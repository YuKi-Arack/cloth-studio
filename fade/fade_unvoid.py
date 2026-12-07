#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
《蓝色星原》日服 —— 相机虚化(void)参数清除工具

原理
----
角色的「靠近虚化」不是着色器逻辑，也不受后处理开关控制。
真正的触发条件在每个相机预制体的控制器组件上，参数为 void_* ：

    void_distance / void_npc_distance / void_npc_radius
    void_coefficient            (虚化强度)
    hide_distance
    void_start_angle / void_max_angle
    void_start_angle_mount / void_max_angle_mount
    voidNpcRadius

本工具把这些参数改成永不可触发的值（距离归零、强度归零、角度 -360/-361）。

实现
----
`.r` 包是 UnityCN(Manjuu) 加密 + LZ4 分块压缩：
    解密块 -> 解压 -> 改字段 -> 压回原长度 -> 重新加密 -> 原地写回
因为改写后必须保持压缩块长度不变，压缩结果偏短时会用「match 拆成 literal」
的方式精确补齐到原长度，从而文件总大小不变、块表无需重写。

用法
----
    python fade_unvoid.py check      # 只扫描，报告哪些包含虚化组件
    python fade_unvoid.py patch      # 打补丁（自动备份）
    python fade_unvoid.py patch -n   # 试运行，不写入
    python fade_unvoid.py revert     # 还原备份
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import atexit
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    import lz4.block as lz4b
except ImportError:
    sys.exit("缺少 lz4：pip install lz4")
try:
    import UnityPy
    UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f3"
except ImportError:
    UnityPy = None

# ---------------------------------------------------------------- 路径配置
GAME_DIR = os.environ.get("CLOTH_GAME_DIR", "")
BUNDLE_DIR = (os.path.join(GAME_DIR, ".res", "default_package", "BundleFiles")
              if GAME_DIR else "")
BACKUP_DIR = os.environ.get("CLOTH_FADE_BACKUP") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "backup")
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "discovered.json")

# ---------------------------------------------------------------- AES-128
SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d8311504c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f8453d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa851a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d197360814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df8ca1890dbfe6426841992d0fb054bb16")
RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _xt(a):
    a <<= 1
    return (a ^ 0x11B) if a & 0x100 else a


def _expand(key):
    w = [list(key[i * 4:i * 4 + 4]) for i in range(4)]
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = [SBOX[b] for b in t[1:] + t[:1]]
            t[0] ^= RCON[i // 4 - 1]
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])
    return w


def aes_encrypt(blk, w):
    s = [[blk[r + 4 * c] for c in range(4)] for r in range(4)]
    for c in range(4):
        for r in range(4):
            s[r][c] ^= w[c][r]
    for rnd in range(1, 11):
        for r in range(4):
            for c in range(4):
                s[r][c] = SBOX[s[r][c]]
        for r in range(1, 4):
            s[r] = s[r][r:] + s[r][:r]
        if rnd != 10:
            for c in range(4):
                a = [s[r][c] for r in range(4)]
                s[0][c] = _xt(a[0]) ^ (_xt(a[1]) ^ a[1]) ^ a[2] ^ a[3]
                s[1][c] = a[0] ^ _xt(a[1]) ^ (_xt(a[2]) ^ a[2]) ^ a[3]
                s[2][c] = a[0] ^ a[1] ^ _xt(a[2]) ^ (_xt(a[3]) ^ a[3])
                s[3][c] = (_xt(a[0]) ^ a[0]) ^ a[1] ^ a[2] ^ _xt(a[3])
        for c in range(4):
            for r in range(4):
                s[r][c] ^= w[rnd * 4 + c][r]
    return bytes(s[r][c] for c in range(4) for r in range(4))


