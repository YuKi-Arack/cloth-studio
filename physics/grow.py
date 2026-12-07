#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
grow.py — 让 `.r` 归档里的某个 UnityFS 段变长，并同步更新 manifest。

背景
----
`.r` 是多个完整 UnityFS 段顺序拼接的归档（YooAsset 2.3 ArchiveFileBuildPipeline）。
段长不存盘，运行时由 manifest 的 56 字节段表推出：

    size[i] = off[i+1] - off[i]            末段 = bundle.size - off[last]

所以"把某段变长"必须同时改三处，否则游戏仍按旧偏移去读，报
`Unable to read header from archive file`（随后 YooAsset 会删除该 .r）：

  1. `.r`：在该段**末尾**插入 N 个 0x00，并把段头的 size 字段（`>i64`）+= N
           → 后面的段在文件里整体后移 N，文件总长 += N
  2. manifest 包表（48 B/条，位置由 manifest_layout.locate() 自动定位）：该
     bundle 的 i64 size += N
  3. manifest 段表（56 B/条，同样自动定位）：该 bundle 里 off >= 插入点的
     `+4` u64 段偏移 += N（该 bundle 的其它段、别的 bundle 的记录一律不动）
     表位置**不写死**：游戏每次更新都会变，写成常量会在更新后写错字节。
  4. `.hash` = md5(新 manifest)，32 字节小写十六进制（无换行）

段内数据区（块表 + 压缩块）的布局完全不变，插入的 0 全部落在段尾，所以
块表定位、LZ4 解压、明文都与原件逐字节一致。

**本工具只读游戏目录**，所有产物写到 `out_dir`。

API
---
    grow_segment(r_path, manifest_path, hash_path, seg_index, extra_bytes, out_dir)
        -> dict   # 三个产物的路径 + md5，外加统计

CLI
---
    python grow.py --dry                 # 只演算并打印，不写任何文件
    python grow.py                       # 默认：2z58 第 56 段（off=1758914）+64
    python grow.py --seg 59 --extra 64   # 换段号（注意：off=1758914 实际是 56 号段）
    python grow.py --seg 56 --extra 64 --out <工作目录>/physics/output

    # 段表 +24 也同步（游戏若校验 +24 时用）
    python grow.py --seg 56 --extra 64 --plus24 next --out physics/output/plus24
    python grow.py --seg 56 --extra 64 --plus24 self --out physics/output/plus24_self

`--plus24` 的两种口径（实测：原表 402,778/402,778 条满足 `+24[row] == size[row+1]`）：
  next  保持全表既有约定（+24 描述"下一条记录那段"），只重算指向被增长段的那一条
  self  按字面公式 `+24[row] == size[row]`（本段大小）重写本 bundle 全部记录

验证请用 `grow_verify.py`（6 项检查，全部在真实产物上跑）。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
import zlib

# 控制台默认 GBK 会把中文和 traceback 弄成乱码；统一 UTF-8（fade_unvoid 只改了 stdout）
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, os.path.join(ROOT, "fade")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fade_unvoid as F                                  # noqa: E402
import manifest_layout as ML                            # noqa: E402
from manifest_chunks import Manifest, CHUNK_SIZE, BUNDLE_SIZE   # noqa: E402

GAME = os.environ.get("CLOTH_GAME", "")     # 命令行默认值；也可 --game-dir / CLOTH_GAME 指定
DEFAULT_R = (GAME + "/BundleFiles/2z58n0ahffxrs7kkp9nqa.r") if GAME else ""


def _default_pair():
    """默认的 manifest/.hash：自动取版本号最大的那份（不写死版本）。"""
    try:
        _data = os.environ.get("CLOTH_DATA_DIR") or HERE
        rec = ML.latest_manifest(GAME, os.path.join(_data, "output", "restore_manifest"))
        return rec["manifest"], rec["hash"]
    except ML.LayoutError as e:
        sys.stderr.write("[warn] 找不到任何 manifest：%s\n" % e)
        return None, None


DEFAULT_MANIFEST, DEFAULT_HASH = _default_pair()
DEFAULT_OUT = os.path.join(os.environ.get("CLOTH_DATA_DIR") or HERE, "output")
# 2z58 的第 56 段就是 off=1758914 那个布料段（_probe 证实；第 59 段是 off=1784595）
DEFAULT_SEG = 56
DEFAULT_EXTRA = 64


class GrowError(RuntimeError):
    """演算/写入阶段的真实错误，直接带上具体数值，不做静默兜底。"""


# ---------------------------------------------------------------- 小工具
_SEG_BUDGET = 64 * 1024 * 1024     # 段表缓存最多占这么多字节
_SEG_CACHE = {}          # (id(字节对象), 长度) -> 段表（同一份 .r 会被反复解析）
_MD5_BUDGET = 130 * 1024 * 1024    # md5 缓存最多占这么多字节
_MD5_CACHE = {}          # id(bytes) -> (长度, md5)；同一份清单一次扩容里要算几十遍


def _md5(b: bytes) -> str:
    """55MB 的 manifest 算一次 md5 要 36ms，一次扩容要算几十次。

    缓存必须**持有对象引用并按身份比对**：只按 id 缓存的话，对象被回收后
    id 会被复用，就会拿别的文件的摘要——表现为"落盘后 md5 与演算不一致"。
    同时只缓存不可变 bytes，bytearray 会被原地修改。
    """
    cacheable = type(b) is bytes
    key = id(b)
    if cacheable:
        hit = _MD5_CACHE.get(key)
        if hit is not None and hit[0] is b:
            return hit[1]
    digest = hashlib.md5(b).hexdigest()
    if cacheable:
        # 按字节封顶：一条 55MB 的清单乘 8 就是 440MB，常驻 worker 会被撑爆
        total = sum(len(v[0]) for v in _MD5_CACHE.values())
        if total + len(b) > _MD5_BUDGET:
            _MD5_CACHE.clear()
        if len(b) <= _MD5_BUDGET:
            _MD5_CACHE[key] = (b, digest)
    return digest


