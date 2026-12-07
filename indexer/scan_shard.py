"""扫描一个包分片，把结果写成 JSONL。

被 tools/build_index.py 用独立子进程拉起（本机 multiprocessing 的 spawn 句柄会报错，
所以走"多个 python 进程 + 分片文件"这条路）。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(ROOT, "core"), os.path.join(ROOT, "physics"),
                os.path.join(ROOT, "fade")]

import cloth_api as CA


def main():
    names_file, out_file = sys.argv[1], sys.argv[2]
    with open(names_file, "r", encoding="utf-8") as f:
        names = json.load(f)
    with open(out_file, "a", encoding="utf-8") as out:
        for n in names:
            try:
                rec = CA.scan_file(n)
            except Exception as e:
                rec = {"offsets": [], "chars": [], "kinds": [], "error": str(e)[:120]}
            out.write(json.dumps({"name": n, "rec": rec}, ensure_ascii=False) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