def _master_bytes():
    """UnityCN 主密钥：必须由本机设置提供，源码里不留明文。

    优先级：环境变量 CLOTH_UNITYCN_KEY > cloth-studio 的 local.config.json（unityCnKey）。
    """
    raw = (os.environ.get("CLOTH_UNITYCN_KEY") or "").strip()
    if not raw:
        try:
            import sys as _sys
            _cfg_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    "cloth-studio", "core")
            if _cfg_dir not in _sys.path:
                _sys.path.insert(0, _cfg_dir)
            import dsh_config as _CFG
            key = _CFG.unitycn_bytes()
            if key:
                return key
        except Exception:
            pass
    if not raw:
        raise RuntimeError(
            "还没有填 UnityCN 密钥：在面板「设置 → 密钥」里填 32 位十六进制，"
            "或设环境变量 CLOTH_UNITYCN_KEY。")
    try:
        b = bytes.fromhex(raw)
    except ValueError:
        b = raw.encode("utf-8")
    if len(b) != 16:
        raise RuntimeError("UnityCN 密钥必须是 16 字节（现在 %d 字节）" % len(b))
    return b


# 密钥延迟到真正解包时再要：插件第一次启动时 local.config.json 可能还没写，
# import 就抛错的话连"读配置/存密钥"这几个接口都起不来（实测）
MASTER = None
_W = None


def _ensure_key():
    global MASTER, _W
    if _W is None:
        MASTER = _master_bytes()
        _W = _expand(MASTER)
    return _W


def reload_key():
    """配置里改了 unityCnKey 之后调用：丢掉旧的扩展密钥，下次解包重新读。"""
    global MASTER, _W
    MASTER = None
    _W = None
SIGNATURE = b"#$manjuuunity*!@"
_TBL_CACHE = {}   # (Index, Sub) -> 64KB 变换表

