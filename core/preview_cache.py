#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""preview_cache.py — 从游戏包体里重建"预览用骨架 + 布料粒子"并缓存成 JSON。

设计目标
--------
* **不依赖 GLB**：骨架直接从角色预制体的 Transform 层级算世界坐标；
  实测 Hips=1.052、LeftFoot=0.155、LeftInnerBreast=(0.046,1.331,0.056)，
  与网格的逆绑定矩阵结果逐位吻合。
* **不依赖外部索引文件**：骨头名字的 hash 由 `crc32(name)` 现算，
  和包里 `rootTranHashList` 的取值对得上，不再需要 `_name_hash_map.json`。
* **可失效**：缓存里记源包的 sha1 + 提取器版本，包换了或算法改了会自动重建。

缓存结构（cache/preview/<角色>.json）
    {
      "char": "1_05_112002",
      "extractor": 1,
      "builtAt": "...",
      "source": {"<bundle>": "<sha1>"},
      "bones": [{"name": "Hips", "hash": 123, "pos": [x,y,z], "parent": 0}],
      "pieces": [{"name": "...", "suffix": "XX", "region": "胸内层",
                  "clothType": 0, "particles": [[x,y,z]...],
                  "anchors": [3, 3, 7...], "offsets": [[dx,dy,dz]...],
                  "params": {...}, "factory": {...}}]
    }

`offsets[i]` 是粒子相对锚点骨头的静止偏移，预览里算运动时要用它。

用法
----
    python preview_cache.py --char 1_05_112002            # 有缓存就直接打
    python preview_cache.py --char 1_05_112002 --refresh  # 强制重建
    python preview_cache.py --char 1_05_112002 --json     # 打到 stdout
