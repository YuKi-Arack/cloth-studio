#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
grow_verify.py — 验证 `grow.py` 的产物：段变长后 `.r` 仍自洽，且 manifest 段表逐条跟上。

六项检查（对应任务书）
  1. 用 fade_unvoid.iter_parts 重解析新 `.r`：段数不变、首段 0、末段结束 == 文件长、
     段间不连续处全为 0；另加结构检查：插入的 N 个 0 正好在目标段尾部、
     目标段原有字节与原件相同、其后内容整体后移 N。
  2. 用 manifest_chunks 的解析函数读新 manifest：该 bundle 的段偏移逐条 == iter_parts（n/n）。
  3. bundle 表里该条 size == 新文件长度。
  4. 除该 bundle 的 size 字段和它的段偏移外，manifest 其它字节逐个相同。
  5. 所有段仍能 `_part_bytes_and_blocks` 解出数据（失败 0），且段内明文与原件逐字节一致。
  6. 段数、其它 bundle 的段记录不受影响（段表 +16 计数链仍连续、其它行字节全同、
     bundle 记录的 id/crc/blob 不变）。

附加：`.hash` == md5(新 manifest)（32 B 小写十六进制）。

用法
    python grow_verify.py                    # 默认检查 physics/output 里的主产物
    python grow_verify.py --grown-r ... --manifest ... --hash ... --seg 59 --extra 64
    python grow_verify.py --grown-r ... --orig-r F:/.../2z58....r --seg 56 --extra 64

退出码 0 = 全部通过。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys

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

import fade_unvoid as F                                   # noqa: E402
from manifest_chunks import Manifest, CHUNK_SIZE, BUNDLE_SIZE   # noqa: E402

GAME = os.environ.get("CLOTH_GAME", "")
DEF_ORIG_R = (GAME + "/BundleFiles/2z58n0ahffxrs7kkp9nqa.r") if GAME else ""
DEF_ORIG_MAN = GAME + "/ManifestFiles/0release_default_package_3299062.bytes"
_DATA_HOME = os.environ.get("CLOTH_DATA_DIR") or HERE
OUT = os.path.join(_DATA_HOME, "output")
DEF_GROWN_R = os.path.join(OUT, "grown_2z58n0ahffxrs7kkp9nqa.r")
DEF_MAN = os.path.join(OUT, "manifest_grown.bytes")
DEF_HASH = os.path.join(OUT, "manifest_grown.hash")


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


def read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def chunk_sizes(data, man) -> list:
    """每行记录所描述那段的 size：同一 bundle 内「下一条偏移 − 本条偏移」，
    末段 = `bundle.size − 末段偏移`（bundle.size 从 data 里读）。"""
    cs = man.chunk_start
    by_idx = {}
    for row in range(man.chunk_count):
        idx = struct.unpack_from("<I", data, cs + row * CHUNK_SIZE)[0]
        off = struct.unpack_from("<Q", data, cs + row * CHUNK_SIZE + 4)[0]
        by_idx.setdefault(idx, []).append((row, off))
    sizes = [0] * man.chunk_count
    for idx, rr in by_idx.items():
        bsize = struct.unpack_from("<q", data, man.bundle_start + idx * BUNDLE_SIZE)[0]
        for j, (row, off) in enumerate(rr):
            sizes[row] = (rr[j + 1][1] - off) if j + 1 < len(rr) else (bsize - off)
    return sizes


def f24(man, row) -> int:
    return struct.unpack_from("<I", man.data, man.chunk_start + row * CHUNK_SIZE + 24)[0]


class Report:
    def __init__(self):
        self.rows = []
        self.failed = 0

    def add(self, no, title, ok, detail):
        self.rows.append((no, title, ok, detail))
        if not ok:
            self.failed += 1
        print("[%s] %-14s %s  %s" % (no, title, "PASS" if ok else "FAIL", detail))

    def summary(self, n):
        print()
        if self.failed:
            print("结果：%d/%d 项通过，%d 项失败" % (n - self.failed, n, self.failed))
        else:
            print("结果：%d/%d 全部通过" % (n, n))
        return 0 if self.failed == 0 else 1