# ---------------------------------------------------------------- UnityCN
class UnityCN:
    def __init__(self, data, hdr_end):
        p = hdr_end + 4
        info_bytes = bytearray(data[p:p + 16]); p += 16
        info_key = data[p:p + 16]; p += 16
        p += 1
        sig_bytes = bytearray(data[p:p + 16]); p += 16
        sig_key = data[p:p + 16]; p += 16
        p += 1
        self.after = p
        if self._dec(sig_key, sig_bytes) != SIGNATURE:
            raise ValueError("不是 Manjuu UnityCN")
        nib = bytearray()
        for x in self._dec(info_key, info_bytes):
            nib.append(x >> 4)
            nib.append(x & 0xF)
        self.Index = bytes(nib[0:16])
        self.Sub = bytearray(16)
        for i in range(16):
            self.Sub[(i % 4 * 4) + (i // 4)] = nib[16 + i]

    @staticmethod
    def _dec(key, data):
        ks = aes_encrypt(bytes(key), _ensure_key())
        return bytes(data[i] ^ ks[i] for i in range(16))

    def _byte(self, buf, offset, index):
        b = (self.Sub[((index >> 2) & 3) + 4] + self.Sub[index & 3]
             + self.Sub[((index >> 4) & 3) + 8] + self.Sub[((index & 0xFF) >> 6) + 12])
        cur = buf[offset]
        v = (((self.Index[cur & 0xF] - b) & 0xF)
             | (0x10 * (self.Index[cur >> 4] - b))) & 0xFF
        buf[offset] = v
        return v

    def _table(self):
        """把逐字节变换预计算成 64KB 表：T[(i8<<8)|cur] -> 明文。

        变换只依赖 index 的低 8 位（见 _byte 的位运算），所以 256×256 就够。
        密钥材料每个包都一样，所以全局缓存，避免每段重建。
        """
        t = getattr(self, "_tbl", None)
        if t is not None:
            return t
        ck = (bytes(self.Index), bytes(self.Sub))
        t = _TBL_CACHE.get(ck)
        if t is None:
            idx, sub = ck[0], ck[1]
            t = bytearray(65536)
            for i8 in range(256):
                b = (sub[((i8 >> 2) & 3) + 4] + sub[i8 & 3]
                     + sub[((i8 >> 4) & 3) + 8] + sub[(i8 >> 6) + 12])
                base = i8 << 8
                for cur in range(256):
                    t[base + cur] = (((idx[cur & 0xF] - b) & 0xF)
                                     | (0x10 * (idx[cur >> 4] - b))) & 0xFF
            _TBL_CACHE[ck] = t
        self._tbl = t
        return t

    def decrypt_block(self, buf, base_index):
        """快版：index 按「序列」递增（不是按字节），所以每轮重算起点。"""
        size = len(buf)
        T = self._table()
        o = 0
        seq = 0
        while o < size:
            start = o
            remaining = size - o
            i0 = (base_index + seq) & 0xFF
            seq += 1
            k = 0
            cur = T[(((i0 + k) & 0xFF) << 8) | buf[o]]; buf[o] = cur
            k += 1; o += 1
            hi = cur >> 4
            lo = cur & 0xF
            if hi == 0xF:
                while o < size:
                    v = T[(((i0 + k) & 0xFF) << 8) | buf[o]]; buf[o] = v
                    k += 1; o += 1
                    hi += v
                    if v != 0xFF:
                        break
            o += hi
            if o - start < remaining and o + 1 < size:
                v = T[(((i0 + k) & 0xFF) << 8) | buf[o]]; buf[o] = v
                k += 1; o += 1
                v = T[(((i0 + k) & 0xFF) << 8) | buf[o]]; buf[o] = v
                k += 1; o += 1
                if lo == 0xF:
                    while o < size:
                        v = T[(((i0 + k) & 0xFF) << 8) | buf[o]]; buf[o] = v
                        k += 1; o += 1
                        if v != 0xFF:
                            break
        return bytes(buf)

    def decrypt_block_generic(self, buf, base_index):
        """原版逐字节实现，Encryptor 复用。"""
        size = len(buf); offset = 0; seq = 0
        while offset < size:
            index = base_index + seq
            seq += 1
            start = offset
            remaining = size - offset
            cur = self._byte(buf, offset, index); index += 1; offset += 1
            hi = cur >> 4
            lo = cur & 0xF
            if hi == 0xF:
                while offset < size:
                    b = self._byte(buf, offset, index); index += 1; offset += 1
                    hi += b
                    if b != 0xFF:
                        break
            offset += hi
            if offset - start < remaining and offset + 1 < size:
                self._byte(buf, offset, index); index += 1; offset += 1
                self._byte(buf, offset, index); index += 1; offset += 1
                if lo == 0xF:
                    while offset < size:
                        b = self._byte(buf, offset, index); index += 1; offset += 1
                        if b != 0xFF:
                            break
        return bytes(buf)


def _bval(u, index):
    return (u.Sub[((index >> 2) & 3) + 4] + u.Sub[index & 3]
            + u.Sub[((index >> 4) & 3) + 8] + u.Sub[((index & 0xFF) >> 6) + 12])


class Encryptor(UnityCN):
    """加密：复用解密流程，把「读密文写明文」换成「读明文写密文」。"""
    def _byte(self, buf, offset, index):
        v = self._plain[offset]
        b = _bval(self, index)
        buf[offset] = ((((v >> 4) + b) & 0xF) << 4) | (((v & 0xF) + b) & 0xF)
        return v

    def enc(self, plain, base_index):
        self._plain = bytes(plain)
        buf = bytearray(plain)
        UnityCN.decrypt_block_generic(self, buf, base_index)
        return bytes(buf)

# ---------------------------------------------------------------- LZ4
def lz4_decompress(src, max_out=None):
    dst = bytearray(); i = 0; n = len(src)
    while i < n:
        tok = src[i]; i += 1
        lit = tok >> 4
        if lit == 15:
            while True:
                if i >= n: return bytes(dst), i
                b = src[i]; i += 1; lit += b
                if b != 255: break
        if i + lit > n: return bytes(dst), i
        dst += src[i:i + lit]; i += lit
        if i >= n: return bytes(dst), i
        if i + 2 > n: return bytes(dst), i
        off = src[i] | (src[i + 1] << 8); i += 2
        if off == 0 or off > len(dst): return bytes(dst), i
        ml = tok & 0x0F
        if ml == 15:
            while True:
                if i >= n: return bytes(dst), i
                b = src[i]; i += 1; ml += b
                if b != 255: break
        ml += 4
        s = len(dst) - off
        if off >= ml:
            dst += dst[s:s + ml]
        else:
            while ml > 0:
                chunk = off if ml > off else ml
                dst += dst[s:s + chunk]
                s += chunk
                ml -= chunk
        if max_out and len(dst) > max_out: return bytes(dst), i
    return bytes(dst), i


def _parse_lz4(src):
    i = 0; n = len(src); dpos = 0; seqs = []
    while i < n:
        tok = src[i]; i += 1
        ll = tok >> 4
        if ll == 15:
            while True:
                b = src[i]; i += 1; ll += b
                if b != 255: break
        lits = bytearray(src[i:i + ll]); i += ll; dpos += ll
        if i >= n:
            seqs.append([lits, 0, 0, dpos]); break
        of = src[i] | (src[i + 1] << 8); i += 2
        ml = tok & 0xF
        if ml == 15:
            while True:
                b = src[i]; i += 1; ml += b
                if b != 255: break
        ml += 4
        seqs.append([lits, of, ml, dpos]); dpos += ml
    return seqs


def _len_bytes(extra):
    """LZ4 扩展长度要几个字节（extra >= 0）。"""
    return extra // 255 + 1


def _chunk_len(ll, ml):
    """一条 sequence 编码后多少字节。"""
    n = 1 + ll
    if ll >= 15:
        n += _len_bytes(ll - 15)
    if ml > 0:
        n += 2
        if ml - 4 >= 15:
            n += _len_bytes(ml - 4 - 15)
    return n


def _chunk(lits, of, ml):
    out = bytearray()
    ll = len(lits)
    out.append((min(ll, 15) << 4) | (0 if ml == 0 else min(ml - 4, 15)))
    if ll >= 15:
        r = ll - 15
        while r >= 255:
            out.append(255); r -= 255
        out.append(r)
    out += lits
    if ml > 0:
        out.append(of & 0xFF); out.append((of >> 8) & 0xFF)
        if ml - 4 >= 15:
            r = ml - 4 - 15
            while r >= 255:
                out.append(255); r -= 255
            out.append(r)
    return bytes(out)


def _emit_lz4(seqs):
    return b"".join(_chunk(lits, of, ml) for lits, of, ml, _ in seqs)


def _fit_lz4(seg, target, source):
    """把 seg 压成恰好 target 字节；偏短时把 match 拆成 literal 精确补齐。

    只重建被改动的那一条 sequence，其余走预算好的字节块——
    原来是每试一个长度就把整条流重新生成一遍，慢了三个数量级。
    """
    for lvl in range(12, 0, -1):
        c = lz4b.compress(seg, store_size=False, mode="high_compression", compression=lvl)
        if len(c) == target:
            return c
        if len(c) > target:
            continue
        sq = _parse_lz4(c)
        chunks = [_chunk(lits, of, ml) for lits, of, ml, _ in sq]
        total = sum(len(x) for x in chunks)
        for j, (lits, of, ml, mp) in enumerate(sq):
            if ml < 8:
                continue
            rest = total - len(chunks[j])
            sp = mp - of
            if sp < 0:
                continue
            head = b"".join(chunks[:j])
            tail = b"".join(chunks[j + 1:])
            base_ll = len(lits)
            for k in range(4, min(ml - 3, 100)):
                if sp + k > len(source):
                    break
                nll, nml = base_ll + k, ml - k
                if rest + _chunk_len(nll, nml) != target:
                    continue
                body = _chunk(bytearray(lits) + source[sp:sp + k], of, nml)
                return head + body + tail
    return None


# ---------------------------------------------------------------- 包结构
def read_header(d, off):
    if d[off:off + 7] != b"UnityFS":
        return None
    p = off + 8 + 4
    p = d.index(b"\0", p) + 1
    p = d.index(b"\0", p) + 1
    size, cbis, ubis, flags = struct.unpack_from(">qIII", d, p)
    return dict(off=off, size=size, cbis=cbis, ubis=ubis, flags=flags, hdr_end=p + 20)


def parse_blocks(d, h):
    he, cbis, ubis = h["hdr_end"], h["cbis"], h["ubis"]
    for tb in ((he + 70 + 15) & ~15, he + 84, (he + 16 + 15) & ~15):
        if tb + cbis > len(d):
            continue
        raw, _ = lz4_decompress(d[tb:tb + cbis], ubis)
        if len(raw) != ubis:
            continue
        q = 16
        bc = struct.unpack_from(">I", raw, q)[0]; q += 4
        if bc <= 0 or bc > 200000:
            continue
        blocks = []
        try:
            for _ in range(bc):
                us, cs, fl = struct.unpack_from(">IIH", raw, q); q += 10
                blocks.append((us, cs, fl))
        except struct.error:
            continue
        return blocks
    return None


def iter_parts(d):
    off = 0
    while off + 8 <= len(d) and d[off:off + 7] == b"UnityFS":
        h = read_header(d, off)
        if not h or h["size"] <= 0 or off + h["size"] > len(d):
            return
        yield off, h
        off += h["size"]

# ---------------------------------------------------------------- 字段
ORDER = ["coefficient", "void_distance", "hide_distance", "void_coefficient",
         "void_start_angle", "void_max_angle", "void_npc_distance", "void_npc_radius",
         "void_npc_angle", "voidNpcRadius", "void_start_angle_mount", "void_max_angle_mount"]
INT_POS = {0, 3}
DISABLED = {1: 0.0, 2: 0.0, 3: 0, 4: -360.0, 5: -361.0, 6: 0.0, 7: 0.0,
            8: -360.0, 9: 0.0, 10: -360.0, 11: -361.0}


def _pack(vals):
    b = b""
    for i, v in enumerate(vals):
        b += struct.pack("<i", int(v)) if i in INT_POS else struct.pack("<f", float(v))
    return b


_TMP_ROOT = os.environ.get("CLOTH_TMP_DIR") or None
if _TMP_ROOT:
    try:
        os.makedirs(_TMP_ROOT, exist_ok=True)
    except Exception:
        _TMP_ROOT = None
# 别用系统临时目录：Windows 上它常在游戏盘，盘满就直接写不出来（Errno 28）。
_TMP_DIR = tempfile.mkdtemp(prefix="fade_unvoid_", dir=_TMP_ROOT)
_TMP_CNT = [0]
atexit.register(lambda: shutil.rmtree(_TMP_DIR, ignore_errors=True))


def _typetree_values(part_bytes):
    """用 UnityPy 读出该子包里虚化组件的当前字段值。"""
    if UnityPy is None:
        return None
    _TMP_CNT[0] += 1
    tmp = os.path.join(_TMP_DIR, "part_%d.bin" % _TMP_CNT[0])
    try:
        with open(tmp, "wb") as f:
            f.write(part_bytes)
        env = UnityPy.load(tmp)
        for o in env.objects:
            if o.type.name != "MonoBehaviour":
                continue
            try:
                tt = o.read_typetree()
            except Exception:
                continue
            if "void_distance" in tt:
                return [tt[k] for k in ORDER]
    except Exception:
        return None
    return None

# ---------------------------------------------------------------- 主流程
def _part_bytes_and_blocks(d, h):
    u = UnityCN(d, h["hdr_end"])
    blocks = parse_blocks(d, h)
    if not blocks:
        raise ValueError("块表解析失败")
    total = sum(b[1] for b in blocks)
    # 数据区起点按 16 字节对齐算；用 off+size-total 倒推只在"零余量"段上碰巧对
    tb_rel = (h["hdr_end"] - h["off"] + 70 + 15) // 16 * 16
    pos = h["off"] + (tb_rel + h["cbis"] + 15) // 16 * 16
    plains, metas = [], []
    for i, (us, cs, fl) in enumerate(blocks):
        bp = pos
        blk = bytearray(d[pos:pos + cs]); pos += cs
        metas.append((i, us, cs, fl, bp))
        if (fl & 0x100) and (fl & 0x3F) in (2, 3):
            dec = u.decrypt_block(blk, i)
            try:
                import lz4.block as _lb
                plains.append(_lb.decompress(dec, uncompressed_size=us))
            except Exception:
                plains.append(lz4_decompress(dec, us * 2)[0])
        else:
            plains.append(bytes(blk))
    return u, metas, b"".join(plains)


def patch_bytes(d, verbose=False):
    """原地修改 bytearray d，返回 (成功列表, 跳过列表)。"""
    done, skip = [], []
    for off, h in list(iter_parts(d)):
        try:
            u, metas, data = _part_bytes_and_blocks(d, h)
        except Exception as e:
            continue
        if b"void_distance" not in data:
            continue
        m = re.search(rb"d_assets_resourcesassets_[a-z0-9_@]*?(?:camera|menu)[a-z0-9_]*", data)
        name = m.group().decode().split("assets_")[-1] if m else "part@%d" % off
        vals = _typetree_values(data)
        if vals is None:
            skip.append(name + ":typettree失败")
            continue
        old, new = _pack(vals), _pack([old_v if i == 0 else DISABLED[i]
                                       for i, old_v in enumerate(vals)])
        found = [m.start() for m in re.finditer(re.escape(old), data)]
        if len(found) != 1:
            skip.append("%s:定位%d处" % (name, len(found)))
            continue
        p = found[0]
        nd = bytearray(data); nd[p:p + len(old)] = new
        enc = Encryptor(d, h["hdr_end"])
        items, cur, ok = [], 0, True
        for (i, us, cs, fl, bp) in metas:
            seg = bytes(nd[cur:cur + us]); orig = bytes(data[cur:cur + us]); cur += us
            if seg == orig:
                continue
            if not ((fl & 0x100) and (fl & 0x3F) in (2, 3)):
                ok = False; break
            c = _fit_lz4(seg, cs, orig)
            if c is None:
                ok = False; break
            items.append((i, cs, bp, c))
        if not ok:
            skip.append(name + ":等长压缩失败")
            continue
        for i, cs, bp, c in items:
            d[bp:bp + cs] = enc.enc(c, i)
        done.append(name)
        if verbose:
            print("    [改] %s" % name)
    return done, skip


def discover(force=False):
    if not force and os.path.exists(CACHE):
        return json.load(open(CACHE, encoding="utf-8"))
    if not os.path.isdir(BUNDLE_DIR):
        sys.exit("找不到游戏目录：" + BUNDLE_DIR)
    files = [f for f in os.listdir(BUNDLE_DIR) if f.endswith(".r")]
    print("扫描 %d 个资源包……" % len(files))
    hits = []
    for n, f in enumerate(files, 1):
        p = os.path.join(BUNDLE_DIR, f)
        try:
            d = open(p, "rb").read()
        except Exception:
            continue
        try:
            for off, h in iter_parts(d):
                u, _, data = _part_bytes_and_blocks(d, h)
                if b"void_distance" in data:
                    hits.append(f)
                    break
        except Exception:
            pass
        if n % 50 == 0:
            print("   %d/%d  命中 %d" % (n, len(files), len(hits)))
    json.dump(hits, open(CACHE, "w", encoding="utf-8"), indent=1)
    return hits


def bundle_values(fname):
    """读出包内第一个虚化组件的字段值（读不出返回 None）。"""
    p = target_path(fname)
    if not os.path.exists(p):
        return None
    try:
        d = open(p, "rb").read()
    except Exception:
        return None
    for off, h in iter_parts(d):
        try:
            _, _, plain = _part_bytes_and_blocks(d, h)
        except Exception:
            continue
        if b"void_distance" not in plain:
            continue
        vals = _typetree_values(plain)
        if vals:
            return dict(zip(ORDER, vals))
    return None


def target_path(fname):
    return os.path.join(BUNDLE_DIR, fname)


def cmd_check(args):
    hits = discover(force=args.rescan)
    print("\n包含虚化组件的包：%d 个" % len(hits))
    for f in hits:
        p = target_path(f)
        b = os.path.join(BACKUP_DIR, f + ".orig")
        vals = bundle_values(f)
        if vals is None:
            state = "目标包不存在（需要 --rescan 重新定位）"
        elif float(vals.get("void_distance") or 0) == 0.0 and float(vals.get("void_coefficient") or 0) == 0.0:
            state = "已清除（void_distance=0, coefficient=0）"
            if not os.path.exists(b):
                state += "  ⚠ 无原版备份，revert 会失败"
        else:
            state = "原版（void_distance=%.2f, coefficient=%.2f）" % (
                float(vals.get("void_distance") or 0), float(vals.get("void_coefficient") or 0))
        print("   %-34s %s" % (f, state))
    return 0


def cmd_patch(args):
    hits = discover(force=args.rescan)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    total_done = total_skip = 0
    for f in hits:
        src = target_path(f)
        bak = os.path.join(BACKUP_DIR, f + ".orig")
        if os.path.exists(bak) and not args.force:
            print("%s 已有备份（已打过补丁？），跳过。用 --force 强制重来" % f)
            continue
        d = bytearray(open(src, "rb").read())
        before = hashlib.sha256(bytes(d)).hexdigest()
        print("\n处理 %s (%d 字节)" % (f, len(d)))
        done, skip = patch_bytes(d, verbose=True)
        print("   成功 %d 个组件，跳过 %d 个" % (len(done), len(skip)))
        for s in skip:
            print("      跳过:", s)
        if not done:
            print("   没有可改内容，未写入。")
            continue
        if len(d) != len(open(src, "rb").read()):
            print("   长度变化，放弃。")
            continue
        if args.dry_run:
            print("   [试运行] 不写入")
            total_done += len(done); total_skip += len(skip)
            continue
        if not os.path.exists(bak):
            shutil.copy2(src, bak)
            print("   已备份 ->", bak)
        open(src, "wb").write(bytes(d))
        print("   已写入 %s" % src)
        print("   sha256 %s -> %s" % (before[:16], hashlib.sha256(bytes(d)).hexdigest()[:16]))
        total_done += len(done); total_skip += len(skip)
    print("\n合计：改写 %d 个组件，跳过 %d 个" % (total_done, total_skip))
    return 0


def cmd_revert(args):
    if not os.path.isdir(BACKUP_DIR):
        sys.exit("没有备份目录")
    n = 0
    for f in sorted(os.listdir(BACKUP_DIR)):
        if not f.endswith(".orig"):
            continue
        name = f[:-5]
        shutil.copy2(os.path.join(BACKUP_DIR, f), target_path(name))
        print("已还原:", name)
        n += 1
    print("共还原 %d 个文件" % n)
    return 0


def main():
    ap = argparse.ArgumentParser(description="《蓝色星原》日服相机虚化清除")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="扫描包含虚化组件的包")
    c.add_argument("--rescan", action="store_true", help="忽略缓存重新扫描")
    c.set_defaults(func=cmd_check)

    p = sub.add_parser("patch", help="打补丁")
    p.add_argument("-n", "--dry-run", action="store_true", help="只演算不写入")
    p.add_argument("--force", action="store_true", help="已有备份也重来")
    p.add_argument("--rescan", action="store_true", help="忽略缓存重新扫描")
    p.set_defaults(func=cmd_patch)

    r = sub.add_parser("revert", help="还原备份")
    r.set_defaults(func=cmd_revert)

    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
