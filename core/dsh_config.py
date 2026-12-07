# -*- coding: utf-8 -*-
"""本机配置：游戏路径 / 缓存目录 / AES Key / 工具路径。

这些值都不进仓库：
  local.config.json        本机真实配置（.gitignore 掉）
  local.config.example.json 字段模板（仓库里只留这个）

优先级：环境变量 > local.config.json > 内置默认。
环境变量：CLOTH_GAME_DIR / CLOTH_CACHE_DIR / CLOTH_KEY / CLOTH_PYTHON / CLOTH_GLB_DIR
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                       # cloth-studio/
# 插件被 DSH 当 npm 包装进 node_modules 时，包目录会被升级覆盖：
# 配置和运行期数据必须落到用户目录，否则升级一次密钥、补丁表、索引全没。
_PACKED = "node_modules" in ROOT.replace("\\", "/").split("/")


def _user_home():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "cloth-studio")


CONFIG_FILE = (os.path.join(_user_home(), "local.config.json") if _PACKED
               else os.path.join(ROOT, "local.config.json"))
EXAMPLE_FILE = os.path.join(ROOT, "local.config.example.json")

# 物理数据目录（索引 / 标签 / 补丁表 / 备份都在这儿）。
# 优先级：环境变量 CLOTH_PHYSICS_DIR > 插件自带的 physics/。
# 新机器 clone 下来直接用，跑一次 indexer/setup_index.py 就有数据。
_PHYSICS_LOCAL = os.path.join(ROOT, "physics")
PHYSICS_DIR = os.environ.get("CLOTH_PHYSICS_DIR") or _PHYSICS_LOCAL
# 运行期数据（索引/标签/补丁表/备份/产物）。代码还在 PHYSICS_DIR，数据另存：
# 装了 npm 包的情况下放用户目录，开发者（仓库目录）仍用 physics/ 本身。
DATA_DIR = os.environ.get("CLOTH_DATA_DIR") or (
    os.path.join(_user_home(), "data") if _PACKED else _PHYSICS_LOCAL)
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError:
    pass

# 默认值必须是"中性"的：路径留空，让首次启动向导去填。
# 以前这里写着某个具体机器的游戏路径，别人 clone 下来不带 local.config.json
# 也能"看起来配好了"，实际全部指向一个不存在的路径。
_DEFAULTS = {
    "gameDir": "",
    "launcherDir": "",
    "cacheDir": (os.path.join(_user_home(), "cache") if _PACKED
                  else os.path.join(ROOT, "cache")),
    "aesKey": "",
    "unityCnKey": "",
    "glbDir": "",
    "python": "",
    "pythonPath": "",
    # 包预筛（不读数据、不解密，只看 UnityFS 的头部结构）。
    # 门槛越低圈得越全、越慢；实测见 docs/INSTALL.md 第 4 节那张表。
    "scanNodes": 50,
    "scanNodeMax": 500000,
    # 扫描时开几个进程。0 = 现场按核数和可用内存自己算（默认，别写死）。
    "scanWorkers": 0,
    # 包索引（bundles_index.json）补全方式：
    #   "slow" 每次启动最多扫 15 秒，慢慢补齐（默认，启动不卡）
    #   "full" 一次跑完（首次可能几十分钟，之后启动就快）
    "indexFill": "slow",
}

_ENV_MAP = {
    "gameDir": "CLOTH_GAME_DIR",
    "launcherDir": "CLOTH_LAUNCHER_DIR",
    "cacheDir": "CLOTH_CACHE_DIR",
    "aesKey": "CLOTH_KEY",
    "unityCnKey": "CLOTH_UNITYCN_KEY",
    "glbDir": "CLOTH_GLB_DIR",
    "python": "CLOTH_PYTHON",
    "pythonPath": "CLOTH_PYTHONPATH",
    "scanNodes": "CLOTH_SCAN_NODES",
    "scanNodeMax": "CLOTH_SCAN_NODE_MAX",
    "scanWorkers": "CLOTH_SCAN_WORKERS",
    "indexFill": "CLOTH_INDEX_FILL",
}

_cache = {"stamp": None, "value": None}


def _stamp():
    try:
        return os.path.getmtime(CONFIG_FILE)
    except OSError:
        return 0


def _read_file():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load(reload=False):
    """合并后的完整配置（不脱敏，只在 worker 内部用）。"""
    s = _stamp()
    if not reload and _cache["value"] is not None and _cache["stamp"] == s:
        return dict(_cache["value"])
    value = dict(_DEFAULTS)
    value.update({k: v for k, v in _read_file().items() if v not in (None, "")})
    for key, env in _ENV_MAP.items():
        got = os.environ.get(env)
        if got:
            value[key] = got
    _cache["stamp"] = s
    _cache["value"] = value
    return dict(value)


def save(patch):
    """写入 local.config.json（只合并给出的键）。"""
    cur = _read_file()
    for key, value in (patch or {}).items():
        if key not in _DEFAULTS:
            continue
        cur[key] = value
    os.makedirs(ROOT, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)
    load(reload=True)
    return load()


def masked():
    """给前端看的版本：密钥只给尾巴，路径全给。"""
    v = load()
    key = v.get("aesKey") or ""
    out = {k: v[k] for k in ("gameDir", "launcherDir", "cacheDir", "glbDir", "python",
                             "pythonPath", "scanNodes", "scanNodeMax", "scanWorkers", "indexFill")}
    out["aesKeySet"] = bool(key)
    out["aesKeyTail"] = key[-4:] if len(key) >= 4 else ""
    cn = (v.get("unityCnKey") or "").strip()
    out["unityCnKeySet"] = bool(cn)
    out["unityCnKeyTail"] = cn[-4:] if len(cn) >= 4 else ""
    out["configFile"] = CONFIG_FILE
    return out


def unitycn_bytes():
    """UnityCN 主密钥（16 字节）。没配就是 None —— 不再硬编码在源码里。"""
    raw = (load().get("unityCnKey") or "").strip()
    if not raw:
        return None
    try:
        b = bytes.fromhex(raw)
        if len(b) == 16:
            return b
    except ValueError:
        pass
    b = raw.encode("utf-8")
    return b if len(b) == 16 else None


def key_bytes():
    """把配置里的密钥转成 fade_unvoid 需要的 16 字节。空则返回 None。"""
    raw = (load().get("aesKey") or "").strip()
    if not raw:
        return None
    try:
        b = raw.encode("ascii").decode("unicode_escape").encode("latin-1")
        if len(b) == 16:
            return b
    except Exception:
        pass
    try:
        b = bytes.fromhex(raw)
        if len(b) == 16:
            return b
    except ValueError:
        pass
    b = raw.encode("utf-8")
    return b[:16].ljust(16, b"\0") if len(b) == 16 else None


def data_res():
    """游戏 .res 目录（常驻包）。"""
    return os.path.join(load()["gameDir"], "AzurPromiliaJP_Data", ".res")


def stream_res():
    return os.path.join(load()["gameDir"], "AzurPromiliaJP_Data",
                        "StreamingAssets", ".res")


def cache_dir(sub=""):
    path = os.path.join(load()["cacheDir"], sub) if sub else load()["cacheDir"]
    os.makedirs(path, exist_ok=True)
    return path