"""

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import cloth_api as A                                        # noqa: E402
import UnityPy                                               # noqa: E402

UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f3"

EXTRACTOR = 8

REGION_WORDS = [
    ("InnerBreast", "胸内层"), ("OuterBreast", "胸外层"), ("Breast", "胸"),
    ("Ear", "耳朵"), ("Skirt", "裙"), ("Cloak", "披风"), ("Collar", "领口"),
    ("Ribbon", "丝带"), ("Sleeve", "袖"), ("Cuff", "袖口"),
    ("HairFront", "刘海"), ("HairBack", "后发"), ("Hair", "头发"),
    ("Waist", "腰部"), ("Hem", "下摆"), ("Belt", "腰带"), ("Tail", "尾巴"),
    ("Hat", "帽子"), ("Coat", "外套"), ("Strap", "背带"), ("Bell", "铃铛"),
]


def s32(x):
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x >= 0x80000000 else x


def name_hash(name):
    return s32(zlib.crc32(name.encode("utf-8")))


# python 的 zlib.crc32 和 Unity 的 hash 在负号处理上一致，直接复用

def cache_dir():
    return A.CFG.cache_dir("preview")


def cache_path(char):
    return os.path.join(cache_dir(), char + ".json")


# ---------------------------------------------------------------- 预制体骨架

def _mat4(q, pos, scale):
    """Unity 的局部 TRS → 4x4 行主序矩阵（用 list，避免 numpy 依赖）。"""
    x, y, z, w = q
    xx, yy, zz = x * x, y * y, z * z
    xy, xz, yz = x * y, x * z, y * z
    wx, wy, wz = w * x, w * y, w * z
    r = ((1 - 2 * (yy + zz), 2 * (xy - wz), 2 * (xz + wy)),
         (2 * (xy + wz), 1 - 2 * (xx + zz), 2 * (yz - wx)),
         (2 * (xz - wy), 2 * (yz + wx), 1 - 2 * (xx + yy)))
    sx, sy, sz = scale
    return [[r[0][0] * sx, r[0][1] * sy, r[0][2] * sz, pos[0]],
            [r[1][0] * sx, r[1][1] * sy, r[1][2] * sz, pos[1]],
            [r[2][0] * sx, r[2][1] * sy, r[2][2] * sz, pos[2]],
            [0.0, 0.0, 0.0, 1.0]]


def _mul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def _prefab_part(char):
    """挑出骨骼最全的「角色主预制体」子包。

    一个角色有多份布料副本（角色主预制体 + 技能过场），技能过场的骨架有时更全，
    但骨骼命名/层级和主预制体不一定一致，所以优先主预制体（kind != cutin），
    只有主预制体读不出来时才退到过场那份。
    """
    ch = A.load_chars().get(char)
    if not ch:
        raise RuntimeError("characters.json 里没有角色 %s" % char)
    targets = [t for t in (ch.get("targets") or []) if t.get("comps")]
    targets.sort(key=lambda t: 0 if (t.get("kind") or "prefab") != "cutin" else 1)
    best = None
    for t in targets:
        tmp = tempfile.mkdtemp(prefix="preview_", dir=A._TMP_ROOT)
        try:
            try:
                _h, _metas, data = A.part_of(t["bundle"], t["offset"])
            except Exception:
                continue
            path = os.path.join(tmp, "part.bin")
            with open(path, "wb") as f:
                f.write(data)
            env = UnityPy.load(path)
            ntrans = sum(1 for o in env.objects if o.type.name == "Transform")
            if ntrans and (best is None or ntrans > best[0]):
                best = (ntrans, t["bundle"], t["offset"], env)
            if best is not None and (t.get("kind") or "prefab") != "cutin":
                break                    # 主预制体能读出来就不用再比
        finally:
            if best is None or best[3] is not env:
                import shutil as _sh
                _sh.rmtree(tmp, ignore_errors=True)
    if best is None:
        raise RuntimeError(
            "角色 %s 在 characters.json 里没有解析出资源包（targets 为空），"
            "旧工具也没给它定位，所以预览读不到骨头。换一个能读到组件的角色试试。" % char)
    return best[1], best[2], best[3]


def load_bones(char):
    """返回 (bones, raw_env) —— bones 是 [{name, hash, pos, parent}]。"""
    bundle, _off, env = _prefab_part(char)
    gameobject = {}
    trans = {}
    for o in env.objects:
        if o.type.name == "GameObject":
            gameobject[o.path_id] = o.read_typetree().get("m_Name") or ""
        elif o.type.name == "Transform":
            trans[o.path_id] = o.read_typetree()
    if not trans:
        raise RuntimeError("预制体里没有 Transform")

    world = {}

    def walk(pid):
        if pid in world:
            return world[pid]
        tt = trans[pid]
        q = tt.get("m_LocalRotation") or {"x": 0, "y": 0, "z": 0, "w": 1}
        p = tt.get("m_LocalPosition") or {"x": 0, "y": 0, "z": 0}
        s = tt.get("m_LocalScale") or {"x": 1, "y": 1, "z": 1}
        local = _mat4((q["x"], q["y"], q["z"], q["w"]),
                      (p["x"], p["y"], p["z"]),
                      (s["x"], s["y"], s["z"]))
        father = (tt.get("m_Father") or {}).get("m_PathID") or 0
        m = _mul(walk(father), local) if father and father in trans else local
        world[pid] = m
        return m

    for pid in trans:
        walk(pid)

    order = sorted(trans)
    index = {pid: i for i, pid in enumerate(order)}
    bones = []
    for pid in order:
        tt = trans[pid]
        name = gameobject.get((tt.get("m_GameObject") or {}).get("m_PathID"), "")
        father = (tt.get("m_Father") or {}).get("m_PathID") or 0
        m = world[pid]
        bones.append({
            "name": name,
            "hash": name_hash(name) if name else 0,
            "pos": [round(m[0][3], 5), round(m[1][3], 5), round(m[2][3], 5)],
            "parent": index.get(father) if father in index else None,
        })
    return bones, bundle


# ---------------------------------------------------------------- 布料

def _selection(tree):
    """取这块布的粒子数据。

    两种布局都存在（实测同一个包里就有）：
      - 老/资产模式：顶层 selectionData
      - 预制体模式：serializeData2.selectionData（顶层 selectionData 是空的）
    过场（cutin）副本常常两边都空 —— 数据在 prebuild 资产里，包里没烘进去。
    """
    sd = tree.get("selectionData")
    if isinstance(sd, dict) and sd.get("positions"):
        return sd
    s2 = tree.get("serializeData2")
    if isinstance(s2, dict):
        sd = s2.get("selectionData")
        if isinstance(sd, dict) and sd.get("positions"):
            return sd
    return {}


def cloth_pieces(char):
    """把每个布料组件的粒子 + 锚点骨 + 参数读出来。"""
    out = []
    for c in A.components_of(char):
        suffix = c["name"].rsplit("_", 1)[-1]
        cp = c["copies"][0]
        tt = None
        sd = {}
        # 同一个组件可能有多个副本（过场 / 预制体），挨个试，取第一个真有粒子的
        for cand in (c.get("copies") or [cp]):
            for _o, tree, name, _r, _m in A.env_of(cand["bundle"], cand["off"]):
                if name != cand["name"]:
                    continue
                got = _selection(tree)
                if got.get("positions"):
                    tt, sd, cp = tree, got, cand
                    break
            if tt:
                break
        if not tt:
            continue
        pos = sd.get("positions") or []
        if not pos:
            continue
        attrs = [a.get("Value") for a in (sd.get("attributes") or [])]
        out.append({
            "name": c["name"],
            "suffix": suffix,
            "clothType": tt.get("clothType"),
            # magicClothType: 0/1 常规布, 3 = 骨骼弹簧（只有两根骨，末端摆动）
            "magic": tt.get("magicClothType"),
            "particles": [[p["x"], p["y"], p["z"]] for p in pos],
            # Value==1 是"钉在骨头上的点"，2 是自由点。真实布料里通常是各占一半，
            # 之前把每个点都钉到最近的骨头上，所以整块布只会跟着身体平移，看着像刚体。
            "pinned": [a == 1 for a in attrs],
            "maxConn": sd.get("maxConnectionDistance") or 0.05,
            "roots": [s32(int(h)) for h in (tt.get("rootTranHashList") or [])],
            "params": c.get("params") or {},
            "factory": c.get("defaults") or {},
        })
    return out


def _dist(a, b):
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def build_links(particles, max_conn):
    """按节点间距连约束：<=maxConn 的相连（距离约束），
    再给"共用一个邻居"的点对加弯曲约束（相当于隔一个点的连接）。"""
    n = len(particles)
    reach = max_conn * 1.2 + 1e-6
    edges = []
    adj = [set() for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            d = _dist(particles[i], particles[j])
            if d <= reach:
                edges.append([i, j, round(d, 5)])
                adj[i].add(j)
                adj[j].add(i)
    # 落单的点连到最近的点上，免得它只受重力直接掉下去
    for i in range(n):
        if adj[i]:
            continue
        best, bj = 1e18, -1
        for j in range(n):
            if j == i:
                continue
            d = _dist(particles[i], particles[j])
            if d < best:
                best, bj = d, j
        if bj >= 0:
            # 第 4 位 = 这是"兜底连线"，不是真实拓扑；画布上不画它，
            # 否则像胸口只有两个点的系带会被连成一条横线
            edges.append([i, bj, round(best, 5), 1])
            adj[i].add(bj)
            adj[bj].add(i)
    seen = {(e[0], e[1]) for e in edges}
    bends = []
    for i in range(n):
        for j in adj[i]:
            if j <= i:
                continue
            for k in adj[j]:
                if k == i:
                    continue
                key = (min(i, k), max(i, k))
                if key in seen or key in {(b[0], b[1]) for b in bends}:
                    continue
                d = _dist(particles[i], particles[k])
                if d <= reach * 2:
                    bends.append([key[0], key[1], round(d, 5)])
    return edges, bends


def _nearest(particles, bones, candidates=None):
    """每个粒子挂到最近的骨头上；candidates 是骨头下标的候选集合。"""
    idxs = candidates if candidates else range(len(bones))
    idxs = list(idxs)
    anchors, offsets = [], []
    for p in particles:
        best, bi = 1e18, idxs[0] if idxs else 0
        for i in idxs:
            q = bones[i]["pos"]
            d = (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 + (p[2] - q[2]) ** 2
            if d < best:
                best, bi = d, i
        q = bones[bi]["pos"]
        anchors.append(bi)
        offsets.append([p[0] - q[0], p[1] - q[1], p[2] - q[2]])
    return anchors, offsets


def region_of(piece, bones):
    text = " ".join(bones[h]["name"] for h in (piece["_root_idx"] or []) if h is not None)
    for word, label in REGION_WORDS:
        if word in text:
            return label
    ys = [p[1] for p in piece["particles"]]
    if not ys:
        return ""
    lo, hi = min(ys), max(ys)
    if lo > 1.45:
        return "头部"
    if hi > 1.15 and lo < 1.45:
        return "胸/肩"
    if hi > 1.25:
        return "上身"
    if lo < 0.6:
        return "腿/裙"
    return "腰/下身"


def _stale(data):
    """缓存里的源包 sha1 和现在的包对不上，就当没有缓存（游戏更新过要用新的）。"""
    source = data.get("source") or {}
    if not source:
        return False
    for name, want in source.items():
        try:
            got = hashlib.sha1(A.base(name)).hexdigest()
        except Exception:
            return True
        if got != want:
            return True
    return False


def build(char, refresh=False):
    path = cache_path(char)
    if os.path.exists(path) and not refresh:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("extractor") == EXTRACTOR and not _stale(data):
                return data
        except Exception:
            pass

    bones, bundle = load_bones(char)
    hash_index = {}
    for i, b in enumerate(bones):
        if b["hash"]:
            hash_index.setdefault(b["hash"], i)

    pieces = cloth_pieces(char)
    if not pieces:
        # 只有过场副本时，多半是索引里缺了资产包（热更后 2z58 这种情况）。
        # 先补扫候选包再试一次，实在没有才报错——比让用户自己去点"完整重扫"快得多。
        try:
            if A.ensure_candidates_indexed(force=True):
                pieces = cloth_pieces(char)
        except Exception:
            pass
    if not pieces:
        if A.components_of(char):
            raise RuntimeError(
                "角色 %s 的布料组件还没烘好粒子数据（索引里只有过场副本）。"
                "在「设置 → 索引 → 完整重扫」跑一遍再来。" % char)
        raise RuntimeError("角色 %s 没有布料组件" % char)

    source = {}
    try:
        h, _metas, _data = A.part_of(bundle, 0)
        src = A.base(bundle)
        source[bundle] = hashlib.sha1(src).hexdigest()
    except Exception:
        pass

    # 骨骼深度：根骨 = 0。骨骼类布料（BoneCloth/BoneSpring）"哪一点能动"取决于
    # 骨头在层级里的位置，不是粒子属性。
    depth = [0] * len(bones)
    for i in range(len(bones)):
        d, j, seen = 0, bones[i].get("parent"), 0
        while isinstance(j, int) and 0 <= j < len(bones) and j != i and seen < 64:
            d += 1
            j = bones[j].get("parent")
            seen += 1
        depth[i] = d

    for p in pieces:
        pinned = p["pinned"]
        root_idx = [hash_index[h] for h in p["roots"] if h in hash_index]
        p["_root_idx"] = root_idx
        # 固定点按顺序对应 rootTranHashList；对不上的退回"最近的根骨头"
        n = len(p["particles"])
        # 每个粒子都挂到最近的骨头上（自由点也要：惯性/碰撞要用骨头位置）
        anchors, offsets = _nearest(p["particles"], bones, None)
        offsets = [[round(o[0], 5), round(o[1], 5), round(o[2], 5)] for o in offsets]
        used = set(anchors) | set(root_idx)
        roots_in_piece = [b for b in used if bones[b].get("parent") not in used]
        if not roots_in_piece and used:
            roots_in_piece = [min(used, key=lambda b: depth[b])]
        # 按布料类型决定"哪些点固定"：
        #   MeshCloth(1)：粒子属性 1=固定 2=自由（可靠）
        #   BoneCloth(0)/BoneSpring(10)：属性里全是 1，那只是"挂在骨头上"的锚点语义，
        #     真正能动的是骨头 —— 只钉这块布层级最浅的根骨，其余摆动。
        #     以前前端 isSpring2 只放开最后一个点，导致 2 点胸和 4 点胸表现不一致。
        is_bone_cloth = bool(p.get("clothType") in (0, 10) or p.get("magic") == 3)
        if is_bone_cloth:
            pinned = [b in roots_in_piece for b in anchors]
            rule = "bone-root"
        else:
            pinned = list(p["pinned"])
            rule = "attribute"
        if n > 1 and all(pinned):
            if rule == "attribute":
                # MeshCloth 属性说"整块固定"就尊重它（实测 8 点袖就是全 1）：
                # 以前这里强行放开只剩 1 个固定点，结果那块布整片飘出去，
                # 用户看到的是"全部点在乱摆"。保持静止，并在规则名里标出来。
                rule = "attribute-allfixed"
            else:
                # 骨骼类整块都挂在根骨上（同级兄弟骨）→ 只钉一个，其余摆动
                pinned = [False] * n
                pinned[0] = True
                rule = "bone-root-fallback"
        # BoneSpring（胸部）的粒子本身就是胸骨：左右两侧各是一根骨头，没有"自由布点"。
        # 以前按骨骼层级只钉一根、把另一根当自由点，它会顺着重力和惯性往下沉，
        # 于是渲染出来就是"一个点在动、另一个点像钉子"（用户实测 1_07_101010）。
        is_spring = p.get("clothType") in (0, 10) and (p.get("magic") == 3 or p.get("clothType") == 10)
        if is_spring:
            pinned = [True] * n
            rule = "bone-spring"
        p["pinned"] = pinned
        p["pinRule"] = rule
        # 骨骼类布料的"固定点"只是挂在骨头上，不是焊死：给它一点滞后跟随，
        # 否则 2 点胸部会表现为"只有一个点在动、另一个像钉子"（用户实测）。
        p["softPin"] = [bool(pinned[i] and (rule.startswith("bone-root") or rule == "bone-spring"))
                        for i in range(n)]
        p["invMass"] = [0.0 if x else 1.0 for x in pinned]
        p["boneDepth"] = [depth[b] for b in anchors]
        edges, bends = build_links(p["particles"], p["maxConn"])
        p["anchors"] = anchors
        p["offsets"] = offsets
        p["links"] = edges
        p["bends"] = bends
        p["region"] = region_of(p, bones)
        del p["roots"]
        del p["_root_idx"]

    data = {
        "char": char,
        "extractor": EXTRACTOR,
        "builtAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": source,
        "bones": bones,
        "pieces": pieces,
    }
    os.makedirs(cache_dir(), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    return data


def summary(data):
    n = sum(len(p["particles"]) for p in data["pieces"])
    return "%s: %d 块布料 / %d 粒子 / %d 骨头" % (
        data["char"], len(data["pieces"]), n, len(data["bones"]))


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成布料预览缓存")
    ap.add_argument("--char", required=True)
    ap.add_argument("--refresh", action="store_true", help="忽略已有缓存")
    ap.add_argument("--json", action="store_true", help="把缓存打到 stdout")
    a = ap.parse_args(argv)
    data = build(a.char, refresh=a.refresh)
    if a.json:
        json.dump(data, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(summary(data) + "\n")
        sys.stdout.write("缓存：%s\n" % cache_path(a.char))
    return 0


if __name__ == "__main__":
    sys.exit(main())
