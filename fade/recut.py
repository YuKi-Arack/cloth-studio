#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UnityFS 段「重新切块」(recut) 原型 —— 段长不变，块的个数/长度可变。

背景
----
`.r` 里的每个 UnityFS 段都是定长的：段头 `size` 写死，下一段紧跟着它，
所以整段字节数不能变。旧工具（fade_unvoid / cloth_tune）只能「等长改写」：
每块重压到恰好原来的 `cs`，压不进去就没辙。

这里换一种做法：把整段解成**一条明文流**，按新的块大小重新切块、重新
压缩、按**新块号**重新加密，重建块表 + 回填段头 `cbis`/`ubis`。
只要 (块表 + 块数据) 放得下，就写回原位 —— 段长一个字节都不变，
块的个数、每块长度全部可以变。省下来的空间留在数据区尾部（填 0），
也就是「还能再大多少」。

实测布局（本包 158 段全部一致，也是 Unity/UnityPy 读段的规则）
------------------------------------------------------------
    段起点 ─┬─ 头            (hdr_end 字节)
            ├─ UnityCN 信息块 (hdr_end 起 70 字节)
            ├─ 块表          tb = off + align16((hdr_end - off) + 70)
            │                纯 LZ4，解压后长度 = ubis
            └─ 块数据        data_start = off + align16((tb - off) + cbis)
                             逐块紧排；原数据没有尾部空隙（末尾贴住段尾）
两块 16 字节对齐都不能省：Unity 的 C++ 读取器和 UnityPy 的
`EndianBinaryReader.align_stream(16)` 就是这么找块表和块数据的。

