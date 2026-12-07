#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""蓝色星原 日服 · MagicaCloth2 布料/物理参数调节器

两种数据源:
  asset  -- Assets/Program/Avatar/MagicaCloth2/Component/*.asset (运行时真正生效的配置)
  prefab -- Assets/Program/Avatar/PV/Prefab/*.prefab 内联组件 (m_Enabled=0 的模板)

用法:
    python cloth_tune.py list --bundle asset --char 1_07
    python cloth_tune.py patch --bundle asset --char 1_07 --target XX \
        --set blendWeight=1.0 --set damping.value=0.05 --set gravity=3
    python cloth_tune.py patch --bundle asset --char 1_07 --target XX --dry-run
    python cloth_tune.py revert --bundle asset

命令只写 output/*.patched, 不碰游戏目录。
"""
import os
import sys
import copy
import shutil
import argparse
import tempfile
import hashlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "fade"))
import fade_unvoid as F  # noqa: E402

GAME_DIR = os.environ.get("CLOTH_GAME_DIR", "")   # 用 CLOTH_GAME_DIR 指到 AzurPromiliaJP_Data
BUNDLE_DIR = (os.path.join(GAME_DIR, ".res", "default_package", "BundleFiles")
              if GAME_DIR else "")
BACKUP_DIR = os.path.join(HERE, "backup")
# 产物/临时件都放数据目录与缓存目录，别写 node_modules
_DATA_HOME = os.environ.get("CLOTH_DATA_DIR") or HERE
OUT_DIR = os.path.join(_DATA_HOME, "output")

BUNDLES = {
    "asset": ("2z58n0ahffxrs7kkp9nqa.r", b"MagicaCloth2/Component"),
    "prefab": ("poue8dc9jnpldxlstaq.r", b"Assets/Program/Avatar/PV/Prefab"),
}
ROOT_KEY = {"asset": "clothSerializeData", "prefab": "serializeData"}
TYPE_NAME = {0: "MeshCloth", 1: "BoneCloth", 2: "BoneSpring", 3: "MeshSpring", 10: "MeshSpring"}

PRESETS = {
    "soft": {"animationPoseRatio": 0.35, "blendWeight": 0.9,
             "angleRestorationConstraint.velocityAttenuation": 0.4},
    "breast": {"blendWeight": 1.0, "damping.value": 0.05, "gravity": 3.0,
               "angleRestorationConstraint.stiffness.value": 0.05,
               "angleRestorationConstraint.stiffness.useCurve": 0},
    "off": {"blendWeight": 0.0},
}


def md5(b):
    return hashlib.md5(b).hexdigest()


def fit_lz4(seg, target, source):
    """统一走 fade 里的快版实现。"""
    import fade_unvoid as _F
    return _F._fit_lz4(seg, target, source)


def find_parts(d, needle):
    out = []
    for off, h in F.iter_parts(d):
        try:
            u, metas, data = F._part_bytes_and_blocks(d, h)
        except Exception:
            continue
        if needle in data:
            out.append((off, h, u, metas, data))
    return out


def open_part(data):
    import UnityPy
    UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f3"
    tmp = tempfile.mkdtemp(prefix="cloth_", dir=os.environ.get("CLOTH_TMP_DIR") or OUT_DIR)
    p = os.path.join(tmp, "part.bin")
    with open(p, "wb") as f:
        f.write(data)
    return UnityPy.load(p), tmp


def components(env, mode):
    out = []
    root_key = ROOT_KEY[mode]
    gonames = {}
    if mode == "prefab":
        for o in env.objects:
            if o.type.name == "GameObject":
                gonames[o.path_id] = o.read().m_Name
    for o in env.objects:
        if o.type.name != "MonoBehaviour":
            continue
        try:
            tt = o.read_typetree()
        except Exception:
            continue
        root = tt.get(root_key)
        if not isinstance(root, dict) or "clothType" not in root:
            continue
        if mode == "prefab":
            name = gonames.get((tt.get("m_GameObject") or {}).get("m_PathID"), "")
        else:
            name = tt.get("m_Name", "")
        out.append((o, tt, name, root))
    return out


def suffix(name):
    i = name.rfind(")_")
    if i >= 0:
        return name[i + 2:].upper()
    return name.rsplit("_", 1)[-1].upper()


def _step(node, k):
    """取下一层：字典按名字，列表按下标（路径里写纯数字即可，如 m_Curve.1.value）。"""
    if isinstance(node, dict):
        return node[k]
    if isinstance(node, list):
        return node[int(k)]
    raise KeyError(k)


def get_path(tree, path):
    node = tree
    for k in path.split("."):
        try:
            node = _step(node, k)
        except (KeyError, IndexError, ValueError, TypeError):
            return None, False
    return node, True


def set_path(tree, path, val):
    keys = path.split(".")
    node = tree
    for k in keys[:-1]:
        node = _step(node, k)
    last = keys[-1]
    old = _step(node, last)
    slot = node[int(last)] if isinstance(node, list) else node
    key = int(last) if isinstance(node, list) else last
    if isinstance(old, bool):
        slot[key] = bool(val)
    elif isinstance(old, int):
        slot[key] = int(round(val))
    else:
        slot[key] = float(val)
    return old


def select(name, args, mode):
    if mode == "asset":
        if args.char and ("ast_%s_" % args.char) not in name:
            return False
    if args.contains and args.contains not in name:
        return False
    if args.target and args.target.lower() != "all":
        if suffix(name) not in {t.strip().upper() for t in args.target.split(",")}:
            return False
    return True


def cmd_list(args):
    fn, needle = BUNDLES[args.bundle]
    d = bytearray(open(os.path.join(BUNDLE_DIR, fn), "rb").read())
    parts = find_parts(d, needle)
    if not parts:
        sys.exit("没有匹配的子包")
    total = 0
    print("%-52s %-11s %5s %6s %6s %7s %8s" % ("名称", "类型", "pose", "blend", "damp", "gravity", "spring"))
    for off, h, u, metas, data in parts:
        env, tmp = open_part(data)
        comps = components(env, args.bundle)
        shutil.rmtree(tmp, ignore_errors=True)
        for o, tt, name, root in comps:
            if not select(name, args, args.bundle):
                continue
            total += 1
            damp = root.get("damping", {})
            damp = damp.get("value") if isinstance(damp, dict) else damp
            sp = (root.get("springConstraint") or {}).get("springPower")
            print("%-52s %-11s %5.2f %6.2f %6.2f %7.1f %8.3f" % (
                name[:52], TYPE_NAME.get(root.get("clothType"), str(root.get("clothType"))),
                root.get("animationPoseRatio", 0), root.get("blendWeight", 0),
                damp or 0, root.get("gravity", 0), sp or 0))
    print("\n合计 %d 个组件" % total)


def cmd_patch(args):
    fn, needle = BUNDLES[args.bundle]
    src = os.path.join(BUNDLE_DIR, fn)
    d = bytearray(open(src, "rb").read())
    parts = find_parts(d, needle)
    if not parts:
        sys.exit("没有匹配的子包")

    changes = {}
    if args.preset:
        if args.preset not in PRESETS:
            sys.exit("预设不存在: " + args.preset)
        changes.update(PRESETS[args.preset])
    for kv in args.set or []:
        if "=" not in kv:
            sys.exit("--set 要写成 key=value: " + kv)
        k, v = kv.split("=", 1)
        changes[k.strip()] = float(v)
    if not changes:
        sys.exit("没有指定改动")

    done = 0
    patched_parts = []
    for off, h, u, metas, data in parts:
        env, tmp = open_part(data)
        comps = components(env, args.bundle)
        nd = bytearray(data)
        hit_here = 0
        for o, tt, name, root in comps:
            if not select(name, args, args.bundle):
                continue
            tree = copy.deepcopy(tt)
            troot = tree[ROOT_KEY[args.bundle]]
            applied, missing = {}, []
            for path, val in changes.items():
                old, ok = get_path(troot, path)
                if not ok:
                    missing.append(path)
                    continue
                set_path(troot, path, val)
                applied[path] = (old, val)
            if not applied:
                if done == 0 and hit_here == 0:
                    print("  ! 全部字段不存在: %s" % ", ".join(missing))
                continue
            raw_old = o.get_raw_data()
            raw_new = o.save_typetree(tree)
            if len(raw_old) != len(raw_new):
                print("  [跳过] %s 长度变化" % name)
                continue
            pos = nd.find(raw_old)
            if pos < 0 or bytes(nd).count(raw_old) != 1:
                print("  [跳过] %s 无法唯一定位" % name)
                continue
            for i in range(len(raw_old)):
                if raw_old[i] != raw_new[i]:
                    nd[pos + i] = raw_new[i]
            done += 1
            hit_here += 1
            if args.verbose:
                print("  [改] %-50s %s" % (name[:50], ", ".join(
                    "%s %g→%g" % (k, a, b) for k, (a, b) in applied.items())))
            if missing and args.verbose:
                print("       ! 缺字段: %s" % ", ".join(missing))
        shutil.rmtree(tmp, ignore_errors=True)
        if hit_here:
            patched_parts.append((off, h, metas, data, nd))

    if not done:
        sys.exit("没有匹配到组件")

    # 校验
    bad = 0
    for off, h, metas, data, nd in patched_parts:
        env2, tmp2 = open_part(bytes(nd))
        for o, tt, name, root in components(env2, args.bundle):
            if not select(name, args, args.bundle):
                continue
            for path, want in changes.items():
                got, ok = get_path(root, path)
                if ok and abs(float(got) - float(want)) > 1e-6:
                    print("  [校验失败] %s %s=%s 期望 %s" % (name, path, got, want))
                    bad += 1
        shutil.rmtree(tmp2, ignore_errors=True)
    if bad:
        sys.exit("校验失败, 不写文件")

    if args.dry_run:
        print("\n[dry-run] 命中 %d 个组件, 未写文件" % done)
        return

    # 重压缩
    import lz4.block as _lb
    total_blocks = 0
    for off, h, metas, data, nd in patched_parts:
        enc = F.Encryptor(d, h["hdr_end"])
        cur = 0
        items = []
        for (i, us, cs, fl, bp) in metas:
            seg = bytes(nd[cur:cur + us])
            orig = bytes(data[cur:cur + us])
            cur += us
            if seg == orig:
                continue
            if not ((fl & 0x100) and (fl & 0x3F) in (2, 3)):
                sys.exit("块 %d 未压缩, 无法等长改写" % i)
            c = fit_lz4(seg, cs, orig)
            if c is None:
                natural = len(_lb.compress(seg, store_size=False, mode="high_compression", compression=12))
                sys.exit("块 %d 等长压缩失败: 上限 %d, 最好 %d (差 %+d)" % (i, cs, natural, natural - cs))
            items.append((i, cs, bp, c))
        for i, cs, bp, c in items:
            d[bp:bp + cs] = enc.enc(c, i)
        total_blocks += len(items)

    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    bak = os.path.join(BACKUP_DIR, fn + ".orig")
    if not os.path.exists(bak):
        shutil.copy2(src, bak)
        print("已备份原版 -> %s" % bak)
    out = os.path.join(OUT_DIR, fn + ".patched")
    with open(out, "wb") as f:
        f.write(d)
    print("完成: %d 个组件, %d 个数据块, 等长=%s" % (done, total_blocks, len(d) == len(open(src, "rb").read())))
    print("MD5 %s" % md5(bytes(d)))
    print("安装: 把 %s 覆盖到 %s" % (fn + ".patched", BUNDLE_DIR))


def cmd_revert(args):
    fn, _ = BUNDLES[args.bundle]
    src = os.path.join(BUNDLE_DIR, fn)
    bak = os.path.join(BACKUP_DIR, fn + ".orig")
    if not os.path.exists(bak):
        sys.exit("没有备份")
    shutil.copy2(bak, src)
    print("已还原: %s  MD5 %s" % (src, md5(open(src, "rb").read())))


def main():
    ap = argparse.ArgumentParser(description="MagicaCloth2 参数调节器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--bundle", default="asset", choices=list(BUNDLES))
        p.add_argument("--char", help="角色号, 如 1_07")
        p.add_argument("--target", help="组件后缀: WB,DZ,ED,XX,QZ 或 all")
        p.add_argument("--contains", help="名称必须包含的子串")

    p = sub.add_parser("list")
    common(p)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("patch")
    common(p)
    p.add_argument("--set", action="append", help="key=value, 可多次")
    p.add_argument("--preset", help="预设: " + "/".join(PRESETS))
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=cmd_patch)

    p = sub.add_parser("revert")
    p.add_argument("--bundle", default="asset", choices=list(BUNDLES))
    p.set_defaults(func=cmd_revert)

    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