def check_segments(rep, orig, grown, seg, extra):
    o = list(F.iter_parts(orig))
    g = list(F.iter_parts(grown))
    n = len(g)
    ok = True
    notes = []

    if len(g) != len(o):
        ok = False
        notes.append("段数 %d != 原 %d" % (len(g), len(o)))
    else:
        notes.append("段数 %d == %d" % (n, len(o)))

    if g and g[0][0] != 0:
        ok = False
        notes.append("首段不是 0（%d）" % g[0][0])
    else:
        notes.append("首段 0")

    last_end = g[-1][0] + g[-1][1]["size"] if g else -1
    if last_end != len(grown):
        ok = False
        notes.append("末段结束 %d != 文件长 %d" % (last_end, len(grown)))
    else:
        notes.append("末段结束 %d == 文件长" % last_end)

    # 段间空洞（不连续处）必须是 0
    gaps = 0
    nz = 0
    for i in range(1, n):
        prev_end = g[i - 1][0] + g[i - 1][1]["size"]
        gap = g[i][0] - prev_end
        if gap < 0:
            ok = False
            notes.append("段 %d 重叠 %d 字节" % (i, -gap))
            continue
        if gap:
            gaps += 1
            nz += sum(1 for c in grown[prev_end:g[i][0]] if c != 0)
    if nz:
        ok = False
    notes.append("空洞 %d 处（非零 %d 字节）" % (gaps, nz))

    # 结构：插入的 0 必须在目标段尾，目标段原有字节不变，其后整体后移 extra
    o_off, o_h = o[seg]
    g_off, g_h = g[seg]
    seg_ok = True
    if g_off != o_off:
        seg_ok = False
        notes.append("目标段起点变了 %d -> %d" % (o_off, g_off))
    if g_h["size"] != o_h["size"] + extra:
        seg_ok = False
        notes.append("目标段 size %d != %d+%d" % (g_h["size"], o_h["size"], extra))
    ins = o_off + o_h["size"]
    if grown[ins:ins + extra] != b"\x00" * extra:
        seg_ok = False
        notes.append("插入区不是全 0")
    # 目标段除"段头 size 字段那 8 字节"外，其余字节必须与原件一致
    sf = o_h["hdr_end"] - 20
    head = bytearray(orig[o_off:ins])
    head2 = bytearray(grown[o_off:ins])
    head[sf - o_off:sf - o_off + 8] = b"\x00" * 8
    head2[sf - o_off:sf - o_off + 8] = b"\x00" * 8
    if head != head2:
        seg_ok = False
        notes.append("目标段原有字节被改动（size 字段除外）")
    elif struct.unpack_from(">q", grown, sf)[0] != o_h["size"] + extra:
        seg_ok = False
        notes.append("段头 size 字段没改对")
    else:
        notes.append("段头 size 字段 %d -> %d" % (o_h["size"], o_h["size"] + extra))
    if grown[ins + extra:] != orig[ins:]:
        seg_ok = False
        notes.append("插入点之后的内容没有整体后移 %d" % extra)
    if not seg_ok:
        ok = False
    else:
        notes.append("插入点 %d 处 %d 个 0，其后整体 +%d" % (ins, extra, extra))

    for i in range(n):
        if i == seg:
            continue
        want_off = o[i][0] if i < seg else o[i][0] + extra
        if g[i][0] != want_off or g[i][1]["size"] != o[i][1]["size"]:
            ok = False
            notes.append("段 %d 偏移/大小异常" % i)
            break
    return ok, "；".join(notes)