注意：原 `fade_unvoid._part_bytes_and_blocks` 用 `off + size - sum(cs)` 倒推
数据区起点（右对齐），只在「尾部没有空隙」时和上面的对齐规则等价；recut 之后
尾部可能有空隙，那个公式就会读错位置（不报错，直接读歪）。多块段重切请用本
模块的 `read_segment()`。
"""
import argparse
import hashlib
import os
import struct
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import lz4.block as lz4b  # noqa: E402

import fade_unvoid as F  # noqa: E402

ALIGN = 16               # 块表/数据区的 16 字节对齐
LZ4_FLAG = 0x100         # 块标志：UnityCN 加密
LZ4_MASK = 0x3F          # 低 6 位：1=LZMA 2=LZ4 3=LZ4HC


def align_up(v, a=ALIGN):
    return (v + a - 1) // a * a


def md5(b):
    return hashlib.md5(b).hexdigest()


# ---------------------------------------------------------------- 读取
def _lz4_dec(src, out_size, what):
    """严格解压：长度必须正好 out_size，失败要抛真实异常。"""
    src = bytes(src)
    try:
        out = lz4b.decompress(src, uncompressed_size=out_size)
    except Exception as e_lz4:
        out, used = F.lz4_decompress(src, out_size)
        if len(out) == out_size:
            return out
        raise ValueError("%s 解压失败: lz4.block=%r，回退实现只得到 %d/%d 字节"
                         % (what, e_lz4, len(out), out_size))
    if len(out) != out_size:
        raise ValueError("%s 解压长度 %d != 期望 %d" % (what, len(out), out_size))
    return out


def locate_blocks_info(d, h):
    """返回 (块表绝对偏移, 块表解压后原始字节)。

    首选「段内对齐」规则 off + align16(hdr_end - off + 70)；再退回
    fade_unvoid.parse_blocks 用过的三个候选。每个候选都必须真正解出
    长度 == ubis 且块数合法的块表，否则换下一个，全部失败就抛异常。
    """
    off, he, cbis, ubis = h["off"], h["hdr_end"], h["cbis"], h["ubis"]
    cands = [off + align_up(he - off + 70),
             (he + 70 + 15) & ~15,
             he + 84,
             (he + 16 + 15) & ~15]
    tried, errs = set(), []
    for tb in cands:
        if tb in tried:
            continue
        tried.add(tb)
        if tb < off or tb + cbis > len(d):
            errs.append("tb=%d 越界" % tb)
            continue
        try:
            raw = _lz4_dec(d[tb:tb + cbis], ubis, "块表(tb=%d)" % tb)
        except Exception as e:
            errs.append("tb=%d %s" % (tb, e))
            continue
        try:
            bc = struct.unpack_from(">I", raw, 16)[0]
        except struct.error as e:
            errs.append("tb=%d 块数字段越界: %r" % (tb, e))
            continue
        if not 0 < bc <= 200000:
            errs.append("tb=%d 块数不合理 %d" % (tb, bc))
            continue
        return tb, raw
    raise ValueError("段 off=%d 块表定位失败: %s" % (off, "; ".join(errs)))


def parse_entries(raw):
    """块表解压后：+16 块数(u32)，+20 起每块 10 字节 (us,cs,fl)。"""
    if len(raw) < 20:
        raise ValueError("块表只有 %d 字节，不够 16+4" % len(raw))
    bc = struct.unpack_from(">I", raw, 16)[0]
    if not 0 < bc <= 200000:
        raise ValueError("块数不合理: %d" % bc)
    blocks, q = [], 20
    for i in range(bc):
        if q + 10 > len(raw):
            raise ValueError("块表项越界: 第 %d/%d 项需要到 %d，实际只有 %d"
                             % (i + 1, bc, q + 10, len(raw)))
        us, cs, fl = struct.unpack_from(">IIH", raw, q)
        q += 10
        blocks.append((us, cs, fl))
    return blocks, q


def parse_nodes(raw, q):
    """块表项之后的目录：节点数(u32)，每项 (offset i64, size i64, flags u32, path 以 NUL 结尾)。"""
    if q + 4 > len(raw):
        raise ValueError("块表在 %d 处结束，后面连节点数都没有（表长 %d）" % (q, len(raw)))
    n = struct.unpack_from(">I", raw, q)[0]
    q += 4
    if n > 100000:
        raise ValueError("节点数不合理: %d" % n)
    out = []
    for i in range(n):
        if q + 20 > len(raw):
            raise ValueError("节点 %d/%d 越界" % (i + 1, n))
        fo, fs, fl = struct.unpack_from(">qqI", raw, q)
        q += 20
        e = raw.index(b"\0", q)
        out.append((fo, fs, fl, raw[q:e].decode("utf-8", "replace")))
        q = e + 1
    return out, q


def read_segment(d, off):
    """解析一段：头、块表、块数据 → 整段明文流。

    返回 dict(h, tb, table, table_end, blocks, data_start, right_aligned,
              tail_slack, stream, cn)。
    """
    d = bytes(d)
    h = F.read_header(d, off)
    if not h:
        raise ValueError("off=%d 不是 UnityFS 段" % off)
    if h["size"] <= 0 or off + h["size"] > len(d):
        raise ValueError("段 off=%d size=%d 越界（文件 %d 字节）"
                         % (off, h["size"], len(d)))
    tb, raw = locate_blocks_info(d, h)
    blocks, table_end = parse_entries(raw)

    tb_rel = tb - off
    data_start = off + align_up(tb_rel + h["cbis"])
    total = sum(b[1] for b in blocks)
    right_aligned = off + h["size"] - total          # 旧工具用的右对齐公式
    slack = off + h["size"] - (data_start + total)   # 尾部空隙（≥0 才合法）
    if slack < 0:
        raise ValueError("段 off=%d 布局异常：块数据从 %d 起、共 %d 字节，"
                         "越过段尾 %d %d 字节"
                         % (off, data_start, total, off + h["size"], -slack))

    cn = F.UnityCN(d, h["hdr_end"])   # 顺带校验 Manjuu 签名
    plains, pos = [], data_start
    for i, (us, cs, fl) in enumerate(blocks):
        if not ((fl & LZ4_FLAG) and (fl & LZ4_MASK) in (2, 3)):
            raise ValueError("块 %d flags=0x%x 不是「LZ4+UnityCN」，recut 暂不支持"
                             % (i, fl))
        blk = d[pos:pos + cs]
        if len(blk) != cs:
            raise ValueError("块 %d 数据越界: 需要 %d 字节，只剩 %d"
                             % (i, cs, len(blk)))
        pos += cs
        dec = cn.decrypt_block(bytearray(blk), i)
        plains.append(_lz4_dec(dec, us, "块 %d" % i))
    return dict(h=h, tb=tb, table=raw, table_end=table_end, blocks=blocks,
                data_start=data_start, right_aligned=right_aligned,
                tail_slack=slack, stream=b"".join(plains), cn=cn)


# ---------------------------------------------------------------- 重切
def _plan(d, info, target_block, compression):
    """按 target_block 重切一次，返回方案 dict（不写 d）。"""
    h, tb, stream = info["h"], info["tb"], info["stream"]
    flag = info["blocks"][0][2]
    chunks = [stream[i:i + target_block] for i in range(0, len(stream), target_block)]
    comps = [lz4b.compress(c, store_size=False, mode="high_compression",
                           compression=compression) for c in chunks]

    table = (info["table"][:16]                         # 前 16 字节原样保留
             + struct.pack(">I", len(comps))            # 新块数
             + b"".join(struct.pack(">IIH", len(c), len(z), flag)
                        for c, z in zip(chunks, comps))
             + info["table"][info["table_end"]:])       # 块表后面的 nodes 原样
    cbis = lz4b.compress(table, store_size=False, mode="high_compression",
                         compression=compression)

    # 数据区起点：块表之后按 16 字节对齐（Unity/UnityPy 的读法）
    data_start = h["off"] + align_up((tb - h["off"]) + len(cbis))
    total = sum(len(c) for c in comps)
    slack = h["off"] + h["size"] - (data_start + total)

    plan = dict(target=target_block, chunks=chunks, comps=comps, table=table,
                cbis=cbis, ubis=len(table), data_start=data_start, total=total,
                slack=slack)
    return plan


def _targets(target_block, stream_len):
    """先试目标块大小，装不下再翻倍（块变少 = 块表变小）。"""
    out, t = [target_block], target_block
    while t < stream_len:
        t *= 2
        out.append(t)
    return out


def recut_segment(d, off, target_block=65536, dry=True, compression=9,
                  verbose=False):
    """把 off 处的 UnityFS 段重新切块，段长保持不变。

    d           : bytearray / bytes。dry=False 时**原地**写入 d。
    target_block: 目标块大小（明文），最后一块可短。
    compression : lz4 HC 等级。默认 9（按需求）；实测游戏自己用的是 12，
                  对同一段 9 比 12 大 75 字节，零余量的段会被判装不下。

    返回 dict：ok / 失败原因与差额 / 统计。
    结构性问题（不是 UnityFS、块表定位失败、块非 LZ4+UnityCN…）直接抛异常。
    """
    info = read_segment(d, off)
    h, stream = info["h"], info["stream"]
    if not stream:
        raise ValueError("段 off=%d 解出来是空的" % off)

    attempts = []
    plan = None
    for target in _targets(int(target_block), len(stream)):
        p = _plan(d, info, target, compression)
        p["nblocks"] = len(p["comps"])
        attempts.append(p)
        if verbose:
            print("    试 target=%-7d 块数=%-3d cbis=%-3d 数据区=%d..%d 余量=%+d"
                  % (target, p["nblocks"], len(p["cbis"]), p["data_start"],
                     p["data_start"] + p["total"], p["slack"]))
        if p["slack"] >= 0:
            plan = p
            break

    result = dict(ok=plan is not None, off=off, h=h, orig_blocks=len(info["blocks"]),
                  orig_cbis=h["cbis"], orig_ubis=h["ubis"],
                  orig_data_start=info["data_start"],
                  orig_data_end=info["data_start"] + sum(b[1] for b in info["blocks"]),
                  orig_total=sum(b[1] for b in info["blocks"]),
                  orig_tail_slack=info["tail_slack"],
                  data_len=len(stream), stream_md5=md5(stream),
                  compression=compression,
                  attempts=attempts, tb=info["tb"], size=h["size"])
    if plan is None:
        worst = attempts[-1]
        result.update(new_blocks=worst["nblocks"], cbis_new=len(worst["cbis"]),
                      ubis_new=worst["ubis"], total_new=worst["total"],
                      data_start_new=worst["data_start"],
                      deficit=-worst["slack"])
        return result

    result.update(target=plan["target"], new_blocks=plan["nblocks"],
                  cbis_new=len(plan["cbis"]), ubis_new=plan["ubis"],
                  total_new=plan["total"], data_start_new=plan["data_start"],
                  data_end_new=plan["data_start"] + plan["total"],
                  slack=plan["slack"])
    if dry:
        return result

    # ---- 写回（段长不变）-------------------------------------------
    if not isinstance(d, bytearray):
        raise TypeError("dry=False 时要原地写回，d 必须是 bytearray（收到 %s）"
                        % type(d).__name__)
    enc = F.Encryptor(d, h["hdr_end"])
    packed = [enc.enc(c, i) for i, c in enumerate(plan["comps"])]
    tb, end = info["tb"], off + h["size"]
    d[tb:tb + len(plan["cbis"])] = plan["cbis"]
    for p in range(tb + len(plan["cbis"]), plan["data_start"]):
        d[p] = 0                                   # 块表尾部空隙清零
    pos = plan["data_start"]
    for c in packed:
        d[pos:pos + len(c)] = c
        pos += len(c)
    for p in range(pos, end):
        d[p] = 0                                   # 尾部空隙清零
    struct.pack_into(">I", d, h["hdr_end"] - 12, len(plan["cbis"]))   # cbis
    struct.pack_into(">I", d, h["hdr_end"] - 8, plan["ubis"])         # ubis

    # ---- 自检 -------------------------------------------------------
    chk = read_segment(d, off)
    if chk["h"]["size"] != h["size"]:
        raise AssertionError("段长被改动: %d -> %d" % (h["size"], chk["h"]["size"]))
    if chk["stream"] != stream:
        raise AssertionError("重切后解压数据不一致（%d vs %d 字节）"
                             % (len(chk["stream"]), len(stream)))
    result["verified"] = True
    result["size_after"] = chk["h"]["size"]
    result["stream_md5_after"] = md5(chk["stream"])
    result["output_md5"] = md5(bytes(d))
    return result


def summary(r, title=""):
    """把结果整理成可打印的几行（验证脚本也用这个）。"""
    lines = []
    if title:
        lines.append(title)
    h = r["h"]
    lines.append("  段 off=%d size=%d hdr_end=%d 块表 tb=%d" %
                 (r["off"], h["size"], h["hdr_end"], r["tb"]))
    lines.append("  块数   %d → %d    目标块 %s（最后一块可短）" %
                 (r["orig_blocks"], r["new_blocks"],
                  r.get("target", "试过 " + str([a["target"] for a in r["attempts"]]))))
    lines.append("  cbis   %d → %d      ubis %d → %d" %
                 (r["orig_cbis"], r["cbis_new"], r["orig_ubis"], r["ubis_new"]))
    lines.append("  数据区 原 %d..%d (%d 字节) → 新 %d..%d (%d 字节)" %
                 (r["orig_data_start"], r["orig_data_end"], r["orig_total"],
                  r["data_start_new"], r["data_start_new"] + r["total_new"],
                  r["total_new"]))
    if r["ok"]:
        lines.append("  总压缩字节 %d → %d (%+d)" %
                     (r["orig_total"], r["total_new"], r["total_new"] - r["orig_total"]))
        lines.append("  剩余空间 %+d 字节（正数 = 还能再大）" % r["slack"])
    else:
        lines.append("  装不下：差 %d 字节（目标块 %d → 块表 %d + 数据 %d > 段长 %d）" %
                     (r["deficit"], r["attempts"][-1]["target"], r["cbis_new"],
                      r["total_new"], h["size"]))
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description="UnityFS 段重新切块（原型）")
    ap.add_argument("bundle")
    ap.add_argument("--off", type=int, required=True, help="段起始偏移")
    ap.add_argument("--target", type=int, default=65536)
    ap.add_argument("--compression", type=int, default=9)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out", help="写出整包（默认不写）")
    a = ap.parse_args(argv)

    d = bytearray(open(a.bundle, "rb").read())
    r = recut_segment(d, a.off, a.target, dry=a.dry_run,
                      compression=a.compression,
                      verbose=True)
    print(summary(r))
    if not r["ok"]:
        return 1
    if a.out and not a.dry_run:
        with open(a.out, "wb") as f:
            f.write(bytes(d))
        print("  已写出 %s  MD5 %s" % (a.out, md5(bytes(d))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
