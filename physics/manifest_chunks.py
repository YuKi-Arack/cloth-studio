#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
manifest_chunks.py — where a YooAsset 2.3.1 package manifest records the
per-UnityFS-segment offsets of a `.r` archive file.

Verified layout of `0release_<pkg>_<ver>.bytes` (AzurPromilia JP, 2026-12):

    0x000000  header      "OOY\\0" + "2.3.1" + flags + build/package strings
    0x00005E  u32         asset count                       (432,931 for default_package)
    0x000062  asset table (variable length; not decoded here)
    [CH]      chunk table: <count> records x 56 bytes        <-- THE OFFSET TABLE
              (position/count vary per build; located by manifest_layout.locate())
                  +0  u32  index into the bundle table (i.e. which .r file)
                  +4  u64  byte offset of this UnityFS segment inside that .r
                  +12 u32  == 1
                  +16 u32  global chunk counter (0 .. 402778, +1 per record)
                  +20 u32  ?               (small, multiple of 512)
                  +24 u32  size of the NEXT chunk record's segment
                  +28 u32  == 0
                  +32 u32  ?   (32-bit hash-like value)
                  +36 u32  == +16 of the next record
                  +40 u32  ?   (0..3)
                  +44 u32  cumulative sum of +48
                  +48 u32  ?   (small)
                  +52 u32  == 0
    [BT]      bundle table: 9,346 records x 48 bytes
                  +0  i64  file size (bytes, must equal the real .r length)
                  +8  u32  bundle id          (stable across builds, e.g. 9255)
                  +12 u32  CRC32 of the .r file as built
                  +16 32 B opaque blob (build-time hash, not offsets)
    [EOF]     tail, 16 bytes for default_package

A `.r` file is a concatenation of whole UnityFS bundles (YooAsset 2.3
"archive file" pipeline); the chunk table is the only place that says where
each of them starts.  There is no container header in front of the first
`UnityFS`.

CLI
    python manifest_chunks.py info   <manifest.bytes>
    python manifest_chunks.py dump   <manifest.bytes> --index 1471 [--limit 5]
    python manifest_chunks.py verify <manifest.bytes> <bundle.r> [--index N]
    python manifest_chunks.py find   <manifest.bytes> --size 5104172
    python manifest_chunks.py poison <manifest.bytes> --index 1471 --delta 1 --out x.bytes

`poison` is a *dry* helper for the decisive experiment: it rewrites the u64
offset of every chunk of one bundle (or of every bundle with --all) and writes
the result to a NEW file; it never touches the game directory.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
import zlib
from collections import defaultdict

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# 记录长度与"表在哪"统一由 manifest_layout 决定（不再写死 0x101B01A/0x3496366）
import manifest_layout as ML                                # noqa: E402

CHUNK_SIZE = ML.SEG_REC
BUNDLE_SIZE = ML.BUNDLE_REC