def _read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _segments(data: bytes, label: str = "r") -> list:
    """用 fade_unvoid.iter_parts 解析全部段，并做基本形状检查。"""
    # 缓存里同时**持有数据对象本身**：否则对象被回收后 id 会被复用，
    # 再次用同一个 id 取到的就是别的文件的段表（曾经因此写错产物）。
    cacheable = type(data) is bytes      # bytearray 会被原地改，缓存住就是过期数据
    sig = (id(data), len(data))
    if cacheable:
        hit = _SEG_CACHE.get(sig)
        if hit is not None and hit[0] is data:
            return hit[1]
    parts = list(F.iter_parts(data))
    if not parts:
        raise GrowError("%s 里 iter_parts 一个段都没解析出来" % label)
    if parts[0][0] != 0:
        raise GrowError("%s 首段偏移不是 0（= %d）" % (label, parts[0][0]))
    for i in range(1, len(parts)):
        end = parts[i - 1][0] + parts[i - 1][1]["size"]
        if end != parts[i][0]:
            raise GrowError("%s 第 %d/%d 段不连续：上一段结束 %d，本段开始 %d（gap %d）"
                            % (label, i - 1, i, end, parts[i][0], parts[i][0] - end))
    last_end = parts[-1][0] + parts[-1][1]["size"]
    if last_end != len(data):
        raise GrowError("%s 末段结束 %d != 文件长 %d" % (label, last_end, len(data)))
    if cacheable:
        total = sum(len(v[0]) for v in _SEG_CACHE.values())
        if total + len(data) > _SEG_BUDGET:
            _SEG_CACHE.clear()
        if len(data) <= _SEG_BUDGET:
            _SEG_CACHE[sig] = (data, parts)
    return parts


_MAN_CACHE = {}          # (路径, 大小, mtime) -> Manifest（一次扩容里同一份清单开多次）


def _manifest_cached(path):
    ap = os.path.abspath(path)
    st = os.stat(ap)
    key = (ap, st.st_size, st.st_mtime_ns)
    hit = _MAN_CACHE.get(key)
    if hit is not None:
        return hit
    man = Manifest(path)
    # 每份 55MB，且还会挂 ~60MB 的段表索引；只留最近 2 份，淘汰时把派生结构一起扔掉
    while len(_MAN_CACHE) >= 2:
        _old = _MAN_CACHE.pop(next(iter(_MAN_CACHE)))
        for attr in ("_offsets_cache", "_chunk_sizes_cache"):
            if hasattr(_old, attr):
                setattr(_old, attr, None)
    _MAN_CACHE[key] = man
    return man


def clear_manifest_cache():
    for man in _MAN_CACHE.values():
        for attr in ("_offsets_cache", "_chunk_sizes_cache"):
            if hasattr(man, attr):
                setattr(man, attr, None)
    _MAN_CACHE.clear()
    _MD5_CACHE.clear()
    _SEG_CACHE.clear()


_SIZE_CACHE = []
_IDX_CACHE = []          # [(长度, 指纹, 索引)]：扩容只动几条记录，抽样一致就复用


