# -*- coding: utf-8 -*-
"""apply_all.py — 游戏每次例行更新后，一键把补丁重新打回去。

只写 `physics/output/`，**不写游戏目录**；`--install` 才装（且游戏必须已退出）。

用法
----
    python apply_all.py --dry        # 只算：产物写到 physics/output/grow_apply/
    python apply_all.py --install    # 真装：先查 tasklist，再备份三件套，再安装
    python apply_all.py --dry --only 1_07_101010

流程
----
1. 自动发现最新 manifest：`ManifestFiles/0release_default_package_<版本号>.bytes`
   里版本号最大的那份（`.hash` 必须存在）。**版本号每次更新都会变**。
2. 用 `manifest_layout.locate()` 自动定位包表/段表（不写死任何偏移）。
3. 若 `.r` 的 md5（或 manifest 的 md5）不等于已记录的基线 → 判定游戏更新过，
   把当前 `.r` + manifest + `.hash` 备份到 `output/update_backup_<ts>/`。
4. 按 `patchset.json` 里每个角色，依次调用 `cloth_api.act_apply_grow()`；
   **链式**：上一步的产物当作下一步的底稿，所以最终产物包含全部角色的补丁。
5. 每个产物同步 CRC32（`manifest` 包表）并重算 `.hash`，再跑结构验证：
   段数 / 段偏移逐条相等 / bundle size 闭合 / 所有段可解 / `.hash` 正确 / +24 不变量。
6. `--install`：`tasklist` 确认 `AzurPromilia.exe` 没在跑 → 备份三件套 →
   安装 → 逐个文件复核 md5 → 更新基线状态。

退出码：0 成功；1 失败（异常会打印完整 traceback，不吞异常）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
import traceback
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "fade"))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception as _e:                # 老终端可能没有 reconfigure，退化为原编码
        sys.__stderr__.write("[warn] 终端编码切 UTF-8 失败：%s\n" % _e)

import cloth_api as A                                       # noqa: E402
import manifest_layout as ML                                # noqa: E402
import grow_verify as GV                                    # noqa: E402
import fade_unvoid as F                                     # noqa: E402

GAME = os.environ.get("CLOTH_GAME", "")      # 命令行默认值；别的机器用 --game-dir 或 CLOTH_GAME 指定
# 数据目录：装成包时由 core/cloth_api.py 通过 CLOTH_DATA_DIR 指到用户目录，
# 否则就是仓库里的 physics/output。不要写死 HERE/output——node_modules 里不该有产物。
_DATA_HOME = os.environ.get("CLOTH_DATA_DIR") or HERE
OUT_DIR = os.path.join(_DATA_HOME, "output")
GROW_DIR = os.path.join(OUT_DIR, "grow_apply")
RESTORE_DIR = os.path.join(OUT_DIR, "restore_manifest")
STATE_FILE = os.path.join(OUT_DIR, "patch_state.json")
PATCHSET = os.path.join(HERE, "patchset.json")
PROC_NAME = "AzurPromiliaJP.exe"   # 日服；国服是 AzurPromilia.exe，两者别搞混


class ApplyError(RuntimeError):
    """流程中任何一个环节不成立都抛这个，带具体数值，绝不静默继续。"""


# ---------------------------------------------------------------- 小工具
def md5b(b):
    return hashlib.md5(b).hexdigest()


def md5file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read(path):
    with open(path, "rb") as f:
        return f.read()


def write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def game_running(name=PROC_NAME):
    """游戏开着时改文件，它内存里记着旧状态，一比对就判损坏并删包。"""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq " + name],
                             capture_output=True, text=True, errors="replace").stdout
    except OSError as e:
        raise ApplyError("调用 tasklist 失败，无法确认游戏是否在运行：%s" % e)
    return name.lower() in (out or "").lower()


# ---------------------------------------------------------------- patchset
def load_patchset(path):
    if not os.path.exists(path):
        raise ApplyError("找不到 patchset：%s" % path)
    with open(path, "r", encoding="utf-8") as f:
        ps = json.load(f)
    for key in ("params", "defaults", "characters"):
        if key not in ps:
            raise ApplyError("patchset 缺少 %r 字段：%s" % (key, path))
    # 参数键必须都是 cloth_api.PARAMS 认识的，写错名字要当场报
    for set_name, params in ps["params"].items():
        bad = sorted(k for k in params if k not in A.PARAMS)
        if bad:
            raise ApplyError("patchset 参数集 %r 里有 cloth_api.PARAMS 不认识的键：%s"
                             % (set_name, ", ".join(bad)))
    return ps


def _pick_set(ps, entry, comp, over):
    """一个组件用哪套参数：组件名覆盖 > 后缀覆盖 > 角色配置里按名/后缀/类 > 默认。"""
    classes = {cls: {str(s).upper() for s in sfx}
               for cls, sfx in (ps.get("suffix_map") or {}).items()}
    cls = "chest" if comp["suffix"].upper() in classes.get("chest", set()) else "cloth"
    for cand in (comp["name"], comp["suffix"], comp["suffix"].upper(), cls):
        if cand in over:
            return over[cand]
    for cand in (comp["name"], comp["suffix"], comp["suffix"].upper(), cls):
        if cand in entry:
            return entry[cand]
    dflt = (ps.get("defaults") or {}).get(cls)
    if not dflt:
        raise ApplyError("组件 %s（后缀 %s）没有参数集：角色配置和 defaults.%s 都是空的"
                         % (comp["name"], comp["suffix"], cls))
    return dflt


def build_off_map(pristine_parts, base_r_path, pristine_r_path):
    """原始 .r 的段偏移 -> 当前底稿 .r 的段偏移（链式打补丁时上一步把段整体推移了）。

    扩段只会在段尾插字节、不增删段，所以按"段序号"一一对应即可；再校验每段
    只可能变长或不变（不可能变短），防止把不是"打过补丁的同一条链"的文件拿来当底稿。
    """
    if os.path.abspath(base_r_path) == os.path.abspath(pristine_r_path):
        return {}
    base = list(F.iter_parts(read(base_r_path)))
    if len(base) != len(pristine_parts):
        raise ApplyError("底稿 %s 有 %d 段，原始 .r 有 %d 段，不是同一条补丁链"
                         % (os.path.basename(base_r_path), len(base),
                            len(pristine_parts)))
    out = {}
    for i, ((old_off, old_h), (new_off, new_h)) in enumerate(zip(pristine_parts, base)):
        if new_h["size"] < old_h["size"]:
            raise ApplyError("底稿第 %d 段比原始 .r 短（%d < %d），不是同一条补丁链"
                             % (i, new_h["size"], old_h["size"]))
        out[old_off] = new_off
    return out


def resolve_groups(char, ps):
    """某个角色 -> {组件名: {参数: 值}}。"""
    if char not in ps["characters"]:
        raise ApplyError("patchset 里没有角色 %r（有的：%s）"
                         % (char, ", ".join(sorted(ps["characters"]))))
    comps = A.components_of(char)
    if not comps:
        raise ApplyError("角色 %s 在 bundles_index 里没有任何布料组件" % char)
    entry = ps["characters"][char] or {}
    # 可选覆盖：components["1_07_101010/XX"] = "chest_tight" / 或 {"XX": "..."}
    over = {}
    for k, v in (ps.get("components") or {}).items():
        if k.startswith("_"):
            continue
        if "/" in k:
            c, rest = k.split("/", 1)
            if c == char:
                over[rest] = v
        elif k in entry.get("_components", {}):
            over[k] = v
    groups = {}
    for comp in comps:
        set_name = _pick_set(ps, entry, comp, over)
        params = ps["params"].get(set_name)
        if params is None:
            raise ApplyError("组件 %s 指向参数集 %r，但 patchset.params 里没有"
                             % (comp["name"], set_name))
        groups[comp["name"]] = dict(params)
    return groups


# ---------------------------------------------------------------- 更新检测/备份
def _load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise ApplyError("状态文件读不了：%s（%s）" % (STATE_FILE, e))


def _save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def ensure_update_backup(r_path, man_path, hash_path, rec):
    """.r / manifest 的 md5 与已记录基线不一致（=游戏更新过）就先整体备份。

    备份到 output/update_backup_<时间戳>/，逐个复核 md5；备份不成功直接抛错，
    因为后面的补丁是"基于当前文件重算"，没有备份就回不去。
    """
    state = _load_state()
    cur_r = md5file(r_path)
    cur_m = md5file(man_path)
    known_r = {v for v in (state.get("pristine_r_md5"),
                           state.get("installed_r_md5")) if v}
    known_m = {v for v in (state.get("pristine_manifest_md5"),
                           state.get("installed_manifest_md5")) if v}
    updated = (cur_r not in known_r) or (cur_m not in known_m)
    info = {"updated": updated, "r_md5": cur_r, "manifest_md5": cur_m,
            "manifest_name": os.path.basename(man_path), "backup_dir": None}
    if not updated:
        return info

    stamp = time.strftime("%Y%m%d_%H%M%S")
    bdir = os.path.join(OUT_DIR, "update_backup_" + stamp)
    n = 1
    while os.path.exists(bdir):
        bdir = os.path.join(OUT_DIR, "update_backup_%s_%d" % (stamp, n))
        n += 1
    os.makedirs(bdir, exist_ok=False)
    pairs = [(r_path, md5file(r_path)), (man_path, md5file(man_path)),
             (hash_path, md5file(hash_path))]
    saved = []
    for src, want in pairs:
        if not os.path.exists(src):
            raise ApplyError("要备份的文件不存在：%s" % src)
        dst = os.path.join(bdir, os.path.basename(src))
        shutil.copy2(src, dst)
        got = md5file(dst)
        if got != want:
            raise ApplyError("备份 %s 后 md5 不符（%s != %s），已中止" % (dst, got, want))
        saved.append({"path": dst, "md5": got, "size": os.path.getsize(dst)})
    info["backup_dir"] = bdir
    info["backup"] = saved
    state.update({
        "pristine_r_md5": cur_r,
        "pristine_manifest_md5": cur_m,
        "manifest_name": os.path.basename(man_path),
        "manifest_version": rec.get("version"),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "update_backup_dir": bdir,
    })
    _save_state(state)
    return info


# ---------------------------------------------------------------- 原始基线
def ensure_baseline(rec, r_path, man_path, hash_path):
    """返回"本版本原始未改动"的三个文件路径。

    打补丁必须从原始文件开始算，不能拿游戏目录里可能已被改过的文件当底稿。
    优先用 output/update_backup_* 里该版本的那一份；没有就看游戏文件是否与
    记录的原始 md5 一致；都不行直接报错（宁可失败，也不要拿错的底稿算出坏包）。
    """
    ver = rec["version"]
    mname = "0release_default_package_%d.bytes" % ver
    bdir = os.path.join(OUT_DIR, "baseline_%d" % ver)
    bm = os.path.join(bdir, mname)
    bh = os.path.join(bdir, mname[:-len(".bytes")] + ".hash")
    br = os.path.join(bdir, "2z58n0ahffxrs7kkp9nqa.r")
    if all(os.path.exists(p) for p in (br, bm, bh)):
        return br, bm, bh, "baseline_%d" % ver

    # 从 update_backup_* / install_backup_* 里找同版本的一份（后者是装补丁前拍的快照，
    # 那套安装不写 patch_state.json，只认 update_ 的话全新机器还原会报"找不到原始基线"）
    cand = []
    if os.path.isdir(OUT_DIR):
        for d in sorted(os.listdir(OUT_DIR)):
            if not (d.startswith("update_backup_") or d.startswith("install_backup_")):
                continue
            d = os.path.join(OUT_DIR, d)
            m = os.path.join(d, mname)
            if os.path.exists(m):
                cand.append(d)
    src = None
    for d in sorted(cand, key=os.path.getmtime, reverse=True):
        if os.path.exists(os.path.join(d, "2z58n0ahffxrs7kkp9nqa.r")):
            src = d
            break
    if src is None:
        state = _load_state()
        if (md5file(r_path) == state.get("pristine_r_md5")
                and md5file(man_path) == state.get("pristine_manifest_md5")):
            os.makedirs(bdir, exist_ok=True)
            shutil.copy2(r_path, br)
            shutil.copy2(man_path, bm)
            shutil.copy2(hash_path, bh)
            return br, bm, bh, "游戏目录（md5 与原始基线一致）"
        raise ApplyError("找不到版本 %d 的原始基线（既无 update_backup_* 记录，"
                         "游戏目录文件也与原始 md5 不符）" % ver)

    os.makedirs(bdir, exist_ok=True)
    shutil.copy2(os.path.join(src, "2z58n0ahffxrs7kkp9nqa.r"), br)
    shutil.copy2(os.path.join(src, mname), bm)
    hh = os.path.join(src, mname[:-len(".bytes")] + ".hash")
    if os.path.exists(hh):
        shutil.copy2(hh, bh)
    else:
        with open(bh, "w") as f:
            f.write(md5file(bm))
    return br, bm, bh, os.path.basename(src)


# ---------------------------------------------------------------- CRC 同步
def sync_product_crc(r_path, man_path, hash_path, bundle_index=None, layout=None):
    """把产物 .r 的 CRC32 写进产物 manifest 的包表，并重算 .hash。

    manifest 的包表位置由 manifest_layout 定位；bundle 下标用"段偏移逐条相等"
    来认（比按 size 认更唯一：更新后包表里大小相同的包可能不止一个）。
    """
    rb = read(r_path)
    md = bytearray(read(man_path))
    if layout and bundle_index is not None:
        # 上游（扩容）刚算过这份清单的布局和包下标：布局没动、段表行数没变，
        # 直接采信，省掉一次 55MB 全表搜索和一次清单解析
        lay = dict(layout)
        idx = int(bundle_index)
    else:
        lay = ML.locate(bytes(md))
        with A._stdout_to_stderr():
            man = A.GROW.Manifest(man_path)
            parts = A.GROW._segments(rb, os.path.basename(r_path))
            idx, _rows = A.GROW._pick_bundle(man, [p[0] for p in parts], rb, None)
    crc = zlib.crc32(rb) & 0xFFFFFFFF
    pos = lay["bundle_base"] + idx * ML.BUNDLE_REC
    old_crc = struct.unpack_from("<I", md, pos + 12)[0]
    struct.pack_into("<I", md, pos + 12, crc)
    write(man_path, bytes(md))
    new_md5 = md5b(bytes(md))
    write(hash_path, new_md5.encode("ascii"))
    if read(hash_path) != new_md5.encode("ascii"):
        raise ApplyError(".hash 落盘后与 md5(manifest) 不一致")
    return {"bundle_index": idx, "crc": crc, "old_crc": old_crc,
            "crc_changed": old_crc != crc, "manifest_md5": new_md5,
            "bundle_base": lay["bundle_base"]}


# ---------------------------------------------------------------- 产物验证
def verify_product(label, base_r_path, r_path, man_path, hash_path,
                   prev_r_path=None, grown_segs=()):
    """用 grow_verify 里现成的检查逻辑验证产物结构。返回 (ok, Report)。

    prev_r_path/grown_segs：链式打补丁时，除本次被扩/重切的段之外，其余段必须
    与上一步产物逐字节相同 —— 用来证明"前面角色的补丁没被冲掉"。
    """
    rep = GV.Report()
    orig = read(base_r_path)
    grown = read(r_path)
    with A._stdout_to_stderr():
        man = GV.Manifest(man_path)
        parts = GV.F.iter_parts(grown)
        idx, _rows = A.GROW._pick_bundle(
            man, [p[0] for p in parts], grown, None)
    o = list(F.iter_parts(orig))
    g = list(F.iter_parts(grown))

    rep.add("1", "段数", len(g) == len(o),
            "%d 段 == 原件 %d 段" % (len(g), len(o)))
    ok, detail = GV.check_manifest_offsets(rep, man, grown, idx)
    rep.add("2", "段偏移", ok, detail)
    ok, detail = GV.check_bundle_size(rep, man, grown, idx)
    rep.add("3", "size 闭合", ok, detail)

    bad = []
    for i, (_off, h) in enumerate(g):
        try:
            F._part_bytes_and_blocks(grown, h)
        except Exception as e:                       # 真实异常照原样报
            bad.append((i, type(e).__name__, str(e)))
    rep.add("4", "所有段可解", not bad,
            "%d/%d 段解压成功%s" % (len(g) - len(bad), len(g),
                                    "" if not bad else "；失败 %s" % (bad[:3],)))

    ok, detail = GV.check_hash(rep, man_path, hash_path)
    rep.add("5", ".hash", ok, detail)

    # +24 不变量（全表）：u32@+24 == 下一段 size，跨 bundle 处例外
    lay = ML.locate(man.data)
    rep.add("6", "+24 不变量", lay.get("seg_invariant", "").endswith("(1.0000)"),
            "段表 0x%X×%d 条，%s" % (lay["seg_base"], lay["seg_count"],
                                     lay.get("seg_invariant")))
    # 首段 0 / 末段结束 == 文件长 / 段间无空洞（复用 grow_verify 的检查口径）
    last_end = g[-1][0] + g[-1][1]["size"] if g else -1
    gaps = sum(1 for i in range(1, len(g))
               if g[i][0] != g[i - 1][0] + g[i - 1][1]["size"])
    rep.add("7", "段链闭合", bool(g) and g[0][0] == 0 and last_end == len(grown)
            and gaps == 0,
            "首段=%d 末段结束=%d 文件长=%d 空洞=%d"
            % (g[0][0] if g else -1, last_end, len(grown), gaps))

    if prev_r_path:
        prev = read(prev_r_path)
        pg = list(F.iter_parts(prev))
        touched = set(grown_segs)
        diff = []
        for i, ((po, ph), (go, gh)) in enumerate(zip(pg, g)):
            if i in touched:
                continue
            if prev[po:po + ph["size"]] != grown[go:go + gh["size"]]:
                diff.append(i)
        rep.add("8", "前序补丁保留", not diff and len(pg) == len(g),
                "除本次扩段 %s 外，%d/%d 段与上一步产物逐字节相同%s"
                % (sorted(touched), len(g) - len(diff), len(g),
                   "" if not diff else "；不一致的段 %s" % diff[:5]))
    return rep.failed == 0, rep


# ---------------------------------------------------------------- 主流程
def run(args):
    ps = load_patchset(args.patchset)
    bundle = ps.get("bundle") or "2z58n0ahffxrs7kkp9nqa.r"
    game = os.path.abspath(args.game_dir)
    bdir = os.path.join(game, "BundleFiles")
    mdir = os.path.join(game, "ManifestFiles")
    r_path = os.path.join(bdir, bundle)
    for p in (r_path, mdir):
        if not os.path.exists(p):
            raise ApplyError("游戏目录不完整，缺 %s" % p)

    try:
        rec = ML.latest_manifest(game, RESTORE_DIR)
    except ML.LayoutError as e:
        raise ApplyError("自动发现最新 manifest 失败：%s" % e)
    man_path, hash_path = rec["manifest"], rec["hash"]
    if not os.path.exists(hash_path):
        raise ApplyError("最新 manifest 没有配套 .hash：%s" % hash_path)

    # 1) 自动定位（顺手把四处偏移打印出来，出问题时一眼能看到对不对）
    lay = ML.locate_file(man_path)
    print("== 游戏 ==")
    print("  目录          %s" % game)
    print("  manifest      %s（版本 %d，%d 字节）"
          % (rec["name"], rec["version"], os.path.getsize(man_path)))
    print("  .r            %s（%d 字节）" % (r_path, os.path.getsize(r_path)))
    print("== manifest_layout.locate() 自动定位 ==")
    print("  包表 bundle_base  0x%X  条数 %d" % (lay["bundle_base"], lay["bundle_count"]))
    print("  段表 seg_base     0x%X  条数 %d" % (lay["seg_base"], lay["seg_count"]))
    print("  不变量            %s（边界来源 %s）"
          % (lay.get("seg_invariant"), lay.get("seg_chain_used")))

    # 2) 更新检测 + 备份
    ub = ensure_update_backup(r_path, man_path, hash_path, rec)
    if ub["updated"]:
        print("== 检测到游戏更新过（.r/md5 与基线不同），已备份 ==")
        print("  %s" % ub["backup_dir"])
        for s in ub.get("backup", []):
            print("    %s  %s  %d B" % (os.path.basename(s["path"]), s["md5"], s["size"]))
    else:
        print("== 基线一致，无需更新备份 ==")

    # 3) 逐角色链式打补丁
    if args.only:
        chars = [c.strip() for c in args.only.split(",") if c.strip()]
        for c in chars:
            if c not in ps["characters"]:
                raise ApplyError("--only 里的 %r 不在 patchset.characters" % c)
    else:
        chars = list(ps["characters"].keys())
    if not chars:
        raise ApplyError("patchset.characters 是空的")

    base_r, base_man, base_hash, base_src = ensure_baseline(
        rec, r_path, man_path, hash_path)
    print("== 底稿（本版本原始文件）==")
    print("  来源 %s" % base_src)
    print("  .r  %s  %d B" % (md5file(base_r), os.path.getsize(base_r)))
    cur_r, cur_man, cur_hash = base_r, base_man, base_hash
    pristine_parts = list(F.iter_parts(read(base_r)))
    steps = []
    print("\n== 逐个角色打补丁（链式：上一步产物作为下一步底稿）==")
    for char in chars:
        groups = resolve_groups(char, ps)
        print("\n[%s] %d 个组件" % (char, len(groups)))
        t0 = time.time()
        off_map = build_off_map(pristine_parts, cur_r, r_path)
        if off_map:
            print("  偏移重映射 %d 段（底稿是上一步产物）" % len(off_map))
        res = A.act_apply_grow({
            "char": char, "groups": groups, "install": False,
            "base_r": cur_r, "base_manifest": cur_man, "base_hash": cur_hash,
            "off_map": off_map,
        })
        if res.get("ok") and args.install:
            # 装成功才写值表：UI 里的扩容从值表取参数，不记就会把别的角色丢掉
            try:
                A.record_params(char, groups)
            except Exception as e:
                print("  [警告] 值表记录失败：%s: %s" % (type(e).__name__, e))
        if not res.get("ok"):
            raise ApplyError("角色 %s 打补丁失败：%s\n%s"
                             % (char, res.get("error"), res.get("trace", "")))
        crc = sync_product_crc(res["r_path"], res["manifest_path"], res["hash_path"])
        off2seg = {off: i for i, (off, _h) in enumerate(pristine_parts)}
        patched = sorted({off2seg[b["part"]] for b in (res.get("blocks") or [])
                          if b.get("part") in off2seg})
        step = {
            "char": char, "grew": res.get("grew"), "spare": res.get("spare"),
            "hit": res.get("hit"), "components": len(groups),
            "patched_segs": patched,
            "grows": [{"seg": g["seg_index"], "off": g["seg_off"],
                       "extra": g["extra"], "new_off": g["new_off"]}
                      for g in res.get("grows", [])],
            "r": res["r_path"], "r_md5": md5file(res["r_path"]),
            "r_size": os.path.getsize(res["r_path"]),
            "manifest": res["manifest_path"],
            "manifest_md5": md5file(res["manifest_path"]),
            "hash": res["hash_path"], "hash_md5": md5file(res["hash_path"]),
            "bundle_index": crc["bundle_index"], "crc": "%08x" % crc["crc"],
            "crc_old": "%08x" % crc["old_crc"],
            "seconds": round(time.time() - t0, 1),
        }
        steps.append(step)
        print("  grew=%s  spare=%s  组件=%d  扩段=%s  改写段=%s  %.1fs"
              % (step["grew"], step["spare"], step["components"],
                 [(g["seg"], "+%d" % g["extra"]) for g in step["grows"]],
                 step["patched_segs"], step["seconds"]))
        print("  产物 .r      %s  %d B  md5 %s"
              % (os.path.basename(step["r"]), step["r_size"], step["r_md5"]))
        print("  bundle 下标  %d  CRC %s（原 %s）" % (step["bundle_index"], step["crc"],
                                                   step["crc_old"]))
        cur_r, cur_man, cur_hash = step["r"], step["manifest"], step["hash"]

    # 4) 验证最终产物（链式最后一份 = 全部补丁）
    verifications = []
    if args.skip_verify:
        print("\n== 跳过结构验证（--skip-verify）==")
    else:
        print("\n== 产物结构验证（grow_verify 的检查逻辑）==")
        prev_r = r_path
        for step in steps:
            print("\n[%s] 产物 vs 本步底稿" % step["char"])
            ok, _rep = verify_product(step["char"], prev_r,
                                      step["r"], step["manifest"], step["hash"],
                                      prev_r_path=(prev_r if prev_r != r_path else None),
                                      grown_segs=sorted({g["seg"] for g in step["grows"]}
                                                        | set(step["patched_segs"])))
            verifications.append({"char": step["char"], "ok": ok})
            if not ok:
                raise ApplyError("角色 %s 的产物结构验证失败（详见上面的 [FAIL] 行）"
                                 % step["char"])
            prev_r = step["r"]

    # 5) 汇总
    total_grew = sum(s["grew"] for s in steps)
    final = steps[-1]
    print("\n== 汇总 ==")
    for s in steps:
        print("  %-14s grew %-5s spare %-4s 组件 %-2d 产物 md5 %s"
              % (s["char"], s["grew"], s["spare"], s["components"], s["r_md5"]))
    print("  总 grew      %d 字节（上限 %d/角色）" % (total_grew, A.GROW_MAX_BYTES))
    print("  最终产物 .r  %d B  md5 %s" % (final["r_size"], final["r_md5"]))
    print("  最终 manifest %s  md5 %s"
          % (os.path.basename(final["manifest"]), final["manifest_md5"]))
    print("  最终 .hash   %s  (md5=%s)" % (os.path.basename(final["hash"]),
                                          final["hash_md5"]))
    print("  验证         %s" % ("全部通过" if verifications and
                                all(v["ok"] for v in verifications) else "未跑"))

    # 写一份汇总产物清单，方便事后查
    summary = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "game": game,
               "manifest": rec["name"], "manifest_version": rec["version"],
               "layout": {k: lay[k] for k in ("bundle_base", "bundle_count",
                                              "seg_base", "seg_count")},
               "update_backup": ub.get("backup_dir"),
               "installed": False, "steps": steps,
               "verifications": verifications}
    summary_path = os.path.join(OUT_DIR, "apply_all_last.json")
    os.makedirs(OUT_DIR, exist_ok=True)
    write(summary_path, json.dumps(summary, ensure_ascii=False, indent=1).encode("utf-8"))
    print("  清单         %s" % summary_path)

    if not args.install:
        print("\n== --dry：游戏目录一个字节都没写 ==")
        return 0

    # 6) 安装
    if game_running():
        raise ApplyError("游戏正在运行（%s）！先完全退出游戏再 --install，"
                         "否则会被判文件损坏并删包。" % PROC_NAME)
    print("\n== 安装 ==")
    ins = A.install_grown({"char": final["char"], "r": final["r"],
                           "manifest": final["manifest"], "hash": final["hash"],
                           "dest_root": game})
    if not ins.get("ok"):
        raise ApplyError("安装失败（stage=%s）：%s\n%s"
                         % (ins.get("stage"), ins.get("error"), ins.get("trace", "")))
    for it in ins.get("installed", []):
        print("  已写 %s  md5 %s" % (it["path"], it["md5"]))
    print("  备份 %s" % ins.get("backup_dir"))

    # 装完把"已安装"记进基线，避免下次运行把刚装的产物当成"游戏更新"再备份一遍
    state = _load_state()
    state.update({
        "installed_r_md5": final["r_md5"],
        "installed_manifest_md5": final["manifest_md5"],
        "manifest_name": os.path.basename(final["manifest"]),
        "installed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    _save_state(state)
    summary["installed"] = True
    summary["install"] = {"backup_dir": ins.get("backup_dir"),
                          "files": ins.get("installed")}
    write(summary_path, json.dumps(summary, ensure_ascii=False, indent=1).encode("utf-8"))
    print("== 安装完成 ==")
    return 0


def _preflight_memory(need_mb=1200):
    """开工前看提交内存：不够就直接拒绝，别把宿主/渲染器拖崩。"""
    avail = ML.avail_commit_bytes()
    if avail < 0:
        return
    if avail < need_mb * 1024 * 1024:
        raise ApplyError(
            "系统可用提交内存只有 %.0f MB（需要约 %d MB）。\n"
            "关掉一些程序（浏览器/QQ/其他大型应用）再试；"
            "这种情况下强行跑会把 DSH 渲染器一起拖崩。" % (avail / 2 ** 20, need_mb))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="游戏更新后一键重打补丁（默认只算不装）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry", action="store_true",
                   help="只算并把产物写到 physics/output/，不碰游戏目录（默认行为）")
    g.add_argument("--install", action="store_true",
                   help="真装进游戏目录（必须先完全退出游戏）")
    ap.add_argument("--patchset", default=PATCHSET, help="补丁清单（默认 physics/patchset.json）")
    ap.add_argument("--game-dir", default=GAME, help="包目录（…/.res/default_package；也可用环境变量 CLOTH_GAME）")
    ap.add_argument("--only", default="", help="只处理这些角色，逗号分隔")
    ap.add_argument("--skip-verify", action="store_true", help="跳过结构验证（不推荐）")
    a = ap.parse_args(argv)
    _preflight_memory()
    try:
        return run(a)
    except ApplyError as e:
        print("\n[FAIL] %s" % e, file=sys.stderr)
        return 1
    except Exception as e:
        print("\n[FAIL] 未预期异常：%s: %s" % (type(e).__name__, e), file=sys.stderr)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
