#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""setup_index.py —— 首次使用时，从游戏包体生成两份索引。

产出（都落在 PHYSICS_DIR 下）：
  prefabs_index.json  枚举候选包里内联的布料组件（预制体 → 组件清单）
  characters.json     角色 = 体系_模型号，带上这个角色的布料/头发编号与资源位置

为什么需要它们：面板的角色列表来自 characters.json，骨骼/预览数据来自
prefabs_index.json。仓库不带这两个文件（它们是从包体扫出来的），所以第一次
使用要跑一遍。候选包不用重新猜：`cloth_api.load_index()` 扫包时已经标了 kinds。

角色号来源（都在包体里）：
  1. 段内容器路径 pre_<体系>_<模型>.prefab —— 角色主预制体
  2. 段内 GameObject 名 <体系>_<模型> —— 技能过场/时间线预制体（容器名不带角色号）
只收「至少有一个启用组件」的段：剧情/角色详情里那套布料的 m_Enabled 是 0，
改了也不会动，把它们算进来只会让列表变脏。

用法：
  python tools/setup_index.py                 # 全量
  python tools/setup_index.py --limit 5       # 只处理前 5 个候选包（试跑）
  python tools/setup_index.py --progress p.json  # 额外把进度写进文件（给面板读）

进度按行输出：`PROGRESS {json}`，最后一行为 `DONE {json}`。
"""
import json
import os
import re
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "core"))

import cloth_api as CA                        # noqa: E402  (加载配置 + 解包工具链)

F = CA.F
ct = CA.ct
PHYS = CA.PHYS

PAT = re.compile(r"(pre_(\d+_\d+)_(\d+(?:_[a-z]\d)?))\.prefab")
MESH = re.compile(r"fbx_\d+_(cloth|hair)_(\d+)_")
GO_NAME = re.compile(r"fbx_(\d+)_(cloth|hair)_(\d+)_lod0\)_(\w+)")
# 段内 GameObject 直接就是角色名（技能过场/时间线预制体里常见），用它认角色
CHAR_GO = re.compile(r"^(?:pre_)?(\d+_\d+)_(\d+(?:_[a-z]\d)?)$")
# 布料件前缀 fbx_02_cloth_001 → 美术系统号 02，用来给段内角色名做过滤
PIECE_SYS = re.compile(r"fbx_(\d+)_(?:cloth|hair)_")
# 产物一律写数据目录（core/cloth_api.py 的 DATA）；装成 npm 包时 PHYS 在 node_modules 里，
# 扫描结果写那儿的话面板永远读不到（读者找的是 DATA）。开发版 DATA 就是 physics/，路径不变。
_DATA = CA.DATA
PREFABS = os.path.join(_DATA, "prefabs_index.json")
PREFABS_SIGS = os.path.join(_DATA, "prefabs_sigs.json")
CHARS = os.path.join(_DATA, "characters.json")


def emit(kind, **kw):
    sys.stdout.write("%s %s\n" % (kind, json.dumps(kw, ensure_ascii=False)))
    sys.stdout.flush()


class Progress:
    def __init__(self, path=None):
        self.path = path

    def __call__(self, stage, done, total, extra=None):
        payload = {"stage": stage, "done": done, "total": total,
                   "t": time.time(), "extra": extra or {}}
        emit("PROGRESS", **payload)
        if self.path:
            try:
                with open(self.path, "w", encoding="utf-8") as f:
                    json.dump(payload, f)
            except OSError:
                pass


def bundle_path(name):
    for root in CA.ROOTS:
        p = os.path.join(root, name)
        if os.path.exists(p):
            return p
    return None


def enumerate_bundle(name):
    """枚举一个包里所有包含 MagicaCloth 的 UnityFS 段。"""
    path = bundle_path(name)
    if not path:
        return []
    with open(path, "rb") as f:
        d = bytearray(f.read())
    out = []
    for off, h in F.iter_parts(d):
        try:
            _u, _metas, data = F._part_bytes_and_blocks(d, h)
        except Exception:
            continue
        if b"MagicaCloth" not in data:
            continue
        env, tmp = ct.open_part(data)
        conts = []
        for o in env.objects:
            if o.type.name == "AssetBundle":
                try:
                    conts += [c[0] for c in o.read().m_Container]
                except Exception:
                    pass
        gonames = {o.path_id: o.read().m_Name
                   for o in env.objects if o.type.name == "GameObject"}
        comps = []
        for o in env.objects:
            if o.type.name != "MonoBehaviour":
                continue
            try:
                tt = o.read_typetree()
            except Exception:
                continue
            root = tt.get("serializeData") or tt.get("clothSerializeData")
            if not isinstance(root, dict) or "clothType" not in root:
                continue
            gid = (tt.get("m_GameObject") or {}).get("m_PathID")
            go = gonames.get(gid, "")
            m = GO_NAME.search(go)
            comps.append({
                "go": go,
                "suffix": m.group(4) if m else "",
                "num": int(m.group(3)) if m else -1,
                "type": root.get("clothType"),
                "enabled": 1 if tt.get("m_Enabled") == 1 else 0,
            })
        ct.shutil.rmtree(tmp, ignore_errors=True)
        if not comps:
            continue
        names = [c.split("/")[-1] for c in conts]
        chars = sorted({m.group(1) for c in conts
                        for m in [re.search(r"pre_(\d+_\d+)_", c)] if m})
        # 段内 GO 名里的角色（技能过场、时间线预制体的容器名不带角色号）
        syses = {m.group(1) for c in comps for m in [PIECE_SYS.search(c["go"])] if m}
        gochars = sorted({(m.group(1), m.group(2))
                          for o in env.objects if o.type.name == "GameObject"
                          for m in [CHAR_GO.match(o.read().m_Name)] if m
                          and m.group(1).split("_")[-1] in syses})
        out.append({"bundle": name, "offset": off, "assets": names,
                    "chars": chars, "gochars": gochars,
                    "enabled": sum(1 for c in comps if c["enabled"]),
                    "comps": comps})
    return out


def build_prefabs(progress, limit=0):
    """枚举候选包里的布料段。包没变（大小 + mtime 对得上）就直接复用上次结果。

    枚举一个包要解压它的每一段（~4 秒/包，113 个包约 7 分钟），但布料数据只在包体
    变化时才变。所以把每个候选包的指纹单独记在 prefabs_sigs.json（含没枚举出段的包），
    热跑只重解变过的包。
    """
    # 候选包用结构预筛（只读包头）挑出来再扫，别让 load_index 的 15 秒预算把
    # 字母靠后的包全饿死——实测那样只有 16 个角色、且抓到的是过场副本。
    index = CA.load_index()
    cands = CA.candidate_bundles()
    if cands:
        progress("scan", 0, len(cands), {"candidates": len(cands)})
        index = CA.scan_candidates(cands, lambda d, t: progress("scan", d, t, {}))
    hits = sorted(n for n, v in index.items() if (v.get("kinds") or []))
    if limit:
        hits = hits[:limit]
    old, sigs_old = {}, {}
    if not limit:
        try:
            with open(PREFABS, "r", encoding="utf-8") as f:
                for r in json.load(f).values():
                    old.setdefault(r["bundle"], []).append(r)
        except Exception:
            old = {}
        try:
            with open(PREFABS_SIGS, "r", encoding="utf-8") as f:
                sigs_old = {k: list(v) for k, v in json.load(f).items()}
        except Exception:
            sigs_old = {}
    out = {}
    sigs_new = {}
    reused = 0
    need = []                                      # 指纹变了、真的要重解的包
    for name in hits:
        sig = list(CA._file_sig(name))
        if sig == [0, 0]:                          # 包已被热更删掉：不留旧段
            continue
        sigs_new[name] = sig
        if sigs_old.get(name) == sig:
            for r in old.get(name, []):
                key = (r["assets"][0] if r["assets"] else "") + "|%d" % r["offset"]
                out[key] = r
            reused += 1
        else:
            need.append(name)
    if reused:
        progress("prefabs", reused, len(hits), {"prefabs": len(out), "reused": reused})
    if need:
        # 枚举要整包解压，比扫描还慢，单进程跑 300 个包要十几分钟；按扫描同一套
        # 分片+子进程并行，进度也用"数结果行数"来喂。
        rows_by_bundle = _enumerate_parallel(need, lambda d, t:
                                             progress("prefabs", reused + d, len(hits),
                                                      {"prefabs": len(out), "reused": reused}))
        for name in need:
            for r in rows_by_bundle.get(name, []):
                key = (r["assets"][0] if r["assets"] else "") + "|%d" % r["offset"]
                out[key] = r
    if not limit:
        with open(PREFABS, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        with open(PREFABS_SIGS, "w", encoding="utf-8") as f:
            json.dump(sigs_new, f, ensure_ascii=False, indent=0)
    return out


def _enumerate_parallel(names, progress=None, workers=0):
    """并行枚举若干包，返回 {包名: [段行...]}。

    走和扫描一样的路子：分片文件 + 子进程 + 数行数报进度（本机 multiprocessing
    的 spawn 句柄有问题，只能用子进程）。
    """
    import subprocess
    import tempfile
    names = list(names)
    total = len(names)
    if not total:
        return {}
    workers = CA.auto_scan_workers(workers)
    workers = max(1, min(workers, total))
    chunk = max(1, (total + workers - 1) // workers)
    shards = [names[i:i + chunk] for i in range(0, total, chunk)]
    root = os.environ.get("CLOTH_TMP_DIR") or tempfile.gettempdir()
    try:
        os.makedirs(root, exist_ok=True)
    except Exception:
        pass
    tmp = tempfile.mkdtemp(prefix="cloth_enum_", dir=root)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "enum_shard.py")
    procs, outs = [], []
    env = dict(os.environ)
    env["CLOTH_TMP_DIR"] = root
    for i, part in enumerate(shards):
        nf = os.path.join(tmp, "names_%02d.json" % i)
        of = os.path.join(tmp, "out_%02d.jsonl" % i)
        with open(nf, "w", encoding="utf-8") as f:
            json.dump(part, f)
        outs.append((of, part))
        procs.append(subprocess.Popen([sys.executable, script, nf, of],
                                      cwd=os.path.dirname(os.path.dirname(script)),
                                      env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL))

    def _lines(path):
        try:
            with open(path, "rb") as f:
                return f.read().count(b"\n")
        except Exception:
            return 0

    last = -1
    # 每个分片单独盯：某个包在 UnityPy 里卡死（实测整段扫描停在 prefabs 69/72，
    # 分片进程活着、CPU 不动，父进程 forever 等它），就杀掉这个分片并跳过，
    # 其余分片照常出结果——不能为了一两个包让整次初始化卡到天亮。
    seen = [0] * len(outs)
    idle_since = [time.time()] * len(outs)
    killed = []
    while True:
        live = sum(_lines(of) for of, _p in outs)
        if live != last:
            last = live
            if progress:
                progress(min(total, live), total)
        now = time.time()
        for i, (of, part) in enumerate(outs):
            n = _lines(of)
            if n != seen[i]:
                seen[i] = n
                idle_since[i] = now
            elif procs[i].poll() is None and now - idle_since[i] > 240:
                procs[i].kill()
                killed.append(part)
                idle_since[i] = now
        if all(pr.poll() is not None for pr in procs):
            break
        time.sleep(1.5)
    for part in killed:
        emit("WARN", stuck=len(part), bundles=part[:3])
    result = {}
    for of, part in outs:
        try:
            with open(of, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except Exception:
                        continue
                    if row.get("error"):
                        emit("WARN", bundle=row.get("bundle"), error=row["error"])
                    result[row["bundle"]] = row.get("rows") or []
        except Exception:
            pass
    for pr in procs:
        if pr.poll() is None:
            pr.kill()
    shutil.rmtree(tmp, ignore_errors=True)
    if progress:
        progress(total, total)
    return result


def build_chars(prefabs, progress):
    """角色表：只收「有启用布料组件」的角色主预制体与技能过场预制体。

    - 角色主预制体：容器名 pre_<体系>_<模型>.prefab → 直接给出角色号
    - 技能过场：容器名 *_skill1_cutin.prefab，段内 GO 名里带角色号（实测 387/387 启用）
    - 剧情/时间线/结算界面（timeline、story、dungeon_results 等）一律不算：那里的布料
      要么 m_Enabled=0，要么是显示用模型，改了游戏里也不会动。

    一个角色可以有多个 target（主预制体一份 + 技能过场一份）。
    """
    chars = {}
    kept = 0
    for r in prefabs.values():
        assets = r.get("assets") or []
        main = [PAT.match(a) for a in assets]
        main = [m for m in main if m]
        # 只收战斗用的角色主预制体（pre_<体系>_<模型>.prefab）。
        # 技能过场/剧情/时间线的副本要么组件全禁用，要么根本没烘粒子数据
        # （实测：过场副本 serializeData2.selectionData.positions 是空的），
        # 收进来只会让面板"有 8 个组件但预览画不出来"。
        if not main:
            continue
        if not r.get("enabled"):
            continue                     # 组件全禁用（剧情/展示用的）不算
        cloth, hair = set(), set()
        for c in r["comps"]:
            mm = MESH.search(c["go"])
            if not mm:
                continue
            (cloth if mm.group(1) == "cloth" else hair).add(mm.group(2))
        if not (cloth or hair):
            continue
        kept += 1
        kind = "prefab"
        keys = [(m.group(2), m.group(3), m.group(1)) for m in main]
        for system, model, prefab in keys:
            e = chars.setdefault(prefab, {
                "system": system, "model": model, "prefab": prefab,
                "cloth": set(), "hair": set(), "targets": [],
            })
            e["cloth"] |= cloth
            e["hair"] |= hair
            t = {"bundle": r["bundle"], "offset": r["offset"], "comps": len(r["comps"]),
                 "kind": kind}
            if t not in e["targets"]:
                e["targets"].append(t)
    progress("chars", kept, len(prefabs))
    # 初始化跑完、一个包都还没动过——这是记"原件 md5"唯一的干净时机。
    try:
        added, skipped = CA.record_origin(set(r["bundle"] for r in prefabs.values()))
        emit("BACKUP", recorded=added, skipped=len(skipped))
    except Exception as e:
        emit("WARN", backup=str(e)[:200])
    out = {}
    for v in chars.values():
        v["cloth"] = sorted(v["cloth"])
        v["hair"] = sorted(v["hair"])
        out["%s_%s" % (v["system"], v["model"])] = v
    with open(CHARS, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    return out


def main():
    limit = 0
    prog_path = None
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--limit":
            limit = int(args[i + 1])
        elif a == "--progress":
            prog_path = args[i + 1]
    prog = Progress(prog_path)
    t0 = time.time()
    emit("START", game=CA.CFG.load().get("gameDir"), physics=PHYS, limit=limit)
    prefabs = build_prefabs(prog, limit)
    chars = build_chars(prefabs, prog) if not limit else {}
    emit("DONE", prefabs=len(prefabs), chars=len(chars),
         sec=round(time.time() - t0, 1),
         prefabs_index=PREFABS, characters=CHARS)


if __name__ == "__main__":
    main()