def _table_fingerprint(data, base, count):
    """段表指纹：扩容会让**一整个后缀的偏移平移**，所以必须密采样。

    6000 个采样点 × 2 次 unpack ≈ 几毫秒，但任何成片的偏移变化都会被抓到；
    只在真的无关紧要时才允许复用（否则宁可全表重扫）。
    """
    if count <= 0:
        return ()
    step = max(1, count // 6000)
    rows = []
    for k in range(0, count, step):
        q = base + k * CHUNK_SIZE
        rows.append((k, struct.unpack_from("<I", data, q)[0],
                     struct.unpack_from("<Q", data, q + 4)[0]))
    return tuple(rows)


def _fingerprint_ok(data, base, count, fp):
    for k, idx, off in fp:
        q = base + k * CHUNK_SIZE
        if struct.unpack_from("<I", data, q)[0] != idx:
            return False
        if struct.unpack_from("<Q", data, q + 4)[0] != off:
            return False
    return True


def _offsets_by_index(man: Manifest) -> dict:
    """bundle 下标 -> [(row, offset)]（表内顺序）。

    40 万条记录用 Python 逐条 unpack 要 0.3~1.7s，而一次扩容里会被问好几次；
    这里用 numpy 的跨步视图直接读结构体，再按下标分组，结果与逐条解析完全一致。
    """
    sig = ((man.layout or {}).get("md5"), len(man.data))
    hit = getattr(man, "_offsets_cache", None)
    if hit and hit[0] == sig:
        return hit[1]
    n, cs = man.chunk_count, man.chunk_start
    out = {}
    if n > 0:
        try:
            import numpy as np
        except Exception:
            np = None
        if np is not None:
            buf = np.frombuffer(man.data, dtype=np.uint8, count=n * CHUNK_SIZE, offset=cs)
            idxs = np.ndarray((n,), dtype=np.dtype("<u4"), buffer=buf, offset=0,
                              strides=(CHUNK_SIZE,))
            offs = np.ndarray((n,), dtype=np.dtype("<u8"), buffer=buf, offset=4,
                              strides=(CHUNK_SIZE,))
            order = np.argsort(idxs, kind="stable")
            si = idxs[order]
            so = offs[order]
            bounds = np.flatnonzero(np.diff(si)) + 1
            starts = np.concatenate((np.array([0], dtype=order.dtype), bounds))
            ends = np.concatenate((bounds, np.array([n], dtype=order.dtype)))
            for a, b in zip(starts.tolist(), ends.tolist()):
                out[int(si[a])] = list(zip(order[a:b].tolist(), so[a:b].tolist()))
        else:                                   # 没有 numpy 就退回逐条解析
            data = man.data
            for row in range(n):
                base = cs + row * CHUNK_SIZE
                idx = struct.unpack_from("<I", data, base)[0]
                off = struct.unpack_from("<Q", data, base + 4)[0]
                out.setdefault(idx, []).append((row, off))
    man._offsets_cache = (sig, out)
    return out


def _chunk_sizes(data, man: Manifest) -> list:
    """每行记录所描述那段的 size：同一 bundle 内「下一条偏移 − 本条偏移」，
    该 bundle 末段 = `bundle.size − 末段偏移`（bundle.size 也从 `data` 里读，
    这样传改过的 manifest 时算的是新布局）。

    这里按包分组后一次性算完；用 numpy 做差分，402782 条从 ~1.1s 降到 ~0.1s。
    """
    sig = ((man.layout or {}).get("md5"), len(data))
    hit = getattr(man, "_chunk_sizes_cache", None)
    if hit and hit[0] == sig:
        return list(hit[1])
    cs = man.chunk_start
    n = man.chunk_count
    # 分组信息（行号）与 _offsets_by_index 完全一致，直接复用，不必再扫一遍
    by_idx = _offsets_by_index(man)
    try:
        import numpy as np
    except Exception:
        np = None
    if np is not None and n > 0:
        buf = np.frombuffer(data, dtype=np.uint8, count=n * CHUNK_SIZE, offset=cs)
        offs = np.ndarray((n,), dtype=np.dtype("<u8"), buffer=buf, offset=4,
                          strides=(CHUNK_SIZE,))
        sizes_arr = np.zeros(n, dtype=np.int64)
        bb = man.bundle_start
        for idx, rr in by_idx.items():
            rows = np.fromiter((r for r, _o in rr), dtype=np.int64, count=len(rr))
            o = offs[rows]
            bsize = struct.unpack_from("<q", data, bb + idx * BUNDLE_SIZE)[0]
            if len(rows) > 1:
                sizes_arr[rows[:-1]] = np.diff(o)
            sizes_arr[rows[-1]] = bsize - o[-1]
        sizes = sizes_arr.tolist()
    else:
        sizes = [0] * n
        for idx, rr in by_idx.items():
            bsize = struct.unpack_from("<q", data, man.bundle_start + idx * BUNDLE_SIZE)[0]
            for j, (row, _o) in enumerate(rr):
                off = struct.unpack_from("<Q", data, cs + row * CHUNK_SIZE + 4)[0]
                nxt = (struct.unpack_from("<Q", data, cs + rr[j + 1][0] * CHUNK_SIZE + 4)[0]
                       if j + 1 < len(rr) else bsize)
                sizes[row] = nxt - off
    man._chunk_sizes_cache = (sig, sizes)
    return list(sizes)


def _check_orig_hash(man: Manifest, hash_path: str) -> None:
    """确认 `.hash` 的语义：内容 == md5(manifest)。"""
    if not os.path.exists(hash_path):
        raise GrowError("找不到 .hash 文件: %s" % hash_path)
    txt = _read(hash_path)
    want = _md5(man.data).encode("ascii")
    if txt.strip().lower() != want:
        raise GrowError(".hash 内容与 md5(原 manifest) 不符：.hash=%r md5=%s"
                        % (txt[:64], want.decode()))


def _pick_bundle(man: Manifest, real_offsets: list, r_bytes: bytes, bundle_index):
    """在 bundle 表里唯一定位该 .r，返回 (下标, [(row, off)])。

    优先用"段表偏移逐条与文件相等"这一最强判据；退化时按 CRC / 文件大小。
    """
    by_idx = _offsets_by_index(man)
    if bundle_index is not None:
        rows = by_idx.get(bundle_index)
        if rows is None:
            raise GrowError("bundle 表下标 %d 在段表里没有任何记录" % bundle_index)
        got = [o for _, o in rows]
        if got != real_offsets:
            where = next((i for i, (a, b) in enumerate(zip(real_offsets, got)) if a != b),
                         min(len(real_offsets), len(got)))
            raise GrowError("--index %d 的段偏移与文件不符（首个差异：段 %d，文件=%s，manifest=%s）"
                            % (bundle_index, where,
                               real_offsets[where] if where < len(real_offsets) else "-",
                               got[where] if where < len(got) else "-"))
        return bundle_index, rows

    exact = sorted(i for i, rows in by_idx.items()
                   if [o for _, o in rows] == real_offsets)
    if len(exact) == 1:
        return exact[0], by_idx[exact[0]]
    if len(exact) > 1:
        # 单段的包（段表就一行 offset=0）在这份清单里有 2394 个，段偏移当然全一样。
        # 再按文件大小 / CRC 筛，能把绝大多数分开；剩下真的字节相同的，取第一个
        # 并在 stderr 里说明——那些包内容一样，改哪个记录对游戏都没有区别。
        same_size = [i for i in exact if man.bundle(i)[0] == len(r_bytes)]
        crc0 = zlib.crc32(r_bytes) & 0xFFFFFFFF
        same_crc = [i for i in same_size if man.bundle(i)[2] == crc0]
        if len(same_crc) == 1:
            return same_crc[0], by_idx[same_crc[0]]
        if len(same_size) == 1:
            return same_size[0], by_idx[same_size[0]]
        pick = (same_crc or same_size or exact)[0]
        sys.stderr.write("[warn] 有 %d 个包的段表/大小都对得上（内容很可能是同一份），"
                         "先按 bundle[%d] 处理\n" % (len(same_crc or same_size or exact), pick))
        return pick, by_idx[pick]

    # 退化：CRC 唯一 / 文件大小唯一（文件已改过时 CRC 必然对不上）
    crc = zlib.crc32(r_bytes) & 0xFFFFFFFF
    hits = [i for i in range(man.bundle_count) if man.bundle(i)[2] == crc]
    how = "crc"
    if len(hits) != 1:
        hits = [i for i in range(man.bundle_count) if man.bundle(i)[0] == len(r_bytes)]
        how = "size"
    if len(hits) > 1:
        # 扩段只改段偏移、不改段数：大小撞车时再用"段行数相同"筛一遍。
        # （实测热更里大小相同的包不少，段数往往能分开）
        same_rows = [i for i in hits if len(by_idx.get(i, [])) == len(real_offsets)]
        if len(same_rows) == 1:
            hits = same_rows
            how += "+段数"
    if len(hits) != 1:
        raise GrowError("manifest 里无法唯一定位该 .r（按 CRC、大小、段数都不唯一），请传 --index")
    idx = hits[0]
    rows = by_idx.get(idx, [])
    if len(rows) != len(real_offsets):
        raise GrowError("按 %s 定位到下标 %d，但它有 %d 条段记录，文件有 %d 段；请传 --index"
                        % (how, idx, len(rows), len(real_offsets)))
    print("[warn] 段表偏移与文件不逐条相等（文件已被改过？），退化用 %s 定位到下标 %d" % (how, idx))
    return idx, rows


# ---------------------------------------------------------------- 核心演算
def plan_growth(r_bytes: bytes, man: Manifest, seg_index: int, extra_bytes: int,
                bundle_index=None, plus24="none") -> dict:
    """纯内存演算，不写任何文件。返回全部新字节 + 统计。

    plus24:
      "none"  段表 +24 一律不动（原始约定：主产物）
      "next"  保持整张表的既有约定 `+24[row] == size[row+1]`（实测 402778/402778），
              只把"指向被增长段"的那条记录重算 —— 段表 +24 在新布局下仍然自洽
      "self"  按字面公式 `+24[row] == size[row]`（本段大小，末段 = bundle.size − 末段偏移）重写
              本 bundle 全部记录 —— 注意这与全表其它 402,621 条记录的既有约定不同
    """
    if extra_bytes <= 0:
        raise GrowError("extra_bytes 必须 > 0（收到 %r）" % (extra_bytes,))
    if plus24 not in ("none", "next", "self"):
        raise GrowError("plus24 只能是 none/next/self（收到 %r）" % (plus24,))
    parts = _segments(r_bytes, "原 .r")
    n = len(parts)
    if not (0 <= seg_index < n):
        raise GrowError("seg_index %d 越界（共 %d 段，0 基）" % (seg_index, n))

    off, h = parts[seg_index]
    size = h["size"]
    size_field = h["hdr_end"] - 20                 # 段头 size 字段的绝对偏移
    end = off + size                               # 插入点：该段末尾
    if size_field + 8 > end:
        raise GrowError("段 %d 的 size 字段(%d) 落在段外（段 [%d,%d)），结构异常"
                        % (seg_index, size_field, off, end))
    if struct.unpack_from(">q", r_bytes, size_field)[0] != size:
        raise GrowError("段 %d 头部 size 字段(%d) 与 iter_parts 的 size(%d) 不一致"
                        % (seg_index, struct.unpack_from(">q", r_bytes, size_field)[0], size))

    # 1) .r：段尾插 0，并更新段头 size
    new_r = bytearray(r_bytes[:end]) + bytearray(extra_bytes) + bytearray(r_bytes[end:])
    struct.pack_into(">q", new_r, size_field, size + extra_bytes)
    new_r = bytes(new_r)

    # 自检：重新解析
    new_parts = _segments(new_r, "新 .r")
    if len(new_parts) != n:
        raise GrowError("插入后段数变了：%d -> %d" % (n, len(new_parts)))
    for i in range(n):
        o_old, h_old = parts[i]
        o_new, h_new = new_parts[i]
        want_off = o_old if i <= seg_index else o_old + extra_bytes
        want_size = size + extra_bytes if i == seg_index else h_old["size"]
        if o_new != want_off or h_new["size"] != want_size:
            raise GrowError("插入后段 %d 与预期不符：off %d!=%d size %d!=%d"
                            % (i, o_new, want_off, h_new["size"], want_size))

    # 2) manifest 定位
    idx, rows = _pick_bundle(man, [p[0] for p in parts], r_bytes, bundle_index)
    if len(rows) != n:
        raise GrowError("bundle %d 有 %d 条段记录，文件有 %d 段" % (idx, len(rows), n))

    # 3) 改 bundle 表 size + 段表偏移
    new_man = bytearray(man.data)
    b_pos = man.bundle_start + idx * BUNDLE_SIZE
    old_bsize = struct.unpack_from("<q", new_man, b_pos)[0]
    if old_bsize != len(r_bytes):
        raise GrowError("bundle %d 的 size=%d != 原文件大小 %d（manifest 与文件不是一对，拒绝改）"
                        % (idx, old_bsize, len(r_bytes)))
    struct.pack_into("<q", new_man, b_pos, old_bsize + extra_bytes)

    shifted, kept = [], 0
    for row, o in rows:
        pos = man.chunk_start + row * CHUNK_SIZE + 4
        cur = struct.unpack_from("<Q", new_man, pos)[0]
        if cur != o:
            raise GrowError("段表行 %d 的 +4 字段(%d) 与解析值(%d) 不一致" % (row, cur, o))
        if o >= end:
            struct.pack_into("<Q", new_man, pos, o + extra_bytes)
            shifted.append((row, o, o + extra_bytes))
        else:
            kept += 1
    # 4) 可选：段表 +24 同步（新布局下的"该段 size"，语义见 plus24 说明）
    plus24_fields = []
    plus24_expected = {}
    if plus24 != "none":
        sizes = _chunk_sizes(new_man, man)           # 用改过偏移的 manifest 算 size
        if plus24 == "next":
            # 既有约定：+24[row] == size[row+1]（跨 bundle 边界也一样）
            targets = [(row, sizes[row + 1]) for row, _o in rows
                       if row + 1 < man.chunk_count]
        else:                                        # "self"：+24[row] == size[row]
            targets = [(row, sizes[row]) for row, _o in rows]
        for row, val in targets:
            pos = man.chunk_start + row * CHUNK_SIZE + 24
            cur = struct.unpack_from("<I", new_man, pos)[0]
            if cur != val:
                struct.pack_into("<I", new_man, pos, val)
                plus24_fields.append((row, cur, val))
        for row, val in targets:                     # 自检 B：写回值必须一致
            if struct.unpack_from("<I", new_man, man.chunk_start + row * CHUNK_SIZE + 24)[0] != val:
                raise GrowError("段表行 %d 的 +24 没写对（应为 %d）" % (row, val))
        if plus24 == "next":                         # 该 bundle 每条都要与下一条的 size 对得上
            for row, _o in rows:
                if row + 1 >= man.chunk_count:
                    continue
                v = struct.unpack_from("<I", new_man, man.chunk_start + row * CHUNK_SIZE + 24)[0]
                if v != sizes[row + 1]:
                    raise GrowError("+24 自检失败：行 %d 的 +24=%d != 下一条 size=%d"
                                    % (row, v, sizes[row + 1]))
        else:
            for row, _o in rows:
                v = struct.unpack_from("<I", new_man, man.chunk_start + row * CHUNK_SIZE + 24)[0]
                if v != sizes[row]:
                    raise GrowError("+24 自检失败：行 %d 的 +24=%d != 本段 size=%d"
                                    % (row, v, sizes[row]))
        plus24_expected = {row: val for row, val in targets}
    new_man = bytes(new_man)
    if len(new_man) == len(man.data):
        # 段表行数没变、两张表位置没动，只有数值变了：把布局登记下去，
        # 后面 verify / CRC 同步 / 安装合并再 open 这份清单就不用再搜 2 秒
        ML.remember(new_man, man.layout)

    # 自检：段表 +4 == 新 .r 的 iter_parts 偏移；bundle size == 新文件长
    got = [struct.unpack_from("<Q", new_man, man.chunk_start + row * CHUNK_SIZE + 4)[0]
           for row, _ in rows]
    want = [p[0] for p in new_parts]
    if got != want:
        where = next(i for i, (a, b) in enumerate(zip(want, got)) if a != b)
        raise GrowError("改后段表与 iter_parts 不符（首个差异：段 %d，文件=%d，manifest=%d）"
                        % (where, want[where], got[where]))
    if struct.unpack_from("<q", new_man, b_pos)[0] != len(new_r):
        raise GrowError("改后 bundle size != 新文件长")

    return {
        "parts": parts, "new_parts": new_parts,
        "new_r": new_r, "new_man": new_man,
        "bundle_index": idx, "bundle_pos": b_pos,
        "seg_index": seg_index, "seg_off": off, "seg_size_old": size,
        "seg_size_new": size + extra_bytes, "size_field": size_field,
        "insert_at": end, "extra": extra_bytes,
        "segments": n, "shifted_rows": shifted, "kept_rows": kept,
        "rows": rows, "chunk_start": man.chunk_start,
        "bundle_size_old": old_bsize, "bundle_size_new": len(new_r),
        "old_len": len(r_bytes), "new_len": len(new_r),
        "old_man_len": len(man.data), "new_man_len": len(new_man),
        "r_md5": _md5(r_bytes), "new_r_md5": _md5(new_r),
        "old_man_md5": _md5(man.data), "new_man_md5": _md5(new_man),
        "hash_text": _md5(new_man),
        "fields": 1 + len(shifted),
        "plus24_mode": plus24, "plus24_fields": plus24_fields,
        "plus24_expected": plus24_expected,
    }


def plan_growth_multi(r_bytes: bytes, man: Manifest, grows, bundle_index=None,
                      plus24="next") -> dict:
    """一次把多个段一起拉长：只改一次 manifest、只做一次全表校验。

    grows: [(seg_index, extra_bytes), ...]，必须是同一个 bundle 里互不相同的段。

    为什么要有这个：一次扩容往往要拉长 3~4 个段（每个超出几十字节的块各占一段）。
    逐段做完再下一段，就要把 55MB 的 manifest 反复读、改、写、校验四遍，
    其中 90% 的工作是重复的。这里从后往前插（先插后面的段，前面的偏移不受影响），
    段表只扫一遍，+24 只算一遍。
    """
    grows = [(int(i), int(e)) for i, e in grows]
    if not grows:
        raise GrowError("grows 不能为空")
    for i, e in grows:
        if e <= 0:
            raise GrowError("段 %d 的 extra 必须 > 0（收到 %r）" % (i, e))
    if len({i for i, _ in grows}) != len(grows):
        raise GrowError("同一个段给定了两次：%s" % grows)
    if plus24 not in ("none", "next", "self"):
        raise GrowError("plus24 只能是 none/next/self（收到 %r）" % (plus24,))

    parts = _segments(r_bytes, "原 .r")
    n = len(parts)
    for i, _e in grows:
        if not (0 <= i < n):
            raise GrowError("seg_index %d 越界（共 %d 段，0 基）" % (i, n))

    # 1) .r：从后往前在段尾插 0（先动后面的段，前面的偏移和 size 字段都还在原位）
    new_r = bytearray(r_bytes)
    detail = {}
    for seg, extra in sorted(grows, reverse=True):
        off, h = parts[seg]
        end = off + h["size"]
        size_field = h["hdr_end"] - 20
        if size_field + 8 > end:
            raise GrowError("段 %d 的 size 字段(%d) 落在段外" % (seg, size_field))
        cur = struct.unpack_from(">q", new_r, size_field)[0]
        if cur != h["size"]:
            raise GrowError("段 %d 头部 size 字段(%d) 与解析值(%d) 不一致"
                            % (seg, cur, h["size"]))
        new_r[end:end] = b"\0" * extra
        struct.pack_into(">q", new_r, size_field, h["size"] + extra)
        detail[seg] = {"seg_off": off, "seg_size_old": h["size"],
                       "seg_size_new": h["size"] + extra,
                       "insert_at": end, "extra": extra}
    new_r = bytes(new_r)

    # 2) 自检：段数不变，每段偏移/大小符合预期
    new_parts = _segments(new_r, "新 .r")
    if len(new_parts) != n:
        raise GrowError("插入后段数变了：%d -> %d" % (n, len(new_parts)))
    total_extra = sum(e for _i, e in grows)
    adds = [0] * n                      # 第 i 段之前一共插了多少
    acc = 0
    for i in range(n):
        adds[i] = acc
        if i in detail:
            acc += detail[i]["extra"]
    for i in range(n):
        o_old, h_old = parts[i]
        o_new, h_new = new_parts[i]
        want_off = o_old + adds[i]
        want_size = detail[i]["seg_size_new"] if i in detail else h_old["size"]
        if o_new != want_off or h_new["size"] != want_size:
            raise GrowError("插入后段 %d 与预期不符：off %d!=%d size %d!=%d"
                            % (i, o_new, want_off, h_new["size"], want_size))

    # 3) manifest 定位（一次）
    idx, rows = _pick_bundle(man, [p[0] for p in parts], r_bytes, bundle_index)
    if len(rows) != n:
        raise GrowError("bundle %d 有 %d 条段记录，文件有 %d 段" % (idx, len(rows), n))

    new_man = bytearray(man.data)
    b_pos = man.bundle_start + idx * BUNDLE_SIZE
    old_bsize = struct.unpack_from("<q", new_man, b_pos)[0]
    if old_bsize != len(r_bytes):
        raise GrowError("bundle %d 的 size=%d != 原文件大小 %d（manifest 与文件不是一对）"
                        % (idx, old_bsize, len(r_bytes)))
    struct.pack_into("<q", new_man, b_pos, old_bsize + total_extra)

    # 4) 段表偏移：一次扫完。第 i 行对应的段，后面的插入量就是 add
    ends = sorted((detail[i]["insert_at"], i) for i in detail)
    for row, o in rows:
        pos = man.chunk_start + row * CHUNK_SIZE + 4
        cur = struct.unpack_from("<Q", new_man, pos)[0]
        if cur != o:
            raise GrowError("段表行 %d 的 +4 字段(%d) 与解析值(%d) 不一致" % (row, cur, o))
    # 段序号 -> 该段起点之前的插入量
    seg_of_off = {o: i for i, (o, _h) in enumerate(parts)}
    for row, o in rows:
        seg = seg_of_off.get(o)
        if seg is None:
            raise GrowError("段表行 %d 的偏移 %d 不在文件段表里" % (row, o))
        add = adds[seg]
        if add:
            struct.pack_into("<Q", new_man, man.chunk_start + row * CHUNK_SIZE + 4, o + add)

    # 5) +24 同步（新布局下的"该段 size"）
    plus24_fields = []
    if plus24 != "none":
        sizes = _chunk_sizes(new_man, man)
        if plus24 == "next":
            targets = [(row, sizes[row + 1]) for row, _o in rows
                       if row + 1 < man.chunk_count]
        else:
            targets = [(row, sizes[row]) for row, _o in rows]
        for row, val in targets:
            pos = man.chunk_start + row * CHUNK_SIZE + 24
            cur = struct.unpack_from("<I", new_man, pos)[0]
            if cur != val:
                struct.pack_into("<I", new_man, pos, val)
                plus24_fields.append((row, cur, val))
        for row, val in targets:                 # 自检：写回值必须一致
            got = struct.unpack_from("<I", new_man, man.chunk_start + row * CHUNK_SIZE + 24)[0]
            if got != val:
                raise GrowError("段表行 %d 的 +24 没写对（应为 %d，实为 %d）" % (row, val, got))
    new_man = bytes(new_man)
    if len(new_man) == len(man.data):
        # 段表行数没变、两张表位置没动，只有数值变了：把布局登记下去，
        # 后面 verify / CRC 同步 / 安装合并再 open 这份清单就不用再搜 2 秒
        ML.remember(new_man, man.layout)

    # 6) 终检：段表 +4 == 新 .r 的段偏移；bundle size == 新文件长
    got = [struct.unpack_from("<Q", new_man, man.chunk_start + row * CHUNK_SIZE + 4)[0]
           for row, _ in rows]
    want = [p[0] for p in new_parts]
    if got != want:
        where = next(i for i, (a, b) in enumerate(zip(want, got)) if a != b)
        raise GrowError("改后段表与段偏移不符（首个差异：段 %d，文件=%d，manifest=%d）"
                        % (where, want[where], got[where]))
    if struct.unpack_from("<q", new_man, b_pos)[0] != len(new_r):
        raise GrowError("改后 bundle size != 新文件长")

    return {
        "parts": parts, "new_parts": new_parts, "grows": detail,
        "new_r": new_r, "new_man": new_man,
        "bundle_index": idx, "bundle_pos": b_pos,
        "total_extra": total_extra, "adds": adds,
        "rows": rows, "chunk_start": man.chunk_start,
        "bundle_size_old": old_bsize, "bundle_size_new": len(new_r),
        "old_len": len(r_bytes), "new_len": len(new_r),
        "r_md5": _md5(r_bytes), "new_r_md5": _md5(new_r),
        "old_man_md5": _md5(man.data), "new_man_md5": _md5(new_man),
        "hash_text": _md5(new_man),
        "plus24_mode": plus24, "plus24_fields": plus24_fields,
    }


# ---------------------------------------------------------------- 对外 API
def grow_segment(r_path, manifest_path, hash_path, seg_index, extra_bytes, out_dir,
                 bundle_index=None, plus24="none", verbose=True):
    """让 `.r` 的第 seg_index 段变长 extra_bytes，并生成配套 manifest/.hash。

    只读 r_path / manifest_path / hash_path；产物写入 out_dir：
        grown_<原包名>  manifest_grown.bytes  manifest_grown.hash

    plus24="none"（默认）不动段表 +24；"next" 按全表既有约定、只重算被增长段那条；
    "self" 按字面公式把本 bundle 全部记录的 +24 写成"本段 size"（见 plan_growth）。

    返回 dict（三个产物的路径 + md5 + 统计）。
    """
    r_bytes = _read(r_path)
    man = _manifest_cached(manifest_path)
    _check_orig_hash(man, hash_path)
    plan = plan_growth(r_bytes, man, seg_index, extra_bytes, bundle_index, plus24)

    base = os.path.basename(r_path)
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    r_out = os.path.join(out_dir, "grown_" + base)
    man_out = os.path.join(out_dir, "manifest_grown.bytes")
    hash_out = os.path.join(out_dir, "manifest_grown.hash")
    targets = ((r_out, plan["new_r"]), (man_out, plan["new_man"]),
               (hash_out, plan["hash_text"].encode("ascii")))
    for path, data in targets:
        with open(path, "wb") as f:
            f.write(data)

    # 读回磁盘重新算 md5，确保落盘内容与演算一致
    r_md5, man_md5, hash_md5 = (_md5(_read(p)) for p in (r_out, man_out, hash_out))
    if r_md5 != plan["new_r_md5"] or man_md5 != plan["new_man_md5"]:
        raise GrowError("落盘后 md5 与演算不一致：r %s/%s  manifest %s/%s"
                        % (r_md5, plan["new_r_md5"], man_md5, plan["new_man_md5"]))
    if _read(hash_out) != man_md5.encode("ascii"):
        raise GrowError("written .hash 内容 != md5(manifest_grown.bytes)")

    res = {
        # 三个产物
        "r_path": r_out, "r_md5": r_md5, "r_size": plan["new_len"],
        "manifest_path": man_out, "manifest_md5": man_md5, "manifest_size": plan["new_man_len"],
        "hash_path": hash_out, "hash_md5": hash_md5, "hash_text": plan["hash_text"],
        # 定位与统计
        "bundle_index": plan["bundle_index"], "seg_index": seg_index,
        "seg_off": plan["seg_off"], "seg_size_old": plan["seg_size_old"],
        "seg_size_new": plan["seg_size_new"], "extra_bytes": extra_bytes,
        "segments": plan["segments"], "changed_offsets": len(plan["shifted_rows"]),
        "changed_fields": plan["fields"],
        "old_r_size": plan["old_len"], "old_r_md5": plan["r_md5"],
        "old_manifest_md5": plan["old_man_md5"],
        "plus24_mode": plan["plus24_mode"], "plus24_fields": plan["plus24_fields"],
    }
    if verbose:
        _print_result(res)
    return res


def _print_result(res):
    print("== grown ==")
    print("  .r        %s" % res["r_path"])
    print("            size %d (%+d)  md5 %s" % (res["r_size"], res["extra_bytes"], res["r_md5"]))
    print("  manifest  %s" % res["manifest_path"])
    print("            size %d  md5 %s" % (res["manifest_size"], res["manifest_md5"]))
    print("  .hash     %s" % res["hash_path"])
    print("            md5(自身)=%s  内容=%s" % (res["hash_md5"], res["hash_text"]))
    print("  bundle    idx=%d  seg=%d (off=%d)  size %d -> %d"
          % (res["bundle_index"], res["seg_index"], res["seg_off"],
             res["seg_size_old"], res["seg_size_new"]))
    print("  改动字段  1 (bundle size) + %d (段偏移) = %d"
          % (res["changed_offsets"], res["changed_fields"]))
    if res["plus24_mode"] != "none":
        print("  +24 同步  mode=%s，实际改写 %d 条（其余已是目标值）"
              % (res["plus24_mode"], len(res["plus24_fields"])))
        for row, old, new in res["plus24_fields"][:8]:
            print("            行 %d  +24 %d -> %d" % (row, old, new))
        if len(res["plus24_fields"]) > 8:
            print("            ... 其余 %d 条" % (len(res["plus24_fields"]) - 8))


# ---------------------------------------------------------------- dry
def run_dry(a):
    r_bytes = _read(a.r)
    man = _manifest_cached(a.manifest)
    _check_orig_hash(man, a.hash)
    plan = plan_growth(r_bytes, man, a.seg, a.extra, a.index, a.plus24)

    print("== grow.py --dry （只演算，不写任何文件） ==")
    print("r            %s" % a.r)
    print("             size %d -> %d  (%+d)  md5(预测) %s"
          % (plan["old_len"], plan["new_len"], plan["extra"], plan["new_r_md5"]))
    print("segments     %d（首段 0，末段结束 %d == 原文件长）"
          % (plan["segments"], plan["old_len"]))
    print("target       seg %d  off=%d  size %d -> %d"
          % (plan["seg_index"], plan["seg_off"], plan["seg_size_old"], plan["seg_size_new"]))
    print("             段头 size 字段 @ %d（abs），插入点 @ %d，插入 %d 个 0x00"
          % (plan["size_field"], plan["insert_at"], plan["extra"]))
    print("shifts       %d 段整体后移 %d 字节（末段 off %d -> %d）"
          % (len(plan["shifted_rows"]), plan["extra"],
             plan["parts"][-1][0], plan["parts"][-1][0] + plan["extra"]))
    print("manifest     %s" % a.manifest)
    print("             段表 0x%X x%d 条 / bundle 表 0x%X x%d 条"
          % (man.chunk_start, man.chunk_count, man.bundle_start, man.bundle_count))
    print("bundle       idx=%d size %d -> %d（48B 记录 @0x%X）"
          % (plan["bundle_index"], plan["bundle_size_old"], plan["bundle_size_new"],
             plan["bundle_pos"]))
    print("段偏移改动   %d 条（保持不动的旧段 %d 条）"
          % (len(plan["shifted_rows"]), plan["kept_rows"]))
    print("manifest 改动字段数 = 1 (bundle size) + %d (段偏移) = %d"
          % (len(plan["shifted_rows"]), plan["fields"]))
    if plan["plus24_mode"] != "none":
        print("+24 同步     mode=%s：目标 %d 条，实际改写 %d 条（其余已是目标值）"
              % (plan["plus24_mode"], len(plan["plus24_expected"]),
                 len(plan["plus24_fields"])))
        for row, old, new in plan["plus24_fields"][:5]:
            print("             行 %d  +24 %d -> %d" % (row, old, new))
        if len(plan["plus24_fields"]) > 5:
            print("             ... 其余 %d 条" % (len(plan["plus24_fields"]) - 5))
    print("新 manifest  size %d  md5(预测) %s" % (plan["new_man_len"], plan["new_man_md5"]))
    print("新 .hash     %s（32 B ascii，无换行）" % plan["hash_text"])
    print("产物将写到   %s" % os.path.join(os.path.abspath(a.out),
                                          "grown_" + os.path.basename(a.r)))
    print("             %s" % os.path.join(os.path.abspath(a.out), "manifest_grown.bytes"))
    print("             %s" % os.path.join(os.path.abspath(a.out), "manifest_grown.hash"))
    print("跳过/未做：")
    print("  - 不写任何产物（--dry），三个 md5 都是内存演算值")
    print("  - 不读回磁盘校验（没有落盘），落盘后的 md5 由 grow_segment 复核")
    print("  - 不跑 6 项验证（dry 无产物；真实产物由 grow_verify.py 检查）")
    print("  - 不验证游戏能否加载（需人工安装测试；本工具绝不直接写游戏目录）")
    if plan["plus24_mode"] == "none":
        print("  - manifest 除该 bundle 的 size 字段与它的段偏移外一律不动"
              "（含段表 +24 旧值，按题目要求保持原样）")
    else:
        print("  - manifest 只动 size、段偏移、以及本 bundle 的 +24（mode=%s），其它字节不动"
              % plan["plus24_mode"])
    return plan


# ---------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="让 .r 里某个 UnityFS 段变长，并同步更新 manifest 段表（只读游戏目录）")
    ap.add_argument("--dry", action="store_true", help="只演算并打印，不写任何文件")
    ap.add_argument("--r", default=DEFAULT_R, help="输入 .r（只读）")
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST, help="输入 manifest .bytes（只读）")
    ap.add_argument("--hash", default=DEFAULT_HASH, help="输入 manifest .hash（只读）")
    ap.add_argument("--seg", type=int, default=DEFAULT_SEG,
                    help="段号，0 基；56 = off1758914 那个布料段（默认 56）")
    ap.add_argument("--extra", type=int, default=DEFAULT_EXTRA, help="插入的 0 字节数（默认 64）")
    ap.add_argument("--out", default=DEFAULT_OUT, help="产物目录（默认 physics/output）")
    ap.add_argument("--index", type=int, default=None, help="手动指定 bundle 表下标（默认自动定位）")
    ap.add_argument("--plus24", choices=["none", "next", "self"], default="none",
                    help="段表 +24 同步：none=不动（默认）；next=保持整表既有约定 "
                         "「+24[row]==size[row+1]」，只重算被增长段那条；"
                         "self=按字面公式把本 bundle 全部记录写成「本段 size」")
    a = ap.parse_args(argv)
    if a.dry:
        run_dry(a)
        return 0
    grow_segment(a.r, a.manifest, a.hash, a.seg, a.extra, a.out,
                 bundle_index=a.index, plus24=a.plus24)
    return 0


if __name__ == "__main__":
    sys.exit(main())