def check_manifest_offsets(rep, man, grown, bundle_index):
    g = list(F.iter_parts(grown))
    rows = man.chunks_of(bundle_index)
    got = [off for _row, off in rows]
    want = [off for off, _h in g]
    ok = got == want
    detail = "%d/%d 逐条相等（bundle 下标 %d）" % (
        sum(1 for a, b in zip(got, want) if a == b), len(want), bundle_index)
    if not ok:
        for i, (a, b) in enumerate(zip(want, got)):
            if a != b:
                detail += "；首个差异 段 %d 文件=%d manifest=%d" % (i, a, b)
                break
        else:
            detail += "；长度 %d vs %d" % (len(want), len(got))
    return ok, detail


def check_bundle_size(rep, man, grown, bundle_index):
    size, bid, crc, blob = man.bundle(bundle_index)
    ok = size == len(grown)
    return ok, "bundle[%d].size=%d 文件长=%d id=%d crc=%08x blob=%s" % (
        bundle_index, size, len(grown), bid, crc, blob.hex()[:16])


def check_manifest_bytes(rep, orig_man, new_man, bundle_index, seg, extra, grown,
                         plus24="none"):
    if len(orig_man.data) != len(new_man.data):
        return False, "manifest 长度变了 %d -> %d" % (len(orig_man.data), len(new_man.data))
    try:
        import numpy as np
    except ImportError:                                  # 退化路径
        np = None
    a = orig_man.data
    b = new_man.data

    rows = new_man.chunks_of(bundle_index)
    bpos = new_man.bundle_start + bundle_index * BUNDLE_SIZE
    cs = new_man.chunk_start
    sizes = chunk_sizes(b, new_man)
    if plus24 == "self":
        want24 = {row: sizes[row] for row, _off in rows}
    elif plus24 == "next":
        want24 = {row: sizes[row + 1] for row, _off in rows
                  if row + 1 < new_man.chunk_count}
    else:
        want24 = {}

    allowed = bytearray(len(a))
    allowed[bpos:bpos + 8] = b"\x01" * 8
    for row, _off in rows:
        allowed[cs + row * CHUNK_SIZE + 4: cs + row * CHUNK_SIZE + 12] = b"\x01" * 8
    for row in want24:
        allowed[cs + row * CHUNK_SIZE + 24: cs + row * CHUNK_SIZE + 28] = b"\x01" * 4

    if np is not None:
        x = np.frombuffer(a, dtype=np.uint8)
        y = np.frombuffer(b, dtype=np.uint8)
        diff = np.nonzero(x != y)[0]
        bad = [int(i) for i in diff if not allowed[int(i)]]
        ndiff = int(diff.size)
    else:
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        bad = [i for i in diff if not allowed[i]]
        ndiff = len(diff)

    ok = not bad
    detail = ("改动字节 %d 个，全部落在允许区（bundle size 8B + 该 bundle 每条段记录的 +4 8B"
              "%s）；" % (ndiff, " + 本 bundle 各条 +24 4B" if want24 else ""))
    if bad:
        detail += "越界改动 %d 处，首个 @0x%X" % (len(bad), bad[0])
    else:
        detail += "越界改动 0 处"

    # 逐字段核对：允许区内也必须精确
    g = list(F.iter_parts(grown))
    ins = g[seg][0] + (g[seg][1]["size"] - extra)        # 插入点（新文件坐标）
    field_bad = []
    if struct.unpack_from("<q", b, bpos)[0] != len(grown):
        field_bad.append("size 字段值不对")
    old_rows = orig_man.chunks_of(bundle_index)
    for i, ((row, old_off), (_r2, new_off)) in enumerate(zip(old_rows, rows)):
        want = old_off + extra if old_off >= ins else old_off
        pos = cs + row * CHUNK_SIZE + 4
        got = struct.unpack_from("<Q", b, pos)[0]
        if got != want:
            field_bad.append("段 %d 偏移 %d != %d" % (i, got, want))
            break
    # 该 bundle 里"插入点之前"的段偏移必须一个字节都没动
    # （上面的 want 已经覆盖：old_off < ins 时 want == old_off）
    # bundle 记录里 size 之外的字段必须原封不动
    if a[bpos + 8:bpos + BUNDLE_SIZE] != b[bpos + 8:bpos + BUNDLE_SIZE]:
        field_bad.append("bundle 记录 +8 之后被改动")
    # 本 bundle 各条 +24 必须等于目标值（plus24=none 时一条都不许动）
    for row in want24:
        pos = cs + row * CHUNK_SIZE + 24
        got = struct.unpack_from("<I", b, pos)[0]
        if got != want24[row]:
            field_bad.append("行 %d 的 +24=%d != %d" % (row, got, want24[row]))
            break
    # 除 +24 外，记录其它字段（+12..+24、+28..+56）一个字节都不许变
    for row, _off in rows:
        p = cs + row * CHUNK_SIZE
        hidden = [i for i in range(12, CHUNK_SIZE)
                  if not (24 <= i < 28 and row in want24) and a[p + i] != b[p + i]]
        if hidden:
            field_bad.append("行 %d 的 +%d 字段被改动" % (row, hidden[0]))
            break
    if field_bad:
        ok = False
        detail += "；" + "；".join(field_bad[:3])
    else:
        detail += "；字段值逐个符合预期"
    return ok, detail


