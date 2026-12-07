# -*- coding: utf-8 -*-
"""manifest_layout.py — 自动定位 YooAsset 2.3.1 package manifest 的两张定长表。

**不硬编码任何偏移**：manifest 里没有"表头指针"，每次游戏例行更新（
`0release_default_package_<版本号>.bytes` 版本号变化）整份文件都会平移/重排，
写死 `0x101B01A` / `0x3496366` 的工具在更新后就会写错位置。本模块只用文件
自身的数据不变量来定位：

包表（48 B/条）
    `+0 i64 size`、`+8 u32 id`、`+12 u32 crc32`、`+16 32 B blob`。
    表在文件尾部，紧跟着一个很短的 trailer（default_package 是 16 字节），
    所以取"EOF 附近最长的一条 48 字节等距记录链"，再逐条做结构校验
    （size>0、高 4 字节为 0、id 高 16 位为 0）。

段表（56 B/条）
    `+0 u32 包表下标`、`+4 u64 段在 .r 里的偏移`、`+24 u32 下一条记录那段的大小`。
    强不变量（在 3299062 / 3330236 两份 manifest 上都是 100% 命中）：

        u32@(+24)          == u64@(+4+112) - u64@(+4+56)

    即"本条记录的 +24 等于下一条记录那段的大小"。唯一允许的例外是**下一条
    记录是它那个 bundle 的末段**：这时下一条的 size 要按 `bundle.size - off`
    算，跨 bundle 之后偏移不连续，用

        u32@(+4+56) 的 bundle 下标 != u32@(+4+112) 的 bundle 下标

    识别并放过。因此流程是：
      1. 按结构筛候选起点（`+12 == 1` 且 `+28 == 0`，这两项在 40 万条里
         只有个位数例外，且都在表尾）；
      2. 取 56 字节步长最长的候选链；
      3. 沿 `+24` 不变量做长跑验证并裁掉表外的偶然命中；
      4. 若存在 `+16` 全局计数链（0..N-1，逐条 +1）就用它精确定边界，
         否则退回不变量长跑边界；
      5. 用 `every row: off < bundle.size`、`seg_end <= bundle_base`、
         不变量命中率做终检。

公开接口::

    locate(manifest_bytes) -> dict
        {"bundle_base", "bundle_count", "seg_base", "seg_count",
         "manifest_size", "bundle_tail", "seg_invariant", "verified",
         "source": "locate"}
    locate_file(path) -> dict
    latest_manifest(game_dir, *fallback_dirs) -> dict
        {"manifest", "hash", "name", "version", "dir"}

异常::

    LayoutError —— 找不到表、或找到但验证不自洽。一律带具体数值抛出，
                  绝不静默返回一个"看起来像"的错偏移。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import sys
import time

# 记录长度是文件格式的一部分（不是"表在文件里的偏移"），集中在这里定义，
# 其它模块统一从这里取，避免各处再写 56 / 48。
BUNDLE_REC = 48
SEG_REC = 56

_Z4 = b"\x00\x00\x00\x00"
_Z2 = b"\x00\x00"
_MAX_BUNDLE_SIZE = 2_000_000_000      # 单包上限，用于包表候选筛选
_BUNDLE_TAIL_SLACK = 4096             # 包表结束后允许的 trailer 长度
_MIN_BUNDLE_RUN = 16
_MIN_SEG_RUN = 256
_MIN_SEG_COUNT = 1000
_MIN_SEG_MATCH_RATIO = 0.995

_CACHE = {}          # md5(内容) -> layout
_FILE_CACHE = {}     # (绝对路径, 大小, mtime_ns) -> layout（同一进程里反复开同一份清单不重算）
_MD5_BUDGET = 115 * 1024 * 1024   # md5 记忆化最多占这么多
_MD5_MEMO = {}       # (id(字节对象), 长度) -> md5（55MB 算一次 36ms，一次扩容要算几十遍）
_SAME_SIZE = {}      # len(manifest) -> [layout]（原地改写后快速复用，不再全表搜索）
STATS = {"calls": 0, "cold": 0, "ms": 0.0}   # 诊断：定位次数 / 全表搜索次数 / 累计耗时


class LayoutError(RuntimeError):
    """表定位失败 / 定位结果不自洽。消息里带足够定位问题的数值。"""


# ---------------------------------------------------------------- 小工具
def _u32(d, p):
    return struct.unpack_from("<I", d, p)[0]


def _u64(d, p):
    return struct.unpack_from("<Q", d, p)[0]


def _as_bytes(data):
    if isinstance(data, bytes):
        return data
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    raise TypeError("locate() 需要 manifest 的字节内容（bytes/bytearray/memoryview），"
                    "收到 %r" % type(data).__name__)


_BUNDLE_SCAN_BYTES = 16 * 1024 * 1024      # 尾部扫描窗口


def avail_commit_bytes():
    """系统当前可提交内存（字节）。提交内存耗尽时再小的 numpy 分配也会 MemoryError。"""
    try:
        import ctypes

        class _M(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = _M()
        m.dwLength = ctypes.sizeof(_M)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return int(m.ullAvailPageFile)
    except Exception:
        return -1


def _numpy():
    try:
        import numpy
        return numpy
    except ImportError:
        return None


# ---------------------------------------------------------------- 包表
def _bundle_candidates(d):
    """所有"看起来像包表记录起点"的字节偏移。"""
    n = len(d)
    np = _numpy()
    out = []
    if np is not None:
        # 用 memoryview 切片：bytes 切片会复制整段 55MB，内存紧张时直接 MemoryError
        mv = memoryview(d)
        for shift in range(8):
            m = ((n - shift) // 8) * 8
            if m <= 8:
                continue
            vals = np.frombuffer(mv[shift:shift + m], dtype="<i8", count=m // 8)
            idx = np.nonzero((vals >= 1) & (vals <= _MAX_BUNDLE_SIZE))[0]
            if idx.size:
                out.extend((shift + idx.astype("int64") * 8).tolist())
            del vals
    else:                                   # 无 numpy 的退化路径
        pos = 0
        while True:
            q = d.find(_Z4, pos)
            if q < 0:
                break
            p = q - 4
            if p >= 0 and p + BUNDLE_REC <= n:
                size = int.from_bytes(d[p:q], "little")
                if 1 <= size <= _MAX_BUNDLE_SIZE:
                    out.append(p)
            pos = q + 1
    good = []
    for p in out:
        if p + BUNDLE_REC > n:
            continue
        if d[p + 4:p + 8] != _Z4:            # i64 size 的高 4 字节必须为 0
            continue
        if d[p + 10:p + 12] != _Z2:          # u32 id 的高 16 位为 0（id 都很小）
            continue
        good.append(int(p))
    return good


def _spaced_runs(cands, rec):
    """把等距记录点整理成 [(起点, 条数), ...]（只保留链头）。"""
    as_set = set(cands)
    runs = []
    for p in cands:
        if p - rec in as_set:
            continue
        end = p
        ln = 1
        while end + rec in as_set:
            end += rec
            ln += 1
        runs.append((p, ln))
    return runs


def _bundle_records_ok(d, start, count):
    """逐条校验包表记录（防止把别的 48 字节结构当包表）。"""
    n = len(d)
    if start < 0x40 or start + count * BUNDLE_REC > n:
        return "范围越界"
    for i in range(count):
        p = start + i * BUNDLE_REC
        size = struct.unpack_from("<q", d, p)[0]
        if not (1 <= size <= _MAX_BUNDLE_SIZE):
            return "第 %d 条 size=%d 不合理" % (i, size)
        if d[p + 4:p + 8] != _Z4:
            return "第 %d 条 size 高字节非 0" % i
        if d[p + 10:p + 12] != _Z2:
            return "第 %d 条 id 高字节非 0" % i
    return None


def _runs_from_mask(mask, np):
    """布尔掩码里所有 True 连续段 -> [(起点, 长度), ...]（小数组，不建大列表）。"""
    b = mask.astype("int8")
    d2 = np.diff(np.concatenate((np.zeros(1, "int8"), b, np.zeros(1, "int8"))))
    starts = np.flatnonzero(d2 == 1)
    ends = np.flatnonzero(d2 == -1)
    return list(zip(starts.tolist(), (ends - starts).tolist()))


def _bundle_runs_fast(d):
    """不物化候选列表：直接在布尔掩码上找 48 字节步长的长链。

    旧实现把所有"像记录"的偏移收进 Python list/set，1.2M 个 int 就吃掉几百 MB，
    在内存受限的进程里直接 MemoryError。这里全程只用 numpy 视图和布尔数组。
    """
    np = _numpy()
    if np is None:
        return None
    # 提交内存吃紧时直接走低内存扫描，不要赌 numpy 能分配成功（会把整个进程/宿主拖死）
    avail = avail_commit_bytes()
    if 0 <= avail < 400 * 1024 * 1024:
        raise MemoryError("可用提交内存仅 %.0f MB，改用低内存扫描" % (avail / 2 ** 20))
    n = len(d)
    mv = memoryview(d)
    best = []
    # 包表紧贴文件尾部（另有 _BUNDLE_TAIL_SLACK 的余量），只扫尾部 16MB 就够，
    # 峰值内存从"整份 manifest 的布尔数组"降到几百 KB —— 提交内存紧张时也能跑。
    tail_start = max(0, n - _BUNDLE_SCAN_BYTES)
    for shift in range(8):
        base = tail_start + ((shift - tail_start) % 8)
        m = ((n - base) // 8) * 8
        if m <= 8:
            continue
        vals = np.frombuffer(mv[base:base + m], dtype="<i8", count=m // 8)
        mask = (vals >= 1) & (vals <= _MAX_BUNDLE_SIZE)
        del vals
        if not mask.any():
            continue
        # 记录步长 48 字节 = 6 个 i8 -> 6 个等价类，各自检查连续段
        for r in range(6):
            sub = mask[r::6]
            if sub.size < _MIN_BUNDLE_RUN:
                continue
            for start, ln in _runs_from_mask(sub, np):
                if ln < _MIN_BUNDLE_RUN:
                    continue
                pos = base + (r + start * 6) * 8
                best.append((pos, ln))
        del mask
    return best


def _rec_ok(mv, p, n):
    """p 处像不像一条包表记录（不抛异常、不分配大内存）。"""
    if p < 0 or p + BUNDLE_REC > n:
        return False
    size = mv[p] | (mv[p + 1] << 8) | (mv[p + 2] << 16) | (mv[p + 3] << 24)
    if not (1 <= size <= _MAX_BUNDLE_SIZE):
        return False
    if mv[p + 4] or mv[p + 5] or mv[p + 6] or mv[p + 7]:
        return False
    if mv[p + 10] or mv[p + 11]:
        return False
    return True


def _bundle_runs_scan(d):
    """纯 Python 兜底：不依赖 numpy、不建候选大列表，只在文件尾部逐字节找长链。

    numpy 路径在提交内存紧张的机器上会直接 MemoryError，这里用最小的分配量
    换速度（实测 4MB 窗口约几秒）。
    """
    mv = memoryview(d)
    n = len(d)
    window = min(n, _BUNDLE_SCAN_BYTES)
    lo = n - window
    runs = []
    i = lo
    while i < n:
        if _rec_ok(mv, i, n):
            j = i
            while _rec_ok(mv, j, n):
                j += BUNDLE_REC
            cnt = (j - i) // BUNDLE_REC
            if cnt >= _MIN_BUNDLE_RUN:
                runs.append((i, cnt))
                i = j
                continue
        i += 1
    return runs


def _locate_bundle_table(d):
    n = len(d)
    try:
        fast = _bundle_runs_fast(d)
    except MemoryError:
        fast = _bundle_runs_scan(d)      # 提交内存不足时的兜底
    if fast is not None:
        runs = fast
        if not runs:
            raise LayoutError("包表定位失败：没有 %d 字节步长的记录链（长度 %d）"
                              % (BUNDLE_REC, n))
        near_eof = [r for r in runs
                    if n - (r[0] + r[1] * BUNDLE_REC) <= _BUNDLE_TAIL_SLACK]
        pool = near_eof if near_eof else runs
        pool.sort(key=lambda r: (-r[1], r[0]))
        tried = []
        for start, count in pool:
            count = min(count, (n - start) // BUNDLE_REC)   # 尾记录不能越界
            if count < _MIN_BUNDLE_RUN:
                continue
            why = _bundle_records_ok(d, start, count)
            if why:
                tried.append("0x%X×%d(%s)" % (start, count, why))
                continue
            return start, count
        raise LayoutError("包表定位失败：候选记录链都不满足结构校验 %s"
                          % "；".join(tried[:4]))
    cands = _bundle_candidates(d)
    if not cands:
        raise LayoutError("包表定位失败：manifest 里没有任何 size 形记录（长度 %d）" % n)
    runs = [r for r in _spaced_runs(cands, BUNDLE_REC) if r[1] >= _MIN_BUNDLE_RUN]
    if not runs:
        raise LayoutError("包表定位失败：没有 %d 字节步长、至少 %d 条的记录链"
                          % (BUNDLE_REC, _MIN_BUNDLE_RUN))
    near_eof = [r for r in runs
                if n - (r[0] + r[1] * BUNDLE_REC) <= _BUNDLE_TAIL_SLACK]
    pool = near_eof if near_eof else runs
    pool.sort(key=lambda r: (-r[1], r[0]))
    tried = []
    for start, count in pool:
        why = _bundle_records_ok(d, start, count)
        if why:
            tried.append("0x%X×%d(%s)" % (start, count, why))
            continue
        return start, count
    raise LayoutError("包表定位失败：候选记录链都不满足结构校验 %s" % "；".join(tried[:4]))


# ---------------------------------------------------------------- 段表
def _seg_candidates(d):
    """结构筛：u32@+12 == 1 且 u32@+28 == 0，返回候选记录起点（字节偏移）。"""
    n = len(d)
    np = _numpy()
    starts = []
    if np is not None:
        for phase in range(4):
            m = ((n - phase) // 4) * 4
            if m < 4 * 10:
                continue
            v = np.frombuffer(d[phase:phase + m], dtype="<u4")
            k = min(len(v) - 8, len(v) - 4)
            if k <= 0:
                continue
            idx = np.nonzero((v[:k] == 1) & (v[4:4 + k] == 0))[0]
            if not idx.size:
                continue
            s = phase + 4 * (idx.astype("int64") - 3)      # +12 在 -3 个 u32
            s = s[(s >= 0) & (s + SEG_REC * 3 <= n)]
            if s.size:
                starts.append(s)
        if not starts:
            return []
        return np.unique(np.concatenate(starts)).tolist()
    # 退化路径：找 b"\x01\x00\x00\x00"（这个 4 字节序列不会太多）
    one = b"\x01\x00\x00\x00"
    pos = 0
    while True:
        q = d.find(one, pos)
        if q < 0:
            break
        p = q - 12
        if p >= 0 and p + SEG_REC <= n and d[p + 28:p + 32] == _Z4:
            starts.append(p)
        pos = q + 1
    return starts


def _seg_pred(d, start, k):
    """第 k 条记录（起点 start）是否满足 +24 == size(下一条)。

    下一条是它那个 bundle 的末段时（下下条的 bundle 下标变了）允许不连续。
    """
    q = start + k * SEG_REC
    t24 = _u32(d, q + 24)
    off1 = _u64(d, q + SEG_REC + 4)
    off2 = _u64(d, q + 2 * SEG_REC + 4)
    idx1 = _u32(d, q + SEG_REC)
    idx2 = _u32(d, q + 2 * SEG_REC)
    if idx1 != idx2:
        return True
    return off2 >= off1 and t24 == off2 - off1


def _longest_true_run(preds):
    best = (0, -1)
    cur = None
    for i, ok in enumerate(preds):
        if ok:
            if cur is None:
                cur = i
        else:
            if cur is not None:
                if i - cur > best[1] - best[0] + 1:
                    best = (cur, i - 1)
                cur = None
    if cur is not None and len(preds) - 1 - cur > best[1] - best[0] + 1:
        best = (cur, len(preds) - 1)
    return best


def _counter_count(d, start, limit_pos):
    """若 +16 是"逐条 +1"的全局计数链，返回链长；否则返回 0。"""
    if start + 2 * SEG_REC + 20 > limit_pos:
        return 0
    c0 = _u32(d, start + 16)
    r = 0
    while start + (r + 1) * SEG_REC + 20 <= limit_pos:
        nxt = _u32(d, start + (r + 1) * SEG_REC + 16)
        if nxt != c0 + r + 1:
            break
        r += 1
    return r + 1


def _refine_seg_run(d, start, ln, bundle_base):
    """把候选链裁到真正满足 +24 不变量的长跑上，并精确求条数。"""
    n = len(d)
    limit = min(bundle_base, n)
    if start + 3 * SEG_REC > limit:
        raise LayoutError("候选段表起点 0x%X 已越过包表范围" % start)
    preds = [_seg_pred(d, start, k) for k in range(ln - 2)]
    a, b = _longest_true_run(preds)
    got = b - a + 1
    if got < _MIN_SEG_RUN:
        raise LayoutError("候选段表 0x%X 的不变量长跑只有 %d 条（要求 ≥ %d）"
                          % (start, got, _MIN_SEG_RUN))
    seg_base = start + a * SEG_REC
    count = got + 2                      # 最后两条无"下一条"可比，随长跑并入

    # 向前补：只有"结构筛也认"的前置行才允许并进来（防止捞到表前的垃圾数据）
    guard = 0
    while guard < 4096 and seg_base - SEG_REC >= 0x40:
        p = seg_base - SEG_REC
        if d[p + 12:p + 16] != b"\x01\x00\x00\x00" or d[p + 28:p + 32] != _Z4:
            break
        if not _seg_pred(d, p, 0):
            break
        seg_base = p
        count += 1
        guard += 1

    # 向后定边界：优先用 +16 计数链（逐条 +1，能精确停在表尾）
    want_chain = _u32(d, seg_base + 16)
    chain = _counter_count(d, seg_base, limit)
    if chain > count:
        count = chain
    else:
        # 没有计数链：沿不变量继续延长，但要求延长行也满足结构筛或落在长跑内
        r = count
        miss = 0
        while seg_base + (r + 1) * SEG_REC <= limit:
            if _seg_pred(d, seg_base, r - 2):
                count = r + 1
                r += 1
                miss = 0
            else:
                miss += 1
                if miss >= 2:
                    break
                r += 1

    # 边界与结构复核
    if seg_base + count * SEG_REC > limit:
        raise LayoutError("段表尾部 0x%X 越过包表起点 0x%X"
                          % (seg_base + count * SEG_REC, bundle_base))
    if count < _MIN_SEG_COUNT:
        raise LayoutError("段表条数只有 %d（要求 ≥ %d）" % (count, _MIN_SEG_COUNT))
    matches = sum(1 for k in range(count - 2) if _seg_pred(d, seg_base, k))
    total = count - 2
    ratio = (matches / total) if total else 0.0
    if ratio < _MIN_SEG_MATCH_RATIO:
        raise LayoutError("段表不变量命中率 %.4f < %.3f（%d/%d，起点 0x%X，%d 条）"
                          % (ratio, _MIN_SEG_MATCH_RATIO, matches, total,
                             seg_base, count))
    return seg_base, count, {
        "seg_invariant": "%d/%d (%.4f)" % (matches, total, ratio),
        "seg_chain_used": "counter" if chain > got else "predicate",
        "seg_tail_chain_value": want_chain + count - 1,
    }


def _locate_seg_table(d, bundle_base):
    cands = _seg_candidates(d)
    if not cands:
        raise LayoutError("段表定位失败：没有 (u32@+12==1 且 u32@+28==0) 的候选记录")
    runs = [r for r in _spaced_runs(cands, SEG_REC) if r[1] >= _MIN_SEG_RUN]
    if not runs:
        raise LayoutError("段表定位失败：没有被 %d 字节步长串起来的候选记录链"
                          % SEG_REC)
    runs.sort(key=lambda r: (-r[1], r[0]))
    tried = []
    for start, ln in runs[:8]:
        try:
            return _refine_seg_run(d, start, ln, bundle_base)
        except LayoutError as e:
            tried.append(str(e))
    raise LayoutError("段表定位失败：前 %d 个候选链都不自洽（最长链 0x%X×%d）：%s"
                      % (len(tried), runs[0][0], runs[0][1],
                         "；".join(tried[:3])))


# ---------------------------------------------------------------- 终检
def _validate(d, L):
    n = len(d)
    bb, bc = L["bundle_base"], L["bundle_count"]
    sb, sc = L["seg_base"], L["seg_count"]
    if bb <= 0 or bc <= 0 or sb <= 0 or sc <= 0:
        raise LayoutError("定位结果含非正数：%r" % {k: L[k] for k in
                                                   ("bundle_base", "bundle_count",
                                                    "seg_base", "seg_count")})
    if bb + bc * BUNDLE_REC > n:
        raise LayoutError("包表越过文件尾：0x%X + %d×%d > 0x%X"
                          % (bb, bc, BUNDLE_REC, n))
    if sb + sc * SEG_REC > bb:
        raise LayoutError("段表尾部 0x%X 越过包表起点 0x%X"
                          % (sb + sc * SEG_REC, bb))
    sizes = [struct.unpack_from("<q", d, bb + i * BUNDLE_REC)[0] for i in range(bc)]
    dangling = 0
    bad_off = 0
    first_bad = None
    for k in range(sc):
        q = sb + k * SEG_REC
        idx = _u32(d, q)
        off = _u64(d, q + 4)
        if idx >= bc:
            dangling += 1
            continue
        if off >= sizes[idx]:
            bad_off += 1
            if first_bad is None:
                first_bad = (k, idx, off, sizes[idx])
    if bad_off:
        raise LayoutError(
            "段表终检失败：%d 条记录的偏移 ≥ 所在 bundle 的 size（首个：第 %d 条 "
            "bundle=%d off=%d size=%d），说明段表/包表没对齐"
            % (bad_off, first_bad[0], first_bad[1], first_bad[2], first_bad[3]))
    if dangling > max(8, sc // 1000):
        raise LayoutError("段表终检失败：%d 条记录的 bundle 下标 ≥ %d（包表条数），"
                          "说明包表定位错了" % (dangling, bc))
    L["bundle_tail"] = n - (bb + bc * BUNDLE_REC)
    L["dangling_bundle_refs"] = dangling
    L["verified"] = True
    return L


# ---------------------------------------------------------------- 公开接口
def _quick_recheck(d, L):
    """长度相同的 manifest：抽样验证两张表仍然自洽（约 1/200 抽样，毫秒级）。"""
    n = len(d)
    bb, bc = L["bundle_base"], L["bundle_count"]
    sb, sc = L["seg_base"], L["seg_count"]
    if bb + bc * BUNDLE_REC > n or sb + sc * SEG_REC > bb:
        return False
    # 包表抽样：size 必须为正且递增合理
    for i in range(0, bc, max(1, bc // 64)):
        v = struct.unpack_from("<q", d, bb + i * BUNDLE_REC)[0]
        if v <= 0:          # 包表不保证按大小排序，只要求每条 size 为正
            return False
    # 段表抽样：bundle 下标与偏移都要落在合法范围
    step = max(1, sc // 200)
    for k in range(0, sc, step):
        q = sb + k * SEG_REC
        idx = _u32(d, q)
        off = _u64(d, q + 4)
        if idx >= bc:
            return False
        size = struct.unpack_from("<q", d, bb + idx * BUNDLE_REC)[0]
        if off >= size:
            return False
    # 末尾几条也要对（增长/回写往往改的是尾部）
    for k in range(max(0, sc - 8), sc):
        q = sb + k * SEG_REC
        idx = _u32(d, q)
        if idx >= bc:
            return False
        off = _u64(d, q + 4)
        if off >= struct.unpack_from("<q", d, bb + idx * BUNDLE_REC)[0]:
            return False
    return True


# ---- 布局磁盘缓存：55MB 清单全表搜索一次要 2~5s，而布局只由内容决定 ----
_LAYOUT_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "output", "layout_cache.json")
_DISK = None


def _disk_cache():
    global _DISK
    if _DISK is not None:
        return _DISK
    try:
        with open(_LAYOUT_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        _DISK = data if isinstance(data, dict) else {}
    except Exception:
        _DISK = {}
    return _DISK


def _disk_save():
    try:
        os.makedirs(os.path.dirname(_LAYOUT_CACHE_PATH), exist_ok=True)
        keys = list(_disk_cache())
        if len(keys) > 24:                      # 只留最近的，别无限长
            for k in keys[:-24]:
                _disk_cache().pop(k, None)
        tmp = _LAYOUT_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_disk_cache(), f)
        os.replace(tmp, _LAYOUT_CACHE_PATH)
    except Exception:
        pass


def locate(manifest_bytes):
    """定位 manifest 的两张表，返回偏移与条数。

    参数是 manifest 的**字节内容**（不是路径）。表找不到 / 不自洽时抛
    LayoutError 并说明是哪一步、什么数值对不上。
    """
    _t_stat = time.time()
    STATS["calls"] += 1
    d = _as_bytes(manifest_bytes)
    if len(d) < 1 << 16:
        raise LayoutError("manifest 只有 %d 字节，太小，不像 YooAsset 清单" % len(d))
    ck = (id(d), len(d))
    memo = _MD5_MEMO.get(ck) if type(d) is bytes else None
    if memo is not None and memo[0] is d:
        key = memo[1]
    else:
        key = hashlib.md5(d).hexdigest()
        if type(d) is bytes:        # 只对不可变字节做记忆化
            # 每条可能是 55MB，按总字节封顶，别把常驻 worker 撑到几个 G
            total = sum(len(v[0]) for v in _MD5_MEMO.values())
            if total + len(d) > _MD5_BUDGET:
                _MD5_MEMO.clear()
            if len(d) <= _MD5_BUDGET:
                _MD5_MEMO[ck] = (d, key)
    hit = _CACHE.get(key)
    if hit is not None:
        STATS["ms"] += (time.time() - _t_stat) * 1000
        return dict(hit)

    # 快速通道：manifest 被原地改写（同为扩容后写回包表/段表）时长度不变，
    # 两张表位置也不变。抽样验一遍记录自洽就直接复用，省掉几秒的全表搜索。
    cached = _disk_cache().get(key)
    if cached and cached.get("manifest_size") == len(d):
        try:
            if _quick_recheck(d, cached):
                L = dict(cached)
                L["source"] = "disk"
                _CACHE[key] = dict(L)
                STATS["ms"] += (time.time() - _t_stat) * 1000
                return dict(L)
        except Exception:
            pass

    for cand in _SAME_SIZE.get(len(d), ())[:4]:
        try:
            if _quick_recheck(d, cand):
                L = dict(cand)
                L["source"] = "reuse"
                L["md5"] = key
                _CACHE[key] = dict(L)
                STATS["ms"] += (time.time() - _t_stat) * 1000
                return dict(L)
        except Exception:
            continue

    bundle_base, bundle_count = _locate_bundle_table(d)
    seg_base, seg_count, stats = _locate_seg_table(d, bundle_base)
    L = {"bundle_base": bundle_base, "bundle_count": bundle_count,
         "seg_base": seg_base, "seg_count": seg_count,
         "manifest_size": len(d), "source": "locate",
         "md5": key}
    L.update(stats)
    _validate(d, L)
    _CACHE[key] = dict(L)
    bucket = _SAME_SIZE.setdefault(len(d), [])
    if len(bucket) < 6:
        bucket.append(dict(L))
    _disk_cache()[key] = {k: v for k, v in L.items() if isinstance(v, (int, str, bool, float))}
    _disk_save()
    STATS["cold"] += 1
    STATS["ms"] += (time.time() - _t_stat) * 1000
    return dict(L)


def remember(data, layout):
    """登记"这段字节的布局已经知道"，下次 locate 同样的内容直接命中。

    扩容时 manifest 是原地改写的：段表行数不变、两张表位置不变，只有偏移/CRC
    数值变了。既然上游已经拿到 layout，就别再花 2 秒全表搜索一遍。
    """
    try:
        d = bytes(data)
        if len(d) < 1 << 16 or not isinstance(layout, dict):
            return None
        if "bundle_base" not in layout or "seg_base" not in layout:
            return None
        key = hashlib.md5(d).hexdigest()
        L = dict(layout)
        L["md5"] = key
        L["manifest_size"] = len(d)
        L["source"] = L.get("source") or "known"
        _CACHE[key] = dict(L)
        bucket = _SAME_SIZE.setdefault(len(d), [])
        if len(bucket) < 6:
            bucket.append(dict(L))
        return key
    except Exception:
        return None


def locate_file(path):
    """同 locate()，参数换成 manifest 路径（同进程重复调用走缓存）。"""
    ap = os.path.abspath(path)
    st = os.stat(ap)
    key = (ap, st.st_size, st.st_mtime_ns)
    hit = _FILE_CACHE.get(key)
    if hit is not None:
        return dict(hit)
    with open(ap, "rb") as f:
        L = locate(f.read())
    _FILE_CACHE[key] = dict(L)
    return dict(L)


# ---------------------------------------------------------------- 找最新 manifest
_MANIFEST_RE = re.compile(r"^0release_default_package_(\d+)\.bytes$")


def scan_manifests(directory):
    """列出目录里所有 `0release_default_package_<版本号>.bytes`（带 .hash 的）。"""
    out = []
    if not directory or not os.path.isdir(directory):
        return out
    for name in os.listdir(directory):
        m = _MANIFEST_RE.match(name)
        if not m:
            continue
        man = os.path.join(directory, name)
        h = man[:-len(".bytes")] + ".hash"
        out.append({"manifest": man, "hash": h, "name": name,
                    "version": int(m.group(1)), "dir": os.path.abspath(directory),
                    "has_hash": os.path.exists(h)})
    out.sort(key=lambda r: (-r["version"], r["manifest"]))
    return out


def latest_manifest(game_dir, *fallback_dirs):
    """自动发现最新版本的 manifest（游戏更新会换版本号文件名）。

    优先 game_dir/ManifestFiles 里版本号最大的那份；找不到（或没有 .hash）时
    依次看 fallback_dirs。返回 dict：manifest / hash / name / version / dir。
    """
    dirs = []
    if game_dir:
        dirs.append(os.path.join(game_dir, "ManifestFiles"))
    dirs.extend(fallback_dirs)
    found = []
    for d in dirs:
        found.extend([r for r in scan_manifests(d) if r["has_hash"]])
    if not found:
        raise LayoutError("找不到任何 manifest（找过：%s）"
                          % ("，".join(dirs) if dirs else "<空>"))
    found.sort(key=lambda r: (-r["version"], r["manifest"]))
    return found[0]


def game_dir_of(manifest_path):
    """manifest 路径 -> (BundleFiles 目录, ManifestFiles 目录)；只按标准布局推。"""
    mdir = os.path.dirname(os.path.abspath(manifest_path))
    root = os.path.dirname(mdir)
    return os.path.join(root, "BundleFiles"), mdir


def main(argv=None):
    """CLI：python manifest_layout.py info <manifest.bytes> [<manifest2.bytes> ...]"""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != "info":
        print("用法: python manifest_layout.py info <manifest.bytes> [...]")
        return 2
    rc = 0
    for p in args[1:]:
        try:
            L = locate_file(p)
        except LayoutError as e:
            print("%s\n  定位失败: %s" % (p, e))
            rc = 1
            continue
        print(p)
        print("  manifest_size  %d" % L["manifest_size"])
        print("  bundle_base    0x%X   bundle_count  %d" % (L["bundle_base"], L["bundle_count"]))
        print("  seg_base       0x%X   seg_count     %d" % (L["seg_base"], L["seg_count"]))
        print("  bundle_tail    %d   不变量 %s   边界来源 %s"
              % (L.get("bundle_tail"), L.get("seg_invariant"), L.get("seg_chain_used")))
        print("  dangling_refs  %s   md5 %s" % (L.get("dangling_bundle_refs"), L["md5"]))
    return rc


if __name__ == "__main__":
    sys.exit(main())
