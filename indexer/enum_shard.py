# -*- coding: utf-8 -*-
"""枚举分片子进程：把一个包里的段/组件解出来，逐行写 JSONL。

用法： python tools/enum_shard.py <names.json> <out.jsonl>
每行： {"bundle": 包名, "rows": [...], "error": ""}
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(HERE, "core"), os.path.join(HERE, "fade"),
                os.path.join(HERE, "physics"), os.path.join(HERE, "tools")]

import setup_index as SI  # noqa: E402


def main():
    names = json.load(open(sys.argv[1], encoding="utf-8"))
    out = open(sys.argv[2], "a", encoding="utf-8")
    for name in names:
        err = ""
        try:
            rows = SI.enumerate_bundle(name)
        except Exception as e:
            rows, err = [], str(e)[:200]
        out.write(json.dumps({"bundle": name, "rows": rows, "error": err},
                             ensure_ascii=False) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