def check_decode(rep, orig, grown, seg):
    o = list(F.iter_parts(orig))
    g = list(F.iter_parts(grown))
    failed = []
    plain_diff = []
    meta_diff = []
    plain_ok = 0
    for i, (off, h) in enumerate(g):
        try:
            _u, metas, data = F._part_bytes_and_blocks(grown, h)
        except Exception as e:                            # 真实异常照原样报
            failed.append((i, "%s: %s" % (type(e).__name__, e)))
            continue
        if i < len(o):
            try:
                _u0, metas0, data0 = F._part_bytes_and_blocks(orig, o[i][1])
            except Exception as e:
                meta_diff.append((i, "原件解不开 %s" % e))
                continue
            if data != data0:
                plain_diff.append(i)
            elif [(m[0], m[1], m[2], m[3]) for m in metas] != \
                    [(m[0], m[1], m[2], m[3]) for m in metas0]:
                # 比 (块号, 解压大小, 压缩大小, flags)；块在文件里的绝对位置会随
                # 段整体后移而改变，不属于"块表变化"
                meta_diff.append(i)
            else:
                plain_ok += 1
    ok = not failed and not plain_diff and not meta_diff
    detail = "%d/%d 段可解，失败 %d；明文与原件逐字节一致 %d 段，不一致 %s，块表不一致 %s" % (
        len(g) - len(failed), len(g), len(failed), plain_ok,
        plain_diff[:5] if plain_diff else 0, meta_diff[:5] if meta_diff else 0)
    if failed:
        detail += "；失败段 %s" % (failed[:3],)
    return ok, detail