class Manifest:
    def __init__(self, path: str):
        self.path = path
        self.data = open(path, "rb").read()
        self.layout = ML.locate(self.data)
        self.chunk_start = self.layout["seg_base"]
        self.chunk_count = self.layout["seg_count"]
        self.bundle_start = self.layout["bundle_base"]
        self.bundle_count = self.layout["bundle_count"]

    # ---------------------------------------------------------------- layout
    def _locate_chunks(self):
        """兼容旧接口：段表位置一律来自 manifest_layout.locate()。"""
        L = getattr(self, "layout", None) or ML.locate(self.data)
        return L["seg_base"], L["seg_count"]

    def _locate_bundles(self):
        """兼容旧接口：包表位置一律来自 manifest_layout.locate()。"""
        L = getattr(self, "layout", None) or ML.locate(self.data)
        return L["bundle_base"], L["bundle_count"]


    # ---------------------------------------------------------------- records
    def chunk(self, row: int):
        o = self.chunk_start + row * CHUNK_SIZE
        idx = struct.unpack_from("<I", self.data, o)[0]
        off = struct.unpack_from("<Q", self.data, o + 4)[0]
        return idx, off

    def chunks_of(self, index: int):
        """[(global_row, offset)] for one bundle index, table order."""
        rows = self._rows_of(index)
        return [(row, self.chunk(row)[1]) for row in rows]

    def _rows_of(self, index: int):
        """该 bundle 在段表里的所有行号。整表 16 万行逐行解包要 0.3s，
        这里用 numpy 一次读出"每行首字段"再比对，几十微秒。"""
        if getattr(self, "_by_bundle", None) is None:
            self._by_bundle = {}
            try:
                import numpy as np
                mv = memoryview(self.data)
                raw = np.frombuffer(mv, dtype=np.uint32,
                                    count=self.chunk_count * (CHUNK_SIZE // 4),
                                    offset=self.chunk_start)
                ids = raw[:: CHUNK_SIZE // 4]
                order = np.argsort(ids, kind="stable")
                si = ids[order]
                bounds = np.flatnonzero(np.diff(si)) + 1
                starts = np.concatenate((np.array([0], dtype=order.dtype), bounds))
                ends = np.concatenate((bounds, np.array([len(ids)], dtype=order.dtype)))
                self._by_bundle = {int(si[a]): order[a:b]
                                   for a, b in zip(starts.tolist(), ends.tolist())}
            except Exception:
                self._by_bundle = None
                return [row for row in range(self.chunk_count) if self.chunk(row)[0] == index]
        hit = self._by_bundle.get(index)
        if hit is None:
            return []
        return hit.tolist() if hasattr(hit, "tolist") else list(hit)

    def bundle(self, index: int):
        o = self.bundle_start + index * BUNDLE_SIZE
        size, bid, crc = struct.unpack_from("<qII", self.data, o)
        return size, bid, crc, self.data[o + 16:o + 48]

    def find_bundle(self, *, size=None, crc=None) -> int:
        hits = []
        for i in range(self.bundle_count):
            s, _bid, c, _b = self.bundle(i)
            if (size is None or s == size) and (crc is None or c == crc):
                hits.append(i)
        if len(hits) != 1:
            raise SystemExit("find_bundle: %d matches" % len(hits))
        return hits[0]

    # ---------------------------------------------------------------- checks
    def verify_file(self, path: str) -> bool:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from fade.fade_unvoid import iter_parts
        data = open(path, "rb").read()
        real = [off for off, _h in iter_parts(data)]
        crc = zlib.crc32(data) & 0xFFFFFFFF
        try:
            idx = self.find_bundle(crc=crc)
        except SystemExit:
            idx = self.find_bundle(size=len(data))
        got = [off for _row, off in self.chunks_of(idx)]
        print("file        %s" % path)
        print("bundle idx  %d  declared size %d  real size %d" %
              (idx, self.bundle(idx)[0], len(data)))
        print("segments    real=%d manifest=%d" % (len(real), len(got)))
        print("offsets match:", got == real)
        if got != real:
            for i, (a, b) in enumerate(zip(real, got)):
                if a != b:
                    print("  first diff segment %d: real=%d manifest=%d" % (i, a, b))
                    break
        return got == real


def cmd_info(man: Manifest):
    print("manifest        %s (%d bytes)" % (man.path, len(man.data)))
    print("chunk table     0x%X .. 0x%X  records=%d  (%d bytes)" %
          (man.chunk_start, man.chunk_start + man.chunk_count * CHUNK_SIZE,
           man.chunk_count, man.chunk_count * CHUNK_SIZE))
    print("bundle table    0x%X .. 0x%X  records=%d" %
          (man.bundle_start, man.bundle_start + man.bundle_count * BUNDLE_SIZE,
           man.bundle_count))
    print("tail bytes      %d" % (len(man.data) - man.bundle_start - man.bundle_count * BUNDLE_SIZE))
    ids = defaultdict(int)
    zero = 0
    for row in range(man.chunk_count):
        i, off = man.chunk(row)
        ids[i] += 1
        zero += off == 0
    print("distinct bundle indices referenced: %d" % len(ids))
    print("records with offset 0 (first chunk of a file): %d" % zero)


def cmd_dump(man: Manifest, index: int, limit: int):
    print("bundle record #%d: size=%d id=%d crc=%08x blob=%s" %
          ((index,) + man.bundle(index)[:3] + (man.bundle(index)[3].hex(),)))
    rows = man.chunks_of(index)
    print("chunk records: %d" % len(rows))
    for row, off in rows[:limit]:
        nxt = man.chunk(row + 1) if row + 1 < man.chunk_count else (None, None)
        print("  row %6d @0x%08X  offset %-9d  next=%s" %
              (row, man.chunk_start + row * CHUNK_SIZE, off, nxt))


def cmd_poison(man: Manifest, index, delta: int, out: str, all_files: bool):
    d = bytearray(man.data)
    n = 0
    for row in range(man.chunk_count):
        idx = struct.unpack_from("<I", d, man.chunk_start + row * CHUNK_SIZE)[0]
        if all_files or idx == index:
            o = man.chunk_start + row * CHUNK_SIZE + 4
            v = struct.unpack_from("<Q", d, o)[0]
            struct.pack_into("<Q", d, o, v + delta)
            n += 1
    open(out, "wb").write(d)
    print("patched %d chunk offsets by %+d -> %s" % (n, delta, out))
    print("new md5 %s (the .hash file must be rewritten with this)" % hashlib.md5(d).hexdigest())


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["info", "dump", "verify", "find", "poison"])
    ap.add_argument("manifest")
    ap.add_argument("bundle", nargs="?")
    ap.add_argument("--index", type=int)
    ap.add_argument("--size", type=int)
    ap.add_argument("--delta", type=int, default=1)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--out")
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)

    man = Manifest(a.manifest)
    if a.cmd == "info":
        cmd_info(man)
    elif a.cmd == "dump":
        cmd_dump(man, a.index, a.limit)
    elif a.cmd == "verify":
        ok = man.verify_file(a.bundle)
        return 0 if ok else 1
    elif a.cmd == "find":
        i = man.find_bundle(size=a.size)
        print("bundle index %d" % i)
        cmd_dump(man, i, a.limit)
    elif a.cmd == "poison":
        cmd_poison(man, a.index, a.delta, a.out, a.all)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
