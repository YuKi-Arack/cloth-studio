#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""建立包索引（bundles_index.json）：结构预筛 → 整包扫描，兜底可并行全量。

用法：
  python tools/build_index.py --auto          # 推荐：先结构预筛，再扫筛出的包
  python tools/build_index.py --quick         # 只做结构预筛，不扫描
  python tools/build_index.py --full          # 兜底：并行整包扫描全部包
  python tools/build_index.py --full --workers 8
  python tools/build_index.py --auto --limit 200   # 只处理前 200 个（调试用）
  python tools/build_index.py --auto --no-cache    # 忽略结构特征缓存，重算预筛

增量：结构特征按（大小, mtime_ns）缓存在 struct_cache.json，扫描结果按同样
指纹缓存在 bundles_index.json。游戏没更新时热跑只花：列目录 + 扫真正变过的包
（热更一般几十个包，十几秒）。冷启动才需要一次全量（实测 ~19 分钟 / 10 进程）。

输出按行 STATUS / DONE / FAIL，DSH 面板和命令行都按这个格式读。
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(ROOT, "core"), os.path.join(ROOT, "physics"),
                os.path.join(ROOT, "fade"), HERE]

import cloth_api as CA


def emit(kind, obj):
    sys.stdout.write("%s %s\n" % (kind, json.dumps(obj, ensure_ascii=False)))
    sys.stdout.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--auto", action="store_true", help="结构预筛 + 扫描候选（默认）")
    ap.add_argument("--quick", action="store_true", help="只出候选清单，不扫描")
    ap.add_argument("--full", action="store_true",
                    help="完整重扫：结构预筛 + 并行扫描全部候选（推荐，不是全解）")
    ap.add_argument("--all", action="store_true",
                    help="连预筛都跳过，把九千多个包全解一遍（一两个小时，兜底用）")
    ap.add_argument("--workers", type=int, default=0, help="并行进程数（默认按核数）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个包")
    ap.add_argument("--out", default="", help="候选清单输出路径")
    ap.add_argument("--nodes", type=int, default=0, help="预筛：节点数门槛（默认读配置，出厂 50）")
    ap.add_argument("--node-max", type=int, default=0, help="预筛：最大节点字节门槛（默认读配置，出厂 500000）")
    ap.add_argument("--no-cache", action="store_true", help="忽略结构特征缓存，重算预筛")
    args = ap.parse_args()
    if not (args.auto or args.quick or args.full or args.all):
        args.auto = True

    t0 = time.time()
    names = CA._all_bundle_names()
    if args.limit:
        names = names[:args.limit]
    emit("STATUS", {"step": "list", "bundles": len(names), "sec": round(time.time() - t0, 1)})

    if args.all:
        # 真正意义上的"一个不落"：九千多个包全解一遍。一两个小时起，只在怀疑预筛漏包时用。
        todo = [n for n in names if not _already_scanned(n)]
        emit("STATUS", {"step": "all", "todo": len(todo), "total": len(names)})
        done = {"n": 0}

        def progress(d, t):
            if d - done["n"] >= max(1, t // 500) or d >= t:
                done["n"] = d
                emit("PROGRESS", {"stage": "scan", "done": d, "total": t,
                                  "sec": round(time.time() - t0, 1), "mode": "all"})

        emit("PROGRESS", {"stage": "scan", "done": 0, "total": len(todo), "sec": 0})
        CA.scan_parallel(todo, workers=args.workers or 0, progress=progress)
        emit("DONE", {"mode": "all", "scanned": len(todo), "skipped": len(names) - len(todo),
                      "sec": round(time.time() - t0, 1)})
        return

    # 结构预筛（门槛来自配置，命令行可临时改）
    t1 = time.time()
    rule = CA.quick_rule()
    if args.nodes > 0:
        rule["nodes"] = args.nodes
    if args.node_max > 0:
        rule["node_max"] = args.node_max
    emit("STATUS", {"step": "rule", "nodes": rule["nodes"], "nodeMax": rule["node_max"]})
    cache = {} if args.no_cache else _load_struct_cache()
    fresh = {}
    reused = 0
    cands = []
    for i, n in enumerate(names):
        f = _struct_cached(n, cache, fresh)
        if not f:
            continue
        if f["nodes"] >= rule["nodes"] or f["node_max"] >= rule["node_max"]:
            cands.append(n)
        if (i + 1) % 500 == 0:
            emit("PROGRESS", {"stage": "quick", "done": i + 1, "total": len(names),
                              "cands": len(cands), "sec": round(time.time() - t1, 1)})
    reused = sum(1 for n in names if n in fresh and fresh[n].get("_cached"))
    for v in fresh.values():
        v.pop("_cached", None)
    _save_struct_cache(fresh)
    emit("PROGRESS", {"stage": "quick", "done": len(names), "total": len(names),
                      "candidates": len(cands), "sec": round(time.time() - t1, 1)})
    emit("STATUS", {"step": "quick", "candidates": len(cands), "cached": reused,
                    "sec": round(time.time() - t1, 1)})
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(cands, f, ensure_ascii=False, indent=0)
    if args.quick:
        emit("DONE", {"mode": "quick", "candidates": len(cands), "sec": round(time.time() - t0, 1)})
        return

    todo = [n for n in cands if not _already_scanned(n)]
    emit("STATUS", {"step": "scan", "todo": len(todo)})
    done = {"n": 0}

    def progress(d, t):
        if d - done["n"] >= max(1, t // 500) or d >= t:
            done["n"] = d
            emit("PROGRESS", {"stage": "scan", "done": d, "total": t,
                              "sec": round(time.time() - t0, 1), "mode": "auto"})

    emit("PROGRESS", {"stage": "scan", "done": 0, "total": len(todo), "sec": 0,
                      "candidates": len(cands)})
    CA.scan_parallel(todo, workers=args.workers or 0, progress=progress)
    emit("DONE", {"mode": "auto", "candidates": len(cands), "scanned": len(todo),
                  "skipped": len(cands) - len(todo), "sec": round(time.time() - t0, 1)})


def _already_scanned(name):
    try:
        idx = CA.load_index()
        rec = idx.get(name)
        if not rec:
            return False
        size, mtime_ns = CA._file_sig(name)
        return (rec.get("size"), rec.get("mtime_ns")) == (size, mtime_ns)
    except Exception:
        return False


# ---------------------------------------------------------------- 结构特征缓存
# 预筛要读每个包的 blocksInfo（14 ms/包，全库约 2 分钟）。包没变就没必要重算，
# 按（大小, mtime_ns）缓存住，热跑只剩列目录的开销。
STRUCT_CACHE = os.path.join(CA.DATA, "struct_cache.json")


def _load_struct_cache():
    try:
        with open(STRUCT_CACHE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _struct_cached(name, cache, fresh):
    """返回结构特征；命中缓存就标 _cached，避免重复读盘。"""
    size, mtime_ns = CA._file_sig(name)
    hit = cache.get(name)
    if hit and hit.get("size") == size and hit.get("mtime_ns") == mtime_ns:
        rec = {k: hit.get(k) for k in ("parts", "nodes", "node_max")}
        fresh[name] = dict(rec, size=size, mtime_ns=mtime_ns, _cached=True)
        return rec
    f = CA.struct_features(name)
    if not f:
        return None
    fresh[name] = dict(f, size=size, mtime_ns=mtime_ns)
    return f


def _save_struct_cache(fresh):
    try:
        tmp = STRUCT_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(fresh, f, ensure_ascii=False)
        os.replace(tmp, STRUCT_CACHE)
    except Exception as e:
        sys.stderr.write("[cloth] 结构缓存写不进去：%s\n" % e)


if __name__ == "__main__":
    main()