def check_other_records(rep, orig_man, new_man, bundle_index, grown, seg, extra):
    a, b = orig_man.data, new_man.data
    cs = new_man.chunk_start
    ok = True
    bad = []
    if orig_man.chunk_count != new_man.chunk_count:
        ok = False
        bad.append("段表条数 %d -> %d" % (orig_man.chunk_count, new_man.chunk_count))
    if orig_man.bundle_count != new_man.bundle_count:
        ok = False
        bad.append("bundle 条数 %d -> %d" % (orig_man.bundle_count, new_man.bundle_count))

    n = new_man.chunk_count
    span = n * CHUNK_SIZE
    try:
        import numpy as np
        mask = np.ones(span, dtype=bool)
        for row, _off in new_man.chunks_of(bundle_index):
            mask[row * CHUNK_SIZE:(row + 1) * CHUNK_SIZE] = False
        same = bool(np.array_equal(
            np.frombuffer(a[cs:cs + span], dtype=np.uint8)[mask],
            np.frombuffer(b[cs:cs + span], dtype=np.uint8)[mask]))
    except ImportError:
        same = all(a[cs + i] == b[cs + i] for i in range(span)
                   if (i // CHUNK_SIZE) not in {r for r, _ in new_man.chunks_of(bundle_index)})
    if not same:
        ok = False
        bad.append("其它 bundle 的段记录有变化")

    # +16 全局计数链：逐条 +1
    chain_bad = 0
    prev = struct.unpack_from("<I", b, cs + 16)[0]
    for row in range(1, n):
        cur = struct.unpack_from("<I", b, cs + row * CHUNK_SIZE + 16)[0]
        if cur != prev + 1:
            chain_bad += 1
            if chain_bad == 1:
                bad.append("+16 计数链在行 %d 断裂（%d -> %d）" % (row, prev, cur))
            break
        prev = cur
    if chain_bad:
        ok = False

    # 该 bundle 的段记录条数不变
    rows = len(new_man.chunks_of(bundle_index))
    if rows != len(orig_man.chunks_of(bundle_index)):
        ok = False
        bad.append("该 bundle 段记录 %d -> %d" % (len(orig_man.chunks_of(bundle_index)), rows))

    # bundle 记录的 id/crc/blob 不变（size 已单独检查）
    bpos = new_man.bundle_start + bundle_index * BUNDLE_SIZE
    if a[bpos + 8:bpos + BUNDLE_SIZE] != b[bpos + 8:bpos + BUNDLE_SIZE]:
        ok = False
        bad.append("bundle 记录 +8 之后被改")
    detail = "段表 %d 条 / bundle %d 条均未变；其它 bundle 记录逐字节相同；+16 计数链连续；" \
             "该 bundle 段记录 %d 条" % (n, new_man.bundle_count, rows)
    if bad:
        detail += "；" + "；".join(bad)
    return ok, detail


def check_plus24(rep, new_man, bundle_index, seg, plus24):
    """+24 约定检查。

    实测（原表 402,778/402,778 条）：`+24[row] == size[row+1]`，也就是每条记录
    的 +24 描述的是"下一条记录那段"的大小，跨 bundle 边界也一样。plus24="self"
    是另一种口径（每条 +24 == 本段 size），与全表其它记录约定不同。
    """
    sizes = chunk_sizes(new_man.data, new_man)
    rows = [row for row, _off in new_man.chunks_of(bundle_index)]
    n = new_man.chunk_count
    if plus24 == "self":
        bad = [(row, f24(new_man, row), sizes[row]) for row in rows
               if f24(new_man, row) != sizes[row]]
        ok = not bad
        detail = ("self 口径：本 bundle %d/%d 条 +24 == 本段 size"
                  "（末段 = bundle.size − 末段偏移 = %d）"
                  % (len(rows) - len(bad), len(rows), sizes[rows[-1]]))
        if bad:
            detail += "；不符 %s" % (bad[:3],)
        return ok, detail
    if plus24 == "next":
        bad = [(row, f24(new_man, row), sizes[row + 1]) for row in rows
               if row + 1 < n and f24(new_man, row) != sizes[row + 1]]
        glob = sum(1 for row in range(n - 1) if f24(new_man, row) == sizes[row + 1])
        ok = not bad and glob == n - 1
        detail = ("next 口径：本 bundle %d/%d 条 +24 == 下一条的 size；全表 %d/%d 条一致"
                  % (len(rows) - len(bad), len(rows), glob, n - 1))
        if bad:
            detail += "；不符 %s" % (bad[:3],)
        return ok, detail
    # plus24="none"：主产物，允许且只允许"指向被增长段"的那一条陈旧
    seg_row = rows[seg]
    stale = [(row, f24(new_man, row), sizes[row + 1]) for row in range(n - 1)
             if f24(new_man, row) != sizes[row + 1]]
    want = [(seg_row - 1, f24(new_man, seg_row - 1), sizes[seg_row])]
    ok = len(stale) == 1 and stale[0][:2] == want[0][:2] and stale[0][2] == want[0][2]
    detail = ("未启用 +24 同步（主产物，按题目要求保留原值）：全表仅 %d 条陈旧，"
              "即行 %d 的 +24=%d 仍写旧 size，新布局应为 %d"
              % (len(stale), stale[0][0] if stale else -1,
                 stale[0][1] if stale else -1, stale[0][2] if stale else -1))
    if not ok:
        detail += "；与预期(行 %d)不符，共 %d 条" % (seg_row - 1, len(stale))
    return ok, detail


def diff_vs_base(new_man, base_man, bundle_index):
    """返回 (ok, fields, detail)。fields = [(row, abs_offset, old_u32, new_u32)]"""
    a, b = base_man.data, new_man.data
    if len(a) != len(b):
        return False, [], "长度不同 %d vs %d" % (len(a), len(b))
    rows = new_man.chunks_of(bundle_index)
    cs = new_man.chunk_start
    allowed24 = set()
    for row, _off in rows:
        allowed24.update(range(cs + row * CHUNK_SIZE + 24, cs + row * CHUNK_SIZE + 28))
    try:
        import numpy as np
        diff = np.nonzero(np.frombuffer(a, dtype=np.uint8) !=
                          np.frombuffer(b, dtype=np.uint8))[0]
        pos = [int(i) for i in diff]
    except ImportError:
        pos = [i for i in range(len(a)) if a[i] != b[i]]
    outside = [i for i in pos if i not in allowed24]
    fields = []
    for row, _off in rows:
        p = cs + row * CHUNK_SIZE + 24
        old = struct.unpack_from("<I", a, p)[0]
        new = struct.unpack_from("<I", b, p)[0]
        if old != new:
            fields.append((row, p, old, new))
    ok = not outside
    detail = "与主产物差异：%d 条记录、%d 个 +24 字段（%s）；+24 之外的差异字节 %d 个" % (
        len(fields), len(fields),
        "行 %d..%d" % (fields[0][0], fields[-1][0]) if fields else "无", len(outside))
    if outside:
        detail += "；越界 @0x%X" % outside[0]
    return ok, fields, detail


def check_hash(rep, man_path, hash_path):
    man_bytes = read(man_path)
    h = read(hash_path)
    want = md5(man_bytes)
    ok = (len(h) == 32 and h.decode("ascii", "replace") == want)
    return ok, ".hash %d B，内容=%r，md5(manifest)=%s" % (len(h), h.decode("ascii", "replace"), want)


def main(argv=None):
    ap = argparse.ArgumentParser(description="验证 grow.py 的产物")
    ap.add_argument("--grown-r", default=DEF_GROWN_R)
    ap.add_argument("--manifest", default=DEF_MAN)
    ap.add_argument("--hash", default=DEF_HASH)
    ap.add_argument("--orig-r", default=DEF_ORIG_R)
    ap.add_argument("--orig-manifest", default=DEF_ORIG_MAN)
    ap.add_argument("--seg", type=int, default=56)
    ap.add_argument("--extra", type=int, default=64)
    ap.add_argument("--index", type=int, default=None,
                    help="bundle 下标（默认：新 .r 的段偏移在 manifest 里自动定位）")
    ap.add_argument("--plus24", choices=["none", "next", "self"], default="none",
                    help="段表 +24 口径：none=主产物（不动）；next=既有约定 +24[row]==size[row+1]；"
                         "self=字面口径 +24[row]==size[row]")
    ap.add_argument("--base-manifest", default=None,
                    help="主产物的 manifest，用来核对「除 +24 外与主产物完全一致」")
    ap.add_argument("--diff-out", default=None,
                    help="把变体 vs 主产物的 +24 差异清单写到此文件")
    a = ap.parse_args(argv)

    orig = read(a.orig_r)
    grown = read(a.grown_r)
    orig_man = Manifest(a.orig_manifest)
    new_man = Manifest(a.manifest)

    # bundle 定位：新 manifest 里"段偏移逐条 == 新文件"的那个下标
    g_offs = [off for off, _h in F.iter_parts(grown)]
    by_idx = {}
    for row in range(new_man.chunk_count):
        i, off = new_man.chunk(row)
        by_idx.setdefault(i, []).append(off)
    hits = [i for i, offs in by_idx.items() if offs == g_offs]
    if a.index is not None:
        if a.index not in by_idx:
            print("错误：--index %d 在段表里没有记录" % a.index)
            return 2
        idx = a.index
    elif len(hits) == 1:
        idx = hits[0]
    else:
        print("错误：新 manifest 里段偏移与文件逐条相等的 bundle 下标有 %d 个：%s"
              "（请用 --index 明确）" % (len(hits), hits[:5]))
        return 2

    print("== grow_verify.py ==")
    print("原 .r        %s  (%d B, md5 %s)" % (a.orig_r, len(orig), md5(orig)))
    print("新 .r        %s  (%d B, md5 %s)" % (a.grown_r, len(grown), md5(grown)))
    print("原 manifest  %s  (%d B, md5 %s)"
          % (a.orig_manifest, len(orig_man.data), md5(orig_man.data)))
    print("新 manifest  %s  (%d B, md5 %s)"
          % (a.manifest, len(new_man.data), md5(new_man.data)))
    print("新 .hash     %s  (%d B)" % (a.hash, os.path.getsize(a.hash)))
    print("bundle 下标  %d   目标段 %d   extra %d   +24 口径 %s"
          % (idx, a.seg, a.extra, a.plus24))
    if a.base_manifest:
        print("对比主产物   %s" % a.base_manifest)
    print()

    rep = Report()
    checks = [
        ("1", "段结构", lambda: check_segments(rep, orig, grown, a.seg, a.extra)),
        ("2", "manifest段偏移", lambda: check_manifest_offsets(rep, new_man, grown, idx)),
        ("3", "bundle size", lambda: check_bundle_size(rep, new_man, grown, idx)),
        ("4", "其余字节不动", lambda: check_manifest_bytes(
            rep, orig_man, new_man, idx, a.seg, a.extra, grown, a.plus24)),
        ("5", "全部段可解", lambda: check_decode(rep, orig, grown, a.seg)),
        ("6", "其它记录不动", lambda: check_other_records(
            rep, orig_man, new_man, idx, grown, a.seg, a.extra)),
        ("7", "+24 约定", lambda: check_plus24(rep, new_man, idx, a.seg, a.plus24)),
    ]
    base_fields = []
    if a.base_manifest:
        base_man = Manifest(a.base_manifest)

        def _check8():
            r = diff_vs_base(new_man, base_man, idx)
            return r[0], r[2]

        checks.append(("8", "与主产物差异", _check8))
    for no, title, fn in checks:
        try:
            ok, detail = fn()
        except Exception as e:                            # 真实异常照原样报，不吞
            import traceback
            traceback.print_exc()
            ok, detail = False, "异常 %s: %s" % (type(e).__name__, e)
        rep.add(no, title, ok, detail)

    if a.base_manifest:
        _ok, base_fields, _d = diff_vs_base(new_man, base_man, idx)
        if a.diff_out:
            with open(a.diff_out, "w", encoding="utf-8") as f:
                f.write("# 行(row)  u32@文件偏移  +24 旧值  +24 新值\n")
                for row, pos, old, new in base_fields:
                    f.write("%6d  0x%08X  %-8d -> %d\n" % (row, pos, old, new))
            print("差异清单写入 %s（%d 条）" % (a.diff_out, len(base_fields)))

    ok, detail = check_hash(rep, a.manifest, a.hash)
    rep.add("H", ".hash=md5", ok, detail)

    rc = rep.summary(len(checks) + 1)
    print()
    print("产物 md5：")
    print("  grown r   %s  %s" % (md5(grown), a.grown_r))
    print("  manifest  %s  %s" % (md5(new_man.data), a.manifest))
    print("  .hash     %s（内容 %s）  %s"
          % (md5(read(a.hash)), read(a.hash).decode("ascii", "replace"), a.hash))
    return rc


if __name__ == "__main__":
    sys.exit(main())
