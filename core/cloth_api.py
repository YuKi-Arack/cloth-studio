#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""布料调参 JSON 接口层。

角色 = 「体系_模型号」（如 1_07_101010）。1_07 只是体系，一个体系下有多个角色，
每个角色用自己的布料/头发网格（cloth_006 + hair_005 这种）。

组件有两个来源：
  asset  —— 独立组件资产 ast_<体系>_<部位>_<网格>_MagicaCloth(...)_<后缀>
  prefab —— 人物预制体内联的同名组件（pre_1_07_101010.prefab）
同一逻辑组件可能两边都有，改的时候两边一起改。

action: state | chars | components | budget | apply | applyFit | applyGrow
        | install | installGrown | revert | tiers | predict | setLabel | rescan

applyFit 和 apply 的区别：apply 只要有一个块压不进就整体失败；applyFit 会先把
同一压缩块里优先级低的组件（非 XX / 非 QZ）改成压缩友好的值，腾出空间再写，
并把牺牲了谁写进返回的 sacrificed 里。XX（胸部）的值永远不动。

applyGrow 是第三条路：块塞不下时**谁都不牺牲**，直接把"放不下的那个 UnityFS 段"
拉长（.r 段头 size + manifest 段表 + .hash 一起改，见 grow.py），再把这几个段
重新切块，让新空间落到段尾。段长变了以后 manifest 必须同步，否则游戏卡读取。
"""
import os
import subprocess
import sys
import json
import tempfile
import datetime
import copy
import time
import shutil
import hashlib
import itertools
import re
import struct
import threading
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
if __name__ == "__main__" and "cloth_api" not in sys.modules:
    # 宿主用 `python core/cloth_api.py --serve` 起进程，此时本模块叫 __main__；
    # 而 apply_all / preview_cache 里写的是 `import cloth_api`。若不登记，
    # Python 会去 sys.path 里另找一份（physics/ 里曾有同名旧副本）并拿到没有
    # CFG 的模块，表现就是面板里报 module 'cloth_api' has no attribute 'CFG'。
    sys.modules["cloth_api"] = sys.modules["__main__"]
import dsh_config as CFG                     # noqa: E402  (本机配置：路径/密钥/缓存)

PHYS = CFG.PHYSICS_DIR                       # 代码目录（grow/manifest_chunks 等在这儿）
DATA = CFG.DATA_DIR                          # 运行期数据（索引/补丁表/备份/产物）
# 装成 npm 包后，代码目录在 node_modules 里（只读、不该写数据）；
# 这里把数据目录导出成环境变量，physics/*.py 统一跟着走，别各自写 HERE/output。
os.environ.setdefault("CLOTH_DATA_DIR", DATA)
# 装了 npm 包时 DATA 在用户目录，升级插件不会把这些清掉；开发者仍是 physics/ 本身。

# 临时/缓存目录跟着配置里的 cacheDir 走（用户可能指到空间大的盘）。
# 以前写系统 %TEMP%：C 盘小的机器解包直接 Errno 28，而且这些临时件可再生产。
# 配置里没填 cacheDir 时用 dsh_config 的默认值（装机版在用户目录，仓库版在仓库 cache/）。
_TMP_ROOT = os.environ.get("CLOTH_TMP_DIR") or CFG.cache_dir("tmp")
sys.path.append(os.path.join(PHYS, "..", "fade"))
sys.path.append(PHYS)
import fade_unvoid as F                      # noqa: E402
import cloth_tune as ct                      # noqa: E402
import tier_model as TM                      # noqa: E402  (按块算档位)
import lz4.block as lb                       # noqa: E402
import UnityPy                               # noqa: E402
import recut as RECUT                        # noqa: E402  (fade/recut.py：段内重切块)
import grow as GROW                          # noqa: E402  (physics/grow.py：段变长 + manifest)
import manifest_layout as ML                 # noqa: E402  (manifest 表自动定位)


def _apply_config():
    """把本机配置套到全局常量和 fade_unvoid 上；改完配置要重新调一次。"""
    global DATA_RES, STREAM_RES, ROOTS
    DATA_RES = CFG.data_res()
    STREAM_RES = CFG.stream_res()
    ROOTS = [
        os.path.join(DATA_RES, "default_package", "BundleFiles"),
        os.path.join(STREAM_RES, "default_package"),
    ]
    F.GAME_DIR = os.path.join(CFG.load()["gameDir"], "AzurPromiliaJP_Data")
    try:
        import apply_all as _aa
        _aa.GAME = _game_pkg_dir()
    except Exception:
        pass
    F.BUNDLE_DIR = ROOTS[0]
    kb = CFG.key_bytes()
    if kb:
        F.MASTER = kb
        F._W = F._expand(kb)


DATA_RES = CFG.data_res()
STREAM_RES = CFG.stream_res()
ROOTS = [
    os.path.join(DATA_RES, "default_package", "BundleFiles"),
    os.path.join(STREAM_RES, "default_package"),
]
BACKUP_DIR = os.path.join(DATA, "backup")
OUT_DIR = os.path.join(DATA, "output")
# 内置归档：游戏只从 StreamingAssets 读它，改更新层那份副本对游戏毫无作用，
# 反而让主清单段偏移/内置名录对不上（0.1.62 起它被并入了组件副本集合）。
# 整只过滤：不读、不写、不重切、不进值表。
#
# **绝不写死包名**：包名（BundleGUID）是内容派生的，每次热更重打包都会变，
# 写死的集合下次更新就静默失效、写坏包的问题会原样复现。判据一律从游戏自己的
# 数据现算（见 _builtin_names / _is_builtin_archive）：
#   ① StreamingAssets/.res/<包>/BuildinCatalog.json 里的 FileName
#   ② 该目录下实际存在的 .r 文件
#   ③ 都读不到时，退到启动器 manifest.json 的 files[].path
# 规则：有 StreamingAssets 副本、且（更新层没有该包 或 两份大小相同）→ 内置，跳过；
# 两份大小不同（说明热更是真的覆盖了）→ 视为可写，不误拒真补丁。
_BUILTIN = {"key": None, "names": None, "logged": False}
INDEX_FILE = os.path.join(DATA, "bundles_index.json")
CHARS_FILE = os.path.join(DATA, "characters.json")
LABELS = os.path.join(DATA, "labels.json")
PATCHES_FILE = os.path.join(DATA, "patches.json")
# 自动分档的基准值（用户可在面板改）。默认 = 1_07_101010 那组，见 tier_model.DEFAULT_BASE。
BASE_FILE = os.path.join(DATA, "base.json")
_apply_config()

# ---------------------------------------------------------------- 扩段参数
GROW_DIR = os.path.join(OUT_DIR, "grow_apply")   # 产物目录：grow_apply/<角色>/
# 面板里"改了参数还没写进包"的草稿（draftSave/draftLoad）；一台机器可多角色并存，
# 一个角色一个 json。这些是本机未提交状态，跟着数据目录走，别写代码目录。
DRAFT_DIR = os.path.join(DATA, "drafts")
DRAFT_WIPE_FILE = os.path.join(DATA, "drafts_wipe.json")
GROW_MAX_BYTES = 64 * 1024       # 单次请求/单段的上限，超过直接报错，不无限变长
GROW_TAIL = 64                   # 段尾固定再留的余量（方便以后微调）
GROW_PAD = 2048                  # 每个要扩的段再多留这么多，供后续微调直接塞进
GROW_BLOCK = 65536               # 重切块的目标块大小（明文）
GROW_COMPRESSION = 12            # 游戏自己用的 LZ4 HC 等级

def _default_manifest_names():
    """当前该用哪份 manifest：自动取版本号最大的（游戏更新会换文件名）。

    更新层和 StreamingAssets 两种布局都要看（首装机器上只有后者）。返回
    (name, hash_name)。这两个常量只是"默认值"，真正用的路径由 _manifest_pairs() 决定。
    """
    pkg = os.path.join(DATA_RES, "default_package")
    spkg = os.path.join(STREAM_RES, "default_package")
    try:
        rec = ML.latest_manifest(pkg, os.path.join(pkg, "ManifestFiles"),
                                 spkg, os.path.join(spkg, "ManifestFiles"),
                                 os.path.join(OUT_DIR, "restore_manifest"))
    except ML.LayoutError as e:
        # 一个 manifest 都找不到时不要退回某个写死的旧版本（会把旧布局写进游戏），
        # 留一个明显不存在的名字，让真正要用的时候报"找不到文件"。
        sys.stderr.write("[warn] 一个 manifest 都没找到：%s\n" % e)
        return ("<no-manifest-found>.bytes", "<no-manifest-found>.hash")
    return os.path.basename(rec["manifest"]), os.path.basename(rec["hash"])


MANIFEST_NAME, HASH_NAME = _default_manifest_names()

PARAMS = {
    "blendWeight": "blendWeight",
    "damping": "damping.value",
    "gravity": "gravity",
    "distance": "distanceConstraint.stiffness.value",
    "tether": "tetherConstraint.distanceCompression",
    "friction": "colliderCollisionConstraint.friction",
    "attenuation": "angleRestorationConstraint.velocityAttenuation",
    "smoothing": "inertiaConstraint.movementInertiaSmoothing",
    "angleRestore": "angleRestorationConstraint.stiffness.value",
    "backstop": "motionConstraint.useBackstop",
    "pose": "animationPoseRatio",
    # ---- 之前漏掉的字段（2026-12-02 解字段树补上）
    "springUse": "springConstraint.useSpring",
    "springPower": "springConstraint.springPower",
    "springLimit": "springConstraint.limitDistance",
    "springNormal": "springConstraint.normalLimitRatio",
    "bend": "triangleBendingConstraint.stiffness",
    "wind": "wind.influence",
    "useAngleRestore": "angleRestorationConstraint.useAngleRestoration",
    "inertiaWorld": "inertiaConstraint.worldInertia",
    "inertiaLocal": "inertiaConstraint.localInertia",
    "moveLimit": "inertiaConstraint.movementSpeedLimit.value",
    "particleLimit": "inertiaConstraint.particleSpeedLimit.value",
    "rotLimit": "inertiaConstraint.rotationSpeedLimit.value",
    "teleportDist": "inertiaConstraint.teleportDistance",
    "radius": "radius.value",
    "maxDistUse": "motionConstraint.useMaxDistance",
    # 曲线开关：useCurve=1 时 value 被曲线覆盖，数值调了也没用
    "angleCurve": "angleRestorationConstraint.stiffness.useCurve",
    "dampCurve": "damping.useCurve",
    "distCurve": "distanceConstraint.stiffness.useCurve",
    # ---- 2026-12-03 补：解完整字段树（142 个叶子）之后挑出的手感缺口
    # 重力方向/衰减（歪着飘、裙摆贴腿）
    "gravityDirX": "gravityDirection.x",
    "gravityDirY": "gravityDirection.y",
    "gravityDirZ": "gravityDirection.z",
    "gravityFalloff": "gravityFalloff",
    "angleGravityFalloff": "angleRestorationConstraint.gravityFalloff",
    # 复位后的稳定时间（传送/换装后抖多久）
    "stabilizeTime": "stablizationTimeAfterReset",
    # 角度限制（防翻卷、防穿）
    "angleLimitUse": "angleLimitConstraint.useAngleLimit",
    "angleLimitAngle": "angleLimitConstraint.limitAngle.value",
    "angleLimitStiff": "angleLimitConstraint.stiffness",
    # 自碰撞（裙/胸自穿插）
    "selfMode": "selfCollisionConstraint.selfMode",
    "selfThickness": "selfCollisionConstraint.surfaceThickness.value",
    "clothMass": "selfCollisionConstraint.clothMass",
    # 碰撞距离（以前只有 friction）
    "colliderMode": "colliderCollisionConstraint.mode",
    "colliderLimitDist": "colliderCollisionConstraint.limitDistance.value",
    # 运动约束的数值（以前只有 useMaxDistance / useBackstop 开关）
    "maxDistance": "motionConstraint.maxDistance.value",
    "backstopRadius": "motionConstraint.backstopRadius",
    "backstopDist": "motionConstraint.backstopDistance.value",
    "motionStiff": "motionConstraint.stiffness",
    # 风（以前只有 influence）
    "windFrequency": "wind.frequency",
    "windTurbulence": "wind.turbulence",
    "windBlend": "wind.blend",
    "windSync": "wind.synchronization",
    "windDepth": "wind.depthWeight",
    "windMoving": "wind.movingWind",
    # 弹簧噪声 + 根部旋转
    "springNoise": "springConstraint.springNoise",
    "rotInterpolate": "rotationalInterpolation",
    "rootRotation": "rootRotation",
    # 曲线末端倍数（m_Curve[1].value）。每条曲线只有 2 个关键帧：
    # t=0 根部、t=1 末端，实际值 = 数值 × 曲线(t)，末端比例就是衰减程度。
    "angleCurveTip": "angleRestorationConstraint.stiffness.curve.m_Curve.1.value",
    "distCurveTip": "distanceConstraint.stiffness.curve.m_Curve.1.value",
    "dampCurveTip": "damping.curve.m_Curve.1.value",
    "radiusCurveTip": "radius.curve.m_Curve.1.value",
    # ---- 布料类型（结构字段，不是手感参数）
    #
    # 2026-12-09 实测（1_05_107002 的 cloth_014_XX）：这个字段决定运行时走哪条求解路径。
    #   10 = 骨弹簧 BoneSpring：给骨骼加弹簧位移（官方说明里就是拿它做胸部晃动），
    #        重力自动关闭、不支持自碰撞、Transform 连接固定为 Line；
    #    1 = 骨链 BoneCloth：只旋转骨骼，只有左右摆动，没有上下形变。
    # 全库 199 个布料组件里 26 个是 10（胸部 _XX 23 个 + _ED 3 个）；
    # 唯一一例 1 就是 107002 的胸块（见 TECH.md §41）。
    # 写内层 serializeData/clothSerializeData 就够：资产包和预制体两份内层都写。
    "clothType": "clothType",
}

# 面板允许选的布料类型：游戏里真实出现过、形态已知的两个值。
# 0/2/3 等值在任何一个角色的包体里都没出现过，写进去可能让组件不初始化，
# 所以下拉框只给这两档；要试别的值必须改代码、自己承担风险。
CLOTH_TYPES = {
    10: "骨弹簧 BoneSpring",
    1: "骨链 BoneCloth",
}

# 面板要看的曲线：key -> (显示名, 路径前缀)
CURVES = [
    ("angleRestore", "角度回正", "angleRestorationConstraint.stiffness"),
    ("distance", "结构刚度", "distanceConstraint.stiffness"),
    ("damping", "阻尼", "damping"),
    ("radius", "碰撞半径", "radius"),
    ("angleLimit", "角度限制", "angleLimitConstraint.limitAngle"),
    ("maxDistance", "最大位移", "motionConstraint.maxDistance"),
    ("backstopDistance", "背挡距离", "motionConstraint.backstopDistance"),
    ("colliderLimit", "碰撞距离", "colliderCollisionConstraint.limitDistance"),
    ("selfThickness", "自碰撞厚度", "selfCollisionConstraint.surfaceThickness"),
]

MESH_RE = re.compile(r"(?:fbx_\d+|ast_\d+_\d+)_(cloth|hair)_(\d+)_")

# 曲线也能写：用 "@<曲线名>.<字段>" 当参数键，走同一条渲染/账本/余量路径。
# 关键帧只改现成的帧（时间/数值），不增删 —— 帧数不变，序列化长度就不变。
_CURVE_PATH = {key: path for key, _label, path in CURVES}


def _is_param_key(k):
    """可写键：普通参数名，或者 "@曲线.字段" 这种曲线操作。"""
    return k in PARAMS or (isinstance(k, str) and k.startswith("@"))


def _curve_op_path(op):
    """'@damping.useCurve' -> ('damping.useCurve', 'int')；认不出返回 (None, None)。"""
    if not isinstance(op, str) or not op.startswith("@"):
        return None, None
    key, _, tail = op[1:].partition(".")
    path = _CURVE_PATH.get(key)
    if not path:
        return None, None
    if tail == "useCurve":
        return path + ".useCurve", "int"
    if tail == "value":
        return path + ".value", "float"
    m = re.match(r"k(\d+)\.([tv])$", tail)
    if not m:
        return None, None
    i = int(m.group(1))
    field = "time" if m.group(2) == "t" else "value"
    return "%s.curve.m_Curve.%d.%s" % (path, i, field), "float"

_INDEX = None
_CHARS = None
_SRC = {}
_CUR = {}              # 现包字节缓存（按 mtime+size）
_PARTS = {}            # (bundle, off) -> (h, metas, data)
_ENVS = {}             # (bundle, off) -> [(o, tt, name, root, mode)]
_BASELINE = {}         # (bundle, off, name) -> raw bytes
_TMPS = []
_MD5 = {}


def md5(b):
    return hashlib.md5(b).hexdigest()


def md5file(path):
    if not os.path.exists(path):
        return None
    stamp = os.path.getmtime(path), os.path.getsize(path)
    cached = _MD5.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    with open(path, "rb") as f:
        value = md5(f.read())
    _MD5[path] = (stamp, value)
    return value


def _game_pkg_dir():
    """游戏包目录（.../AzurPromiliaJP_Data/.res/default_package）。

    以前各处的默认值写死在代码里；改成环境变量后又忘了运行期还要用——
    还原原始文件会拿它去找 manifest，空值就会报「找不到任何 manifest」。
    这里统一按本机配置推导，环境变量优先。
    """
    g = (os.environ.get("CLOTH_GAME") or "").strip()
    if not g:
        try:
            g = (CFG.load().get("gameDir") or "").strip()
        except Exception:
            g = ""
    if not g:
        return ""
    if g.replace("\\", "/").rstrip("/").endswith("default_package"):
        return g
    return os.path.join(g, "AzurPromiliaJP_Data", ".res", "default_package")


def bundle_path(name):
    for root in ROOTS:
        path = os.path.join(root, name)
        if os.path.exists(path):
            return path
    return os.path.join(ROOTS[0], name)


def backup_path(name):
    return os.path.join(BACKUP_DIR, name + ".orig")


# ---------------------------------------------------------------- 内置归档判定
def _stream_pkg_dir():
    """StreamingAssets 里那个包目录（内置副本住这儿）。"""
    return os.path.join(STREAM_RES, "default_package")


def _builtin_names():
    """内置归档的包名集合 —— 从游戏自己的数据现算，**不写死任何名字**。

    为什么不能写死：包名（BundleGUID）由内容派生，每次热更重打包都会换新名字；
    写死的集合会在下一次更新后静默失效，写坏内置包的问题就原样复现。

    来源按可靠性排序，任一可用即可：
      ① `<StreamingAssets>/.res/<包>/BuildinCatalog.json` 的 `FileName`
         （游戏自己的内置名录，带 PackageVersion，每版本重写）
      ② 该目录下实际存在的 `*.r`
      ③ 以上都读不到时，退到启动器 `manifest.json` 的 `files[].path`
    结果按「名录 size+mtime / 目录 mtime」缓存，游戏热更后自动失效重建。
    全部来源都不可用时返回 None —— 调用方必须保守处理，绝不能默认放行。
    """
    pkg = _stream_pkg_dir()
    cat = os.path.join(pkg, "BuildinCatalog.json")
    try:
        st = os.stat(cat)
        key = ("cat", st.st_size, st.st_mtime_ns, os.path.getmtime(pkg))
    except OSError:
        st = None
        key = ("dir", pkg)
    if _BUILTIN["names"] is not None and _BUILTIN["key"] == key:
        return _BUILTIN["names"]

    names = None
    src = ""
    if st is not None:
        try:
            with open(cat, encoding="utf-8") as f:
                cat_d = json.load(f)
            got = {w.get("FileName") for w in (cat_d.get("Wrappers") or [])}
            got.discard(None)
            if got:
                names, src = got, "BuildinCatalog.json"
        except Exception as e:
            sys.stderr.write("[warn] 内置名录读取失败（%s），改用目录扫描：%s\n"
                             % (os.path.basename(cat), e))
    if names is None:
        try:
            got = {f for f in os.listdir(pkg) if f.endswith(".r")}
            if got:
                names, src = got, "StreamingAssets 目录"
        except OSError:
            pass
    if names is None:
        try:
            man = os.path.join(CFG.load()["gameDir"], "manifest.json")
            with open(man, encoding="utf-8") as f:
                d = json.load(f)
            got = {os.path.basename(x.get("path") or "") for x in (d.get("files") or [])}
            got = {x for x in got if x.endswith(".r")}
            if got:
                names, src = got, "启动器 manifest.json"
        except Exception:
            pass

    if names is None:
        sys.stderr.write("[warn] 读不到内置归档名录（StreamingAssets / 启动器清单都不可用），"
                         "只能按 StreamingAssets 里是否存在同名文件判断\n")
        _BUILTIN.update({"key": key, "names": None})
        return None
    _BUILTIN.update({"key": key, "names": names})
    if not _BUILTIN["logged"]:
        _BUILTIN["logged"] = True
        sys.stderr.write("[cloth] 内置归档 %d 个（来源：%s）\n" % (len(names), src))
    return names


def _is_builtin_archive(name):
    """这个包是不是"内置归档"——游戏只读 StreamingAssets 里那份，不能写。

    判据（全部来自游戏数据，不看包名本身）：
      - 名录/目录里有它，且 StreamingAssets 里真有这个文件；
      - 并且：更新层没有同名副本（只有内置一份），或两份**大小相同**（同一份）。

    两份大小不同说明热更真的覆盖了更新层那份，游戏读更新层 → 当作可写，
    避免以后误拒真实补丁。
    """
    if not name:
        return False
    stream = os.path.join(_stream_pkg_dir(), name)
    names = _builtin_names()
    if names is None:                      # 名录不可用：只能看文件在不在
        return os.path.exists(stream)
    if name not in names:
        return False
    if not os.path.exists(stream):
        return False                       # 名录登记了但文件不在，游戏读不到它
    local = os.path.join(DATA_RES, "default_package", "BundleFiles", name)
    if not os.path.exists(local):
        return True                        # 只有内置一份
    try:
        return os.path.getsize(local) == os.path.getsize(stream)
    except OSError:
        return True


def output_path(name):
    return os.path.join(OUT_DIR, name + ".patched")


# ---------------------------------------------------------------- 索引


def _file_sig(name):
    """包的指纹：大小 + mtime_ns。游戏热更或者我们自己写过包，指纹都会变。"""
    try:
        st = os.stat(bundle_path(name))
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return (0, 0)


def _marker_scan(data, offsets, chars, kinds, off=None):
    """从一段明文里认组件标记；返回这段是否有组件（供 scan_file 复用）。"""
    hit = False
    if b"MagicaCloth2/Component" in data:
        kinds.add("asset"); hit = True
    if b"MagicaCloth(fbx_" in data:
        kinds.add("inline"); hit = True
    if b"/PV/Prefab/pre_" in data:
        kinds.add("prefab"); hit = True
    if hit and off is not None:
        offsets.append(off)
    if b"ast_" in data or b"pre_" in data or b"MagicaCloth(" in data:
        chars.update(m.group(1).decode() for m in
                     re.finditer(rb"(?:ast_|pre_)(\d+_\d+)_", data))
    return hit


def scan_file(name, src=None, plains=None):
    size, mtime_ns = _file_sig(name)
    sig = {"size": size, "mtime_ns": mtime_ns}
    try:
        d = bytearray(src if src is not None else open(bundle_path(name), "rb").read())
    except Exception:
        return dict({"offsets": [], "chars": [], "kinds": []}, **sig)
    offsets, chars, kinds = [], set(), set()
    # 已经解好的明文：段数对得上就直接扫，省掉整轮解密（一次 ~3 秒）
    if plains is not None:
        parts = [off for off, _h in F.iter_parts(d)]
        if len(parts) == len(plains):
            for off, data in zip(parts, plains):
                _marker_scan(data, offsets, chars, kinds, off)
            return dict({"offsets": offsets, "chars": sorted(chars),
                         "kinds": sorted(kinds)}, **sig)
    for off, h in F.iter_parts(d):
        try:
            u, metas, data = F._part_bytes_and_blocks(d, h)
        except Exception:
            continue
        hit = False
        if b"MagicaCloth2/Component" in data:
            kinds.add("asset"); hit = True
        if b"MagicaCloth(fbx_" in data:
            kinds.add("inline"); hit = True
        if b"/PV/Prefab/pre_" in data:
            kinds.add("prefab"); hit = True
        if hit:
            offsets.append(off)
        if b"ast_" in data or b"pre_" in data or b"MagicaCloth(" in data:
            chars.update(m.group(1).decode() for m in
                         re.finditer(rb"(?:ast_|pre_)(\d+_\d+)_", data))
    return dict({"offsets": offsets, "chars": sorted(chars), "kinds": sorted(kinds)},
                size=size, mtime_ns=mtime_ns)


# 结构预筛规则的默认值（可在 local.config.json 里改，见 quick_rule()）。
# 实测（已知 110 个含魔法布的包 / 1500 个随机普通包）：
#   节点>=20 或 最大节点>=200KB → 命中 109（99%），但要扫 44% 的包（首跑 ~24 分钟）
#   节点>=50 或 最大节点>=500KB → 命中 103（94%），只扫 25% 的包（首跑 ~15 分钟），
#                                漏掉的 7 个都不被现有角色引用（受影响角色 0 个）
#   再收紧到 93% → 有个装角色组件的包被漏掉，8 个角色会「找不到组件」
QUICK_RULE = {"nodes": 50, "node_max": 500000}


def quick_rule():
    """当前生效的预筛门槛（配置优先，坏值退回默认）。"""
    out = dict(QUICK_RULE)
    cfg = CFG.load()
    for key, name in (("nodes", "scanNodes"), ("node_max", "scanNodeMax")):
        try:
            v = int(cfg.get(name))
        except (TypeError, ValueError):
            continue
        if v > 0:
            out[key] = v
    return out


def struct_features(name):
    """只看 blocksInfo（不加密、不解数据）算结构特征：段数、节点数、最大节点。

    单包 ~14 ms；全库 9748 个约 2~3 分钟。
    """
    try:
        fh = open(bundle_path(name), "rb")
    except OSError:
        return None
    parts = nodes = 0
    node_max = 0
    with fh:
        size = os.fstat(fh.fileno()).st_size
        off = 0
        while off + 8 <= size:
            fh.seek(off)
            head = fh.read(1 << 16)
            if head[:7] != b"UnityFS":
                break
            h = F.read_header(head, 0)
            if not h or h["size"] <= 0 or off + h["size"] > size:
                break
            parts += 1
            he, cbis, ubis = h["hdr_end"], h["cbis"], h["ubis"]
            raw = None
            for tb in ((he + 70 + 15) & ~15, he + 84, (he + 16 + 15) & ~15):
                if tb + cbis > len(head):
                    continue
                try:
                    r, _ = F.lz4_decompress(head[tb:tb + cbis], ubis)
                except Exception:
                    continue
                if len(r) == ubis:
                    raw = r
                    break
            if raw is not None:
                try:
                    q = 16
                    bc = struct.unpack_from(">I", raw, q)[0]
                    q += 4 + bc * 10
                    nc = struct.unpack_from(">I", raw, q)[0]
                    q += 4
                    for _ in range(nc):
                        ns = struct.unpack_from(">q", raw, q)[0]
                        if ns > node_max:
                            node_max = ns
                        nodes += 1
                        q += 20
                        q = raw.index(b"\0", q) + 1
                except Exception:
                    pass
            off += h["size"]
    return {"parts": parts, "nodes": nodes, "node_max": node_max}


def quick_candidates(names=None):
    """结构预筛：返回「可能有预制体/魔法布」的包名列表。不读数据、不解密。"""
    if names is None:
        names = _all_bundle_names()
    rule = quick_rule()
    out = []
    for n in names:
        f = struct_features(n)
        if not f:
            continue
        if f["nodes"] >= rule["nodes"] or f["node_max"] >= rule["node_max"]:
            out.append(n)
    return out


_MAN_SIZE_SET = {"key": None, "sizes": None}


def manifest_sizes():
    """当前游戏清单里出现过的所有包大小（去重集合）。

    用途：判断本地某个 .r 是不是"这个版本的包"。热更之后，旧版本留在
    StreamingAssets 里的包还在（名字对、大小对不上新清单），它们不是这个
    版本的资源，拿它们当副本会把补丁写到游戏根本不读的文件上；
    自检时也会误报"段表/大小与清单不符"。清单里没有这个大小 = 旧版本残留。
    """
    try:
        rec = ML.latest_manifest(os.path.join(DATA_RES, "default_package"))
        key = (rec["manifest"], os.path.getsize(rec["manifest"]),
               os.path.getmtime(rec["manifest"]))
        if _MAN_SIZE_SET["key"] == key:
            return _MAN_SIZE_SET["sizes"]
        man = GROW.Manifest(rec["manifest"])
        sizes = {man.bundle(i)[0] for i in range(man.bundle_count)}
        _MAN_SIZE_SET.update({"key": key, "sizes": sizes})
        return sizes
    except Exception:
        return None


def _is_stale_bundle(name, path=None):
    """这个 .r 的大小在新清单里根本不存在 -> 旧版本残留，不能用。"""
    sizes = manifest_sizes()
    if not sizes:
        return False
    try:
        path = path or bundle_path(name)
        return os.path.getsize(path) not in sizes
    except OSError:
        return False


def _all_bundle_names():
    names = set()
    sizes = manifest_sizes()
    for root in ROOTS:
        if not os.path.isdir(root):
            continue
        for n in os.listdir(root):
            if not n.endswith(".r"):
                continue
            if sizes:
                try:
                    if os.path.getsize(os.path.join(root, n)) not in sizes:
                        continue     # 旧版本残留，不进候选
                except OSError:
                    continue
            names.add(n)
    return sorted(names)


def auto_scan_workers(workers=0):
    """扫描该开几个进程：0 = 现场算，绝不写死。

    优先级：显式传入 > 配置 scanWorkers > 环境变量 CLOTH_SCAN_WORKERS >
    现场按"核数 - 2"和"可用内存 / 每进程约 600MB"取小。别人的机器核少核多都自适应，
    内存吃紧的机器也不会因为开太多进程被系统杀。
    """
    try:
        want = int(workers or 0)
    except Exception:
        want = 0
    if want > 0:
        return max(1, min(want, 64))
    try:
        want = int(CFG.load().get("scanWorkers") or 0)
    except Exception:
        want = 0
    if want > 0:
        return max(1, min(want, 64))
    try:
        cpu = os.cpu_count() or 4
        by_cpu = cpu - 2 if cpu >= 6 else max(1, cpu - 1)
        free = _avail_commit_mb()
        by_mem = 64 if free <= 0 else max(1, int(free / 600))
        return max(1, min(by_cpu, by_mem, 64))
    except Exception:
        return 2


def scan_parallel(names, workers=10, progress=None, merge=True):
    """并行整包扫描（兜底用）：一个分片一个独立子进程。

    本机 multiprocessing 的 spawn 句柄会报错，所以走「子进程 + 分片 JSONL」。
    progress(done, total) 每片结束回调一次。
    """
    import subprocess
    import tempfile
    names = list(names)
    total = len(names)
    if not total:
        return {}
    workers = auto_scan_workers(workers)
    chunk = max(1, (total + workers - 1) // workers)
    shards = [names[i:i + chunk] for i in range(0, total, chunk)]
    tmp = tempfile.mkdtemp(prefix="cloth_scan_", dir=_TMP_ROOT)
    shard_script = os.path.join(os.path.dirname(HERE), "indexer", "scan_shard.py")
    procs, outs = [], []
    for i, part in enumerate(shards):
        nf = os.path.join(tmp, "names_%02d.json" % i)
        of = os.path.join(tmp, "out_%02d.jsonl" % i)
        with open(nf, "w", encoding="utf-8") as f:
            json.dump(part, f)
        outs.append((of, part))
        _env = dict(os.environ)
        _env["CLOTH_TMP_DIR"] = _TMP_ROOT
        _env["TMPDIR"] = _TMP_ROOT
        _env["TEMP"] = _TMP_ROOT
        _env["TMP"] = _TMP_ROOT
        procs.append(subprocess.Popen([sys.executable, shard_script, nf, of],
                                      cwd=os.path.dirname(HERE), env=_env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    result = {}

    def _lines(path):
        try:
            with open(path, "rb") as f:
                return f.read().count(b"\n")
        except Exception:
            return 0

    # 边跑边报进度：分片把结果逐行写进 JSONL，数行数就是"扫了多少个包"。
    # 以前只在分片**跑完**时回调一次，单分片就等于全程没有进度。
    last = -1
    while True:
        live = sum(_lines(of) for of, _part in outs)
        if live != last:
            last = live
            if progress:
                progress(min(total, live), total)
        if all(pr.poll() is not None for pr in procs):
            break
        time.sleep(1.5)
    for (of, part), pr in zip(outs, procs):
        try:
            pr.wait(timeout=5)
        except Exception:
            pass
        if os.path.exists(of):
            with open(of, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except Exception:
                        continue
                    result[row["name"]] = row["rec"]
    if progress:
        progress(total, total)
    for pr in procs:
        if pr.poll() is None:
            pr.kill()
    if merge and result:
        _merge_index(result)
    shutil.rmtree(tmp, ignore_errors=True)
    return result


def _merge_index(rows):
    idx = {}
    try:
        with open(INDEX_FILE, "r", encoding="utf-8") as f:
            idx = json.load(f)
    except Exception:
        idx = {}
    idx.update(rows)
    try:
        tmp = INDEX_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False, indent=0)
        os.replace(tmp, INDEX_FILE)
    except OSError as e:
        sys.stderr.write("[warn] 索引写不进去：%s\n" % e)


def load_index():

    global _INDEX
    if _INDEX is not None:
        return _INDEX
    index = {}
    if os.path.exists(INDEX_FILE):
        try:
            with open(INDEX_FILE, "r", encoding="utf-8") as f:
                index = json.load(f)
        except Exception:
            index = {}
    names = set()
    for root in ROOTS:
        if os.path.isdir(root):
            names.update(n for n in os.listdir(root) if n.endswith(".r"))
    fresh, backfill = [], []
    for _n in sorted(names):
        _rec = index.get(_n)
        if _rec is None:
            fresh.append(_n)
            continue
        if "size" not in _rec:          # 老格式缓存：只补指纹，不重扫
            backfill.append(_n)
            continue
        if (_rec.get("size"), _rec.get("mtime_ns")) != _file_sig(_n):
            fresh.append(_n)
    if backfill:
        for _n in backfill:
            _d = index[_n]
            _d["size"], _d["mtime_ns"] = _file_sig(_n)
    if fresh:
        started = time.time()
        done = 0
        try:
            _budget = 0 if (CFG.load().get("indexFill") == "full") else 3
        except Exception:
            _budget = 3
        # 之前每次调用都在这儿花 15 秒补索引（面板一打开就像卡住，实测一次
        # components 要 86 秒）。索引只用来加速，缺的包用到时再扫也不慢；
        # 这里只给刚建库第一天留个小额度。
        for n in fresh:
            if _budget and done and time.time() - started > _budget:
                break
            index[n] = scan_file(n)
            done += 1
            # 每 200 个包喊一声：全量扫时这一段可能跑十几分钟，一声不响会被
            # 看门狗当成卡死（用户只看到进度条不动）。走 stderr，日志区和
            # init.log 都能看到。
            if done % 200 == 0:
                sys.stderr.write("[cloth] 扫描包 %d/%d，%.0fs\n"
                                 % (done, len(fresh), time.time() - started))
                sys.stderr.flush()
        print("[cloth] 新扫 %d/%d 个包，%.1fs" % (done, len(fresh), time.time() - started),
              file=sys.stderr, flush=True)
        try:
            with open(INDEX_FILE, "w", encoding="utf-8") as f:
                json.dump(index, f, ensure_ascii=False, indent=0)
        except OSError as e:
            sys.stderr.write("[warn] 索引缓存写不进去（不影响本次运行）：%s\n" % e)
    _INDEX = index
    return _INDEX


def save_index(index):
    tmp = INDEX_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False, indent=0)
        os.replace(tmp, INDEX_FILE)
    except OSError as e:
        sys.stderr.write("[warn] 索引缓存写不进去：%s\n" % e)


def candidate_bundles():
    """结构预筛：只读 UnityFS 头，挑出可能内联了布料组件的包。

    以前 setup_index 直接用 load_index()，而 load_index 只给 15 秒预算、按文件名
    顺序扫，于是永远只看得到字母靠前的那些包（实测 213 个里只有 1 个含布料），
    角色表因此只有 16 个、而且抓到的是过场副本。
    """
    cfg = CFG.load()
    nodes = int(cfg.get("scanNodes") or 50)
    node_max = int(cfg.get("scanNodeMax") or 500000)
    out = []
    for n in _all_bundle_names():
        f = struct_features(n)
        if not f:
            continue
        if f["nodes"] >= nodes or f["node_max"] >= node_max:
            out.append(n)
    return out


def _scan_one(name):
    """子进程：扫一个包，失败就当没有。"""
    try:
        return name, scan_file(name)
    except Exception:
        return name, None


def scan_candidates(names, progress=None, workers=None):
    """把候选包扫进索引（不设 15 秒预算），返回更新后的索引。

    候选包有几千个，单进程要几十分钟；整包解压是纯 CPU，按核数并行。
    """
    global _INDEX
    index = load_index()
    todo = []
    for n in names:
        rec = index.get(n)
        if rec is None or (rec.get("size"), rec.get("mtime_ns")) != _file_sig(n):
            todo.append(n)
    if not todo:
        _INDEX = index
        return index
    n_workers = workers or min(8, max(1, (os.cpu_count() or 2) - 1))
    done = 0
    if len(todo) <= 8 or n_workers <= 1:
        for name in todo:
            got, rec = _scan_one(name)
            if rec:
                index[got] = rec
            done += 1
            if progress and (done % 5 == 0 or done == len(todo)):
                progress(done, len(todo))
    else:
        from concurrent.futures import ProcessPoolExecutor
        try:
            with ProcessPoolExecutor(max_workers=n_workers) as ex:
                for got, rec in ex.map(_scan_one, todo, chunksize=4):
                    if rec:
                        index[got] = rec
                    done += 1
                    if progress and (done % 20 == 0 or done == len(todo)):
                        progress(done, len(todo))
        except Exception as e:
            sys.stderr.write("[warn] 并行扫描起不来，退回单进程：%s\n" % e)
            for name in todo[done:]:
                got, rec = _scan_one(name)
                if rec:
                    index[got] = rec
                done += 1
                if progress and (done % 5 == 0 or done == len(todo)):
                    progress(done, len(todo))
    save_index(index)
    _INDEX = index
    return index


def ensure_candidates_indexed(force=False):
    """索引不全时先补扫候选包，否则安装会写错副本。

    索引平时只有 15 秒预算（indexFill=slow），字母靠后的资产包（例子：2z58）
    进不来时，角色只看得见预制体副本，补丁写不到游戏真正读的资产副本，
    表现是"装完在游戏里一点变化都没有"（实测踩过，查了很久）。
    结构特征有缓存，热跑只列目录，代价很小。
    """
    try:
        cands = candidate_bundles()
    except Exception as e:
        sys.stderr.write("[warn] 候选包预筛失败，跳过补扫：%s\n" % e)
        return 0
    if not cands:
        return 0
    index = load_index()
    missing = [n for n in cands if n not in index]
    # force：调用方已经确认"这个角色只看得见预制体副本"，哪怕只缺几个包也要补。
    # 以前按比例判断（少于 1/8 就跳过），热更后 2z58 这种只缺一个的情况永远补不上，
    # 角色就一直只有预制体副本，预览报"没烘好粒子数据"、装了也不生效。
    if not force and len(missing) < max(64, len(cands) // 8):
        return 0
    sys.stderr.write("[cloth] 补扫候选包：索引缺 %d/%d 个（%s）\n"
                     % (len(missing), len(cands),
                        "强制" if force else "比例超阈值"))
    # 只扫缺的那几个。以前传 cands（2280 个）——明明只缺 3 个，却把 2280 个
    # 全扫一遍，实测一次 63 秒（用户看到的"第二次安装 90 秒"就是这个）。
    scan_candidates(missing)
    return len(missing)


def load_chars():
    global _CHARS
    if _CHARS is not None:
        return _CHARS
    try:
        with open(CHARS_FILE, "r", encoding="utf-8") as f:
            _CHARS = json.load(f)
    except Exception:
        _CHARS = {}
    return _CHARS


GAME_STATE = os.path.join(DATA, "game_state.json")


def _manifest_fingerprint():
    """当前游戏清单的指纹：只 stat，不打 md5（面板每几秒问一次）。"""
    try:
        pkg = _game_pkg_dir()
    except Exception:
        return None
    md = os.path.join(pkg, "ManifestFiles")
    if not os.path.isdir(md):
        return None
    cands = []
    for f in os.listdir(md):
        if not f.endswith(".bytes"):
            continue
        try:
            st = os.stat(os.path.join(md, f))
        except OSError:
            continue
        if st.st_size < 4096:            # ApplicationFootPrint 这种小文件不算清单
            continue
        cands.append((st.st_mtime, f, st.st_size, st.st_mtime_ns))
    if not cands:
        return None
    cands.sort()
    _mt, name, size, mtime_ns = cands[-1]
    return {"manifest": name, "size": size, "mtime_ns": mtime_ns}


def _bundle_file_count():
    n = 0
    for root in ROOTS:
        try:
            n += sum(1 for f in os.listdir(root) if f.endswith(".r"))
        except OSError:
            pass
    return n


def game_update_info():
    """游戏热更过没有。

    判据：清单换了（名字/大小/mtime 任一不同）或包文件数变了。
    装补丁会重写清单，所以每次写盘后都要 mark_game_state()，否则自己改的
    会被当成"游戏更新"，面板一直弹提示。
    """
    cur = _manifest_fingerprint()
    if not cur:
        return {"known": False}
    cur["bundles"] = _bundle_file_count()
    try:
        with open(GAME_STATE, "r", encoding="utf-8") as f:
            old = json.load(f) or {}
    except Exception:
        old = {}
    if not old:
        return {"known": False, "now": cur}
    changed = (old.get("manifest") != cur["manifest"]
               or old.get("size") != cur["size"]
               or int(old.get("mtime_ns") or 0) != int(cur["mtime_ns"] or 0)
               or old.get("bundles") != cur["bundles"])
    return {"known": True, "updated": bool(changed), "now": cur, "before": old}


def mark_game_state():
    """把当前清单指纹记成"这是我们认可的状态"。装完/还原完/扫描完都要调。"""
    cur = _manifest_fingerprint()
    if not cur:
        return False
    cur["bundles"] = _bundle_file_count()
    cur["at"] = int(time.time())
    try:
        tmp = GAME_STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
        os.replace(tmp, GAME_STATE)
        return True
    except OSError:
        return False


_PRUNE_DONE = False


def prune_missing_bundles(force=False):
    """热更会删包/换名，索引、角色表、预制体表、备份记录里的旧条目要清掉。

    不清的后果（这次热更实测）：角色表里挂着已经不存在的 2z58，
    还原时对着空气比对 md5，面板还会列出一个游戏里根本没有的包。
    """
    global _PRUNE_DONE
    if _PRUNE_DONE and not force:
        return {}
    existing = set()
    for root in ROOTS:
        try:
            existing.update(f[:-2] for f in os.listdir(root) if f.endswith(".r"))
        except OSError:
            pass
    if not existing:
        return {}
    _PRUNE_DONE = True
    report = {}

    idx = load_index()
    gone = [n for n in idx if n.endswith(".r") and n[:-2] not in existing]
    for n in gone:
        idx.pop(n, None)
    if gone:
        save_index(idx)
        report["index"] = len(gone)

    chars = load_chars()
    dropped, trimmed = [], 0
    for cid, info in list(chars.items()):
        tg = info.get("targets") or []
        if not tg:
            continue
        keep = [t for t in tg if (t.get("bundle") or "").endswith(".r")
                and t["bundle"][:-2] in existing]
        if not keep:
            chars.pop(cid, None)
            dropped.append(cid)
        elif len(keep) != len(tg):
            info["targets"] = keep
            trimmed += 1
    if dropped or trimmed:
        tmp = CHARS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(chars, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CHARS_FILE)
        report["chars"] = len(dropped)
        report["targets"] = trimmed

    rec = load_backup_record()
    gone_b = [n for n in rec if n.endswith(".r") and n[:-2] not in existing]
    if gone_b:
        for n in gone_b:
            rec.pop(n, None)
        save_backup_record(rec)
        report["backup"] = len(gone_b)

    try:
        with open(os.path.join(DATA, "prefabs_index.json"), "r", encoding="utf-8") as f:
            rows = json.load(f)
        dead = sorted({r.get("bundle") for r in rows.values()
                       if r.get("bundle") and r["bundle"].endswith(".r")
                       and r["bundle"][:-2] not in existing})
        if dead:
            drop_prefab_rows(dead)
            report["prefabs"] = len(dead)
    except Exception:
        pass

    # 顺手把当前版本的清单副本放进 orig_manifests，并挪走旧版本的
    # （旧版本留在那儿只会在 _manifest_pairs 里制造候选，热更后就是坑）
    try:
        cur = ML.latest_manifest(os.path.join(DATA_RES, "default_package"))
        cname = os.path.basename(cur["manifest"])
        chash = os.path.basename(cur["hash"])
        stale_dir = os.path.join(ORIG_MAN_DIR, "_stale")
        moved = 0
        if os.path.isdir(ORIG_MAN_DIR):
            for f in os.listdir(ORIG_MAN_DIR):
                if not f.endswith((".bytes", ".hash")) or f in (cname, chash):
                    continue
                os.makedirs(stale_dir, exist_ok=True)
                try:
                    os.replace(os.path.join(ORIG_MAN_DIR, f), os.path.join(stale_dir, f))
                    moved += 1
                except OSError:
                    pass
        for src in (cur["manifest"], cur["hash"]):
            dst = os.path.join(ORIG_MAN_DIR, os.path.basename(src))
            if not os.path.exists(dst):
                os.makedirs(ORIG_MAN_DIR, exist_ok=True)
                shutil.copy2(src, dst)
                moved += 1
        if moved:
            report["manifests"] = moved
    except Exception:
        pass

    # 旧版本残留的包（大小在新清单里根本不存在）也要从索引里清掉：
    # 留着它们会让角色多出"游戏根本不读的副本"，装补丁写错地方。
    try:
        idx = load_index()
        bad = [n for n in list(idx.keys()) if _is_stale_bundle(n)]
        if bad:
            for n in bad:
                idx.pop(n, None)
            cur = load_chars()
            for c in cur.values():
                # 顺带丢掉"索引里已经不存在"的 target（热更换了包名、旧残留被清掉
                # 之后，角色表里会留着指向空气的条目，装的时候报"清单里已经没有 N 个包"）。
                c["targets"] = [t for t in c.get("targets") or []
                                if t.get("bundle") not in bad and t.get("bundle") in idx]
            tmp = CHARS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=1)
            os.replace(tmp, CHARS_FILE)
            globals()["_CHARS"] = None
            save_index(idx)
            report["stale"] = len(bad)
            sys.stderr.write("[prune] 清掉 %d 个旧版本残留包\n" % len(bad))
    except Exception as e:
        sys.stderr.write("[warn] 清理旧版本残留失败：%s\n" % e)

    try:
        cur_patches = load_patches() or {}
        bad_keys = [k for k in cur_patches
                    if _is_stale_bundle(k.split("|")[0]) or not os.path.exists(
                        bundle_path(k.split("|")[0]))]
        if bad_keys:
            for k in bad_keys:
                cur_patches.pop(k, None)
            save_patches(cur_patches, reason="prune-stale")
            report["patches"] = len(bad_keys)
            sys.stderr.write("[prune] 清掉 %d 条指向旧版本/缺失包的补丁\n" % len(bad_keys))
    except Exception as e:
        sys.stderr.write("[warn] 清理失效补丁失败：%s\n" % e)

    if report:
        sys.stderr.write("[prune] 热更清掉了旧条目：%s\n"
                         % ", ".join("%s=%d" % kv for kv in sorted(report.items())))
    return report


def char_bundles(system):
    return [n for n, info in load_index().items() if system in info.get("chars", [])]


# ---------------------------------------------------------------- 数据


def refresh_index_touch(name):
    """装完之后只更新这条索引的"文件指纹"，偏移一个都不动。

    索引里的段偏移是**底稿（原始 .r）空间**的（`_asset_offsets` 拿 `base(name)`
    逐条校验），而安装只改游戏里那张包、不改底稿——所以偏移、chars、kinds
    全都还成立，唯一过期的是 `size`/`mtime_ns`：不改它，`load_index()` 会把
    这个包当"变过"，下次进来又要整包重扫（0.7s/包）。
    没有旧记录时返回 False，调用方回落到 scan_file。
    """
    try:
        rec = load_index().get(name)
        if not rec or not (rec.get("offsets") or rec.get("chars")):
            return False
        size, mtime_ns = _file_sig(name)
        fresh = dict(rec)
        fresh["size"], fresh["mtime_ns"] = size, mtime_ns
        if _INDEX is not None:
            _INDEX[name] = fresh
        _merge_index({name: fresh})
        return True
    except Exception:
        return False


def refresh_index(names, plains_map=None):
    """装完之后只重算这几个包的索引条目，别把整张 _INDEX 丢掉。

    丢了会触发 load_index() 的全量比对：实测每次重扫约 21 个包、15.3 秒
    （[cloth] 新扫 21/6893 个包，15.3s），每装一次都付一遍。
    """
    global _INDEX
    names = {n for n in (names or []) if n}
    if not names:
        return 0
    try:
        rows = {n: scan_file(n, plains=(plains_map or {}).get(n)) for n in names
                if any(os.path.exists(os.path.join(r, n)) for r in ROOTS)}
    except Exception as e:
        sys.stderr.write("[warn] 重算索引失败，退回整表作废：%s\n" % e)
        _INDEX = None
        return 0
    if _INDEX is not None:
        _INDEX.update(rows)
    _merge_index(rows)
    return len(rows)


def drop_caches(reason=""):
    """安装/还原之后必须调用：底稿、分段、环境都是按"原始备份"缓存的，
    一旦备份在运行期间被换过（比如重新生成基线），旧缓存就会把补丁后的值
    当成出厂值读出来——面板显示错、后续比较也错。"""
    # 段偏移索引也必须失效：写包会把段重新切一遍，旧偏移全作废。
    # （实测：第一次智能安装成功，第二次就报"偏移 2018787 不是 UnityFS 段"）
    global _INDEX
    _INDEX = None
    for name in ("_SRC", "_PARTS", "_BASELINE", "_ENV", "_ENVS", "_GEO_CACHE", "_VALUE",
                 "_COMPS_CACHE", "_FV_CACHE"):
        d = globals().get(name)
        if isinstance(d, dict):
            d.clear()
    # 清单缓存按 (路径, 大小, mtime) 自校验，写回之后自然会 miss；
    # 这里主动清掉纯属白扔 2.3 秒/次的解析（55MB × 两份）。


def remap_prefab_rows(name, old_bytes, new_bytes):
    """装完之后把 prefabs_index 里这个包的行改成新段偏移，而不是整段删掉。

    整段删的话下次要点开这个角色时得重新解包枚举（实测一次安装后要再扫
    29 个包、15.4 秒）；而段偏移的变化是确定的：旧第 i 段 -> 新第 i 段。
    映射不出来的行才作废（返回 False 让调用方走老路子整段丢）。
    """
    try:
        old_parts = [o for o, _h in F.iter_parts(old_bytes)]
        old_idx = {o: i for i, o in enumerate(old_parts)}
        new_parts = [o for o, _h in F.iter_parts(new_bytes)]
    except Exception:
        return False
    path = os.path.join(DATA, "prefabs_index.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            rows = json.load(f)
    except Exception:
        return True                      # 没有索引 = 无可失效，算成功
    moved = dropped = 0
    for key, val in list(rows.items()):
        if not isinstance(val, dict) or val.get("bundle") != name:
            continue
        try:
            i = old_idx.get(int(val.get("off")))
        except (TypeError, ValueError):
            i = None
        if i is None or i >= len(new_parts):
            rows.pop(key, None)
            dropped += 1
            continue
        noff = new_parts[i]
        if noff != val.get("off"):
            val["off"] = noff
            moved += 1
    if moved or dropped:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    sys.stderr.write("[remap] %s 段偏移改写 %d 行、作废 %d 行\n" % (name, moved, dropped))
    return dropped == 0


def drop_prefab_rows(names):
    """写过的包要从 prefabs_index 里剔除：段偏移已经变了，留着会把预览导到别处。

    只丢这几个包的段和指纹，下次 setup_index 只重枚举它们（几秒），不用全量重扫。
    """
    import os as _os
    names = {n for n in (names or []) if n}
    if not names:
        return
    path = _os.path.join(DATA, "prefabs_index.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            rows = json.load(f)
    except Exception:
        return
    keep = {k: v for k, v in rows.items() if v.get("bundle") not in names}
    if len(keep) != len(rows):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(keep, f, ensure_ascii=False, indent=1)
        _os.replace(tmp, path)
    sig_path = _os.path.join(DATA, "prefabs_sigs.json")
    try:
        with open(sig_path, "r", encoding="utf-8") as f:
            sigs = json.load(f)
        for n in names:
            sigs.pop(n, None)
        with open(sig_path, "w", encoding="utf-8") as f:
            json.dump(sigs, f, ensure_ascii=False, indent=0)
    except Exception:
        pass
    global _INDEX
    if isinstance(_INDEX, dict):
        for n in names:
            _INDEX.pop(n, None)
        try:
            save_index(_INDEX)
        except Exception:
            pass


def drop_caches_for(names, reason=""):
    """装完之后精确失效：只丢"没有原始备份"的包。

    有备份的包，底稿永远是那份备份（安装只改游戏目录里的当前包），所以它们的
    分段/环境/BASELINE 缓存装完仍然有效；全清的话下一轮每个角色都要重新解包，
    一批 53 个角色白等 100 秒。
    """
    names = {n for n in (names or []) if n}
    try:
        stale = {n for n in names if not os.path.exists(backup_path(n))}
    except Exception:
        stale = set(names)
    if stale:
        for var in ("_SRC", "_PARTS", "_BASELINE", "_ENVS"):
            d = globals().get(var)
            if not isinstance(d, dict):
                continue
            for k in list(d):
                first = k[0] if isinstance(k, tuple) else k
                if isinstance(first, str) and first in stale:
                    d.pop(k, None)
    for var in ("_ENV", "_VALUE", "_GEO_CACHE"):
        d = globals().get(var)
        if isinstance(d, dict):
            d.clear()
    # 清单缓存按 (路径, 大小, mtime) 自校验，写回之后自然会 miss；
    # 这里主动清掉纯属白扔 2.3 秒/次的解析（55MB × 两份）。
    return sorted(stale)


def base(name):
    """一切计算都以**原始备份**为底，包已经被改过也不会滚雪球。"""
    if name not in _SRC:
        source = backup_path(name)
        if not os.path.exists(source):
            source = bundle_path(name)
            patched = {k.split("|", 1)[0] for k in load_patches()}
            if name in patched and not _WARNED_BACKUP.get(name):
                _WARNED_BACKUP[name] = True
                sys.stderr.write("[cloth_api] 警告：%s 的原始备份不存在，改用当前包作底稿"
                                 "（补丁会被当成出厂值）\n" % name)
        with open(source, "rb") as f:
            _SRC[name] = bytes(f.read())
    return _SRC[name]


def part_of(name, off):
    key = (name, off)
    if key in _PARTS:
        return _PARTS[key]
    src = base(name)
    h = F.read_header(src, off)
    u, metas, data = F._part_bytes_and_blocks(src, h)
    _PARTS[key] = (h, metas, data)
    return _PARTS[key]


def env_of(name, off):
    key = (name, off)
    if key in _ENVS:
        return _ENVS[key]
    h, metas, data = part_of(name, off)
    UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f3"
    import tempfile
    tmp = tempfile.mkdtemp(prefix="cloth_", dir=_TMP_ROOT)
    _TMPS.append(tmp)
    path = os.path.join(tmp, "part.bin")
    with open(path, "wb") as f:
        f.write(data)
    env = UnityPy.load(path)
    comps = []
    for mode, rootkey in (("asset", "clothSerializeData"), ("prefab", "serializeData")):
        for o, tt, comp_name, root in ct.components(env, mode):
            comps.append((o, tt, comp_name, root, mode))
            _BASELINE[(name, off, comp_name)] = o.get_raw_data()
    _ENVS[key] = comps
    return comps


# ---------------------------------------------------------------- 现包底稿
#
# 以前的底稿永远是 physics/backup/<包>.orig：写出来的意义就是
#     写(包) = .orig + 值表(整包)
# 于是值表变成唯一真值源——表里丢一行，下一次安装就把它在包里写回出厂值。
# 现在改成以"游戏里现在这张包"为底稿，只把这次要改的组件重渲一遍，
# 其余字节原样抄；值表退化成账本，丢行最多是"忘了记录"，不会改坏包。

_SRC_PARTS = {}      # (tag, off) -> (h, metas, data)


def _tag_of(src):
    """底稿字节 -> 缓存标签。按内容算，谁传进来的都不会串味。"""
    return "b%d:c%08x" % (len(src), zlib.crc32(src) & 0xffffffff)
_SRC_ENVS = {}       # (tag, off) -> (comps, baselines)
_LIVE = {}           # name -> ((mtime_ns, size), tag, bytes)


def live(name):
    """本包"未改动的那份"字节，用来当打补丁的底稿。

    顺序：内置层（StreamingAssets，游戏不写这里）> 原始备份（md5 和记录一致）
    > 现包。以前直接用现包，第二次给同一个包扩容时就拿到"已经改过的"字节，
    再按它去找原始 manifest 必然失败（实测报"无法唯一定位该 .r"），
    接着连锁把备份记录也写脏。改成从原版重算之后，装多少次结果都一样。
    """
    stream = os.path.join(STREAM_RES, name)
    if os.path.exists(stream):
        path = stream
    else:
        rec = load_backup_record().get(name) or {}
        op = backup_path(name)
        if rec.get("orig_md5") and os.path.exists(op) and _md5_file(op) == rec["orig_md5"]:
            path = op
        else:
            path = bundle_path(name)
    if not os.path.exists(path):
        return "orig", base(name)
    st = os.stat(path)
    sig = (st.st_mtime_ns, st.st_size)
    cur = _LIVE.get(name)
    if cur and cur[0] == sig:
        return cur[1], cur[2]
    with open(path, "rb") as f:
        raw = f.read()
    tag = _tag_of(raw)
    _LIVE[name] = (sig, tag, raw)
    return tag, raw


def current(name):
    """游戏现在真正会加载的那份字节（更新层优先，没有再退回内置层）。

    和 live() 的区别很重要：live() 是"打补丁用的原始底稿"（故意绕开更新层，
    否则第二次扩容会拿到改过的字节）；读当前值、装完对账必须用 current()，
    否则读回来的是出厂值——实测把曲线装进去了，面板却报"曲线没写进包"。
    """
    path = bundle_path(name)
    if not os.path.exists(path):
        return "orig", base(name)
    st = os.stat(path)
    sig = (st.st_mtime_ns, st.st_size)
    cur = _CUR.get(name)
    if cur and cur[0] == sig:
        return cur[1], cur[2]
    with open(path, "rb") as f:
        raw = f.read()
    tag = _tag_of(raw)
    _CUR[name] = (sig, tag, raw)
    return tag, raw


def part_of_src(src, off, tag):
    """按指定底稿字节解段（缓存按 tag 分开，别和 .orig 的缓存串味）。"""
    key = (tag, off)
    if key in _SRC_PARTS:
        return _SRC_PARTS[key]
    h = F.read_header(src, off)
    if h is None:
        raise GROW.GrowError("偏移 %d 不是 UnityFS 段（底稿 %s）" % (off, tag))
    _u, metas, data = F._part_bytes_and_blocks(src, h)
    _SRC_PARTS[key] = (h, metas, data)
    return _SRC_PARTS[key]


def env_of_src(src, off, tag):
    """从**指定字节**解类型树，并把这批组件在底稿里的原始字节当 baseline。

    底稿换成现包以后，组件在明文里的字节已经和 .orig 那份不一样了；
    拿 .orig 的 baseline 去 find() 会一个都找不到，改值会静默失效。
    所以 baseline 必须和底稿同源。
    """
    key = (tag, off)
    if key in _SRC_ENVS:
        return _SRC_ENVS[key]
    h, metas, data = part_of_src(src, off, tag)
    UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f3"
    import tempfile
    tmp = tempfile.mkdtemp(prefix="cloth_", dir=_TMP_ROOT)
    _TMPS.append(tmp)
    path = os.path.join(tmp, "part.bin")
    with open(path, "wb") as f:
        f.write(data)
    env = UnityPy.load(path)
    comps, baseline = [], {}
    for mode in ("asset", "prefab"):
        for o, tt, comp_name, root in ct.components(env, mode):
            comps.append((o, tt, comp_name, root, mode))
            baseline[comp_name] = o.get_raw_data()
    _SRC_ENVS[key] = (comps, baseline)
    return comps, baseline


def off_map_pristine_to(src, name):
    """原始 .orig 的段偏移 -> 底稿里的段偏移。

    扩段只在段尾插字节、不增删段，所以按段序号一一对应；再校验每段只可能
    变长或不变，防止把不是"同一条补丁链"的文件当底稿。
    """
    if src is base(name):
        return {}
    old = list(F.iter_parts(base(name)))
    new = list(F.iter_parts(src))
    if len(old) != len(new):
        raise GROW.GrowError("%s 底稿有 %d 段、原始备份有 %d 段，不是同一条补丁链"
                             % (name, len(new), len(old)))
    out = {}
    for i, ((o_off, o_h), (n_off, n_h)) in enumerate(zip(old, new)):
        if n_h["size"] < o_h["size"]:
            raise GROW.GrowError("%s 底稿第 %d 段比原始短（%d < %d）"
                                 % (name, i, n_h["size"], o_h["size"]))
        out[o_off] = n_off
    return out


# ---------------------------------------------------------------- 标签


def load_labels():
    if not os.path.exists(LABELS):
        return {}
    try:
        with open(LABELS, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def label_of(char, kind, mesh, suffix):
    labels = load_labels()
    # 先找角色级，再退回体系级
    key = "%s|%s" % (char, suffix)
    if labels.get(key):
        return labels[key]
    info = load_chars().get(char) or {}
    system = info.get("system") or char[:4]
    key = "%s|%s" % (system, suffix)
    if labels.get(key):
        return labels[key]
    return "%s%s" % ("布" if kind == "cloth" else "发", suffix)


def act_set_label(req):
    key = req.get("key")
    label = (req.get("label") or "").strip()
    if not key:
        return {"ok": False, "error": "缺少 key"}
    data = load_labels()
    if label:
        data[key] = label
    else:
        data.pop(key, None)
    with open(LABELS, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return {"ok": True, "key": key, "label": label}


# ---------------------------------------------------------------- 组件


_RELOC_NOTES = []      # 索引偏移过期、按内容重新定位过的记录（给面板提示用）
_PARTS_BY_PREFIX = {}  # (bundle, prefix) -> [段偏移]，按内容建立，只算一次


def _parts_with_prefix(name, prefix):
    """该包里明文含 `prefix`（例：b"ast_1_04_"）的段偏移，按内容找，不信索引。"""
    key = (name, prefix)
    if key in _PARTS_BY_PREFIX:
        return _PARTS_BY_PREFIX[key]
    src = base(name)
    out = []
    for off, h in F.iter_parts(src):
        try:
            _u, _metas, data = F._part_bytes_and_blocks(src, h)
        except Exception:
            continue
        if prefix in data:
            out.append(off)
    _PARTS_BY_PREFIX[key] = out
    return out


def _rescan_index(bundle):
    """按底稿内容整包重扫，并写回索引缓存。

    逐条"猜偏移"是不可靠的（多个段都含同一角色前缀，猜错就改到别人的数据上），
    所以索引一旦和底稿对不上，就重扫这一张包，用内容算出的偏移。
    """
    rec = scan_file(bundle, src=base(bundle))
    try:
        idx = load_index()
        idx[bundle] = rec
        with open(INDEX_FILE, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False, indent=0)
    except Exception as e:
        sys.stderr.write("[warn] 索引缓存写不回去（不影响本次）：%s\n" % e)
    note = "%s: 索引过期，整包重扫出 %d 个候选段" % (bundle, len(rec.get("offsets") or []))
    if note not in _RELOC_NOTES:
        _RELOC_NOTES.append(note)
        sys.stderr.write("[cloth] %s 索引偏移与底稿不符，按内容重扫（%d 个候选段）\n"
                         % (bundle, len(rec.get("offsets") or [])))
    return rec


def _asset_offsets(bundle):
    """该包的候选段：先信索引，逐条用底稿头校验；有一条对不上就整包重扫。"""
    rec = load_index().get(bundle) or {}
    offs = list(rec.get("offsets") or [])
    if not offs:
        return []
    src = base(bundle)
    for off in offs:
        if F.read_header(src, off) is None:
            return list(_rescan_index(bundle).get("offsets") or [])
    return offs


_COMPS_CACHE = {}       # char -> (sig, payload)；包一改 sig 就变，自动失效
_FV_CACHE = {}          # char -> (sig, payload)


# 组件缓存：配置里填了 cacheDir 就用它（用户可能嫌 C 盘小，指到别的盘），
# 没填就落在数据目录下——绝不能落在代码目录（装成包时那是 node_modules）。
def _comps_cache_dir():
    """配置里的缓存目录（用户可能指到别的盘），没配就落数据目录下。"""
    try:
        return CFG.cache_dir("comps")
    except Exception:
        return os.path.join(DATA, "cache", "comps")


COMPS_CACHE_DIR = _comps_cache_dir()


def _disk_get(kind, key, sig):
    """落盘缓存：worker 一重启（改代码/心跳太胖被重启）就不用再解一遍包。"""
    path = os.path.join(COMPS_CACHE_DIR, "%s-%s.json" % (kind, key.replace("/", "-")))
    try:
        with open(path, "r", encoding="utf-8") as f:
            blob = json.load(f)
        if blob.get("sig") == json.loads(json.dumps(sig)):
            return blob.get("payload")
    except Exception:
        pass
    return None


def _disk_put(kind, key, sig, payload):
    try:
        os.makedirs(COMPS_CACHE_DIR, exist_ok=True)
        path = os.path.join(COMPS_CACHE_DIR, "%s-%s.json" % (kind, key.replace("/", "-")))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"sig": json.loads(json.dumps(sig)), "payload": payload}, f,
                      ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _files_sig():
    """索引/角色表/值表这三份文件的指纹，任何一份被改，缓存就得作废。"""
    out = []
    for p in (INDEX_FILE, CHARS_FILE, PATCHES_FILE):
        try:
            st = os.stat(p)
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


def _char_bundle_sig(char):
    """这个角色会用到的所有包的 (大小, mtime)。"""
    info = load_chars().get(char) or {}
    names = set()
    for t in info.get("targets") or []:
        if t.get("bundle"):
            names.add(t["bundle"])
    system = info.get("system")
    if system:
        try:
            names.update(char_bundles(system))
        except Exception:
            pass
    files = []
    for b in sorted(names):
        try:
            st = os.stat(bundle_path(b))
            files.append((b, st.st_size, st.st_mtime_ns))
        except OSError:
            files.append((b, None, None))
    return (_files_sig(), tuple(files))


def components_of(char):
    """某个角色的所有布料组件（逻辑组件，含多个物理副本）。

    结果按"包的指纹"缓存：一次 129 个段要解 4~5 秒，面板开一次、切一次角色
    都重算，预览就要灰好几秒。装完/还原完 mtime 变了会自动重算。
    """
    sig = _char_bundle_sig(char)
    hit = _COMPS_CACHE.get(char)
    if hit and hit[0] == sig:
        return copy.deepcopy(hit[1])
    disk = _disk_get("comps", char, sig)
    if disk is not None:
        _COMPS_CACHE[char] = (sig, disk)
        return copy.deepcopy(disk)
    data = _components_of_uncached(char)
    _COMPS_CACHE[char] = (sig, copy.deepcopy(data))
    _disk_put("comps", char, sig, data)
    return data


def _components_of_uncached(char):
    """某个角色的所有布料组件（逻辑组件，含多个物理副本）。"""
    chars = load_chars()
    info = chars.get(char)
    if info is None:
        # 兼容：只给了体系号，就把该体系所有组件都返回
        system, allowed = char, None
    else:
        system = info["system"]
        allowed = {"cloth": set(info.get("cloth", [])),
                   "hair": set(info.get("hair", []))}

    logical = {}

    def add(bundle, off, comp_name, root, mode, origin="asset"):
        # 内置归档整只跳过（判据见 _is_builtin_archive，不写死包名）。放在最前面：
        # 后面三个循环（资产包 / 预制体 / 过场）都从这里进来，一处拦掉就够了。
        if _is_builtin_archive(bundle):
            return
        m = MESH_RE.search(comp_name)
        kind, mesh = (m.group(1), m.group(2)) if m else ("cloth", "")
        if allowed is not None and mesh not in allowed[kind]:
            return
        suffix = ct.suffix(comp_name)
        key = (kind, mesh, suffix)
        factory = read_params(root)
        item = logical.setdefault(key, {
            "kind": kind, "mesh": mesh, "suffix": suffix,
            "name": "%s_%s_%s" % (kind, mesh, suffix),
            "copies": [], "params": factory,
            # 出厂值单独留一份：面板每行"还原这个值"按钮就靠它
            "defaults": dict(factory),
            "clothType": root.get("clothType"),
        })
        root_index = 0 if bundle_path(bundle).startswith(ROOTS[0]) else 1
        item["copies"].append({"bundle": bundle, "off": off, "name": comp_name,
                               "mode": mode, "root": root_index,
                               "origin": origin})

    prefix = "ast_%s_" % system
    for bundle in char_bundles(system):
        if "asset" not in load_index()[bundle].get("kinds", []):
            continue
        for off in _asset_offsets(bundle):
            try:
                for o, tt, comp_name, root, mode in env_of(bundle, off):
                    if mode == "asset" and comp_name.startswith(prefix):
                        add(bundle, off, comp_name, root, mode)
            except Exception as e:
                sys.stderr.write("[cloth] 段 %s@%d 解析失败：%s\n" % (bundle, off, e))
                continue

    if info:
        for t in info.get("targets", []):
            _off = t["offset"]
            try:
                for o, tt, comp_name, root, mode in env_of(t["bundle"], _off):
                    if mode == "prefab" and comp_name.startswith("MagicaCloth("):
                        add(t["bundle"], _off, comp_name, root, mode,
                            t.get("kind") or "prefab")
            except Exception as e:
                sys.stderr.write("[cloth] 预制体段 %s@%d 解析失败：%s\n"
                                 % (t["bundle"], _off, e))
                continue

    out = []
    for key in sorted(logical, key=lambda x: (x[0], x[1], x[2])):
        item = logical[key]
        copies = item["copies"]
        # 兜底再滤一次：磁盘里旧缓存/旧值表可能还带着内置归档的副本
        copies = [c for c in copies if not _is_builtin_archive(c.get("bundle") or "")]
        if not copies:
            continue
        # 更新层优先：同一个组件两层都有时，只改游戏真正读的那份。
        # 流式包(StreamingAssets)是独立的一套清单（自带更旧的版本号），
        # 混在一起改会改错 manifest，所以这里仍然只取常驻包那份。
        if any(c["root"] == 0 for c in copies):
            copies = [c for c in copies if c["root"] == 0]
        # 副本全改：资产包那份和预制体内联那份都要写。
        # 实测普攻吃的是预制体里那份（改战斗预制体生效），只改资产会在游戏里
        # 看不出变化，所以战斗副本全写。**技能过场那份不写**：
        # 手册 19.4 实测大招渲染用的是战斗预制体，过场专用预制体没被加载，
        # 改它毫无反馈，白写两个 5MB 大包（安装时间翻倍）。
        combat = [c for c in copies if c.get("origin") != "cutin"]
        if combat:
            copies = combat
        item["copies"] = copies
        # 值表里记的是"当前装着的值"，优先于备份里的出厂值，否则重开面板会看到原版
        patches = load_patches()
        for c in copies:
            entry = patches.get("%s|%d|%s" % (c["bundle"], c["off"], c["name"]))
            if entry and c is copies[0]:
                item["params"] = dict(item["params"], **entry)
        # 出厂值必须来自**原始备份**：写完补丁之后现包里的参数已经是用户的值，
        # 再拿现包当"出厂值"，对比/还原/补丁表就全是自己跟自己比
        # （用户实测："我调的值和出厂值用对比选项，两者没有区别"）。
        for c in copies:
            try:
                k2 = "%s|%d|%s" % (c["bundle"], c["off"], c["name"])
            except Exception:
                continue
            if k2 in patches:
                fv2 = _defaults_for(k2)
                if fv2:
                    item["defaults"] = fv2
                break
        item["char"] = char
        item["label"] = label_of(char, item["kind"], item["mesh"], item["suffix"])
        item["sources"] = sorted({c["mode"] for c in copies})
        out.append(item)
    return out


def read_params(root):
    res = {}
    for key, path in PARAMS.items():
        v, ok = ct.get_path(root, path)
        if ok:
            res[key] = v
    return res


def act_components(req):
    char = req.get("char")
    if not char:
        return {"ok": False, "error": "缺少 char"}
    try:
        comps = components_of(char)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "char": char, "components": comps}


# ---- 硬规则：这些组合会让物理"看起来正常但完全不动"，一律纠正 ----
# 来源：2026-12-02 实测（springUse=0 两次导致物理全失效；useCurve=1 覆盖数值；
# damping=0 抖不停；moveLimit 默认 1.0 低于走路速度会丢动量）。
# 只强制真正会让物理失效的东西；数值类一律尊重用户（区间见前端 SLIDERS）
_SAFE_FORCED = {"springUse": 1}
# 出厂默认值本身就是坑：moveLimit 1.0 低于步行速度会丢动量，particleLimit 4.0 太紧。
# 只在"用户没动、还是出厂默认"时抬到安全值；用户自己写了别的值就原样尊重。
_SAFE_BUMP = {"moveLimit": (1.0, 5.0), "particleLimit": (4.0, 12.0)}
# 区间必须和前端面板一致，否则会出现"拖到 0.002 装进去变成 0.01"的静默改动
_SAFE_RANGE = {"damping": (0.0, 1.0), "springPower": (0.001, 0.2),
               "springLimit": (0.0, 1.0), "radius": (0.0, 0.2),
               "blendWeight": (0.0, 1.0), "angleRestore": (0.0, 1.0)}


def _sanitize_params(params):
    """把会失效/不稳定的组合纠正好，返回 (新参数, 纠正说明列表)。"""
    if not params:
        return params, []
    out = dict(params)
    fixes = []
    for key, value in _SAFE_FORCED.items():
        if key in out and out[key] != value:
            fixes.append("%s %s→%s" % (key, out[key], value))
            out[key] = value
    for key, (stock, safe) in _SAFE_BUMP.items():
        if key not in out:
            continue
        try:
            v = float(out[key])
        except (TypeError, ValueError):
            continue
        if abs(v - stock) < 1e-9:
            fixes.append("%s %s→%s（出厂默认会丢动量）" % (key, v, safe))
            out[key] = safe
    for key, (lo, hi) in _SAFE_RANGE.items():
        if key not in out:
            continue
        try:
            v = float(out[key])
        except (TypeError, ValueError):
            continue
        c = min(hi, max(lo, v))
        if c != v:
            fixes.append("%s %s→%s" % (key, v, c))
            out[key] = c
    # 只要开了角度回正，就必须真的启用它（否则数值再高也不生效）
    if out.get("angleRestore", 0) and not out.get("useAngleRestore"):
        fixes.append("useAngleRestore 0→1（angleRestore>0 时必须启用）")
        out["useAngleRestore"] = 1
    # 布料类型是枚举：必须是整数，且只认游戏里真实出现过的值。
    # 写错值最轻的表现是组件不初始化（物理整体失效），所以宁可拒绝也不能猜。
    if "clothType" in out:
        try:
            want = int(round(float(out["clothType"])))
        except (TypeError, ValueError):
            want = None
        if want not in CLOTH_TYPES:
            fixes.append("clothType %r 不是已知类型，已忽略" % (out.get("clothType"),))
            out.pop("clothType", None)
        else:
            if out["clothType"] != want:
                fixes.append("clothType %r→%d" % (out["clothType"], want))
            out["clothType"] = want
    return out, fixes


_LAST_FIXES = []


def _params_for(req, name, suffix, comp=None):
    groups = req.get("groups") or {}
    raw = groups.get(name) or groups.get(suffix) or req.get("params") or {}
    from_table = None
    if not raw and comp is not None:
        # 没带参数 = "按当前表里的值重做一遍"（点智能安装但没改任何东西）。
        # 必须按 (包, 偏移, 组件全名) 精确回查：只按后缀找会匹配到别的包/别的角色
        # 同名组件，把别人的参数写进来（实测把预览副本的 QZ 值写进了战斗副本）。
        try:
            table = load_patches()
            for cp in comp.get("copies") or []:
                key = "%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
                if key in table:
                    raw = from_table = table[key]
                    break
        except Exception:
            raw = {}
    if not raw:
        # 表里也没有这条 = 这个组件本来就不改，直接返回空。
        # 交给 _sanitize_params 会把"强制安全值"当成用户设置写进去。
        return {}
    if raw is from_table:
        # 表里的值已经是"要装进游戏的样子"，不能再跑一遍强制安全值：
        # 否则同一份表，按组件渲染和按包渲染会得到两份不同的字节（差 16 字节），
        # 每点一次安装都像在变。
        return {k: v for k, v in raw.items()
                if k in PARAMS or (isinstance(k, str) and k.startswith("@"))}
    clean, fixes = _sanitize_params(raw)
    if fixes:
        for f in fixes:
            if f not in _LAST_FIXES:
                _LAST_FIXES.append(f)
    return clean


def _wanted(name, suffix, targets):
    if not targets:
        return True
    if name in targets:
        return True
    return suffix.upper() in {t.upper() for t in targets if len(t) <= 4}



_WARNED_BACKUP = {}
_LAST_SKIPPED = []       # 本轮因为"该布型没有这个字段"而跳过的键
_LAST_MISSING = []       # 本轮"字段压根不存在于组件里"的键（真失败，不是幂等）
_LAST_SAME = []          # 本轮"请求值和当前值本来就一样"的组件（幂等，不算失败）


_DUP_WARNED = set()


_WARN_ONCE = set()


def _warn_once(tag, msg):
    if tag in _WARN_ONCE:
        return
    _WARN_ONCE.add(tag)
    sys.stderr.write("[cloth_api] 警告：%s\n" % msg)


def _blob_positions(data, raw, comp_name=""):
    """返回 raw 在 data 里所有出现位置。

    正常只有一个；库里若有两个字节完全相同的 MagicaCloth 组件，`find()` 永远
    返回第一个——改 A 会写到 B 上，而且不报错。这种情况把每一处都写一遍
    （它们本来就一模一样），同时记一条告警让人知道。
    """
    out = []
    start = 0
    while True:
        pos = data.find(raw, start)
        if pos < 0:
            break
        out.append(pos)
        start = pos + 1
    if len(out) > 1 and comp_name not in _DUP_WARNED:
        _DUP_WARNED.add(comp_name)
        sys.stderr.write("[cloth_api] 注意：%s 的原始数据在同一段里出现 %d 次，"
                         "已同时写入\n" % (comp_name, len(out)))
    return out


def _apply_params(troot, params, comp_name=""):
    """把参数写进树。返回 (写入数, 跳过列表)。

    关键：不同布型的字段集合不一样——clothType=1（骨链）没有 springLimit /
    distance 这些网格布字段。以前只要有一个路径不存在就当整条记录失败，
    于是这个组件被静默跳过：改了参数、装了包、进游戏毫无变化。
    """
    applied, skipped, identical = 0, [], []
    for k, v in params.items():
        if isinstance(k, str) and k.startswith("@"):
            cpath, kind = _curve_op_path(k)
            if cpath is None:
                skipped.append(k)
                continue
            if kind == "int":
                try:
                    v = int(round(float(v)))
                except (TypeError, ValueError):
                    skipped.append(k)
                    continue
            _cur, ok = ct.get_path(troot, cpath)
            if not ok:
                skipped.append(k)
                continue
            if _set_if_different(troot, cpath, v):
                applied += 1
            else:
                skipped.append(k)
            continue
        path = PARAMS.get(k)
        if path is None:
            skipped.append(k)
            continue
        cur, ok = ct.get_path(troot, path)
        if not ok:
            skipped.append(k)
            _LAST_MISSING.append("%s:%s" % (comp_name or "?", k))
            continue
        if _set_if_different(troot, path, v):
            applied += 1
        else:
            skipped.append(k)
            identical.append(k)
    if params and not applied:
        skipped = list(params)
    if skipped:
        tag = "%s:%s" % (comp_name or "?", ",".join(skipped))
        if tag not in _LAST_SKIPPED:
            _LAST_SKIPPED.append(tag)
    if params and not applied and identical:
        tag = "%s:%d" % (comp_name or "?", len(identical))
        if tag not in _LAST_SAME:
            _LAST_SAME.append(tag)
    return applied, skipped


def _set_if_different(troot, path, value):
    """值本来就一样就别写——写进去浮点精度不同，字节变了块就压不回去。"""
    cur, ok = ct.get_path(troot, path)
    if not ok:
        return False
    if isinstance(cur, dict):
        cur = cur.get("value")
    if isinstance(cur, (int, float)) and isinstance(value, (int, float)):
        if abs(float(cur) - float(value)) < 1e-6:
            return True
    elif cur == value:
        return True
    ct.set_path(troot, path, value)
    return True

def _compute(req, dry):
    _LAST_FIXES.clear()
    _LAST_SKIPPED.clear()
    char = req.get("char")
    targets = list(req.get("targets") or [])
    if not char:
        return None, {"ok": False, "error": "缺少 char"}

    comps = components_of(char)
    picked = [c for c in comps if _wanted(c["name"], c["suffix"], targets)]
    picked = [c for c in picked if _params_for(req, c["name"], c["suffix"], c)]
    if not picked:
        return None, {"ok": False, "error": "没有匹配到组件"}

    by_part = {}
    hit = 0
    for c in picked:
        params = _params_for(req, c["name"], c["suffix"], c)
        for cp in c["copies"]:
            by_part.setdefault((cp["bundle"], cp["off"]), []).append((cp, params, c["suffix"]))
            hit += 1

    outputs = {}
    blocks = []
    agg = {"comp_missing": [], "no_baseline": 0, "no_positions": 0}
    _LAST_MISSING.clear()
    _LAST_SAME.clear()
    for (bundle, off), items in by_part.items():
        src = base(bundle)
        d = outputs.get(bundle) or bytearray(src)
        outputs[bundle] = d
        h, metas, data = part_of(bundle, off)
        raw = bytearray(data)
        local = 0
        touched = set()
        for cp, params, suffix in items:
            comp = None
            for o, tt, comp_name, root, mode in env_of(bundle, off):
                if comp_name == cp["name"]:
                    comp = (o, tt, root)
                    break
            if comp is None:
                agg["comp_missing"].append(cp["name"])
                continue
            o, tt, _root = comp
            tree = copy.deepcopy(tt)
            troot = tree.get("clothSerializeData") or tree.get("serializeData")
            applied, _skipped = _apply_params(troot, params, cp["name"])
            if not applied:
                continue
            base_raw = _BASELINE.get((bundle, off, cp["name"]))
            if base_raw is None:
                agg["no_baseline"] += 1
                continue
            positions = _blob_positions(data, base_raw, cp["name"])
            if not positions:
                agg["no_positions"] += 1
                continue
            rn = o.save_typetree(tree)
            if len(rn) != len(base_raw):
                raise GROW.GrowError(
                    "%s 写入后长度变了 %d -> %d（会破坏块布局）"
                    % (cp["name"], len(base_raw), len(rn)))
            for pos in positions:
                raw[pos:pos + len(base_raw)] = rn
            local += 1
            touched.add(suffix)
        if not local:
            continue

        enc = F.Encryptor(src, h["hdr_end"])
        cur = 0
        for (i, us, cs, fl, bp) in metas:
            seg = bytes(raw[cur:cur + us])
            orig = bytes(data[cur:cur + us])
            cur += us
            if seg == orig:
                continue
            if not ((fl & 0x100) and (fl & 0x3F) in (2, 3)):
                return None, {"ok": False, "error": "块 %d 未压缩" % i}
            natural = len(lb.compress(seg, store_size=False,
                                      mode="high_compression", compression=12))
            headroom = cs - natural
            blocks.append({"block": i, "bundle": bundle, "part": off, "cs": cs,
                           "used": natural, "headroom": headroom,
                           "suffixes": sorted(touched), "ok": headroom >= 0})
            if dry or headroom < 0:
                continue
            c = ct.fit_lz4(seg, cs, orig)
            if c is None:
                blocks[-1]["ok"] = False
                blocks[-1]["headroom"] = -1
                continue
            d[bp:bp + cs] = enc.enc(c, i)

    if not blocks and by_part:
        hard = list(agg["comp_missing"]) + list(_LAST_MISSING)
        if agg["no_baseline"] or agg["no_positions"]:
            hard.append("找不到原始字节 %d 处、定位不到 %d 处"
                        % (agg["no_baseline"], agg["no_positions"]))
        if hard:
            return None, {"ok": False, "hit": hit, "changedBlocks": 0,
                          "error": "值表命中 %d 个副本，但一个字段都没写进去：%s"
                                   % (hit, "；".join(str(x) for x in hard[:4])),
                          "missing": hard[:12],
                          "skipped": list(_LAST_SKIPPED)}
        res = {"ok": True, "hit": hit, "changedBlocks": 0, "capacity": 0,
               "used": 0, "spare": None, "blocks": [], "bundles": sorted(outputs),
               "fixes": list(_LAST_FIXES), "skipped": list(_LAST_SKIPPED),
               "noop": True, "same": list(_LAST_SAME)}
        return None if dry else outputs, res

    spare = min((b["headroom"] for b in blocks), default=None)
    res = {"ok": True, "hit": hit, "changedBlocks": len(blocks),
           "capacity": sum(b["cs"] for b in blocks),
           "used": sum(b["used"] for b in blocks),
           "spare": spare, "blocks": blocks,
           "bundles": sorted({b["bundle"] for b in blocks}),
           "fixes": list(_LAST_FIXES), "skipped": list(_LAST_SKIPPED)}
    if dry:
        return None, res
    return outputs, res


def act_budget(req):
    return _compute(req, True)[1]


PATCHES_BACKUP_KEEP = 20


def _backup_patches(reason):
    """动值表之前先存一份到 output/。

    `整体还原` 会直接删掉 patches.json，`还原该组` 会把行改写出厂值——两种都
    不可逆，2026-12-04 就因为整表被清丢过调参。这里只留最近 20 份，避免堆满。
    """
    try:
        if not os.path.exists(PATCHES_FILE):
            return None
        with open(PATCHES_FILE, "rb") as f:
            raw = f.read()
        if not raw.strip():
            return None
        try:
            if not json.loads(raw.decode("utf-8")):
                return None                      # 空表不值得存
        except Exception:
            pass
        os.makedirs(OUT_DIR, exist_ok=True)
        name = "patches_backup_%s_%s.json" % (
            reason, datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        path = os.path.join(OUT_DIR, name)
        with open(path, "wb") as f:
            f.write(raw)
        olds = sorted(x for x in os.listdir(OUT_DIR)
                      if x.startswith("patches_backup_%s_" % reason) and x.endswith(".json"))
        for x in olds[:-PATCHES_BACKUP_KEEP]:
            try:
                os.remove(os.path.join(OUT_DIR, x))
            except OSError:
                pass
        return path
    except Exception:
        return None


def load_patches():
    if not os.path.exists(PATCHES_FILE):
        return {}
    try:
        with open(PATCHES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


LEDGER_FILE = os.path.join(OUT_DIR, "ledger.jsonl")
WRITE_LOG = os.path.join(OUT_DIR, "write_log.jsonl")


def _append_jsonl(path, rows):
    """追加写：账本只增不改。写失败绝不打断主流程（记录比数据次要）。"""
    if not rows:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception as e:
        sys.stderr.write("[cloth_api] 写 %s 失败：%s\n" % (os.path.basename(path), e))


def read_ledger(limit=None):
    """读账本（最后 limit 条）。坏了就跳过坏行，不影响别的。"""
    if not os.path.exists(LEDGER_FILE):
        return []
    out = []
    with open(LEDGER_FILE, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out[-limit:] if limit else out


def _ledger_diff(old, new, reason, char):
    """把"这次改了哪些值"按字段记进账本。"""
    when = datetime.datetime.now().isoformat(timespec="seconds")
    rows = []
    for key in sorted(set(old) | set(new)):
        a = old.get(key) or {}
        b = new.get(key) or {}
        if a == b:
            continue
        if not b:
            rows.append({"t": when, "kind": "drop", "reason": reason, "char": char,
                         "key": key, "before": a})
            continue
        diff = {k: [a.get(k), b[k]] for k in sorted(set(a) | set(b))
                if k not in a or k not in b or a.get(k) != b[k]}
        if diff:
            rows.append({"t": when, "kind": "set", "reason": reason, "char": char,
                         "key": key, "fields": diff})
    return rows


def remap_patch_offsets(name, old_bytes, new_bytes):
    """写包之后把补丁表里这个包的段偏移换成新偏移。

    段重新切过以后，表里 "%s|旧偏移|组件名" 这种键就指向空气了，
    下次安装会拿旧偏移去渲染，直接报"偏移 N 不是 UnityFS 段"。
    """
    old_parts = [o for o, _h in F.iter_parts(old_bytes)]
    old_idx = {o: i for i, o in enumerate(old_parts)}
    new_parts = [o for o, _h in F.iter_parts(new_bytes)]
    try:
        table = load_patches()
    except Exception:
        return 0
    fresh, moved, dropped = {}, 0, 0
    for key, val in table.items():
        parts3 = key.split("|", 2)
        if len(parts3) != 3 or parts3[0] != name:
            fresh[key] = val
            continue
        try:
            i = old_idx.get(int(parts3[1]))
        except ValueError:
            i = None
        if i is None or i >= len(new_parts):
            dropped += 1                      # 对不上段：这条记录作废
            continue
        nkey = "%s|%d|%s" % (name, new_parts[i], parts3[2])
        if nkey != key:
            moved += 1
        fresh[nkey] = val
    if moved or dropped:
        save_patches(fresh, reason="remap", char="")
    return moved + dropped


def save_patches(data, reason="", char=""):
    # 先记账再落表：万一落表失败，账本里至少有"本来要改成什么"
    try:
        _append_jsonl(LEDGER_FILE, _ledger_diff(load_patches(), data, reason, char))
    except Exception:
        pass
    _GEO_CACHE.clear()
    tmp = PATCHES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, PATCHES_FILE)


def log_write(entry):
    """一次真正的写入（装进游戏）记一条：谁、哪个包、扩了多少、md5、结果。"""
    row = {"t": datetime.datetime.now().isoformat(timespec="seconds")}
    row.update(entry)
    _append_jsonl(WRITE_LOG, [row])


def _name_owned_by(comp_name, system):
    """这个组件是不是**该角色自己的**（共享包里别的角色的组件不算）。

    2z58 这种包一个包里塞了好几个角色的资产，只按 mesh 名（cloth_014）过滤会
    把 1_05 的胸算成 1_04 的——"还原 108001"就把 107002 一起改了（用户实测）。
    资产组件名带 ast_<体系>_ 前缀；预制体内联那份是 MagicaCloth(fbx_04_...)，
    取 fbx 后面的两位和体系号比。认不出来的就放行，交给后面的 mesh 过滤。
    """
    if comp_name.startswith("ast_"):
        return comp_name.startswith("ast_%s_" % system)
    m = re.search(r"fbx_(\d+)_", comp_name)
    if m:
        return m.group(1) == str(system).split("_")[-1]
    return True


def _entries_for(char):
    """值表里属于这个角色的条目：{"bundle|off|name": {...}}"""
    chars = load_chars()
    info = chars.get(char)
    if info is None:
        system, allowed = char, None
    else:
        system = info["system"]
        allowed = {"cloth": set(info.get("cloth", [])),
                   "hair": set(info.get("hair", []))}
    out = {}
    for key, entry in load_patches().items():
        bundle, off, name = key.split("|", 2)
        if not _name_owned_by(name, system):
            continue
        m = MESH_RE.search(name)
        kind, mesh = (m.group(1), m.group(2)) if m else ("cloth", "")
        if allowed is not None and mesh not in allowed[kind]:
            continue
        if system not in load_index().get(bundle, {}).get("chars", []) and \
                system not in name:
            continue
        out[key] = entry
    return out



_ORIG_OFF_CACHE = {}


def _orig_offset(bundle, off):
    """现包里的段偏移 -> 原始备份里的段偏移。

    值表在每次写包之后都被 remap_patch_offsets 换成**新偏移**，包一旦扩容过，
    这个偏移在原始备份里根本不存在，直接拿它去 env_of_src 会报
    "偏移 N 不是 UnityFS 段"（实测：还原时出厂值全读不出，于是把行删了）。
    """
    key = bundle
    try:
        bp = bundle_path(bundle)
        st = os.stat(bp)
        sig = (st.st_size, st.st_mtime_ns)
        hit = _ORIG_OFF_CACHE.get(key)
        if hit and hit[0] == sig:
            return hit[1].get(off, off)
        with open(bp, "rb") as f:
            cur = f.read()
        table = {}
        try:
            for o_off, n_off in off_map_pristine_to(cur, bundle).items():
                table[n_off] = o_off
        except Exception:
            table = {}
        _ORIG_OFF_CACHE[key] = (sig, table)
        return table.get(off, off)
    except Exception:
        return off


def _defaults_for(key):
    """从**原始备份**里读这个组件的出厂参数。

    以前这里读的是现包（env_of），打完补丁后现包就是用户的值，于是
    "出厂值"变成了"当前值"：对比选项两边一样、还原按钮还原成自己。
    """
    bundle, off, comp_name = key.split("|", 2)
    try:
        bpath = backup_path(bundle)
        if os.path.exists(bpath):
            # env_of_src 要的是**字节**，不是路径：传路径时 read_header 拿不到段头，
            # 直接报"偏移 N 不是 UnityFS 段"，出厂值读不出来 → 还原时把行删了（实测）。
            comps, _baseline = env_of_src(base(bundle), _orig_offset(bundle, int(off)),
                                          "orig:" + bundle)
            for c in comps:
                if c[2] == comp_name:
                    return read_params(c[3])
        for c in env_of(bundle, int(off)):
            if c[2] == comp_name:
                return read_params(c[3])
    except Exception as e:                 # 读不到出厂值不该让整条流程崩，但必须说清楚
        sys.stderr.write("[warn] 读 %s 的出厂参数失败：%s: %s\n"
                         % (key, type(e).__name__, e))
    return {}

def _render(name, entries, src, dry=False, off_map=None, skip_offsets=(),
            collect_plain=False, tag="orig"):
    """原始底稿 + 值表 -> 新包字节（render_bundle 的内核，可换底稿）。

    src          : 底稿字节。默认是原始备份；扩段后传"已经拉长过的 .r"。
    off_map      : {旧段偏移: 新段偏移}。扩段会把后面的段整体后移，而值表里的
                   key 用的还是原始偏移，所以定位段数据时要用新偏移。
    skip_offsets : 旧段偏移集合。这些段已经由 `_write_segment` 重切块写好了，
                   这里不再重复渲染（否则会被旧的块表 cs 卡住）。
    collect_plain: 顺便把"打好补丁的整段明文流"带出来，重切块要用。

    返回 (data|None, blocks, info, plains)。
    """
    src = bytes(src)
    marks = {}
    for key in entries:
        bundle, off, comp_name = key.split("|", 2)
        if bundle == name:
            marks.setdefault(int(off), []).append(comp_name)
    plains = {}
    if not marks:
        return (None if dry else bytearray(src)), [], {"ok": True, "blocks": [],
                                                        "spare": None}, plains

    d = bytearray(src)
    blocks = []
    agg = {"comp_missing": [], "no_baseline": 0, "no_positions": 0}
    _LAST_MISSING.clear()
    _LAST_SAME.clear()
    for off, names in sorted(marks.items()):
        if off in skip_offsets:
            continue
        new_off = off_map.get(off, off) if off_map else off
        # 段内明文和原始备份完全一样（扩段只在段尾插 0），但块的绝对位置 bp
        # 会随段整体后移，所以按新偏移重新解一遍。
        h = F.read_header(src, new_off)
        if h is None:
            return None, blocks, {"ok": False, "error": "偏移 %d 不是 UnityFS 段" % new_off}, plains
        _u, metas, data = F._part_bytes_and_blocks(src, h)
        raw = bytearray(data)
        # 组件位置和原始字节都要从**同一份底稿**取：底稿是现包时，
        # 明文里躺着的是上次改过的值，.orig 的 baseline 在这里根本对不上
        _comps, _baselines = env_of_src(src, new_off, tag)
        cur_comps = {c[2]: c for c in _comps}
        local = 0
        for comp_name in names:
            comp = cur_comps.get(comp_name)
            if comp is None:
                agg["comp_missing"].append(comp_name)
                continue
            o, tt, _n, _r, _m = comp
            entry = entries.get("%s|%d|%s" % (name, off, comp_name))
            if not entry:
                continue
            tree = copy.deepcopy(tt)
            troot = tree.get("clothSerializeData") or tree.get("serializeData")
            applied, _skipped = _apply_params(troot, entry, comp_name)
            if not applied:
                continue
            base_raw = _baselines.get(comp_name)
            if base_raw is None:
                agg["no_baseline"] += 1
                continue
            positions = _blob_positions(data, base_raw, comp_name)
            if not positions:
                agg["no_positions"] += 1
                continue
            rn = o.save_typetree(tree)
            if len(rn) != len(base_raw):
                raise GROW.GrowError(
                    "%s 写入后长度变了 %d -> %d（会破坏块布局）"
                    % (comp_name, len(base_raw), len(rn)))
            for pos in positions:
                raw[pos:pos + len(base_raw)] = rn
            local += 1
        if not local:
            continue
        if collect_plain:
            plains[off] = bytes(raw)

        enc = F.Encryptor(src, h["hdr_end"])
        cur = 0
        for (i, us, cs, fl, bp) in metas:
            seg = bytes(raw[cur:cur + us])
            orig = bytes(data[cur:cur + us])
            cur += us
            if seg == orig:
                continue
            if not ((fl & 0x100) and (fl & 0x3F) in (2, 3)):
                return None, blocks, {"ok": False, "error": "块 %d 未压缩" % i}, plains
            natural = len(lb.compress(seg, store_size=False,
                                      mode="high_compression", compression=12))
            headroom = cs - natural
            blocks.append({"block": i, "bundle": name, "part": off, "cs": cs,
                           "used": natural, "headroom": headroom,
                           "suffixes": sorted({n.rsplit("_", 1)[-1] for n in names}),
                           "ok": headroom >= 0})
            if dry or headroom < 0:
                continue
            c = ct.fit_lz4(seg, cs, orig)
            if c is None:
                blocks[-1]["ok"] = False
                blocks[-1]["headroom"] = -1
                continue
            d[bp:bp + cs] = enc.enc(c, i)

    # 值表里明明有这一批组件、却一个块都没变——必须报错，不能当成功。
    # 例外只有一种：请求值和现包里的值本来就一样（幂等重装），此时 _LAST_SAME 有内容。
    if not blocks and marks:
        hard = list(agg["comp_missing"]) + list(_LAST_MISSING)
        if agg["no_baseline"] or agg["no_positions"]:
            hard.append("找不到原始字节 %d 处、定位不到 %d 处"
                        % (agg["no_baseline"], agg["no_positions"]))
        if hard:
            info = {"ok": False, "blocks": [], "spare": None, "changedBlocks": 0,
                    "error": "值表命中 %d 个组件，但一个字段都没写进去：%s"
                             % (sum(len(v) for v in marks.values()),
                                "；".join(str(x) for x in hard[:4])),
                    "missing": hard[:12]}
            return None, blocks, info, plains
        info = {"ok": True, "blocks": [], "spare": None, "changedBlocks": 0,
                "noop": True, "same": list(_LAST_SAME)}
        return (None if dry else d), blocks, info, plains

    spare = min((b["headroom"] for b in blocks), default=None)
    info = {"ok": True, "blocks": blocks, "spare": spare,
            "changedBlocks": len(blocks),
            "capacity": sum(b["cs"] for b in blocks),
            "used": sum(b["used"] for b in blocks)}
    return (None if dry else d), blocks, info, plains


def render_bundle(name, entries, dry=False, src=None, tag=None):
    """底稿 + 值表 -> 新包字节。底稿默认是**游戏里现在这张包**。dry 只算块余量。

    底稿用现包以后，值表里"没有行"的组件保持现包里已有的值（原样字节），
    这就是"值表丢行不会擦掉别人"的根子。要重新按原始备份重算（重装值表补丁），
    显式传 src=base(name)。
    """
    if src is None:
        tag, src = live(name)
    tag = tag if tag and tag != "orig" else _tag_of(src)
    off_map = off_map_pristine_to(src, name)
    data, blocks, info, _plains = _render(name, entries, src, dry=dry,
                                          off_map=off_map, tag=tag or "orig")
    return data, blocks, info


def _char_bundles_of(char):
    comps = components_of(char) if char else []
    return sorted({cp["bundle"] for c in comps for cp in c["copies"]})


def act_apply(req):
    char = req.get("char")
    targets = list(req.get("targets") or [])
    comps = components_of(char) if char else []
    picked = [c for c in comps if _wanted(c["name"], c["suffix"], targets)]
    picked = [c for c in picked if _params_for(req, c["name"], c["suffix"], c)]
    if not picked:
        return {"ok": False, "error": "没有匹配到组件"}

    patches = load_patches()
    hit = 0
    for c in picked:
        params = _params_for(req, c["name"], c["suffix"], c)
        for cp in c["copies"]:
            key = "%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
            patches[key] = {k: v for k, v in params.items() if _is_param_key(k)}
            hit += 1

    groups = {}
    for key in patches:
        groups.setdefault(key.split("|", 2)[0], {})[key] = patches[key]

    all_blocks, outputs = [], {}
    for name, entries in groups.items():
        _ensure_backup(name)
        data, blocks, info = render_bundle(name, entries)
        if data is None:
            return {"ok": False, "error": info.get("error", "渲染失败")}
        all_blocks += blocks
        outputs[name] = data

    bad = [b for b in all_blocks if not b["ok"]]
    spare = min((b["headroom"] for b in all_blocks), default=None)
    res = {"ok": True, "hit": hit, "changedBlocks": len(all_blocks),
           "capacity": sum(b["cs"] for b in all_blocks),
           "used": sum(b["used"] for b in all_blocks),
           "spare": spare, "blocks": all_blocks,
           "bundles": sorted(outputs)}
    if bad:
        res["ok"] = False
        res["error"] = "压不进原长度：%d 个块超了，最紧的差 %d 字节" % (
            len(bad), -min(b["headroom"] for b in bad))
        return res

    os.makedirs(OUT_DIR, exist_ok=True)
    written = []
    for name, data in outputs.items():
        with open(output_path(name), "wb") as f:
            f.write(data)
        written.append({"name": name, "md5": md5(bytes(data))})
    res["outputs"] = written
    res["md5"] = written[0]["md5"] if len(written) == 1 else None
    res["installed"] = False
    if req.get("install"):
        # 等长这条路以前只拷 .r、不刷 manifest 里的 CRC（游戏会认为包坏了），
        # 而且跟扩容路径是两套语义。现在统一走扩容路径：它带 CRC + 清单合并 + 回滚。
        return act_apply_grow(req)
    return res


# ---------------------------------------------------------------- 联合适配
#
# 压缩是按「块」整体做的：一个块里只要有几字节的改动破坏了长匹配，整块就变大。
# 反过来说，把同一个块里的多个组件改成**同一套圆整值**，反而常常能压得比原来更小。
# applyFit 就是利用这一点：先把用户想要的值摆上去，块压不进就牺牲块里优先级低的
# 组件（非 XX / 非 QZ）去换取空间，XX 的值永远保持用户给的那套。

# 优先级：数字越小越该保。XX=胸，QZ 次之，其余（ED/WB/DZ/LH/BJ/CF/XZ/ZZ/KZ…）都是捐赠者。
KEEP_RANK = {"XX": 0, "QZ": 1}

# 候选 b)：整套「圆整」值。同一个块里的捐赠者一起换成同一套，压缩率最好。
ROUND_VALUES = {
    "blendWeight": [0.2, 0.3, 0.4],
    "damping": [0.2, 0.3],
    "distance": [0.5, 1.0],
    "gravity": [0, 1, 2, 5],
    "angleRestore": [0.2, 0.4],
    "attenuation": [0.6],
    "smoothing": [0.4],
    "tether": [0.1],
    "friction": [0.2],
}

# 候选 d)：整套圆整值都救不了时，单个参数在阶梯上微调（按离用户值近的优先）。
TUNE_LADDER = [0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.5, 0.6, 0.75, 1.0]
GRAVITY_LADDER = [0, 1, 2, 3, 5, 7, 9.8, 10]

PARAM_ORDER = ["blendWeight", "damping", "distance", "gravity", "angleRestore",
               "attenuation", "smoothing", "tether", "friction"]


def _keep_rank(suffix):
    return KEEP_RANK.get((suffix or "").upper(), 9)


def _same_vec(a, b):
    if not a or not b:
        return not a and not b
    keys = set(a) | set(b)
    for k in keys:
        if k not in a or k not in b:
            return False
        try:
            if abs(float(a[k]) - float(b[k])) > 1e-9:
                return False
        except (TypeError, ValueError):
            if a[k] != b[k]:
                return False
    return True


def _round_vectors():
    keys = list(ROUND_VALUES)
    out = []
    for combo in itertools.product(*(ROUND_VALUES[k] for k in keys)):
        out.append(dict(zip(keys, combo)))
    return out


ROUND_VECTORS = _round_vectors()


def _split_key(key):
    bundle, off, name = key.split("|", 2)
    return bundle, int(off), name


def _fit_screen(bundle, off, entries, exact=False):
    """只渲染一个块，返回 (是否需要改动, 最小余量, 是否真的能补到原长)。

    exact=True 时走非 dry 渲染，会把 LZ4 补齐也跑一遍——余量 >= 0 不等于一定补得上，
    fade 的 fit_lz4 只能在有限的 match 里拆字面量，实测确实有「+0 但补不上」的块。
    """
    part = {}
    for key, val in entries.items():
        b, o, _n = _split_key(key)
        if b == bundle and o == off:
            part[key] = val
    if not part:
        return False, None, True
    _data, blocks, info = render_bundle(bundle, part, dry=not exact)
    if info.get("ok") is False:
        return True, -10 ** 9, False     # 块根本没压缩，救不了
    if not blocks:
        return False, None, True         # 一个字节都没变，本来就不用写
    headroom = min(b["headroom"] for b in blocks)
    exact_ok = all(b["ok"] for b in blocks) if exact else True
    return True, headroom, exact_ok


def _fit_candidates(donors, values, defaults_of, ref):
    """按 a) 出厂默认 → b) 整套圆整值 → c) 统一向量 → d) 单参数微调 产出候选。"""
    if not donors:
        return
    # a) 退回出厂默认（= 原始字节，代价最小，但组件也就没改了）
    cand = {}
    for key in donors:
        d = defaults_of(key)
        cand[key] = dict(d) if d else None
    if any(cand.values()):
        yield "default", cand
    # b) 整套圆整值，整块捐赠者共用一套
    for vec in ROUND_VECTORS:
        yield "round", {key: dict(vec) for key in donors}
    # c) 统一：捐赠者全部改用该块优先级最高组件的用户向量（整块一套值，压缩率最好）
    if ref:
        yield "unify", {key: dict(ref) for key in donors}
    # d) 单参数微调：只挪一个参数，尽量少动用户想要的曲线
    for param in PARAM_ORDER:
        base = ref.get(param) if ref else None
        if base is None:
            continue
        ladder = GRAVITY_LADDER if param == "gravity" else TUNE_LADDER
        for v in sorted(ladder, key=lambda x: abs(float(x) - float(base))):
            if abs(float(v) - float(base)) < 1e-9:
                continue
            yield ("tune:%s=%g" % (param, v),
                   {key: dict(values.get(key) or {}, **{param: v}) for key in donors})


def act_apply_fit(req):
    """和 act_apply 一样写补丁，但压不进时会牺牲同块里低优先级的组件来腾空间。

    优先级：XX（胸）> QZ > 其它后缀。XX 永远保持用户给的值；同一块里 XX 和 QZ
    同时存在时先牺牲除 QZ 外的组件，还不行再牺牲 QZ。
    """
    _LAST_SKIPPED.clear()
    char = req.get("char")
    if not char:
        return {"ok": False, "error": "缺少 char"}
    targets = list(req.get("targets") or [])
    try:
        comps = components_of(char)
    except Exception as e:
        return {"ok": False, "error": str(e)}

    picked = [c for c in comps if _wanted(c["name"], c["suffix"], targets)]
    picked = [c for c in picked if _params_for(req, c["name"], c["suffix"], c)]
    if not picked:
        return {"ok": False, "error": "没有匹配到组件"}

    base_table = load_patches()

    meta = {}                     # key -> 组件信息
    by_block = {}                 # (bundle, off) -> [key]
    for c in comps:
        for cp in c["copies"]:
            key = "%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
            meta[key] = {"name": c["name"], "suffix": (c.get("suffix") or "").upper(),
                         "label": c.get("label") or c["name"],
                         "bundle": cp["bundle"], "off": cp["off"]}
            by_block.setdefault((cp["bundle"], cp["off"]), []).append(key)

    want = {}                     # key -> 用户想要的值
    for c in picked:
        params = {k: v for k, v in
                  _params_for(req, c["name"], c["suffix"], c).items()
                  if _is_param_key(k)}
        for cp in c["copies"]:
            key = "%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
            want[key] = dict(params)

    defaults_cache = {}

    def defaults_of(key):
        if key not in defaults_cache:
            defaults_cache[key] = _defaults_for(key)
        return defaults_cache[key]

    target_blocks = sorted({(meta[k]["bundle"], meta[k]["off"]) for k in want})

    blocks = {}                   # (bundle, off) -> {key: 值} 或 None（整块放弃）
    sacrificed = []
    dropped = []
    failed = []
    attempts = 0

    for bkey in target_blocks:
        bundle, off = bkey
        keys = by_block[bkey]
        cur = {}
        for k in keys:
            if k in base_table:
                cur[k] = dict(base_table[k])
        for k in keys:
            if k in want:
                cur[k] = dict(want[k])

        changed, headroom, exact = _fit_screen(bundle, off, cur, exact=True)
        if not changed or (headroom >= 0 and exact):
            blocks[bkey] = cur          # 本来就压得进（或根本不用改）
            continue

        xx = [k for k in keys if meta[k]["suffix"] == "XX"]
        # 逐级放弃保护：先牺牲非 XX/非 QZ，再牺牲 QZ（没有 XX 时就是整块可动）
        rank = {k: _keep_rank(meta[k]["suffix"]) for k in keys}
        level1 = [k for k in keys if rank[k] > 1]
        level2 = [k for k in keys if rank[k] > 0]
        levels = []
        if level1:
            levels.append(level1)
        if level2 and level2 != level1:
            levels.append(level2)

        ref_key = None
        for k in sorted(keys, key=lambda k: (rank[k], k)):
            if k in want:
                ref_key = k
                break
        ref = dict(want[ref_key]) if ref_key else None

        values = {k: dict(cur.get(k) or defaults_of(k) or {}) for k in keys}

        accepted = None
        best = headroom
        for level in levels:
            for tag, cand in _fit_candidates(level, values, defaults_of, ref):
                attempts += 1
                trial = dict(cur)
                for k, v in cand.items():
                    if v is None:
                        trial.pop(k, None)
                    else:
                        trial[k] = dict(v)
                changed2, headroom2, _ = _fit_screen(bundle, off, trial)
                if headroom2 is not None and headroom2 > best:
                    best = headroom2
                if changed2 and headroom2 >= 0:
                    # 余量够了还得确认真的能补到原长（fit_lz4 只拆有限的 match）
                    _c, _h, exact2 = _fit_screen(bundle, off, trial, exact=True)
                    if exact2:
                        accepted = (tag, trial)
                        break
            if accepted:
                break

        if accepted:
            tag, trial = accepted
            blocks[bkey] = trial
            for k in keys:
                before = cur.get(k)
                after = trial.get(k)
                # 值表里没有条目 = 用出厂值；比较的是「实际生效值」，不是条目有没有
                before_eff = before if before is not None else defaults_of(k) or None
                after_eff = after if after is not None else defaults_of(k) or None
                if after_eff is not None and k in want and _same_vec(after_eff, want[k]):
                    continue           # 还是用户的值，不算牺牲
                if _same_vec(before_eff, after_eff):
                    continue
                item = {"name": meta[k]["name"],
                        "label": meta[k]["label"],
                        "suffix": meta[k]["suffix"],
                        "bundle": bundle, "off": off, "key": k,
                        "from": before_eff, "to": after_eff, "by": tag,
                        "targeted": k in want}
                sacrificed.append(item)
            continue

        if xx:
            failed.append({"bundle": bundle, "off": off,
                           "suffixes": sorted({meta[k]["suffix"] for k in keys}),
                           "headroom": best})
            blocks[bkey] = None
        else:
            # 整块都是捐赠者，没有必须保的组件：这块干脆不动，保持出厂值
            blocks[bkey] = None
            dropped.append({"bundle": bundle, "off": off, "headroom": best,
                            "components": [{"name": meta[k]["name"],
                                            "suffix": meta[k]["suffix"]} for k in keys]})

    if failed:
        worst = min(f["headroom"] for f in failed)
        reason = ("最紧的还差 %d 字节" % -worst) if worst < 0 else "余量够但补不到原长"
        return {"ok": False,
                "error": "保不住 XX：%d 个块塞不进（%s）" % (len(failed), reason),
                "char": char, "failed": failed, "sacrificed": sacrificed,
                "dropped": dropped, "attempts": attempts}

    table = dict(base_table)
    applied = []
    for bkey in target_blocks:
        bundle, off = bkey
        block = blocks.get(bkey)
        if block is None:
            for k in by_block[bkey]:
                table.pop(k, None)     # 放弃这个块 = 恢复原值
            continue
        if any(k in want for k in block):
            applied.append(bkey)
        for k, v in block.items():
            table[k] = v

    # 安全闸：XX 的值必须还是用户给的那套
    for k, v in want.items():
        if meta[k]["suffix"] == "XX" and not _same_vec(table.get(k), v):
            return {"ok": False, "char": char,
                    "error": "内部错误：XX 的值被改动了（%s）" % meta[k]["name"]}

    groups = {}
    for key, entry in table.items():
        groups.setdefault(key.split("|", 2)[0], {})[key] = entry

    outputs, all_blocks = {}, []
    for name, entries in groups.items():
        _ensure_backup(name)
        data, blks, info = render_bundle(name, entries)
        if data is None:
            return {"ok": False, "error": info.get("error", "渲染失败"),
                    "char": char, "sacrificed": sacrificed}
        outputs[name] = data
        all_blocks += blks

    bad = [b for b in all_blocks if not b["ok"]]
    spare = min((b["headroom"] for b in all_blocks), default=None)
    res = {"ok": True, "char": char, "hit": len(want),
           "changedBlocks": len(all_blocks),
           "capacity": sum(b["cs"] for b in all_blocks),
           "used": sum(b["used"] for b in all_blocks),
           "spare": spare, "blocks": all_blocks,
           "bundles": sorted(outputs),
           "sacrificed": sacrificed, "dropped": dropped,
           "attempts": attempts, "dry": bool(req.get("dry")),
           "installed": False}
    if bad:
        res["ok"] = False
        res["error"] = "压不进原长度：%d 个块超了，最紧的差 %d 字节" % (
            len(bad), -min(b["headroom"] for b in bad))
        return res
    if not applied:
        res["ok"] = False
        res["error"] = "这个角色没有块能塞下这组值，全部保持原样"
        return res

    if req.get("dry"):
        return res

    if req.get("install"):
        save_patches(table)
    os.makedirs(OUT_DIR, exist_ok=True)
    written = []
    for name, data in outputs.items():
        with open(output_path(name), "wb") as f:
            f.write(data)
        written.append({"name": name, "md5": md5(bytes(data))})
    res["outputs"] = written
    res["md5"] = written[0]["md5"] if len(written) == 1 else None
    if req.get("install"):
        for name in outputs:
            if _is_builtin_archive(name):    # 内置归档：不写游戏
                continue
            old_bytes = None
            try:
                with open(bundle_path(name), "rb") as f:
                    old_bytes = f.read()
            except Exception:
                pass
            shutil.copy2(output_path(name), bundle_path(name))
            if old_bytes:
                try:
                    remap_patch_offsets(name, old_bytes, bytes(outputs[name]))
                    note_patched(name, outputs[name])
                except Exception as e:
                    sys.stderr.write("[warn] 补丁表偏移重映射失败：%s\n" % e)
        res["installed"] = True
        drop_caches("install")
        drop_prefab_rows(set(outputs))
        # 值表只留"包里真的是这个数"的条目，别把牺牲/圆整过程中的中间值记下来
        try:
            res["tableSynced"] = sync_table_to_file(char)
        except Exception:
            pass
    return res


BACKUP_RECORD = os.path.join(DATA, "backup.json")


def _md5_bytes(data):
    return hashlib.md5(data).hexdigest()


def _md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _manifest_problems(names):
    """装完/还原后自检：段表、包大小、CRC、.hash 是否都和 manifest 对得上。

    这是"卡读取"的直接判据：YooAsset 只看 manifest。只要有一条对不上，
    游戏启动时就会把那个包删掉，表现就是卡加载（手册 §8 / §24）。
    """
    problems = []
    pkg = _game_pkg_dir()
    if not pkg:
        return ["没有配置游戏目录，无法自检"]
    mdir = os.path.join(pkg, "ManifestFiles")
    # 取最大的那个 .bytes：同目录里还有 ApplicationFootPrint.bytes（32 字节）这类小文件，
    # 按文件名排序会把它排到最后，一解析就报"manifest 只有 32 字节"。
    mans = [(os.path.getsize(os.path.join(mdir, f)), f)
            for f in os.listdir(mdir) if f.endswith(".bytes")] if os.path.isdir(mdir) else []
    mans = [c for c in mans if c[0] > 4096]
    if not mans:
        return ["ManifestFiles 里没有像样的 .bytes 清单"]
    man_path = os.path.join(mdir, max(mans)[1])
    return _problems_for(man_path, names)


def _problems_for(man_path, names):
    """拿指定这份清单去核这几个包（还原时要挑"和原始文件配套"的那份清单）。"""
    problems = []
    try:
        man = GROW.Manifest(man_path)
        by_idx = GROW._offsets_by_index(man)
    except Exception as e:
        return ["清单解析失败：%s" % e]
    # .hash 必须等于 md5(清单)
    try:
        hpath = man_path[:-len(".bytes")] + ".hash"
        if os.path.exists(hpath):
            want = md5file(man_path)
            got = open(hpath, "rb").read().decode("ascii", "replace").strip().lower()
            if got != want:
                problems.append("%s 与 md5(清单) 不符（%s vs %s）"
                                % (os.path.basename(hpath), got[:12], want[:12]))
    except Exception as e:
        problems.append("校验 .hash 失败：%s" % e)
    for name in names or []:
        try:
            path = bundle_path(name)
        except Exception:
            continue
        if not os.path.exists(path):
            problems.append("%s 不在游戏目录里" % name)
            continue
        try:
            data = open(path, "rb").read()
            real = [o for o, _h in F.iter_parts(data)]
            crc = zlib.crc32(data) & 0xFFFFFFFF
            hit = [i for i, rows in by_idx.items()
                   if [o for _r, o in rows] == real and man.bundle(i)[0] == len(data)]
            if not hit:
                sizes_here = {man.bundle(i)[0] for i in range(man.bundle_count)}
                if len(data) not in sizes_here:
                    problems.append("%s 是旧版本残留（%d 字节这份清单里没有），"
                                    "游戏不会读它" % (name, len(data)))
                    continue
                problems.append("%s 的段表/大小与清单不符" % name)
                continue
            if man.bundle(hit[0])[2] != crc:
                problems.append("%s 的 CRC 与清单不符" % name)
        except Exception as e:
            problems.append("%s 自检失败：%s" % (name, e))
    return problems


def load_backup_record():
    try:
        with open(BACKUP_RECORD, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_backup_record(rec):
    tmp = BACKUP_RECORD + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, BACKUP_RECORD)


def record_origin(names):
    """初始化跑完那一刻记下每个包的原始 md5——这是"出厂值"的唯一凭据。

    只认**第一次**看到的状态，绝不覆盖已有记录；已经有补丁记录的包直接跳过，
    因为那时候的文件可能已经被改过，把它的 md5 记成"原件"就是给自己挖坑。
    """
    rec = load_backup_record()
    patched = {k.split("|", 1)[0] for k in load_patches()}
    added, skipped = 0, []
    for name in sorted(set(names or [])):
        p = bundle_path(name)
        if not os.path.exists(p):
            continue
        if name in patched:
            skipped.append(name)
            continue
        if rec.get(name, {}).get("orig_md5"):
            continue
        rec[name] = {
            "orig_md5": _md5_file(p),
            "orig_size": os.path.getsize(p),
            "at": int(time.time()),
        }
        added += 1
    if added or skipped:
        save_backup_record(rec)
    return added, skipped


def backup_state(name):
    """能不能拿这个包开刀：返回 (ok, 说明)。

    规则只有一条：**必须有一份 md5 能对上的原件**，否则不写。
    宁可报错让人去修游戏，也不能把改过的文件当原件备份。
    """
    rec = load_backup_record().get(name) or {}
    bpath = backup_path(name)
    live = bundle_path(name)
    if not os.path.exists(live):
        return False, "包不在游戏目录里"
    live_md5 = _md5_file(live)
    orig = rec.get("orig_md5")
    if rec.get("needs_restore"):
        return False, ("这个包的原件丢了（上一次改完之后才做的备份）。"
                       "先用启动器校验修复、或从别的机器拷一份原件，再重新初始化")
    if os.path.exists(bpath):
        bmd5 = _md5_file(bpath)
        if orig and bmd5 != orig:
            return False, ("备份的 md5 和记录对不上（%s ≠ %s），备份被人覆盖过，不敢用"
                           % (bmd5[:8], orig[:8]))
        return True, "备份可用"
    if not orig:
        return False, ("没有这个包的原始记录（没跑过完整初始化？），"
                       "现在这份可能已经被改过，不能当原件备份")
    if live_md5 == orig:
        return True, "现包就是原件"
    if live_md5 == (rec.get("patched_md5") or ""):
        return False, ("原始备份丢了，现包是上一次改完的产物，"
                       "拿它当原件会把改过的值记成出厂值")
    return False, ("现包既不是初始化时的原件、也不是本工具改出来的"
                   "（游戏更新过？），重新初始化之后再改")


def _backup_verified(name, live):
    """扩容写盘前必须先有原件备份，而且必须是"初始化时记下的那份"。

    与 _ensure_backup 的区别：这里显式拿 live 路径来比对（扩容可能写到
    StreamingAssets 或测试目录），对不上就中止——绝不让改过的包冒充原件。
    """
    rec = load_backup_record().get(name) or {}
    orig = rec.get("orig_md5")
    bpath = backup_path(name)
    if not os.path.exists(live):
        raise GROW.GrowError("游戏目录里没有 %s" % live)
    if os.path.exists(bpath):
        if orig and _md5_file(bpath) != orig:
            raise GROW.GrowError("备份的 md5 和记录对不上（%s ≠ %s），备份被人覆盖过，不敢用"
                                 % (_md5_file(bpath)[:8], orig[:8]))
        return
    if not orig:
        raise GROW.GrowError("没有 %s 的原始记录（没跑过完整初始化？），现在这份可能已经被改过，"
                             "不能当原件备份" % name)
    got = _md5_file(live)
    if got != orig:
        raise GROW.GrowError("现包不是初始化时的原件（%s ≠ %s）：先用启动器校验修复，"
                             "或从 game-orig 还原，再重新初始化" % (got[:8], orig[:8]))
    os.makedirs(BACKUP_DIR, exist_ok=True)
    tmp = bpath + ".tmp"
    shutil.copy2(live, tmp)
    if _md5_file(tmp) != orig:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise GROW.GrowError("备份写入后 md5 不符，已中止")
    os.replace(tmp, bpath)


def _ensure_backup(name):
    """写入前的最后一道闸：备份必须能证明是原件，证明不了就报错。"""
    ok, why = backup_state(name)
    if not ok:
        raise GROW.GrowError("包 %s 不能改：%s" % (name, why))
    backup = backup_path(name)
    if not os.path.exists(backup):
        os.makedirs(BACKUP_DIR, exist_ok=True)
        tmp = backup + ".tmp"
        shutil.copy2(bundle_path(name), tmp)
        os.replace(tmp, backup)
        rec = load_backup_record()
        item = rec.setdefault(name, {})
        item.setdefault("orig_md5", _md5_file(backup))
        item.setdefault("orig_size", os.path.getsize(backup))
        item["backed_up_at"] = int(time.time())
        save_backup_record(rec)
    return backup


def note_patched(name, data):
    """写完之后记下"改过的产物 md5"，下次靠它区分"原件丢了"和"游戏更新了"。"""
    rec = load_backup_record()
    rec.setdefault(name, {})["patched_md5"] = _md5_bytes(bytes(data))
    rec[name]["patched_at"] = int(time.time())
    save_backup_record(rec)


# ---------------------------------------------------------------- 扩段（applyGrow）
#
# 块压不进时，applyFit 靠牺牲同块的低优先级组件腾空间；applyGrow 走另一条路：
# 把**放不下的那个 UnityFS 段**整体拉长，谁都别动。
#
# 为什么必须拉长"放不下的那一段"而不是随便挑一段（比如最后一个段）：
#   块的压缩长度 cs 写在段内块表里，段尾补 0 不会让任何块变宽。只有把**这个段**
#   拉长、再把它按新的块长重新切块（recut，实测安全），新空间才能真的落到块上。
#   .r 是多段顺序拼接，拉长第 i 段会让 i 之后的所有段后移 —— 这没关系，grow.py
#   会同步 manifest 段表里这些段的偏移（§21/§23 实测可进游戏）。
#
# 只改 .r 不行：段移位后 manifest 段表还指旧位置，游戏会 `Unable to read header`。
# 所以三个产物必须成套：.r + manifest(.bytes) + .hash(=md5(manifest))。

def _align16(v):
    return (int(v) + 15) // 16 * 16


class _stdout_to_stderr(object):
    """grow.py 的 CLI 会往 stdout 打进度；接口层不能污染 JSON 行协议。"""

    def __enter__(self):
        self._old = sys.stdout
        sys.stdout = sys.stderr
        return self

    def __exit__(self, *_a):
        sys.stdout = self._old
        return False


# 原始 manifest 的仓库外副本目录。放进仓库的 physics/output 里迟早会被
# git clean 清掉（实测：清完克隆之后连 baseline 都没了，扩容直接定位不到包）。
ORIG_MAN_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                            "cloth-studio", "orig_manifests")


def _remember_manifest(path):
    """把定位成功的原始 manifest（.bytes/.hash）另存一份到仓库外，供下次用。"""
    try:
        os.makedirs(ORIG_MAN_DIR, exist_ok=True)
        base = os.path.basename(path)
        dst = os.path.join(ORIG_MAN_DIR, base)
        src_hash = path[:-len(".bytes")] + ".hash"
        if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(path):
            shutil.copy2(path, dst)
            if os.path.exists(src_hash):
                shutil.copy2(src_hash, dst[:-len(".bytes")] + ".hash")
            return True
    except Exception:
        pass
    return False


def _manifest_dirs():
    """manifest 可能出现的位置，按「越靠前越可信」排。

    **两种布局都要看**（2026-12-08 用户反馈「候选目录都是空的」就是这个坑）：

    - 更新层 `.res/default_package/ManifestFiles/<包名>_<版本>.bytes`（YooAsset 标准布局）
    - StreamingAssets `.res/default_package/<包名>_<版本>.bytes`
      ——首装那份直接躺在包目录里，**没有 ManifestFiles 子目录**

    只扫更新层的话，一台从没热更过的机器上一个候选都找不到：包在
    StreamingAssets 里（初始化照常能跑），manifest 却谁都看不见，于是扩容
    永远失败、每次都被迫退回去牺牲组件。
    """
    pkg = os.path.join(DATA_RES, "default_package")
    spkg = os.path.join(STREAM_RES, "default_package")
    dirs = [os.path.join(pkg, "ManifestFiles"), pkg,
            os.path.join(spkg, "ManifestFiles"), spkg,
            ORIG_MAN_DIR]
    # output/baseline_<版本>/ 是"这个版本的原始 manifest"（游戏目录那份已经被
    # 我们改过 CRC/段表，和原始 .r 不再配套；缺了这个就只能退到历史版本）
    if os.path.isdir(OUT_DIR):
        for d in sorted(os.listdir(OUT_DIR)):
            if d.startswith("baseline_"):
                dirs.append(os.path.join(OUT_DIR, d))
    dirs.append(os.path.join(OUT_DIR, "restore_manifest"))
    out, seen = [], set()
    for d in dirs:
        key = os.path.abspath(d)
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    return out


def _manifest_dir_report():
    """候选目录各自的状态，拼进报错里（用户反馈常常没有日志，得让它自己说清）。"""
    rows = []
    for d in _manifest_dirs():
        if not os.path.isdir(d):
            rows.append("%s（目录不存在）" % d)
            continue
        n = sum(1 for r in ML.scan_manifests(d) if r["has_hash"])
        rows.append("%s（%d 份可用）" % (d, n) if n
                    else "%s（没有 .bytes + .hash）" % d)
    return "；".join(rows)


def _manifest_pairs():
    """可能和当前 .r 配套的 manifest/.hash 候选，**版本号大的优先**。

    游戏目录里那份是"当前版本"，更新后必须优先用它（写回旧版本等于把游戏
    降级，而且旧 manifest 里的偏移已经和新布局对不上）；output/restore_manifest
    里放的是历史原件，只在游戏目录那份不配套时兜底。候选目录见 _manifest_dirs()。
    """
    dirs = _manifest_dirs()

    recs, seen = [], set()
    for d in dirs:
        for rec in ML.scan_manifests(d):
            if not rec["has_hash"]:
                continue
            key = os.path.abspath(rec["manifest"])
            if key in seen:
                continue
            seen.add(key)
            recs.append(rec)
    recs.sort(key=lambda r: r["version"], reverse=True)   # 新版本优先
    return [(rec["manifest"], rec["hash"]) for rec in recs]


def _pristine_manifest(r_bytes, name):
    """找到与原始备份 .r 配套的那份 manifest（bundle size / 段表偏移逐条对得上）。

    游戏目录里的 manifest 可能已经被上一次扩段改过（段表跟着变了），那份就不能
    再当成"和原始 .r 配套"来用；output/restore_manifest/ 里的原件永远是对的。
    """
    tried = []
    pairs = _manifest_pairs()
    # 顺序很重要：**先试游戏当前版本那份**。
    # 以前反过来优先 baseline_/orig_manifests，热更换版本号之后就踩了：拿旧版
    # manifest（3330236）算出产物、写回时目标文件已经不存在，118 秒的扩容白做，
    # 最后报"游戏目录里没有 …3330236.bytes"。
    try:
        pkg = os.path.join(DATA_RES, "default_package")
        spkg = os.path.join(STREAM_RES, "default_package")
        # 两种布局都带上：更新层先看 ManifestFiles，再看包目录；StreamingAssets 同理
        cur = ML.latest_manifest(pkg, os.path.join(pkg, "ManifestFiles"),
                                 spkg, os.path.join(spkg, "ManifestFiles"))
        cur_abs = os.path.abspath(cur["manifest"])
    except Exception:
        cur_abs = ""
    # 同目录优先用 _manifest_dirs() 的次序（游戏当前版本 > StreamingAssets > 历史备份）
    order = {os.path.abspath(d): i for i, d in enumerate(_manifest_dirs())}
    pairs.sort(key=lambda p: (0 if os.path.abspath(p[0]) == cur_abs else 1,
                              order.get(os.path.dirname(os.path.abspath(p[0])), 99),
                              p[0]))
    for m, h in pairs:
        try:
            with _stdout_to_stderr():
                man = GROW.Manifest(m)
                GROW._check_orig_hash(man, h)
                parts = GROW._segments(r_bytes, name)
                idx, rows = GROW._pick_bundle(man, [p[0] for p in parts], r_bytes, None)
            bsize = man.bundle(idx)[0]
            if bsize != len(r_bytes):
                raise GROW.GrowError("bundle[%d].size=%d != .r 长度 %d"
                                     % (idx, bsize, len(r_bytes)))
        except Exception as e:
            tried.append("%s（%s）" % (m, e))
            continue
        _remember_manifest(m)
        return {"manifest": m, "hash": h, "man": man, "bundle_index": idx,
                "rows": len(rows), "parts": parts}
    shown = tried[:6]
    if len(tried) > len(shown):
        shown.append("…另有 %d 份也不配套" % (len(tried) - len(shown)))
    raise GROW.GrowError(
        "找不到与 %s 配套的原始 manifest（.r=%d 字节）：%s。找过的目录：%s"
        % (name, len(r_bytes),
           "；".join(shown) or "没有任何可用的 manifest",
           _manifest_dir_report()))


def _seg_index(parts, off):
    for i, (o, _h) in enumerate(parts):
        if o == off:
            return i
    raise GROW.GrowError("偏移 %d 不是任何段的起点" % off)


def _recut_plan(src, off, plain, size=None):
    """给"段 off 的明文流 plain"出一份重切块方案（不写字节）。

    size 可以覆盖段长，用来演算"拉长 extra 字节之后装不装得下"。
    """
    info = RECUT.read_segment(src, off)
    h = dict(info["h"])
    if size is not None:
        h["size"] = int(size)
    info = dict(info)
    info["h"] = h
    info["stream"] = bytes(plain)
    last = None
    for target in RECUT._targets(int(GROW_BLOCK), len(plain)):
        last = RECUT._plan(src, info, target, GROW_COMPRESSION)
        if last["slack"] >= 0:
            return last, info
    return last, info                     # slack < 0：装不下


def _growth_extra(src, off, plain, need):
    """这一段要拉长多少字节（≥ align16(need) + GROW_TAIL，末尾固定留余量）。"""
    info = RECUT.read_segment(src, off)
    size0 = info["h"]["size"]
    extra = _align16(max(int(need), 1)) + GROW_TAIL
    plan = None
    for _try in range(8):
        if extra > GROW_MAX_BYTES:
            raise GROW.GrowError("段 off=%d 要拉长 %d 字节，超过单段上限 %d"
                                 % (off, extra, GROW_MAX_BYTES))
        plan, _info = _recut_plan(src, off, plain, size=size0 + extra)
        if plan["slack"] >= 0:
            return extra, plan
        extra = _align16(extra + _align16(-plan["slack"]) + 16)
    raise GROW.GrowError("段 off=%d 试到拉长 %d 字节重切后仍差 %d"
                         % (off, extra, -plan["slack"]))


def _write_segment(d, off, plain, plan):
    """把重切好的块表 + 块数据写回段 off（段长不变，多出来的空间留 0 在段尾）。"""
    info = RECUT.read_segment(d, off)
    h = info["h"]
    end = off + h["size"]
    if plan["data_start"] + plan["total"] > end:
        raise GROW.GrowError("段 off=%d 重切后数据越过段尾（%d+%d > %d）"
                             % (off, plan["data_start"], plan["total"], end))
    enc = F.Encryptor(d, h["hdr_end"])
    packed = [enc.enc(c, i) for i, c in enumerate(plan["comps"])]
    tb = info["tb"]
    cbis = plan["cbis"]
    d[tb:tb + len(cbis)] = cbis
    for p in range(tb + len(cbis), plan["data_start"]):
        d[p] = 0
    pos = plan["data_start"]
    for c in packed:
        d[pos:pos + len(c)] = c
        pos += len(c)
    for p in range(pos, end):
        d[p] = 0
    struct.pack_into(">I", d, h["hdr_end"] - 12, len(cbis))      # cbis
    struct.pack_into(">I", d, h["hdr_end"] - 8, plan["ubis"])    # ubis
    chk = RECUT.read_segment(d, off)                             # 自检：明文必须一致
    if chk["h"]["size"] != h["size"]:
        raise GROW.GrowError("段 off=%d 重切后段长变了 %d -> %d"
                             % (off, h["size"], chk["h"]["size"]))
    if chk["stream"] != bytes(plain):
        raise GROW.GrowError("段 off=%d 重切后明文与期望不一致（%d vs %d 字节）"
                             % (off, len(chk["stream"]), len(plain)))
    return {"off": off, "size": h["size"], "new_blocks": len(plan["comps"]),
            "cbis": len(cbis), "ubis": plan["ubis"], "cs": plan["total"],
            "slack": end - (plan["data_start"] + plan["total"])}


def _product_off_map(one):
    """值表 key（原始底稿偏移）→ 产物里的偏移。

    两段合成：原始→现包（off_map），现包→产物（grows / rebuilt 里记的旧新偏移）。
    以前直接拿 off_map 当"产物偏移"用，扩过段就全错位。
    """
    amap = {}
    for k, v in (one.get("offset_map") or {}).items():
        try:
            amap[int(k)] = int(v)
        except (TypeError, ValueError):
            pass
    pmap = {}
    for g in (one.get("grows") or []):
        try:
            pmap[int(g["seg_off"])] = int(g["new_off"])
        except (KeyError, TypeError, ValueError):
            pass
    for r in (one.get("rebuilt") or []):
        try:
            pmap[int(r["part"])] = int(r["off"])
        except (KeyError, TypeError, ValueError):
            pass
    full = {k: pmap.get(v, v) for k, v in amap.items()}
    for k, v in pmap.items():
        full.setdefault(k, v)
    return full


CURVE_OF_TIP = {"dampCurveTip": "damping", "distCurveTip": "distance",
                "angleCurveTip": "angleRestore", "radiusCurveTip": "radius"}


def verify_entries(char, name, r_bytes, entries, off_map=None):
    """产物回读：值表里写过的字段，必须真的出现在产物字节里。

    和 _check_product 分工不同——那个只管"包结构没坏"，这个管"值真落地了"。
    以前装完只看结构，出现"装成功但游戏里没变化"只能靠人进游戏发现。
    """
    problems, checked = [], 0
    want = {}
    for key, entry in (entries or {}).items():
        parts = key.split("|", 2)
        if len(parts) != 3 or parts[0] != name:
            continue
        want.setdefault(int(parts[1]), []).append((parts[2], entry))
    if not want:
        return problems, checked
    omap = {}
    for k, v in (off_map or {}).items():
        try:
            omap[int(k)] = int(v)
        except (TypeError, ValueError):
            pass
    tag = _tag_of(bytes(r_bytes))
    for off, items in sorted(want.items()):
        new_off = omap.get(off, off)
        try:
            comps, _base = env_of_src(bytes(r_bytes), new_off, tag)
        except Exception as e:
            problems.append("@%d 解不开：%s" % (new_off, e))
            continue
        by_name = {}
        for c in comps:
            by_name.setdefault(c[2], c)
        for comp_name, entry in items:
            comp = by_name.get(comp_name)
            if comp is None:
                problems.append("%s 在产物里找不到" % comp_name)
                continue
            troot = comp[3]
            # 按"最终落到哪个字段"归一：曲线操作（@damping.k1.v）和标量
            # （dampCurveTip）会指向同一个路径，后写的赢 —— 只校验每个路径的**最终值**。
            # 以前曲线操作整段跳过不校验，于是"曲线上写了但没落地"完全看不出来，
            # 面板就一直挂着"N 处未写入"却永远是安装成功。
            finals = {}
            for k, v in entry.items():
                if isinstance(k, str) and k.startswith("@"):
                    path, kind = _curve_op_path(k)
                else:
                    path, kind = PARAMS.get(k), "float"
                if not path:
                    continue
                finals[path] = (v, kind, k)
            for path, (v, kind, k) in finals.items():
                cur, ok = ct.get_path(troot, path)
                if not ok:
                    # 该布型没有这条曲线/这个字段：和 _apply_params 一样按"不支持"处理，
                    # 不算失败（不然骨链布会被 angleLimit 之类卡死装不上）。
                    continue
                checked += 1
                try:
                    if kind == "int":
                        same = int(round(float(cur))) == int(round(float(v)))
                    else:
                        same = abs(float(cur) - float(v)) <= 1e-4
                except (TypeError, ValueError):
                    same = (cur == v)
                if not same:
                    problems.append("%s.%s 期望 %s 实际 %s" % (comp_name, k, v, cur))
    return problems, checked


def _check_product(name, r_bytes, man_path, bundle_index, only_offsets=None, full=True):
    """产物自检：段数 / 段偏移逐条相等 / bundle size 闭合 / 段可解。

    only_offsets 给了就只解这些段（本次扩过的），其余段在渲染时已经解过一遍；
    逐段全解 158 段要 1.1s，而真正动过的只有 3~4 段。
    """
    problems = []
    try:
        with _stdout_to_stderr():
            parts = GROW._segments(r_bytes, name)
    except Exception as e:
        return ["产物解析失败：%s: %s" % (type(e).__name__, e)]
    if not full:
        # 快路：不解 55MB 清单。清单与段表的一致性由安装时对合并清单的
        # _pick_bundle 再验一遍（那步本来就要做），md5 由 install_grown 每个
        # 文件校验。这里只验"段能解开"——真正动过的段，重切错了只有这步能抓。
        # None = 调用方没给范围（保守：全解）；[] = 本次一个段都没动（不猜，直接跳过）
        check = (range(len(parts)) if only_offsets is None else
                 [i for i, (off, _h) in enumerate(parts) if off in set(only_offsets)])
        for i in check:
            _off, h = parts[i]
            try:
                with _stdout_to_stderr():
                    F._part_bytes_and_blocks(r_bytes, h)
            except Exception as e:
                problems.append("段 %d 解不开：%s: %s" % (i, type(e).__name__, e))
        return problems
    try:
        with _stdout_to_stderr():
            man = GROW.Manifest(man_path)
    except Exception as e:
        return ["产物清单解析失败：%s: %s" % (type(e).__name__, e)]
    want = [off for off, _h in parts]
    try:
        with _stdout_to_stderr():
            _idx, rows = GROW._pick_bundle(man, want, r_bytes, bundle_index)
        got = [off for _row, off in rows]
    except Exception as e:
        problems.append("manifest 与 .r 对不上：%s: %s" % (type(e).__name__, e))
        got = []
    if got != want:
        same = sum(1 for a, b in zip(got, want) if a == b)
        problems.append("manifest 段偏移与 .r 不逐条相等（%d/%d）" % (same, len(want)))
    size = man.bundle(bundle_index)[0]
    if size != len(r_bytes):
        problems.append("bundle size %d != .r 长度 %d" % (size, len(r_bytes)))
    check = range(len(parts)) if not only_offsets else [
        i for i, (off, _h) in enumerate(parts) if off in set(only_offsets)]
    for i in check:
        _off, h = parts[i]
        try:
            with _stdout_to_stderr():
                F._part_bytes_and_blocks(r_bytes, h)
        except Exception as e:
            problems.append("段 %d 解不开：%s: %s" % (i, type(e).__name__, e))
    return problems


_READ_CACHE = {}          # (绝对路径, 大小, mtime_ns) -> bytes
_READ_BUDGET = 160 * 1024 * 1024   # 最多缓存这么多字节（约两份 55MB 清单 + 几个包）


# ---------------------------------------------------------------- 缓存清理
_PRUNE_PAT = re.compile(r"^install_backup_\d{8}_\d{6}$")
_PRUNE_KEEP = 20        # 只留最近这么多次安装快照（每次约 58MB）
_PRUNE_MIN_KEEP = 5     # 配置再离谱也不许清到只剩 5 份以下


def _prune_install_backups(keep=_PRUNE_KEEP, root=None):
    """删掉旧的安装快照，只动 output/ 下形如 install_backup_YYYYmmdd_HHMMSS 的目录。

    越界保险（每一条都是硬的，宁可少删）：
      1. 根目录必须是 OUT_DIR 解析后的真实路径，且不能是盘符根；
      2. 候选项必须是根目录的**直接子项**（realpath 之后父目录仍等于根）；
      3. 目录名必须整串匹配时间戳格式，子目录/文件一律不碰；
      4. 符号链接 / 交叉点一律跳过（is_dir(follow_symlinks=False) 为假就不进候选）；
      5. 删除前再核一遍：仍在根下、仍是真实目录、仍匹配格式、不是链接。
    """
    keep = max(int(keep or _PRUNE_KEEP), _PRUNE_MIN_KEEP)
    root = os.path.realpath(root or OUT_DIR)
    if not root or not os.path.isdir(root):
        return {"ok": True, "removed": [], "kept": 0, "why": "缓存目录不存在"}
    if os.path.dirname(root) == root:          # 盘符根 / 根目录：绝不在这上面删东西
        return {"ok": False, "removed": [], "kept": 0, "why": "拒绝对根目录做清理"}
    cands = []
    try:
        entries = list(os.scandir(root))
    except OSError as e:
        return {"ok": False, "removed": [], "kept": 0, "why": "列目录失败：%s" % e}
    for ent in entries:
        name = ent.name
        if not _PRUNE_PAT.match(name):
            continue
        if not ent.is_dir(follow_symlinks=False):     # 文件 / 符号链接 / 交叉点 → 不碰
            continue
        # Windows 的 junction 在 is_dir(follow_symlinks=False) 里也报 True，
        # 但它指向目录外，必须单独排除（Python 3.12+ 才有 is_junction）
        _is_junction = getattr(ent, "is_junction", None)
        if callable(_is_junction) and _is_junction():
            continue
        real = os.path.realpath(os.path.join(root, name))
        if os.path.dirname(real) != root:             # 解析后跑出缓存目录 → 不碰
            continue
        cands.append((name, real))
    cands.sort()                                      # 名字含时间戳，字典序即新旧
    doomed = cands[:-keep] if keep < len(cands) else []
    removed = []
    for name, real in doomed:
        # 删除前逐条复核，任何一条不满足就跳过（快照丢了无所谓，删错东西才是事故）
        if not _PRUNE_PAT.match(name):
            continue
        if os.path.dirname(real) != root:
            continue
        if os.path.islink(real) or not os.path.isdir(real):
            continue
        _j = getattr(os.path, "isjunction", None)
        if callable(_j) and _j(real):
            continue
        if os.path.dirname(os.path.realpath(real)) != root:
            continue
        try:
            shutil.rmtree(real)
            removed.append(name)
        except OSError:
            pass
    return {"ok": True, "removed": removed, "kept": len(cands) - len(removed),
            "root": root}


def _read_file(path):
    """读文件，带"按 mtime/大小失效"的小缓存。

    一次扩容里同一个 55MB 清单要被读四五遍（自检、CRC、合并、拷贝），
    拷进游戏的也正是我们刚写的那份，重复读纯属浪费。
    """
    try:
        ap = os.path.abspath(path)
        st = os.stat(ap)
        key = (ap, st.st_size, st.st_mtime_ns)
        hit = _READ_CACHE.get(key)
        if hit is not None:
            return hit
        with open(ap, "rb") as f:
            data = f.read()
        if st.st_size <= 64 * 1024 * 1024:
            total = sum(len(v) for v in _READ_CACHE.values())
            while _READ_CACHE and total + len(data) > _READ_BUDGET:
                old_key = next(iter(_READ_CACHE))
                total -= len(_READ_CACHE.pop(old_key))
            _READ_CACHE[key] = data
        return data
    except OSError:
        with open(path, "rb") as f:
            return f.read()


def _write_products(char, name, r_bytes, man_path, out_name=None):
    """把三个产物落到 output/grow_apply/<角色>/。.hash 一律按新 manifest 重算。

    manifest/.hash 的**文件名跟"进来的那份底稿"一致**（不写死版本号）：更新后
    产物必须叫 `0release_default_package_<新版本>.bytes`，否则装进游戏目录也不生效。
    out_name 显式指定（grow.py 的中间产物一律叫 manifest_grown.bytes，不能拿来
    当最终文件名）。
    """
    out = os.path.join(GROW_DIR, char or "nolabel")
    os.makedirs(out, exist_ok=True)
    r_out = os.path.join(out, name)
    m_name = out_name or os.path.basename(man_path)
    h_name = (m_name[:-len(".bytes")] + ".hash") if m_name.endswith(".bytes") \
        else m_name + ".hash"
    m_out = os.path.join(out, m_name)
    h_out = os.path.join(out, h_name)
    with open(r_out, "wb") as f:
        f.write(r_bytes)
    shutil.copy2(man_path, m_out)
    man_md5 = md5(_read_file(m_out))
    with open(h_out, "wb") as f:
        f.write(man_md5.encode("ascii"))
    if _read_file(h_out) != man_md5.encode("ascii"):
        raise GROW.GrowError(".hash 内容与 md5(manifest) 不一致")
    return {
        "bundle": name,
        "r": {"path": r_out, "md5": md5(r_bytes), "size": len(r_bytes)},
        "manifest": {"path": m_out, "md5": man_md5, "size": os.path.getsize(m_out)},
        "hash": {"path": h_out, "md5": md5(man_md5.encode("ascii")),
                 "text": man_md5, "size": 32},
    }


def _grow_one_bundle(name, entries, char, src0, blocks0, plains0, man_path,
                     hash_path, bundle_index, dry=False, src_file=None,
                     entry_map=None):
    """单个包：把"塞不进"的段拉长 + 重切，再把剩下的段正常渲染。

    判定分两轮：先看 dry 的负余量；拉长重切之后再实跑一遍，`fit_lz4` 补不到原长的
    （余量 +1 也可能补不上，见 TECH §20）同样把该段拉长——重切块本来就不需要
    "精确补齐到原 cs"，段尾多出来的空间直接吸收。

    返回 (res, r_bytes, manifest_path, hash_path)。
    """
    parts0 = GROW._segments(src0, name)
    # entry_map: 值表 key 里的"原始 .r 偏移" -> 本步底稿 src0 里的偏移。
    # 链式打补丁时 src0 是上一个角色的产物，段偏移已经被扩出的字节整体推移过。
    entry_map = {int(k): int(v) for k, v in (entry_map or {}).items()}
    inv_map = {v: k for k, v in entry_map.items()}

    def _base_off(off):
        return entry_map.get(off, off)

    r_bytes = src0
    src_tag = _tag_of(src0)
    work_root = os.path.join(GROW_DIR, char or "nolabel", "grow")
    # grow.py 把产物命名成 grown_<输入文件名>；输入用原始包名，产物名字才好看
    input_dir = os.path.join(work_root, "_input")
    os.makedirs(input_dir, exist_ok=True)
    if src_file:
        src_path = src_file
    else:
        src_path = backup_path(name) if os.path.exists(backup_path(name)) else bundle_path(name)
    r_path_cur = os.path.join(input_dir, name)
    shutil.copy2(src_path, r_path_cur)
    off_map = dict(entry_map) if entry_map else None
    growth = {}            # 原始段偏移 -> {"extra": n, "seg_index": i}
    # 现包底稿常常"余量还够、这轮不用扩段"，那就走不到下面给 _man_layout 赋值
    # 的分支，返回时会 NameError（实测：装完一次再改回去就炸）
    _man_layout = {}
    grew = 0
    grows, rebuilt, work_dirs = [], [], []
    blocks = []
    data = None

    for _rnd in range(4):
        skip = set(growth)
        # 一次渲染就把明文流一起收下来：下面原来还要再完整渲染一遍只为拿 plains
        data, blocks, info, plains = _render(name, entries, r_bytes, dry=dry,
                                             off_map=off_map, skip_offsets=skip,
                                             collect_plain=True, tag=src_tag)
        if info.get("ok") is False:
            raise GROW.GrowError(info.get("error", "渲染失败"))
        need = {}
        for b in blocks:
            if b["ok"]:
                continue
            if b["part"] in growth:
                raise GROW.GrowError("段 off=%d 拉长过还是塞不进（余量 %+d）"
                                     % (b["part"], b["headroom"]))
            # 负余量按差的字节数；fit_lz4 补不到原长时至少补 1 字节再重切。
            # 额外留 PAD 字节：改数值只是浮点数换内容、长度不变，压缩后却会差十几
            # 字节。留出余量后，后续微调就不用再走一次扩容（5.6s → 1.6s）。
            need[b["part"]] = max(need.get(b["part"], 0),
                                  max(1, -b["headroom"]) + GROW_PAD)
        if not need:
            break
        planned = sum(_align16(v) + GROW_TAIL for v in need.values())
        if grew + planned > GROW_MAX_BYTES:
            raise GROW.GrowError(
                "本次要扩 %d 字节（%d 段），加上已扩的 %d 会超过上限 %d"
                % (planned, len(need), grew, GROW_MAX_BYTES))

        # 一次算完本轮所有要扩的段，再一次性改 manifest。
        # 逐段做的话 55MB 的 manifest 要被读、改、写、校验四遍，其中三遍纯属重复。
        work = os.path.join(work_root, "step%d" % (len(grows) + 1))
        os.makedirs(work, exist_ok=True)
        reqs = []
        for off in sorted(need):
            plain = plains.get(off)
            if plain is None:
                raise GROW.GrowError("段 off=%d 没拿到打好补丁的明文流（值没变化？）" % off)
            seg = _seg_index(parts0, _base_off(off))
            cur_off = GROW._segments(r_bytes, name)[seg][0]
            extra, _p = _growth_extra(r_bytes, cur_off, plain, need[off])
            reqs.append((off, seg, extra, plain))
        batch = sum(r[2] for r in reqs)
        if grew + batch > GROW_MAX_BYTES:
            raise GROW.GrowError("本次累计要扩 %d 字节，超过上限 %d"
                                 % (grew + batch, GROW_MAX_BYTES))
        input_r, input_man = r_path_cur, man_path
        _man_obj = GROW.Manifest(man_path)
        plan = GROW.plan_growth_multi(r_bytes, _man_obj,
                                      [(r[1], r[2]) for r in reqs],
                                      bundle_index=bundle_index, plus24="next")
        # 只有清单长度没变（段表行数不动、两张表位置不动）时，布局才可以沿用
        _man_layout = (dict(getattr(_man_obj, "layout", None) or {})
                       if len(plan["new_man"]) == len(_man_obj.data) else {})
        r_bytes = bytearray(plan["new_r"])
        parts_new = plan["new_parts"]
        if len(parts_new) != len(parts0):
            raise GROW.GrowError("扩段后段数变了 %d -> %d" % (len(parts0), len(parts_new)))
        grown_by_off = {_base_off(k): v["extra"] for k, v in growth.items()}
        for off, seg, extra, plain in reqs:
            grown_by_off[_base_off(off)] = extra
        for i, (o0, h0) in enumerate(parts0):
            want = h0["size"] + grown_by_off.get(o0, 0)
            if parts_new[i][1]["size"] != want:
                raise GROW.GrowError("扩段后段 %d 大小 %d != 预期 %d"
                                     % (i, parts_new[i][1]["size"], want))
        # 原始偏移 -> 新文件偏移（底稿偏移先反查回原始偏移，值表 key 才能对上）
        off_map = {inv_map.get(parts0[i][0], parts0[i][0]): parts_new[i][0]
                   for i in range(len(parts0))}
        for off, seg, extra, plain in reqs:
            new_off = off_map[off]
            # 段已经拉长，按新空间重切块（段长不变，剩余空间留 0 在段尾）
            rplan, _info = _recut_plan(r_bytes, new_off, plain)
            if rplan["slack"] < 0:
                raise GROW.GrowError("段 %d 重切后还差 %d 字节（扩段计划算错了）"
                                     % (new_off, -rplan["slack"]))
            st = _write_segment(r_bytes, new_off, plain, rplan)
            rebuilt.append(dict(st, part=off))
            growth[off] = {"extra": extra, "seg_index": seg}
            grows.append({
                "seg_index": seg, "seg_off": off, "new_off": new_off,
                "need": need[off], "extra": extra,
                "seg_size_old": plan["grows"][seg]["seg_size_old"],
                "seg_size_new": plan["grows"][seg]["seg_size_new"],
                "plus24_fields": plan["plus24_fields"],
                "r_md5": plan["r_md5"], "manifest_md5": plan["new_man_md5"],
                "work_dir": work, "input_r": input_r, "input_manifest": input_man,
            })
        grew += batch
        # manifest 只落盘一次：下一轮渲染/最终产物都用它
        man_path = os.path.join(work, "manifest_grown.bytes")
        hash_path = os.path.join(work, "manifest_grown.hash")
        with open(man_path, "wb") as f:
            f.write(plan["new_man"])
        with open(hash_path, "wb") as f:
            f.write(plan["hash_text"].encode("ascii"))
        r_bytes = bytes(r_bytes)
        r_path_cur = os.path.join(work, "grown.r")
        with open(r_path_cur, "wb") as f:
            f.write(r_bytes)
        work_dirs.append(work)
    else:
        worst = min((b["headroom"] for b in blocks if not b["ok"]), default=0)
        raise GROW.GrowError("连续 4 轮扩段后仍有块塞不进（最紧的差 %d 字节）" % -worst)

    all_blocks = list(blocks)
    for rb in rebuilt:
        suffixes = sorted({k.split("|", 2)[2].rsplit("_", 1)[-1]
                           for k in entries if k.split("|", 2)[1] == str(rb["part"])})
        all_blocks.append({
            "block": -1, "bundle": name, "part": rb["part"], "new_off": rb["off"],
            "rebuilt": True, "cs": rb["cs"], "used": rb["cs"],
            "headroom": rb["slack"], "ok": True, "suffixes": suffixes,
            "new_blocks": rb["new_blocks"],
        })

    spare = min((b["headroom"] for b in all_blocks if b["headroom"] is not None),
                default=None)
    res = {
        "ok": True, "bundle": name, "grew": grew, "spare": spare,
        "blocks": all_blocks, "grows": grows, "rebuilt": rebuilt,
        "work_dirs": work_dirs,
        "manifest_path": man_path, "hash_path": hash_path,
        "bundle_index": bundle_index, "layout": _man_layout,
        "offset_map": {str(k): v for k, v in (off_map or {}).items()},
    }
    if data is None:
        data = bytearray(r_bytes)
    # dry 也必须把字节交出去：外层还要拿它跑产物自检（段数/偏移/size/可解）。
    # 以前这里返回 None，导致干跑必然报 "TypeError: NoneType has no len()"。
    return res, bytes(data), man_path, hash_path


def record_params(char, groups):
    """把"这次真正装进去的参数"合并进值表。

    apply_all 走自己的安装流程（先算产物、再自己拷文件），不会经过
    act_apply_grow 的 install 分支，所以必须显式记一次；否则下次 UI 里
    扩容时读到的值表是空的，会把其它角色的补丁冲掉。
    """
    comps = components_of(char)
    table = load_patches()
    added = 0
    for c in comps:
        params = groups.get(c["name"]) or groups.get((c.get("suffix") or "").upper())
        if not params:
            continue
        clean, _fixes = _sanitize_params(params)
        clean = {k: v for k, v in clean.items() if _is_param_key(k)}
        if not clean:
            continue
        for cp in c["copies"]:
            key = "%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
            merged = dict(table.get(key) or {})
            merged.update(clean)
            table[key] = merged
            added += 1
    if added:
        save_patches(table)
    return {"ok": True, "recorded": added, "total": len(table)}


def sync_table_to_file(char):
    """装完/还原之后把值表对齐到"包里现在装着的值"。

    为什么必须做：applyFit 的牺牲逻辑、applyGrow 的分块，都会顺手把同块里
    其它组件的值写进值表（那些值不一定真的落进包里）。值表又是面板默认值的
    来源，于是面板会冒出"我没填过的参数，而且永远显示未写入"。
    装完按文件重新记一遍，表 == 包，面板就不会再有幽灵差异。
    """
    try:
        vals = file_values_of(char) or {}
    except Exception:
        return 0
    if not vals:
        return 0
    try:
        comps = components_of(char)
    except Exception:
        return 0
    table = load_patches()
    n = 0
    for c in comps:
        v = vals.get(c["name"]) or {}
        if not v:
            continue
        for cp in c["copies"]:
            key = "%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
            merged = dict(table.get(key) or {})
            merged.update(v)
            if merged != (table.get(key) or {}):
                table[key] = merged
                n += 1
    if n:
        save_patches(table, reason="sync", char=char)
    return n


def act_apply_grow(req):
    _enter = time.time()
    import cProfile as _cP
    _prof = None
    if os.environ.get("CLOTH_PROFILE") == "1":     # 平时不开：profile 本身有 10% 开销
        _prof = _cP.Profile()
        _prof.enable()
    """块塞不下就扩段：不牺牲任何组件，直接让放不下的段变长再重切。

    返回 ok / spare / grew（一共扩了多少字节）/ 三个产物的路径和 md5。
    grew 有上限（GROW_MAX_BYTES = 64KB），超了直接报错说明原因。
    """
    if req.get("install"):
        _refuse = _running_refusal()
        if _refuse:
            return _refuse
    _LAST_SKIPPED.clear()
    _ph = {}

    def _mark(key, t0):
        _ph[key] = int((time.time() - t0) * 1000)

    char = req.get("char")
    if not char:
        return {"ok": False, "error": "缺少 char"}
    targets = list(req.get("targets") or [])
    _t = time.time()
    try:
        comps = components_of(char)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    # 游戏里已经装过、包被拉长过：manifest 记的是拉长后的尺寸，直接从原版重算会报
    # "无法唯一定位该 .r"。这种情况先整体还原到原版，再从原版算（代价是几 MB 拷贝）。
    try:
        _inv = sorted({cp["bundle"] for c in comps for cp in (c.get("copies") or [])})
    except Exception:
        _inv = []
    # 只看到预制体副本 = 索引没扫到资产包（那才是游戏真正加载的那份）。
    # 这时才去补扫，平时不付出这个代价（候选包预筛要读几千个包头）。
    if comps and not any((cp.get("mode") == "asset")
                         for c in comps for cp in (c.get("copies") or [])):
        sys.stderr.write("[cloth] 这个角色只看到预制体副本，先补扫候选包\n")
        if ensure_candidates_indexed(force=True):
            comps = components_of(char)
            try:
                _inv = sorted({cp["bundle"] for c in comps for cp in (c.get("copies") or [])})
            except Exception:
                _inv = []
    def _is_grown(n):
        """这个包现在是不是"改过/扩过的版本"。比 md5：扩段有可能总长度不变
        （块里有空隙），只比 size 会漏判，然后拿改过的字节去当底稿。"""
        p, b = bundle_path(n), backup_path(n)
        if not (os.path.exists(p) and os.path.exists(b)):
            return False
        try:
            if os.path.getsize(p) != os.path.getsize(b):
                return True
            return _md5_file(p) != _md5_file(b)
        except Exception:
            return False

    _restored_all = False
    _grown = [n for n in _inv if _is_grown(n)]
    if _grown and not req.get("no_restore"):
        sys.stderr.write("[cloth] 这些包已被扩容，先还原到原版：%s\n" % ", ".join(_grown))
        try:
            _r = act_restore({"reason": "applyGrow 自动还原", "keep_patches": True})
            if _r.get("ok"):
                # 整体还原会把这个角色**以及别的角色**的包都退回原版（manifest 必须
                # 整体一致，见 act_restore 的注释）。所以还原之后不能只重新装"这次
                # 要装的包"，否则别的角色调好的值就从游戏里消失了（用户实测报障）。
                # 标记一下，下面把值表里所有包一起重装。
                _restored_all = True
                comps = components_of(char)
        except Exception as e:
            sys.stderr.write("[warn] 自动还原失败（继续尝试直接扩段）：%s\n" % e)
    _mark("components", _t)

    explicit = [b for b in (req.get("bundles") or []) if b]
    dropped = []

    if explicit:
        # 还原路径：值表已经被改成出厂值，这里直接用表里的内容重渲染+扩容，
        # 不再走"等长压缩"——别的角色还带着补丁，原长度本来就装不下。
        patches = load_patches()
        names = sorted(set(explicit))
        if _restored_all:
            # 刚整体还原过：值表里每个包都得按表重装，不能只装传进来的这几个
            names = sorted(set(names) | {k.split("|", 2)[0] for k in patches})
        hit = sum(1 for k in patches if k.split("|", 2)[0] in names)
        groups = {}
        for key, entry in patches.items():
            b = key.split("|", 2)[0]
            if b in names:
                groups.setdefault(b, {})[key] = entry
        if not groups:
            return {"ok": False, "error": "值表里没有这些包的条目：%s" % "，".join(names)}
    else:
        picked = [c for c in comps if _wanted(c["name"], c["suffix"], targets)]
        picked = [c for c in picked if _params_for(req, c["name"], c["suffix"], c)]
        if not picked:
            return {"ok": False, "error": "没有匹配到组件"}

        patches = load_patches()
        hit = 0
        for c in picked:
            params = _params_for(req, c["name"], c["suffix"], c)
            for cp in c["copies"]:
                key = "%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
                # 合并而不是替换：前端只发改过的组件，字段可能不全；
                # 直接替换会把这条记录里其它调好的字段冲掉
                merged = dict(patches.get(key) or {})
                merged.update({k: v for k, v in params.items() if _is_param_key(k)})
                patches[key] = merged
                hit += 1

        names = sorted({cp["bundle"] for c in picked for cp in c["copies"]})
        if _restored_all:
            # 刚做过整体还原：值表里每个包都要按表重装一遍，否则别的角色的补丁
            # 就永远从游戏里消失了（要等用户再点一次那个角色才回来）。
            names = sorted(set(names) | {k.split("|", 2)[0] for k in patches})
        # 本次真正要装的 key：只有这些允许覆盖"包已回原版"的判定
        wanted = {"%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
                  for c in picked for cp in c["copies"]}
        # 以前这里有个"包已经是原版就把别的角色的条目删掉"的判断，本意是防止
        # 还原之后又把旧补丁写回去，结果造成了更严重的问题：A 角色调好的值，
        # 装 B 角色（两个角色的组件经常在同一个包里，比如 2z58）时被当成残留
        # 删掉，B 一装 A 就回去了（用户实测报障）。
        # 结论：值表就是"用户想要什么"，只按表重渲染，绝不因为文件状态删条目。
        dropped = []
        groups = {}
        for key, entry in patches.items():
            b = key.split("|", 2)[0]
            if b in names:
                groups.setdefault(b, {})[key] = entry

    # 内置归档整只不装（判据见 _is_builtin_archive，不写死包名）：值表里可能还残留
    # 旧版本写进去的条目，这里连 names/groups 一起滤掉，后面的扩容、重切、清单都没机会碰它。
    if names:
        _skip = [n for n in names if _is_builtin_archive(n)]
        if _skip:
            names = [n for n in names if n not in set(_skip)]
            groups = {b: v for b, v in groups.items() if b not in set(_skip)}
            if not names:
                return {"ok": False, "char": char,
                        "error": "本次只剩内置归档可装，已跳过（游戏只读 StreamingAssets 那份，"
                                 "改更新层副本无效）：%s" % "、".join(sorted(_skip))}

    _mark("scan", _t)
    dry = bool(req.get("dry"))
    # 链式打补丁：值表 key 是原始 .r 的段偏移，底稿却可能是上一个角色的产物
    entry_map = req.get("off_map") or {}
    if not isinstance(entry_map, dict):
        return {"ok": False, "char": char, "error": "off_map 必须是 {旧偏移: 新偏移} 字典"}
    entry_map = {int(k): int(v) for k, v in entry_map.items()}
    # 底稿覆盖：apply_all 会显式传"当前游戏里的 .r + 最新 manifest"，
    # 避免内部再去猜"哪份 manifest 才算和原始 .r 配套"（更新后版本号会变）。
    base_r = req.get("base_r")
    base_man = req.get("base_manifest")
    base_hash = req.get("base_hash")
    if (base_man or base_hash) and not (base_man and base_hash):
        return {"ok": False, "char": char,
                "error": "base_manifest 与 base_hash 必须同时给（收到 %r/%r）"
                         % (base_man, base_hash)}
    man_cur = hash_cur = None
    grown, total_grew, all_blocks, all_grows = [], 0, [], []
    pl_map = {}          # 包名 -> 渲染时已解好的明文（装完刷新索引用，省一轮解密）
    try:
        prod_man_name = None
        for name in names:
            if base_r:
                src0, tag0 = _read_file(base_r), None
            else:
                tag0, src0 = live(name)       # 底稿 = 游戏里现在这张包
            # 现包的段偏移已经和原始 .r 不一样了（扩过段），先重映射，
            # 否则会按老偏移去改别的段。**不能覆盖 entry_map**：那是下一个包的基准
            use_map = entry_map or off_map_pristine_to(src0, name)
            _d0, blocks0, info0, plains0 = _render(name, groups.get(name, {}), src0,
                                                   dry=True, off_map=use_map or None,
                                                   collect_plain=True,
                                                   tag=tag0 or _tag_of(src0))
            if info0.get("ok") is False:
                return {"ok": False, "char": char,
                        "error": "包 %s 渲染失败：%s" % (name, info0.get("error"))}
            if man_cur is None and base_man:
                # 显式底稿：先确认这份 manifest 与 .r 逐条配套，再开跑
                with _stdout_to_stderr():
                    man = GROW.Manifest(base_man)
                    GROW._check_orig_hash(man, base_hash)
                    bundle_index, _rows = GROW._pick_bundle(
                        man, [p[0] for p in GROW._segments(src0, name)], src0, None)
                    if man.bundle(bundle_index)[0] != len(src0):
                        raise GROW.GrowError(
                            "底稿 manifest bundle[%d].size=%d != .r 长度 %d"
                            % (bundle_index, man.bundle(bundle_index)[0], len(src0)))
                man_cur, hash_cur = base_man, base_hash
                prod_man_name = os.path.basename(base_man)
            elif man_cur is None:
                pair = _pristine_manifest(src0, name)
                man_cur, hash_cur = pair["manifest"], pair["hash"]
                prod_man_name = os.path.basename(pair["manifest"])
                bundle_index = pair["bundle_index"]
                # 用原始基线重算是刻意的；安装时会与游戏里现有清单合并，
                # 只替换本次改的包，不会冲掉别的补丁。
            else:
                with _stdout_to_stderr():
                    man = GROW.Manifest(man_cur)
                    parts_src = GROW._segments(src0, name)
                    bundle_index, _rows = GROW._pick_bundle(
                        man, [p[0] for p in parts_src], src0, None)
            _tg = time.time()
            one, r_bytes, man_cur, hash_cur = _grow_one_bundle(
                name, groups.get(name, {}), char, src0, blocks0, plains0,
                man_cur, hash_cur, bundle_index, dry=dry,
                # 底稿文件也要是现包：grow.py 会把它拷进 _input 当输入
                src_file=(base_r if base_r else bundle_path(name)), entry_map=use_map)
            _mark("grow", _tg)
            if not one.get("ok"):
                one["char"] = char
                return one
            total_grew += one["grew"]
            all_blocks += one["blocks"]
            all_grows += one["grows"]
            grown.append((name, r_bytes, one))
            pl_map[name] = plains0
    except GROW.GrowError as e:
        return {"ok": False, "char": char, "error": "扩段失败：%s" % e}
    except Exception as e:
        import traceback
        return {"ok": False, "char": char, "error": "扩段异常：%s: %s" % (type(e).__name__, e),
                "trace": traceback.format_exc()[-1200:]}

    # 每个包都要拿最终 manifest 自检一遍（段数 / 偏移 / size / 可解）
    _t = time.time()
    problems = []
    for name, r_bytes, one in grown:
        touched = [g["new_off"] for g in (one.get("grows") or [])]
        _probs = _check_product(name, r_bytes, man_cur, one["bundle_index"],
                                only_offsets=touched, full=False)
        if _probs:
            # 快路报错才走全量：把清单也解一遍，给出完整原因（正常永不触发）
            _probs = _check_product(name, r_bytes, man_cur, one["bundle_index"],
                                    only_offsets=None, full=True)
        problems += ["%s: %s" % (name, p) for p in _probs]
    _mark("verify", _t)
    if problems:
        return {"ok": False, "char": char,
                "error": "产物自检失败：" + "；".join(problems[:4]),
                "problems": problems,
                "grew": total_grew, "grows": all_grows}
    # 值校验：结构对不代表值落地，单独再过一遍（dry 没有产物字节，跳过）
    vchecked = None
    if not dry:
        vprobs = []
        vchecked = 0
        for _name, _r, _one in grown:
            _p, _c = verify_entries(char, _name, _r, groups.get(_name, {}),
                                    _product_off_map(_one))
            vprobs += ["%s: %s" % (_name, x) for x in _p]
            vchecked += _c
        if vprobs:
            return {"ok": False, "char": char,
                    "error": "产物回读校验失败（值没落地）：" + "；".join(vprobs[:4]),
                    "problems": vprobs, "verified_fields": vchecked,
                    "grew": total_grew, "grows": all_grows}
    if total_grew > GROW_MAX_BYTES:
        return {"ok": False, "char": char,
                "error": "本次共要扩 %d 字节，超过上限 %d" % (total_grew, GROW_MAX_BYTES),
                "grew": total_grew}

    spare = min((b["headroom"] for b in all_blocks if b["headroom"] is not None),
                default=None)
    res = {"ok": True, "char": char, "hit": hit, "sacrificed": [],
           "verified_fields": vchecked,
           "grew": total_grew, "spare": spare,
           "bundles": [n for n, _r, _o in grown],
           "grows": all_grows, "blocks": all_blocks,
           "dry": dry, "installed": False,
           "saved": False}

    if dry:
        res["products"] = None
        return res

    _t = time.time()
    _ensure_disk_space(600, protect=char)
    products = [_write_products(char, name, r_bytes, man_cur, out_name=prod_man_name)
                for name, r_bytes, _one in grown]
    _mark("write", _t)

    # 产物 .r 的内容变了，CRC 必然变。manifest 包表里记的还是旧 CRC，
    # 不写回去装上去就会被游戏判成损坏（grow.py 只用 CRC 认包，不负责写）。
    _t = time.time()
    try:
        import apply_all
        crc_done = []
        for _i, prod in enumerate(products):
            _one = grown[_i][2] if _i < len(grown) else {}
            info = apply_all.sync_product_crc(
                prod["r"]["path"], prod["manifest"]["path"], prod["hash"]["path"],
                bundle_index=_one.get("bundle_index"), layout=_one.get("layout"))
            crc_done.append(info)
            for key, src in (("manifest", prod["manifest"]), ("hash", prod["hash"])):
                src["md5"] = apply_all.md5file(src["path"])
                src["size"] = os.path.getsize(src["path"])
        res_crc = crc_done[0]
    except Exception as e:
        return {"ok": False, "char": char,
                "error": "产物 CRC 同步失败：%s: %s" % (type(e).__name__, e)}
    _mark("crc", _t)

    res["products"] = {"bundles": products, "manifest": products[0]["manifest"],
                       "hash": products[0]["hash"]}
    res["r_path"] = products[0]["r"]["path"]
    res["r_md5"] = products[0]["r"]["md5"]
    res["r_size"] = products[0]["r"]["size"]
    res["manifest_path"] = products[0]["manifest"]["path"]
    res["manifest_md5"] = products[0]["manifest"]["md5"]
    res["hash_path"] = products[0]["hash"]["path"]
    res["hash_md5"] = products[0]["hash"]["md5"]
    res["crc"] = res_crc["crc"]
    res["hash_text"] = products[0]["hash"]["text"]
    res["offset_map"] = {}
    for _n, _r, one in grown:
        res["offset_map"].update(one.get("offset_map") or {})

    meta = {"char": char, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "grew": total_grew, "hit": hit,
            "bundles": [{"name": p["bundle"], "r": p["r"]["path"],
                         "r_md5": p["r"]["md5"], "r_size": p["r"]["size"]}
                        for p in products],
            "manifest": products[0]["manifest"],
            "hash": products[0]["hash"],
            "grows": all_grows}
    out = os.path.join(GROW_DIR, char)
    os.makedirs(out, exist_ok=True)
    meta_path = os.path.join(out, "grow_last.json")
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1, sort_keys=True)
    res["meta_path"] = meta_path

    res["saved"] = False
    _t = time.time()
    if req.get("install"):
        ins = install_grown({"char": char, "dest_root": req.get("dest_root"),
                             "dest_bundle_dir": req.get("dest_bundle_dir"),
                             "dest_manifest_dir": req.get("dest_manifest_dir"),
                             "plains": pl_map})
        res["install"] = ins
        if ins.get("ok"):
            # 装到 dest_root（测试用假游戏目录）是演练，游戏目录一个字节没动，
            # 值表也不能记成"已经装好了"
            if req.get("dest_bundle_dir"):
                _dest_bdir = req["dest_bundle_dir"]
            elif req.get("dest_root"):
                _dest_bdir = os.path.join(req["dest_root"], "BundleFiles")
            else:
                _dest_bdir = os.path.join(DATA_RES, "default_package", "BundleFiles")
            for _name, _r, _one in grown:
                try:
                    # 校验要读"装到哪儿"，不是永远读游戏目录：演练装到临时目录时
                    # 读游戏目录必然对不上（实测报"与产物不一致"）。
                    _dst = os.path.join(_dest_bdir, _name)
                    _cur = open(_dst if os.path.exists(_dst) else bundle_path(_name), "rb").read()
                except OSError as _e:
                    res["ok"] = False
                    res["error"] = "装完读不回 %s：%s" % (_name, _e)
                    break
                if _cur != bytes(_r):
                    res["ok"] = False
                    res["error"] = ("装上去的 %s 与产物不一致（%d vs %d 字节）"
                                    % (_name, len(_cur), len(bytes(_r))))
                    break
            if not (req.get("dest_root") or req.get("dest_bundle_dir")):
                save_patches(patches, reason="install", char=char)
                res["saved"] = True
            log_write({"kind": "install", "char": char, "hit": hit, "grew": total_grew,
                       "crc": res.get("crc"), "r_md5": res.get("r_md5"),
                       "r_size": res.get("r_size"),
                       "manifest_md5": res.get("manifest_md5"),
                       "rehearsal": bool(req.get("dest_root") or req.get("dest_bundle_dir")),
                       "ok": True})
        res["installed"] = bool(ins.get("ok"))
        if res["installed"] and not (req.get("dest_root") or req.get("dest_bundle_dir")):
            # 值表按"包里现在装着的值"重新记一遍：牺牲/圆整过程里的中间值
            # 一旦留在表里，面板就会把它当成默认值显示成"未写入"。
            # 只有真的发生过牺牲/圆整才需要这趟回读：没有中间值时，表里就是
            # 刚写下去的那套值，回读一次要 8 秒（实测 phases: 总 13.3s 里占 8.1s）。
            if res.get("sacrificed") or res.get("dropped"):
                try:
                    res["tableSynced"] = sync_table_to_file(char)
                except Exception as _e:
                    res["tableSynced"] = {"ok": False, "why": str(_e)}
            else:
                res["tableSynced"] = {"ok": True, "skipped": "没有牺牲/圆整，无需回读"}
        try:
            if res["installed"]:
                res["pruned"] = _prune_install_backups()
        except Exception as _e:
            res["pruned"] = {"ok": False, "why": str(_e)}
        if not ins.get("ok"):
            res["ok"] = False
            res["error"] = "产物已生成，但安装失败：%s" % ins.get("error")
        else:
            drop_caches_for([n for n, _r, _o in grown], "install")
            # 装完立刻自检：段表/size/CRC/.hash 任何一项对不上，游戏那边就是
            # "卡读取 + 删包"，必须在这里就报出来，而不是等用户进游戏才发现。
            try:
                _bad = _manifest_problems([n for n, _r, _o in grown])
            except Exception as _e:
                _bad = ["自检异常：%s" % _e]
            res["consistency"] = "ok" if not _bad else _bad
            if dropped:
                res["droppedStale"] = len(dropped)
            if _bad:
                res["ok"] = False
                res["error"] = "装完自检不通过（游戏会卡读取）：%s" % "；".join(_bad[:3])
    _mark("install", _t)
    try:
        _ph["ml"] = "calls=%d cold=%d ms=%d" % (ML.STATS["calls"], ML.STATS["cold"], int(ML.STATS["ms"]))
    except Exception:
        pass
    res["phases"] = _ph
    try:
        _real = int((time.time() - _enter) * 1000)
        sys.stderr.write("[timing] applyGrow %s 分段到 %dms 真实 %dms\n"
                         % (json.dumps(_ph, ensure_ascii=False), _ph.get("install", 0), _real))
        if _prof is not None and _real > 8000:
            try:
                _prof.disable()
                import pstats, io as _io
                _b = _io.StringIO()
                pstats.Stats(_prof, stream=_b).sort_stats("cumulative").print_stats(12)
                sys.stderr.write("[profile] 慢在哪：\n" + "\n".join(_b.getvalue().splitlines()[-16:]) + "\n")
            except Exception:
                pass
        sys.stderr.flush()
    except Exception:
        pass
    return res


def _current_manifest_rec(base_dir=None):
    """游戏"现在这份"manifest 在哪。

    首装机器上更新层 `.res` 里可能一份都没有（清单只在内置层
    `StreamingAssets/.res/default_package/`，而且直接躺在包目录里）；
    安装目标目录自己那份优先（那是我们上一次装出来的，别的包记录在里面）。
    """
    cands = []
    for d in (base_dir, _game_pkg_dir(),
              os.path.join(STREAM_RES, "default_package")):
        if d and os.path.isdir(d):
            cands.append(d)
    for d in cands:
        try:
            rec = ML.latest_manifest(d, d, os.path.join(OUT_DIR, "restore_manifest"))
        except Exception:
            continue
        return rec
    return None


def _merge_manifest(product_path, r_paths, base_dir=None):
    """把产物清单合并进"游戏里现在这份"：只替换本次安装的那几个包。

    产物清单是从原始基线推出来的，它记的其它包还是出厂状态；直接装上去会把
    别的包（之前打的补丁）的 size/CRC 一起冲回出厂，游戏就判损坏。
    包表里的 id 是稳定的，用它对齐，只搬"这次改的包"的记录和段表。
    """
    try:
        rec = _current_manifest_rec(base_dir)
        if not rec:
            return product_path
        cur = GROW.Manifest(rec["manifest"])
        prod = GROW.Manifest(product_path)
    except Exception:
        return product_path
    if cur.bundle_count != prod.bundle_count or cur.chunk_count != prod.chunk_count:
        return product_path
    data = bytearray(cur.data)
    replaced = 0
    for rp in r_paths:
        try:
            rb = _read_file(rp)
            parts = GROW._segments(rb, os.path.basename(rp))
        except Exception:
            continue
        crc = zlib.crc32(rb) & 0xffffffff
        hits = [i for i in range(prod.bundle_count)
                if prod.bundle(i)[2] == crc and prod.bundle(i)[0] == len(rb)]
        if len(hits) != 1:
            continue
        pidx = hits[0]
        bid = prod.bundle(pidx)[1]
        cidx = [i for i in range(cur.bundle_count) if cur.bundle(i)[1] == bid]
        if len(cidx) != 1:
            continue
        cidx = cidx[0]
        p_rows = prod.chunks_of(pidx)
        c_rows = cur.chunks_of(cidx)
        if len(p_rows) != len(c_rows) or len(c_rows) != len(parts):
            continue
        struct.pack_into("<q", data, cur.bundle_start + cidx * GROW.BUNDLE_SIZE, len(rb))
        struct.pack_into("<I", data, cur.bundle_start + cidx * GROW.BUNDLE_SIZE + 12, crc)
        for (prow, _po), (crow, _co) in zip(p_rows, c_rows):
            src = prod.chunk_start + prow * GROW.CHUNK_SIZE
            dst = cur.chunk_start + crow * GROW.CHUNK_SIZE
            data[dst:dst + GROW.CHUNK_SIZE] = prod.data[src:src + GROW.CHUNK_SIZE]
            struct.pack_into("<I", data, dst, cidx)   # 段表 +0 是包下标，按新清单写
        replaced += 1
    if not replaced:
        return product_path
    tmp = os.path.join(OUT_DIR, "_merge")
    os.makedirs(tmp, exist_ok=True)
    mp = os.path.join(tmp, os.path.basename(product_path))
    hp = os.path.join(tmp, _hash_name(os.path.basename(product_path)))
    with open(mp, "wb") as f:
        f.write(bytes(data))
    with open(hp, "wb") as f:
        f.write(md5(bytes(data)).encode("ascii"))
    return mp


def _buildin_manifests():
    """StreamingAssets 里那份"随游戏安装"的清单（它校验的是同目录下的 .r）。"""
    out = []
    for d in (STREAM_RES, os.path.join(STREAM_RES, "default_package")):
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            if not f.endswith(".bytes") or "default_package" not in f:
                continue
            mp = os.path.join(d, f)
            hp = os.path.join(d, _hash_name(f))
            if os.path.exists(hp):
                out.append((mp, hp))
    return out


def _buildin_update(name, rb):
    """同一个 .r 如果也记在 StreamingAssets 那份清单里，得同步改它的记录。

    这类副本游戏是按**内置清单**校验的：只改 BundleFiles 那份清单，
    内置清单还记着出厂长度/CRC，启动时就报"游戏文件损坏"（实测踩过）。
    """
    res = []
    parts = GROW._segments(rb, name)
    key_new = (len(rb), zlib.crc32(rb) & 0xFFFFFFFF)
    keys = []
    try:
        cur = _read_file(bundle_path(name))
        keys.append((len(cur), zlib.crc32(cur) & 0xFFFFFFFF))
    except Exception:
        pass
    bp = backup_path(name)
    if bp and os.path.exists(bp):
        try:
            pr = _read_file(bp)
            keys.append((len(pr), zlib.crc32(pr) & 0xFFFFFFFF))
        except Exception:
            pass
    keys.append(key_new)
    tmp = os.path.join(OUT_DIR, "_buildin")
    os.makedirs(tmp, exist_ok=True)
    for mp, hp in _buildin_manifests():
        try:
            man = GROW.Manifest(mp)
        except Exception:
            continue
        idxs = [i for i in range(man.bundle_count)
                if (man.bundle(i)[0], man.bundle(i)[2]) in keys]
        idxs = [i for i in idxs if len(man.chunks_of(i)) == len(parts)]
        if len(idxs) != 1:
            continue          # 这个包不在这份清单里
        idx = idxs[0]
        rows = man.chunks_of(idx)
        if len(rows) != len(parts):
            raise GROW.GrowError(
                "内置清单 %s 里这个包有 %d 条段记录，文件有 %d 段，对不上"
                % (os.path.basename(mp), len(rows), len(parts)))
        data = bytearray(man.data)
        b_pos = man.bundle_start + idx * GROW.BUNDLE_SIZE
        struct.pack_into("<q", data, b_pos, len(rb))
        struct.pack_into("<I", data, b_pos + 12, key_new[1])
        for i, (row, _o) in enumerate(rows):
            base = man.chunk_start + row * GROW.CHUNK_SIZE
            struct.pack_into("<Q", data, base + 4, parts[i][0])
            if i + 2 < len(parts):
                struct.pack_into("<I", data, base + 24, parts[i + 2][0] - parts[i + 1][0])
        nm = os.path.join(tmp, os.path.basename(mp))
        nh = os.path.join(tmp, os.path.basename(hp))
        with open(nm, "wb") as f:
            f.write(bytes(data))
        with open(nh, "wb") as f:
            f.write(md5(bytes(data)).encode("ascii"))
        res.append((nm, mp))
        res.append((nh, hp))
    return res


def _hash_name(man_name):
    return (man_name[:-len(".bytes")] + ".hash") if man_name.endswith(".bytes") \
        else man_name + ".hash"


def _rollback_install(backup):
    """把 install_backup_* 里的三个文件原样拷回去，并逐个用 md5 确认。"""
    if not backup:
        return False
    ok = True
    for item in backup:
        dst = item.get("dest")
        if not dst:
            ok = False
            continue
        if item.get("new"):
            # 这次是新增进更新层的，回滚就是把它删掉（内置层那份还在）
            try:
                if os.path.exists(dst):
                    os.remove(dst)
            except Exception:
                ok = False
            continue
        try:
            shutil.copy2(item["path"], dst)
            ok = ok and md5file(dst) == item["md5"]
        except Exception:
            ok = False
    return ok


def install_grown(req):
    """把扩段产物的三个文件（.r / manifest / .hash）一起装进游戏目录。

    拷之前先把游戏目录里现有的三个文件备份到 output/install_backup_<时间戳>/，
    备份失败（或备份后 md5 对不上）就中止，一个字节都不写。

    req: {"char": ..., "r": 可选, "manifest": 可选, "hash": 可选,
          "dest_root": 可选（测试用假游戏目录）}
    """
    char = req.get("char") or ""
    r_path = req.get("r")
    m_path = req.get("manifest")
    h_path = req.get("hash")
    bundles = None
    if r_path and m_path and h_path:
        bundles = [{"name": os.path.basename(r_path), "r": r_path}]
    else:
        meta_path = os.path.join(GROW_DIR, char, "grow_last.json")
        if not os.path.exists(meta_path):
            return {"ok": False, "error": "还没有 applyGrow 产物：%s 不存在" % meta_path}
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        bundles = meta.get("bundles") or []
        m_path = (meta.get("manifest") or {}).get("path")
        h_path = (meta.get("hash") or {}).get("path")
        if not bundles or not m_path or not h_path:
            return {"ok": False, "error": "grow_last.json 不完整：%s" % meta_path}

    # 内置归档绝不允许经安装路径写进游戏：产物里冒出一条就拒装，不能指望上游已经
    # 滤干净——这条是把"游戏能启动"钉死在安装口上。判据动态，不写死包名。
    _bad = [os.path.basename(b.get("name") or "") for b in bundles]
    _bad = [n for n in _bad if _is_builtin_archive(n)]
    if _bad:
        return {"ok": False, "stage": "prepare",
                "error": "产物里含内置归档 %s，拒绝安装（游戏只读 StreamingAssets 那份，"
                         "改更新层副本会让主清单与内置名录对不上）" % "、".join(_bad)}

    missing = [p for p in [b["r"] for b in bundles] + [m_path, h_path]
               if not p or not os.path.exists(p)]
    if missing:
        return {"ok": False, "stage": "prepare",
                "error": "产物文件不存在：%s" % "，".join(map(str, missing))}

    # 产物清单必须是游戏当前版本的名字：拿旧版本名写回去 = 把游戏降级，
    # 而且 ManifestsFiles 里根本没有那个文件，下面的备份会直接失败。
    # 当前版本要从"游戏现在真正在用的那份"取：首装机器上它在内置层。
    cur_name = ""
    try:
        _rec = _current_manifest_rec()
        if _rec:
            cur_name = os.path.basename(_rec["manifest"])
    except Exception:
        cur_name = ""
    prod_name = os.path.basename(m_path)
    if cur_name and prod_name != cur_name:
        return {"ok": False, "stage": "prepare",
                "error": "产物是按旧清单 %s 算的，游戏现在是 %s。"
                         "游戏更新过：请在「设置 → 索引 → 完整重扫」跑一遍再装。"
                         % (prod_name, cur_name)}
    # 三个文件必须自洽：.hash == md5(manifest)，且 manifest 的 bundle size 与 .r 对得上
    if _read_file(h_path) != md5(_read_file(m_path)).encode("ascii"):
        return {"ok": False, "stage": "prepare",
                "error": ".hash 内容 != md5(manifest)，产物不成套"}
    for b in bundles:
        rb = _read_file(b["r"])
        try:
            with _stdout_to_stderr():
                man = GROW.Manifest(m_path)
                parts = GROW._segments(rb, b["name"])
                idx, _rows = GROW._pick_bundle(man, [p[0] for p in parts], rb, None)
        except Exception as e:
            return {"ok": False, "stage": "prepare",
                    "error": "manifest 与 %s 不配套：%s: %s"
                             % (b["name"], type(e).__name__, e)}
        if man.bundle(idx)[0] != len(rb):
            return {"ok": False, "stage": "prepare",
                    "error": "manifest bundle size %d != %s 长度 %d"
                             % (man.bundle(idx)[0], b["name"], len(rb))}

    dest_root = req.get("dest_root") or os.path.join(DATA_RES, "default_package")
    # 预览副本住在 StreamingAssets（包和清单同级、没有 BundleFiles/ManifestFiles 子目录），
    # 所以两个目录要能分开指定。
    bundle_dir = req.get("dest_bundle_dir") or os.path.join(dest_root, "BundleFiles")
    man_dir = req.get("dest_manifest_dir") or os.path.join(dest_root, "ManifestFiles")
    # 产物清单只更新本次这几个包，其余包沿用游戏里现有的记录（否则会把别的补丁冲掉）
    # 合并基准优先用安装目标目录那份：首装机器的更新层是空的，清单只在内置层。
    merged = _merge_manifest(m_path, [b["r"] for b in bundles], base_dir=man_dir)
    m_path = merged
    h_path = os.path.join(os.path.dirname(merged), _hash_name(os.path.basename(merged)))
    targets = [(b["r"], os.path.join(bundle_dir, b["name"])) for b in bundles]
    targets.append((m_path, os.path.join(man_dir, os.path.basename(m_path))))
    targets.append((h_path, os.path.join(man_dir, os.path.basename(h_path))))
    # 装进 StreamingAssets 才动内置清单；装进下载目录时**绝不能**碰它，
    # 否则启动器按自己的清单比文件大小就会判"文件损坏"（实测踩过）。
    stream_install = os.path.abspath(bundle_dir).startswith(os.path.abspath(STREAM_RES))
    for b in (bundles if stream_install else []):
        try:
            targets.extend(_buildin_update(b["name"], _read_file(b["r"])))
        except Exception as e:
            return {"ok": False, "stage": "prepare",
                    "error": "内置清单同步准备失败：%s: %s" % (type(e).__name__, e)}

    # 热更会把更新层里的包删掉、只剩内置层那份（这次 2z58 就是这样）。
    # 这种包该装进更新层（内置层不动，游戏按"更新层优先"读到我们的补丁），
    # 目标文件此刻还不存在，属于"新增文件"，备份阶段不该拦。
    # 清单同理：首装机器更新层里一份清单都没有（全在内置层），第一次装补丁
    # 就是在更新层"新建"清单；只有目标目录里一份清单都没有时才允许新建，
    # 否则宁可报错，也不能往已有清单旁边再塞一份不同版本号的。
    man_dir_empty = not any(r["has_hash"] for r in ML.scan_manifests(man_dir)) \
        if man_dir else True
    new_dests = {}
    for _src, dst in targets:
        if os.path.exists(dst):
            continue
        if not _src or not os.path.exists(_src):
            continue
        d_abs = os.path.abspath(dst)
        b_abs = os.path.abspath(bundle_dir)
        if d_abs.startswith(b_abs) and not d_abs.startswith(os.path.abspath(STREAM_RES)):
            new_dests[d_abs] = _src
        elif man_dir_empty and os.path.dirname(d_abs) == os.path.abspath(man_dir):
            new_dests[d_abs] = _src

    stamp = time.strftime("%Y%m%d_%H%M%S")
    bdir = os.path.join(OUT_DIR, "install_backup_" + stamp)
    backup = []
    try:
        os.makedirs(bdir, exist_ok=True)
        for _src, dst in targets:
            if not os.path.exists(dst):
                if os.path.abspath(dst) in new_dests:
                    backup.append({"path": None, "dest": dst, "md5": None,
                                   "size": 0, "new": True,
                                   "from": os.path.abspath(new_dests[os.path.abspath(dst)])})
                    continue
                raise GROW.GrowError("游戏目录里没有 %s，无法备份，已中止" % dst)
            bdst = os.path.join(bdir, os.path.basename(dst))
            shutil.copy2(dst, bdst)
            want, got = md5file(dst), md5file(bdst)
            if want != got:
                raise GROW.GrowError("备份 %s 之后 md5 不符（%s != %s），已中止"
                                     % (bdst, got, want))
            backup.append({"path": bdst, "dest": dst, "md5": got,
                           "size": os.path.getsize(bdst)})
    except Exception as e:
        import traceback
        return {"ok": False, "stage": "backup", "backup_dir": bdir,
                "error": "备份失败，已中止（游戏目录一个字节都没写）：%s" % e,
                "trace": traceback.format_exc()[-1200:]}

    # 扩容走的是另一条写盘路径，以前完全没做记账：physics/backup 里没有原件、
    # backup.json 里没有 orig/patched md5。结果就是"第一次装成功、第二次被守卫拒"，
    # 报"现包既不是初始化时的原件、也不是本工具改出来的"。这里补齐。
    def _pristine_live(name):
        # 原件优先取内置层：更新层那份可能是上一次装补丁写的（内容已经改过），
        # 拿它当"原件"记账会把凭据写脏，下次就没法判断"现包是不是原版"了。
        stream = os.path.join(STREAM_RES, name)
        if os.path.exists(stream):
            return stream
        p = os.path.join(bundle_dir, name)
        return p if os.path.exists(p) else (bundle_path(name) or p)

    olds = {}
    for b in bundles:
        live = _pristine_live(b["name"])
        try:
            olds[b["name"]] = _read_file(live)
        except Exception:
            olds[b["name"]] = b""
    try:
        for b in bundles:
            _backup_verified(b["name"], _pristine_live(b["name"]))
    except Exception as e:
        return {"ok": False, "stage": "backup",
                "error": "原件备份失败，已中止（游戏目录一个字节都没写）：%s" % e}

    _t0 = time.time()
    installed = []
    try:
        for src, dst in targets:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            # 先写临时文件、md5 校验过再 os.replace：单个文件要么是旧的、要么是新的，
            # 不会出现"拷了一半"的包（三个文件之间的成套性靠下面的回滚兜）
            tmp = dst + ".dsh-tmp"
            shutil.copy2(src, tmp)
            want, got = md5file(src), md5file(tmp)
            if want != got:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise GROW.GrowError("写入 %s 后 md5 不符（%s != %s）" % (dst, got, want))
            os.replace(tmp, dst)
            installed.append({"path": dst, "md5": got, "size": os.path.getsize(dst)})
    except Exception as e:
        import traceback
        # 写到一半失败必须立刻回滚：三个文件是"成套"才有意义，
        # 半新半旧（比如 manifest 新、.r 旧）游戏会直接判损坏并删包。
        rolled = _rollback_install(backup)
        return {"ok": False, "stage": "install", "backup_dir": bdir, "backup": backup,
                "installed": installed, "rolled_back": rolled,
                "error": "安装失败，%s：%s"
                         % ("已回滚到安装前" if rolled else "回滚也失败了，请手动用备份恢复", e),
                "trace": traceback.format_exc()[-1200:]}
    _t_written = time.time()
    for b in bundles:
        name = b["name"]
        try:
            new_bytes = _read_file(os.path.join(bundle_dir, name))
        except Exception:
            continue
        try:
            remap_patch_offsets(name, olds.get(name) or b"", new_bytes)
        except Exception as e:
            sys.stderr.write("[warn] 扩容后补丁表偏移重映射失败：%s\n" % e)
        try:
            note_patched(name, new_bytes)
        except Exception as e:
            sys.stderr.write("[warn] 扩容后记产物 md5 失败：%s\n" % e)
    # 扩段会把段重新切一遍：段偏移索引、组件缓存、清单缓存全作废。
    # 不清就会出现"第一次装好、第二次报 偏移 2018787 不是 UnityFS 段"。
    # 不要 drop_caches：它会把 _INDEX 置空，下一次任何操作都要全量比对
    # （实测 15 秒级）。这里只重算这几个包的条目，其余缓存按包失效。
    try:
        _miss = {b["name"] for b in bundles if not refresh_index_touch(b["name"])}
        if _miss:
            refresh_index(_miss)
    except Exception as e:
        sys.stderr.write("[warn] 索引刷新失败：%s\n" % e)
    try:
        drop_caches_for({b["name"] for b in bundles}, "grow-install")
    except Exception:
        pass
    # 优先"改写偏移"，改写不了才整段删（前者不触发重扫，快 15 秒级别）
    try:
        bad = set()
        for b in bundles:
            nm = b["name"]
            try:
                ok_rows = remap_prefab_rows(nm, olds.get(nm) or b"",
                                            _read_file(os.path.join(bundle_dir, nm)))
            except Exception:
                ok_rows = False
            if not ok_rows:
                bad.add(nm)
        if bad:
            drop_prefab_rows(bad)
    except Exception:
        try:
            drop_prefab_rows({b["name"] for b in bundles})
        except Exception:
            pass
    sys.stderr.write("[timing] install_grown 写盘 %.1fs 收尾 %.1fs 总 %.1fs\n"
                     % (_t_written - _t0, time.time() - _t_written, time.time() - _t0))
    try:
        mark_game_state()          # 自己写的清单也是"当前状态"，否则会被当成游戏更新
    except Exception:
        pass
    sys.stderr.flush()
    return {"ok": True, "backup_dir": bdir, "backup": backup, "installed": installed}


_PREFAB_SUFFIX_FIELDS_CACHE = {}


def _prefab_prefix(asset_name):
    """资产组件名 -> 预览副本组件名。

    "ast_1_05_cloth_016_MagicaCloth(fbx_05_cloth_016_lod0)_XX"
      -> "MagicaCloth(fbx_05_cloth_016_lod0)_XX"
    """
    i = asset_name.find("MagicaCloth(")
    return asset_name[i:] if i >= 0 else None


def _installed_crcs():
    """已装清单里所有包的 CRC32 集合（用来判断某份文件游戏到底会不会读）。"""
    try:
        import apply_all
        rec = _game_pkg_dir() and apply_all.ML.latest_manifest(_game_pkg_dir(), apply_all.RESTORE_DIR)
        with _stdout_to_stderr():
            man = GROW.Manifest(rec["manifest"])
        return {man.bundle(i)[2] for i in range(man.bundle_count)}
    except Exception:
        return None


def _prefab_copies(char):
    """找出该角色"预览/展示副本"（预制体序列化）里的对应组件。

    返回 [{"bundle", "off", "name", "asset_name", "live", "fields"}]。
    live 表示该文件在已装清单里（游戏真的会读它）。
    """
    comps = components_of(char)
    by_prefab = {}
    for c in comps:
        for cp in c["copies"]:
            if cp.get("mode") != "asset":
                continue
            pn = _prefab_prefix(cp["name"])
            if pn:
                by_prefab[pn] = cp["name"]
    if not by_prefab:
        return []
    crcs = _installed_crcs()
    info = load_chars().get(char) or {}
    # 角色配置里已经记了"哪些包里还有这个角色的副本"，直接问它，
    # 不要全库扫（扫一遍 500 多秒，全是白解压）。
    spots = []
    for t in info.get("targets") or []:
        b = t.get("bundle")
        if not b:
            continue
        spots.append((b, t.get("offset")))
    out, seen = [], set()
    names = set(by_prefab)
    for bundle, only_off in spots:
        if bundle_path(bundle) is None or not os.path.exists(bundle_path(bundle)):
            continue
        offs = [only_off] if only_off is not None else list(
            (load_index().get(bundle) or {}).get("offsets") or [])
        for off in offs:
            try:
                env = env_of(bundle, off)
            except Exception:
                continue
            for o, tt, name, root, mode in env:
                if name not in names:
                    continue
                key = (bundle, name)
                if key in seen:
                    continue
                seen.add(key)
                sd = tt.get("serializeData")
                fields = []
                for key, path in PARAMS.items():
                    try:
                        _v, ok = ct.get_path(sd, path)
                    except Exception:
                        ok = False
                    if ok:
                        fields.append(key)
                live = None
                if crcs is not None:
                    try:
                        with open(bundle_path(bundle), "rb") as f:
                            live = (zlib.crc32(f.read()) & 0xffffffff) in crcs
                    except Exception:
                        live = False
                out.append({"bundle": bundle, "off": off, "name": name,
                            "asset_name": by_prefab[name], "live": live,
                            "mode": mode, "fields": fields})
    return out


def _prefab_current_matches(bundle, want):
    """游戏里那份预览副本是不是已经等于想要的参数了。

    注意不能用 env_of()：它读的是**原始备份**（渲染要从基线出发），
    用它判断"现在装着什么"会永远看到出厂值。
    """
    fp = bundle_path(bundle)
    if not os.path.exists(fp):
        return False
    try:
        src = _read_file(fp)
        # 只解"表里记过的那些段"，不必把 195 段全解一遍
        offs = set()
        for k in load_patches():
            parts_ = k.split("|", 2)
            if parts_[0] == bundle:
                offs.add(int(parts_[1]))
        segs = GROW._segments(src, bundle)
        if offs:
            segs = [(o, h) for o, h in segs if o in offs]
        rows = []
        with _stdout_to_stderr():
            for off, _h in segs:
                hh = F.read_header(src, off)
                _u, _m, data = F._part_bytes_and_blocks(src, hh)
                env = UnityPy.load(data)
                rows += list(ct.components(env, "prefab"))
    except Exception:
        return False
    seen = 0
    for obj, tt, name, root in rows:
        if name not in want:
            continue
        seen += 1
        sd = tt.get("serializeData")
        for k, v in want[name].items():
            path = PARAMS.get(k)
            if not path:
                continue
            cur, ok = ct.get_path(sd, path)
            if not ok:
                continue
            if isinstance(cur, dict):
                cur = cur.get("value")
            try:
                if abs(float(cur) - float(v)) > 1e-6:
                    return False
            except Exception:
                if cur != v:
                    return False
    return seen > 0


def _prime_manifest_for(bundle, pristine_path):
    """把清单里这个包的记录改回"原始文件"的长度/CRC，供从原始文件重算用。

    预览副本被改过之后，清单记的是拉长后的长度，直接拿原始文件去扩会报
    "bundle size != 原文件大小"。这里只在**内存/临时文件**里把这一条改回去，
    其它包的记录原样保留（用备份时代的旧清单会冲掉别的包的记录）。
    """
    import apply_all
    rec = _game_pkg_dir() and apply_all.ML.latest_manifest(_game_pkg_dir(), apply_all.RESTORE_DIR)
    man_path, hash_path = rec["manifest"], rec["hash"]
    man = GROW.Manifest(man_path)
    pr = _read_file(pristine_path)
    cur = _read_file(bundle_path(bundle))
    idx, _rows = GROW._pick_bundle(man, [p[0] for p in GROW._segments(cur, bundle)],
                                   cur, None)
    data = bytearray(man.data)
    b_pos = man.bundle_start + idx * GROW.BUNDLE_SIZE
    struct.pack_into("<q", data, b_pos, len(pr))
    struct.pack_into("<I", data, b_pos + 12, zlib.crc32(pr) & 0xffffffff)
    # 段偏移也要改回原始文件的：拉长过的包里，后面所有段的偏移都被推后了，
    # 只改 size/CRC 的话从原始文件重算会在第一处偏移就报"与文件不符"。
    parts = GROW._segments(pr, bundle)
    rows = man.chunks_of(idx)
    if len(rows) != len(parts):
        raise GROW.GrowError("原始文件有 %d 段，清单记录 %d 条，对不上"
                             % (len(parts), len(rows)))
    for i, (row, _o) in enumerate(rows):
        struct.pack_into("<Q", data, man.chunk_start + row * GROW.CHUNK_SIZE + 4,
                         parts[i][0])
    # +24 沿用既有约定：等于"下一条记录那一段的 size"（不是自己那段的 size）。
    # 最后一行指向下一个包，那个包没动，保持原值。
    for i, (row, _o) in enumerate(rows):
        if i + 2 < len(parts):
            nxt = parts[i + 2][0] - parts[i + 1][0]
            struct.pack_into("<I", data, man.chunk_start + row * GROW.CHUNK_SIZE + 24, nxt)
    tmp = os.path.join(OUT_DIR, "_prime")
    os.makedirs(tmp, exist_ok=True)
    mp = os.path.join(tmp, os.path.basename(man_path))
    hp = os.path.join(tmp, os.path.basename(hash_path))
    with open(mp, "wb") as f:
        f.write(bytes(data))
    with open(hp, "wb") as f:
        f.write(md5(bytes(data)).encode("ascii"))
    return {"manifest": mp, "hash": hp, "bundle_index": idx,
            "pristine": pristine_path}


def act_prefab_sync(req):
    """把当前调好的参数同步到"预览副本"（StreamingAssets 里的预制体）。

    只写两边都有的字段：预览副本是预制体序列化，没有 bend / angleRestore /
    springUse 这些，硬写会静默跳过，所以先探测再写。
    """
    char = req.get("char")
    if not char:
        return {"ok": False, "error": "缺少 char"}
    if req.get("install"):
        _refuse = _running_refusal()
        if _refuse:
            return _refuse
    copies = _prefab_copies(char)
    if not copies:
        return {"ok": False, "error": "这个角色没找到预览副本（可能只在大地图用）"}
    live = [c for c in copies if c["live"]]
    dead = [c for c in copies if not c["live"]]
    if not live:
        return {"ok": False,
                "error": "找到 %d 份预览副本，但都不在已装清单里（游戏不会读），不写"
                         % len(copies), "found": len(copies)}
    table = load_patches()
    written, skipped_fields = 0, set()
    by_name = {c["name"]: c for c in live}
    for c in components_of(char):
        asset_copy = next((cp for cp in c["copies"] if cp.get("mode") == "asset"), None)
        if not asset_copy:
            continue
        target = by_name.get(_prefab_prefix(asset_copy["name"]) or "")
        if not target:
            continue
        params = dict(c.get("params") or {})
        if not params:
            continue
        usable = {k: v for k, v in params.items() if k in target["fields"]}
        skipped_fields |= (set(params) - set(usable))
        if not usable:
            continue
        key = "%s|%d|%s" % (target["bundle"], target["off"], target["name"])
        merged = dict(table.get(key) or {})
        merged.update(usable)
        table[key] = merged
        written += 1
    if not written:
        return {"ok": False, "error": "预览副本里没有可写的字段"}
    bundles = sorted({c["bundle"] for c in live})
    for b in bundles:
        _ensure_backup(b)
    save_patches(table)
    res = {"ok": True, "written": written, "bundles": bundles,
           "dead_bundles": sorted({c["bundle"] for c in dead}),
           "unsupported": sorted(skipped_fields)}
    if not req.get("install"):
        return res
    # 已经一致就别重算（每次点安装都重做一遍既慢又没必要）
    want = {}
    for c in components_of(char):
        cp = next((x for x in c["copies"] if x.get("mode") == "asset"), None)
        if not cp:
            continue
        pn = _prefab_prefix(cp["name"]) or ""
        tgt = by_name.get(pn)
        if not tgt:
            continue
        want[pn] = {k: v for k, v in (c.get("params") or {}).items()
                    if k in tgt["fields"]}
    if len(bundles) == 1 and _prefab_current_matches(bundles[0], want):
        res.update({"ok": True, "installed": False, "grew": 0,
                    "already": True,
                    "note": "预览副本已经是这套参数，跳过"})
        return res

    # 写进**下载目录**（BundleFiles），不要写 StreamingAssets：
    # 内置副本受启动器"文件大小"校验管，一扩容就会弹"文件损坏"；
    # 下载目录里同样的包优先级更高，且启动器不管它。
    req2 = {"char": char, "bundles": bundles, "install": True,
            "dest_bundle_dir": req.get("dest_bundle_dir")
                               or os.path.join(DATA_RES, "default_package", "BundleFiles"),
            "dest_manifest_dir": req.get("dest_manifest_dir")}
    try:
        import apply_all
        rec = _game_pkg_dir() and apply_all.ML.latest_manifest(_game_pkg_dir(), apply_all.RESTORE_DIR)
        if rec:
            req2["base_manifest"] = rec["manifest"]
            req2["base_hash"] = rec["hash"]
    except Exception:
        pass
    # 上一轮已经改过这个包：清单记的是拉长后的长度，直接从原始文件重算会对不上。
    # 先把这一条记录临时改回原始长度/CRC，再从原始文件重算，别的包记录不动。
    if len(bundles) == 1:
        b = bundles[0]
        pristine = backup_path(b)
        try:
            cur_len = len(_read_file(bundle_path(b)))
        except Exception:
            cur_len = None
        if pristine and os.path.exists(pristine) and cur_len != os.path.getsize(pristine):
            try:
                primed = _prime_manifest_for(b, pristine)
                req2.update({"base_r": pristine,
                             "base_manifest": primed["manifest"],
                             "base_hash": primed["hash"]})
                res["rebuild"] = True
            except Exception as e:
                res["prime_error"] = "%s: %s" % (type(e).__name__, e)
    g = act_apply_grow(req2)
    res.update({"ok": bool(g.get("ok")), "grew": g.get("grew"),
                "installed": g.get("installed"), "error": g.get("error"),
                "install": g.get("install")})
    return res


def act_install(req):
    _refuse = _running_refusal()
    if _refuse:
        return _refuse
    char = req.get("char")
    # 游戏里那份已经被扩容过（长度 != 原始备份）时，绝不能走等长重渲染：
    # 等长产物是按原始长度算的，游戏清单里记的却是扩容后的长度，
    # _pick_bundle 会因"没有一条记录对得上"而报"无法唯一定位"（实测踩过）。
    # 这种情况直接走扩容安装，和智能安装同一条路。
    names_now = _char_bundles_of(char)
    grown_now = False
    for _n in names_now:
        _p = backup_path(_n)
        if os.path.exists(_p) and os.path.exists(bundle_path(_n)) and \
                os.path.getsize(bundle_path(_n)) != os.path.getsize(_p):
            grown_now = True
            break
    if grown_now:
        entries = {k: v for k, v in _entries_for(char).items()
                   if k.split("|", 1)[0] in set(names_now)}
        # 表里的 key 用的是资产组件全名（ast_…_MagicaCloth(…)_XX），
        # 而 applyGrow 认的是逻辑名（cloth_016_XX），必须按 (包, 偏移) 翻译。
        groups = {}
        for key, val in entries.items():
            _b, _off, _nm = key.split("|", 2)
            m = MESH_RE.search(_nm)
            _kind, _mesh = (m.group(1), m.group(2)) if m else ("cloth", "")
            groups.setdefault("%s_%s_%s" % (_kind, _mesh, ct.suffix(_nm)), val)
        if not groups:
            return {"ok": False, "error": "值表里没有可安装的条目"}
        res = act_apply_grow({"char": char, "targets": sorted(groups),
                              "groups": groups, "install": True})
        ins = (res.get("install") or {})
        return {"ok": bool(res.get("ok")), "via": "grow",
                "installed": ins.get("installed") or [],
                "grew": res.get("grew"), "error": res.get("error")}
    patches = load_patches()
    groups = {}
    for key, entry in patches.items():
        groups.setdefault(key.split("|", 2)[0], {})[key] = entry
    names = _char_bundles_of(char) or sorted(groups)
    done = []
    for name in names:
        if _is_builtin_archive(name):  # 内置归档：不写游戏
            continue
        if name in groups:
            data, blocks, info = render_bundle(name, groups[name])
            if data is None:
                return {"ok": False, "error": info.get("error", "渲染失败")}
            out = output_path(name)
            with open(out, "wb") as f:
                f.write(data)
        out = output_path(name)
        if not os.path.exists(out):
            continue
        _ensure_backup(name)

        # 写入前先确认游戏里那份 manifest 记录的 size 与产物一致。
        # 我们扩过段之后，manifest 记的是扩过的长度；直接拷一份等长 .r 上去
        # 会变成"size/CRC 与 manifest 不符"，游戏启动就判损坏。
        man_path = hash_path = None
        try:
            import apply_all
            rec = _game_pkg_dir() and apply_all.ML.latest_manifest(_game_pkg_dir(), apply_all.RESTORE_DIR)
            man_path, hash_path = rec["manifest"], rec["hash"]
            data_len = os.path.getsize(out)
            with _stdout_to_stderr():
                man0 = GROW.Manifest(man_path)
                idx0, _r0 = GROW._pick_bundle(
                    man0, [p[0] for p in GROW._segments(_read_file(out), name)],
                    _read_file(out), None)
            rec_size = man0.bundle(idx0)[0]
            if rec_size != data_len:
                return {"ok": False,
                        "error": "游戏里的 manifest 记录 %s 长度 %d 字节，产物是 %d 字节，"
                                 "直接覆盖会造成不一致。\n"
                                 "请先跑 apply_all.py --install 重装成一致状态，再试。"
                                 % (name, rec_size, data_len)}
        except Exception as e:
            return {"ok": False, "error": "安装前校验失败：%s: %s" % (type(e).__name__, e)}

        shutil.copy2(out, bundle_path(name))
        done.append({"name": name, "md5": md5file(bundle_path(name))})
        # 等长替换：内容变了 CRC 就变了，必须同步进 manifest 包表并重算 .hash
        try:
            import apply_all
            crc_info = apply_all.sync_product_crc(
                bundle_path(name), man_path, hash_path)
            done[-1]["crc"] = crc_info["crc"]
            done[-1]["manifest_md5"] = crc_info["manifest_md5"]
        except Exception as e:
            return {"ok": False, "installed": done,
                    "error": "包已写入，但 CRC 同步失败：%s: %s。\n"
                             "游戏现在可能不一致，请立刻跑 apply_all.py --install 修复。"
                             % (type(e).__name__, e)}
    if not done:
        return {"ok": False, "error": "还没有生成补丁"}
    return {"ok": True, "installed": done}


def act_revert(req):
    """还原这个角色：把它的条目改写成出厂默认值，再按整张表重渲染。"""
    _refuse = _running_refusal()
    if _refuse:
        return _refuse
    char = req.get("char")
    entries = _entries_for(char)
    if not entries:
        return {"ok": False, "error": "这个角色没有改过的记录"}

    saved = _backup_patches("revert")       # 行会被改写出厂值，先留原样
    patches = load_patches()
    restored = 0
    for key in entries:
        defaults = _defaults_for(key)
        if not defaults:
            patches.pop(key, None)
            continue
        patches[key] = defaults
        restored += 1
    save_patches(patches)

    # 要重装的包 = 值表里**所有**包，不只是这个角色的：
    # apply_grow 发现包被扩容过会先整体还原到原版（manifest 必须整体一致），
    # 那条路会把别的角色的包也退回原版；只重装本角色的包，别的角色就永远
    # 停在原版了（用户实测：还原 108001 之后 107002 的 UI 全变出厂值）。
    names = sorted({k.split("|", 2)[0] for k in patches})
    # 别的角色还带着补丁，原长度不一定装得下——直接复用扩容+安装那条成熟路径
    grown = act_apply_grow({"char": char, "bundles": names, "install": True})
    if not grown.get("ok"):
        return {"ok": False, "stage": "grow",
                "error": "还原时扩容/安装失败：%s" % (grown.get("error") or "未知原因")}
    done = [{"name": grown.get("bundles", [names[0]])[0] if grown.get("bundles") else names[0],
             "md5": grown.get("r_md5")}]
    return {"ok": True, "patches_backup": saved,
            "reverted": done, "entries": restored,
            "grew": grown.get("grew"), "spare": grown.get("spare"),
            "manifest_md5": grown.get("manifest_md5")}


def act_restore(req):
    """整体还原原版：所有留过备份的包 + manifest + .hash 一起回去。

    按约定，「还原原始文件」= 一切回出厂：包字节、manifest、值表（全部角色的
    调参）、面板草稿。值表清空前会归档到 output/patches_backup_restore_<时间>.json。

    还原范围必须是**全部有备份的包**，不能只还原某个角色的：
    实测只还原一部分时，没备份的包还带着扩容，而 manifest 已回原版 →
    游戏启动校验把对不上的包直接删掉（手册 §24），表现就是卡读取。
    还原完立刻自检；值表保留（用户调好的参数库，见下），但装补丁时会按
    "文件是否已回原版"自动丢弃陈旧条目，不会把旧值重放回去。
    """
    _refuse = _running_refusal()
    if _refuse:
        return _refuse

    # 1) 所有有备份的包一起还原
    names = []
    try:
        for f in os.listdir(BACKUP_DIR):
            if f.endswith(".orig"):
                names.append(f[:-len(".orig")])
    except OSError:
        names = []
    if not names:
        return {"ok": False, "error": "没有任何备份（physics/backup/*.orig），无法还原"}

    rec_bak = load_backup_record()
    done, wrong = [], []
    done_names = []
    stale_files = []
    for name in sorted(names):
        backup = backup_path(name)
        if not os.path.exists(backup):
            continue
        # 旧版本残留的包不属于这份清单，游戏不会读，别去动它（动了也只会
        # 在自检里多出一条永远修不掉的错）。
        if _is_stale_bundle(name):
            stale_files.append(name)
            continue
        # 原件优先用内置层：游戏从不写 StreamingAssets，那份一定是最初的样子。
        # 备份文件可能是"上一次扩容前拍的"，甚至被前人写脏过，不能全信。
        stream = os.path.join(STREAM_RES, name)
        if os.path.exists(stream):
            backup = stream
        try:
            shutil.copy2(backup, bundle_path(name))
        except Exception as e:
            wrong.append("%s 还原失败：%s" % (name, e))
            continue
        got = md5file(bundle_path(name))
        want = (rec_bak.get(name) or {}).get("orig_md5")
        row = {"name": name, "md5": got}
        if want and got != want:
            row["expect"] = want
            wrong.append("%s 还原后 md5 与记录的原始值不符（%s ≠ %s）" % (name, got[:12], want[:12]))
        done.append(row)
        done_names.append(name)
    if not done:
        return {"ok": False, "error": "备份文件都存在，但没有一个能还原成功"}

    # 2) manifest 与 .hash 一起回原版（只回 .r 会被判成损坏）
    try:
        import apply_all
        rec = apply_all.ML.latest_manifest(_game_pkg_dir(), apply_all.RESTORE_DIR)
        man_path, hash_path = rec["manifest"], rec["hash"]
        # 候选清单：baseline_<版本>、orig_manifests、各次 install_backup/update_backup。
        # 以前的逻辑是"有 baseline 就用它"，可 baseline 是热更/上次扩容后拍的快照，
        # 拿它配原版 .r 必然对不上（实测还原后自检报 3 个包段表不符）。
        cands = []
        ver = os.path.basename(man_path)
        try:
            for d in os.listdir(OUT_DIR):
                full = os.path.join(OUT_DIR, d)
                if not os.path.isdir(full):
                    continue
                if d.startswith(("baseline_", "install_backup_", "update_backup_")):
                    p = os.path.join(full, ver)
                    if os.path.exists(p):
                        cands.append(p)
        except OSError:
            pass
        for d in (ORIG_MAN_DIR, apply_all.RESTORE_DIR):
            p = os.path.join(d or "", ver)
            if d and os.path.exists(p):
                cands.append(p)
        cands.append(man_path)
        best = None
        for c in cands:
            h = c[:-len(".bytes")] + ".hash" if c.endswith(".bytes") else ""
            try:
                if h and os.path.exists(h):
                    if open(h, "rb").read().decode("ascii", "replace").strip().lower() != md5file(c):
                        continue
            except Exception:
                pass
            if not _problems_for(c, [n for n in names if n in done_names] or names):
                best = c
                break
        base_m = best or man_path
        base_h = base_m[:-len(".bytes")] + ".hash"
        shutil.copy2(base_m, man_path)
        shutil.copy2(base_h, hash_path)
        done.append({"name": os.path.basename(man_path), "md5": md5file(man_path), "kind": "manifest"})
        done.append({"name": os.path.basename(hash_path), "md5": md5file(hash_path), "kind": "hash"})
    except Exception as e:
        return {"ok": False, "restored": done,
                "error": "包已还原，但 manifest/.hash 还原失败：%s: %s" % (type(e).__name__, e)}

    # 3) 还有哪些包仍是改过的（有记录、但没备份，还原不了）
    left = []
    for name, info in rec_bak.items():
        if name in names:
            continue
        try:
            path = bundle_path(name)
        except Exception:
            continue
        if not os.path.exists(path):
            continue
        want = info.get("orig_md5")
        if want and _md5_file(path) != want:
            left.append(name)

    # 4) 自检：段表/大小/CRC/.hash 必须全对上，否则启动时会删包。
    # 旧版本残留（热更后留在 StreamingAssets 的旧包）不参与自检：它们不属于
    # 这份清单，游戏不会读，报出来只会让"还原"看起来永远失败。
    try:
        fresh = [n for n in names if not _is_stale_bundle(n)]
        stale_skipped = [n for n in names if n not in fresh]
        problems = _manifest_problems(fresh)
    except Exception as e:
        stale_skipped = []
        problems = ["自检异常：%s" % e]

    # 值表按约定一起清掉（先归档），UI 收到 patches_cleared 会把草稿和面板数值
    # 一起重置——"还原"就是回出厂，不留半吊子状态。
    saved = _backup_patches("restore")
    patches_cleared = 0
    drafts_cleared = 0
    # 只有"用户点的还原"才清值表和草稿。装补丁时为了 manifest 一致会自动走一次
    # 还原（applyGrow → act_restore），那条路必须保留值表，否则装 B 会把 A 的值
    # 从表里清掉，A 就跟着回原版了（实测 20:26 账本里就是 drop A 的条目）。
    keep = bool(req.get("keep_patches"))
    if not keep:
        try:
            cur_patches = load_patches() or {}
            patches_cleared = len(cur_patches)
            if patches_cleared:
                save_patches({}, reason="restore-clear")
            _w = act_draft_wipe({})
            drafts_cleared = int(_w.get("removed") or 0)
        except Exception as e:
            sys.stderr.write("[warn] 清值表/草稿失败：%s\n" % e)
    out = {"ok": not (wrong or problems), "restored": done, "patches_backup": saved,
           "patches_kept": bool(keep), "patches_cleared": patches_cleared,
           "drafts_cleared": drafts_cleared}
    stale_skipped = list(dict.fromkeys(stale_skipped + stale_files))
    if stale_skipped:
        out["staleSkipped"] = stale_skipped[:10]
        out["staleSkippedCount"] = len(stale_skipped)
    if wrong:
        out["error"] = "；".join(wrong[:3])
    if problems:
        out["consistency"] = problems
        out["error"] = (out.get("error") and out["error"] + "；" or "") + \
            "还原后自检不通过（游戏会卡读取）：" + "；".join(problems[:3])
    if left:
        out["stillPatched"] = left[:10]
        out["stillPatchedCount"] = len(left)
        out["error"] = (out.get("error") and out["error"] + "；" or "") + \
            "有 %d 个包没有备份、仍是改动版：%s（需要重新下载或从原始底稿补）" % (
                len(left), "、".join(left[:3]))
        out["ok"] = False
    try:
        mark_game_state()
    except Exception:
        pass
    return out

def _draft_path(char):
    safe = re.sub(r"[^\w.-]", "_", str(char or ""))[:120]
    return os.path.join(DRAFT_DIR, "%s.json" % safe) if safe else None


def file_values_of(char):
    """直接读游戏现包里这个角色每个组件的当前值（不经过值表）。

    和 components_of 一样按包的指纹缓存：这个接口每次都要把整包读一遍再解，
    面板打开时会紧跟着 components 再跑一次，两次加起来十秒就没了。
    """
    sig = _char_bundle_sig(char)
    hit = _FV_CACHE.get(char)
    if hit and hit[0] == sig:
        return copy.deepcopy(hit[1])
    disk = _disk_get("vals", char, sig)
    if disk is not None:
        _FV_CACHE[char] = (sig, disk)
        return copy.deepcopy(disk)
    data = _file_values_of_uncached(char)
    _FV_CACHE[char] = (sig, copy.deepcopy(data))
    _disk_put("vals", char, sig, data)
    return data


def _file_values_of_uncached(char):
    """直接读游戏现包里这个角色每个组件的当前值（不经过值表）。

    面板原来的 c.params = 出厂值 + 值表，从来不是文件里的真值；
    表里没行时它等于出厂值，看起来就像"文件被还原了"。这个接口给面板一份真值。
    """
    out = {}
    comps = components_of(char) if char else []
    raws, maps = {}, {}
    for c in comps:
        for cp in c["copies"]:
            b = cp["bundle"]
            if b in raws:
                continue
            path = bundle_path(b)
            if not os.path.exists(path):
                raws[b] = None
                continue
            with open(path, "rb") as f:
                raws[b] = f.read()
            try:
                maps[b] = off_map_pristine_to(raws[b], b)
            except Exception:
                maps[b] = {}
    for c in comps:
        got = {}
        for cp in c["copies"]:
            raw = raws.get(cp["bundle"])
            if raw is None:
                continue
            off = maps.get(cp["bundle"], {}).get(cp["off"], cp["off"])
            try:
                envs, _b = env_of_src(raw, off, _tag_of(raw))
            except Exception:
                continue
            for _o, _tt, name, root, _m in envs:
                if name == cp["name"]:
                    got = dict(read_params(root))
        if got:
            out[c["name"]] = got
    return out


def act_file_values(req):
    char = req.get("char")
    if not char:
        return {"ok": False, "error": "缺少 char"}
    try:
        vals = file_values_of(char)
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    return {"ok": True, "char": char, "values": vals}


def _wipe_stamp():
    """最近一次"清空草稿"的时间戳；没有就 None。"""
    try:
        if os.path.exists(DRAFT_WIPE_FILE):
            with open(DRAFT_WIPE_FILE, "r", encoding="utf-8") as f:
                return (json.load(f) or {}).get("at")
    except Exception:
        return None
    return None


def act_draft_save(req):
    """面板里的改动（只存差异）落一份到磁盘，防"只活在内存里"。"""
    char = req.get("char")
    if not char:
        return {"ok": False, "error": "缺 char"}
    edits = req.get("edits") or {}
    if not isinstance(edits, dict):
        return {"ok": False, "error": "edits 得是对象"}
    # 只留非空组件、非空字段，别把一整份参数塞进来
    clean = {}
    for name, fields in edits.items():
        if not isinstance(fields, dict):
            continue
        keep = {k: v for k, v in fields.items() if v is not None}
        if keep:
            clean[name] = keep
    # 这个页面读草稿之后，草稿被"清空"过：它在内存里还攥着旧值，
    # 每 1.2 秒又写回来 —— 实测把清空直接撤销掉，面板永远显示"未写入"。
    # 所以带上自己看到的 wipe 戳，对不上就拒收，让客户端把本地那份丢掉。
    stamp = _wipe_stamp()
    mine = req.get("wipe")
    if stamp and mine is not None and str(mine) != str(stamp):
        return {"ok": True, "stale": True, "wipe": stamp}
    path = _draft_path(char)
    if not path:
        return {"ok": False, "error": "角色名不能当文件名"}
    try:
        os.makedirs(DRAFT_DIR, exist_ok=True)
        if not clean:
            if os.path.exists(path):
                os.remove(path)          # 没有未写入的改动了，草稿也撤掉
            return {"ok": True, "cleared": True, "comps": 0}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"char": char,
                       "t": datetime.datetime.now().isoformat(timespec="seconds"),
                       "edits": clean}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return {"ok": True, "path": path, "comps": len(clean),
                "fields": sum(len(v) for v in clean.values())}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def act_draft_load(req):
    """读回草稿：重开面板 / 换浏览器都能把没写入的改动带回来。"""
    char = req.get("char")
    path = _draft_path(char) if char else None
    wipe = _wipe_stamp()
    if not path or not os.path.exists(path):
        return {"ok": True, "edits": {}, "comps": 0, "wipe": wipe}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        edits = data.get("edits") or {}
        return {"ok": True, "edits": edits, "comps": len(edits), "t": data.get("t"), "wipe": wipe}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "edits": {}}


def act_draft_wipe(req):
    """把所有角色的面板草稿清掉（只删草稿，不动任何包/值表）。

    同时写一个时间戳，客户端看到戳变了会把自己的 localStorage 草稿一起丢掉 ——
    否则删了服务端，下次打开又会被浏览器那份塞回来。
    """
    stamp = str(int(__import__("time").time() * 1000))
    removed = 0
    try:
        os.makedirs(DRAFT_DIR, exist_ok=True)
        for name in os.listdir(DRAFT_DIR):
            if not name.endswith(".json") or name.startswith("_"):
                continue
            try:
                os.remove(os.path.join(DRAFT_DIR, name))
                removed += 1
            except OSError:
                pass
        with open(DRAFT_WIPE_FILE, "w", encoding="utf-8") as f:
            json.dump({"at": stamp}, f)
    except Exception as e:
        return {"ok": False, "error": "清不掉 %s：%s" % (DRAFT_DIR, e)}
    return {"ok": True, "at": stamp, "removed": removed, "dir": DRAFT_DIR}


def act_rebuild_table(req):
    """按游戏包里现在的值重写值表（dry 只数一下）。

    值表现在是账本 + 缓存：真正的真值源是包本身。这个动作把包里实际装着的值
    重新记成表里的行，顺手丢掉"包里已经等于出厂值"的行。旧表先备份。
    """
    chars = [req["char"]] if req.get("char") else act_chars()["chars"]
    dry = bool(req.get("dry"))
    # 老表的键要优先沿用：同一个组件在"资产/预制体"两种视图里名字不一样
    # （短名 cloth_020_CB vs 全名 ast_1_03_cloth_020_MagicaCloth(...)_CB），
    # 按短名记行会让 _entries_for 的 mesh 白名单匹配不上，整行等于没记。
    by_off = {}
    try:
        for k in load_patches():
            b, off, name = k.split("|", 2)
            by_off[(b, int(off))] = k
    except Exception:
        by_off = {}
    table, problems, per_char = {}, [], []
    for char in chars:
        try:
            comps = components_of(char)
            fv = file_values_of(char)
        except Exception as e:
            problems.append("%s: %s: %s" % (char, type(e).__name__, e))
            continue
        n = 0
        for c in comps:
            vals = fv.get(c["name"]) or {}
            if not vals:
                continue
            dflt = c.get("defaults") or {}
            diff = {}
            for k, v in vals.items():
                if k not in PARAMS:
                    continue
                d = dflt.get(k)
                if isinstance(v, float) or isinstance(d, float):
                    if d is None or abs(float(v) - float(d)) > 1e-9:
                        diff[k] = v
                elif d is None or v != d:
                    diff[k] = v
            if not diff:
                continue
            cps = [x for x in (c.get("copies") or []) if x]
            if not cps:
                continue
            key = None
            for cp in cps:
                key = by_off.get((cp["bundle"], int(cp["off"])))
                if key:
                    break
            if not key:
                # 新组件：优先用带 ast_ 前缀的全名（和 _entries_for 的解析口径一致）
                cp = next((x for x in cps if str(x.get("name", "")).startswith("ast_")), cps[0])
                key = "%s|%d|%s" % (cp["bundle"], cp["off"], cp["name"])
            rows = vals
            if not rows:
                for cp in cps:
                    got = fv.get(cp.get("name"))
                    if got:
                        rows = got
                        break
            table[key] = {k: rows[k] for k in rows if k in PARAMS}
            n += 1
        if n:
            per_char.append({"char": char, "components": n})
    res = {"ok": True, "dry": dry, "rows": len(table), "chars": per_char,
           "problems": problems, "backup": None}
    if dry:
        return res
    old = {}
    try:
        old = load_patches()
    except Exception:
        pass
    stamp = time.strftime("%Y%m%d_%H%M%S")
    bpath = os.path.join(OUT_DIR, "patches_backup_rebuild_%s.json" % stamp)
    try:
        with open(bpath, "w", encoding="utf-8") as f:
            json.dump(old, f, ensure_ascii=False, indent=1, sort_keys=True)
        res["backup"] = bpath
    except Exception as e:
        return {"ok": False, "error": "旧值表备份失败，没敢重建：%s" % e}
    save_patches(table, reason="rebuild", char="")
    res["dropped"] = len([k for k in old if k not in table])
    return res


def act_ledger(req):
    """看账本：默认最后 200 条，可按角色过滤。"""
    rows = read_ledger(int(req.get("limit") or 200))
    char = req.get("char")
    if char:
        rows = [r for r in rows if r.get("char") == char]
    return {"ok": True, "rows": rows, "count": len(rows)}


def act_state(req):
    char = req.get("char")
    names = _char_bundles_of(char)
    entries = _entries_for(char) if char else {}
    modified = 0
    for key, entry in entries.items():
        defaults = _defaults_for(key)
        if defaults and any(abs(float(entry.get(k, 0)) - float(defaults.get(k, 0))) > 1e-6
                            for k in defaults):
            modified += 1
    mine = {k.split("|", 2)[0] for k in entries}
    bundles = []
    for name in names:
        installed = md5file(bundle_path(name))
        original = md5file(backup_path(name))
        bundles.append({
            "name": name,
            "hasBackup": os.path.exists(backup_path(name)),
            "backupMd5": original, "installedMd5": installed,
            "outputMd5": md5file(output_path(name)),
            "charEntries": sum(1 for k in entries if k.startswith(name + "|")),
            "isOriginal": installed is not None and installed == original,
            "isPatched": installed is not None and installed != original,
        })
    return {"ok": True, "char": char, "bundles": bundles,
            "game_running": bool(_jp_running()),
            "entries": len(entries), "modified": modified,
            "hasPatch": bool(mine) and modified > 0,
            "isOriginal": all(b["isOriginal"] for b in bundles) if bundles else None,
            "isPatched": any(b["isPatched"] for b in bundles)}


# ---------------------------------------------------------------- 首次初始化
#
# 新机器 clone 下来只有代码：角色表 / 预制体索引都得从包体里扫出来（几分钟）。
# 以前要让用户自己敲两条命令行，现在面板里点一下就行：
#   initStatus —— 现在准备到哪一步了（有没有索引、有没有在跑、跑到哪）
#   initRun    —— 起一个后台线程跑 indexer/setup_index.py，进度写文件、日志进缓冲
#   initCancel —— 中止
# worker 是单线程读 stdin 的，长时间任务不能就地等，所以放线程里，
# 前端像心电图一样轮询 initStatus 就行。

INIT_PROGRESS = os.path.join(DATA, "init_progress.json")
INIT_SCRIPT = os.path.join(os.path.dirname(HERE), "indexer", "setup_index.py")
_INIT = {"proc": None, "thread": None, "started": 0.0, "ended": 0.0, "rc": None,
         "lines": [], "stage": "", "done": 0, "total": 0, "error": "",
         "last_line": time.time()}
_INIT_LOCK = threading.Lock()


INIT_LOCK = os.path.join(DATA, ".init.lock")
INIT_LOG = os.path.join(os.path.dirname(DATA), "logs", "init.log")


def _init_lock_age():
    """初始化锁文件的年龄（秒）；没有锁返回 None。"""
    try:
        return time.time() - os.path.getmtime(INIT_LOCK)
    except OSError:
        return None


def _init_artifacts():
    prefabs = os.path.join(DATA, "prefabs_index.json")
    chars_ok = False
    n_chars = 0
    try:
        with open(CHARS_FILE, "r", encoding="utf-8") as f:
            chars_ok = True
            n_chars = len(json.load(f) or {})
    except Exception:
        chars_ok = False
    return {
        "bundles": os.path.exists(INDEX_FILE),
        "prefabs": os.path.exists(prefabs) and os.path.getsize(prefabs) > 10,
        "characters": chars_ok and n_chars > 0,
        "chars": n_chars,
    }


def _init_snapshot():
    with _INIT_LOCK:
        proc = _INIT["proc"]
        running = bool(proc is not None and proc.poll() is None)
        snap = {k: _INIT.get(k) for k in ("started", "ended", "rc", "stage", "done", "total",
                                          "error", "full", "space")}
        snap["lines"] = list(_INIT["lines"])[-12:]
        snap["running"] = running
    art = _init_artifacts()
    snap["artifacts"] = art
    snap["ready"] = bool(art["characters"])
    try:
        if snap["ready"] and not running:
            # 初始化进程在跑的时候绝不能 prune：两边同时改 characters.json / 索引
            # 会互相踩（实测出现过扫描进程卡在 prefabs 阶段不动）。
            lock = _init_lock_age()
            if lock is None or lock > 900:
                prune_missing_bundles()
        snap["game"] = game_update_info()
    except Exception as e:
        snap["game"] = {"known": False, "error": "%s: %s" % (type(e).__name__, e)}
    # 扫完了却什么也没有：别让面板停在"待初始化"装作没事
    if not running and snap.get("ended") and not snap.get("error"):
        rc = snap.get("rc")
        if rc not in (0, None):
            # 只说"退出码 1"用户没法判断：把 init.log 最后一行非空内容带上，
            # 是崩了、被杀掉、还是参数不对，一眼能分出来。
            tail = ""
            try:
                with open(INIT_LOG, "r", encoding="utf-8", errors="replace") as f:
                    lines = [x.strip() for x in f.readlines()[-40:]]
                tail = next((x for x in reversed(lines) if x), "")
            except OSError:
                pass
            snap["error"] = ("扫描进程异常退出（退出码 %s）。%s"
                             % (rc, ("最后一行：" + tail[:200]) if tail else
                                "没有任何输出，多半是进程被杀/内存不足"))
            snap["errorHint"] = "日志：%s" % INIT_LOG
        elif not art["characters"]:
            snap["error"] = ("扫描结束，但没找到任何角色。多半是游戏目录或 UnityCN 密钥不对，"
                             "检查「设置」后重试。")
    prog = {}
    try:
        with open(INIT_PROGRESS, "r", encoding="utf-8") as f:
            prog = json.load(f) or {}
    except Exception:
        prog = {}
    if running and prog:
        snap["stage"] = prog.get("stage") or snap["stage"]
        snap["done"] = prog.get("done") if prog.get("done") is not None else snap["done"]
        snap["total"] = prog.get("total") if prog.get("total") is not None else snap["total"]
    if snap["started"]:
        snap["elapsed"] = int((snap["ended"] or time.time()) - snap["started"])
    snap["ok"] = True
    return snap


def _init_watchdog(proc, idle=600):
    """扫描进程 10 分钟没有任何输出就中止它并留下原因。

    看门狗以前只盯 init_progress.json 的 mtime，但扫描里有一段"枚举全部包"
    （打印 `[cloth] 新扫 10/9687 个包`）根本不写 PROGRESS —— 冷缓存时每 10 个包
    要 20 多秒，于是它看起来"5 分钟没进度"被误杀（用户实测报障）。
    现在任何一行输出都算活着：pump 会更新 _INIT["last_line"]。
    """
    last = time.time()
    seen = None
    seen_line = None
    while proc.poll() is None:
        time.sleep(10)
        try:
            m = os.path.getmtime(INIT_PROGRESS)
        except OSError:
            m = None
        with _INIT_LOCK:
            ln = _INIT.get("last_line")
        if m != seen or ln != seen_line:
            seen = m
            seen_line = ln
            last = time.time()
            continue
        if time.time() - last > idle:
            try:
                proc.kill()
            except Exception:
                pass
            with _INIT_LOCK:
                _INIT["error"] = ("扫描卡住了（%d 分钟没有任何输出），已经中止。"
                                  "重新点一次「重新初始化」；如果再卡，把 logs/init.log 发我。"
                                  % (idle // 60))
            return


def _init_pump(proc, rest=None, started_in=None):
    """把一条命令的输出泵进 _INIT；rest 里还有命令就顺序接着跑。

    完整扫描 = build_index.py --full 之后再 setup_index.py，两段都算同一次初始化。
    """
    try:
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            with _INIT_LOCK:
                _INIT["lines"].append(line)
                _INIT["last_line"] = time.time()   # 看门狗据此判断"还活着"
                if len(_INIT["lines"]) > 400:
                    del _INIT["lines"][:200]
            # 落盘一份：卡住时面板只看得到最后 12 行，事后查不了（实测卡在 prefabs 69/72 时
            # host.log 里一行扫描输出都没有）。放在 logs/init.log，出事直接看最后 50 行。
            try:
                with open(INIT_LOG, "a", encoding="utf-8") as lf:
                    lf.write("%s %s\n" % (time.strftime("%H:%M:%S"), line))
            except OSError:
                pass
            if line.startswith("PROGRESS "):
                try:
                    d = json.loads(line[9:])
                    with _INIT_LOCK:
                        _INIT["stage"] = str(d.get("stage") or "")
                        _INIT["done"] = int(d.get("done") or 0)
                        _INIT["total"] = int(d.get("total") or 0)
                except Exception:
                    pass
            elif line.startswith("DONE "):
                try:
                    d = json.loads(line[5:])
                    with _INIT_LOCK:
                        _INIT["stage"] = "done"
                        _INIT["done"] = _INIT["total"] = int(d.get("chars") or 0)
                except Exception:
                    pass
    except Exception as e:
        with _INIT_LOCK:
            _INIT["error"] = str(e)
    rc = proc.wait()
    if rest:
        nxt = rest[0]
        try:
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"
            with _INIT_LOCK:
                _INIT["stage"] = os.path.basename(nxt[1]) if len(nxt) > 1 else "next"
                _INIT["done"] = 0
                _INIT["total"] = 0
            child = subprocess.Popen(nxt, cwd=os.path.dirname(HERE), stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, env=env)
            with _INIT_LOCK:
                _INIT["proc"] = child
            _init_pump(child, rest[1:])
            return
        except Exception as e:
            with _INIT_LOCK:
                _INIT["error"] = "下一步起不来：%s" % e
    freed = 0
    try:
        freed = cleanup_temp_dirs(min_age=60)
        with _INIT_LOCK:
            _INIT["lines"].append("SPACE 清理临时文件 %d MB，插件盘剩余 %d MB"
                                  % (freed, _free_mb(DATA)))
    except Exception:
        pass
    with _INIT_LOCK:
        _INIT["rc"] = rc
        _INIT["ended"] = time.time()
        _INIT["proc"] = None
    try:
        os.remove(INIT_LOCK)
    except OSError:
        pass
    if rc == 0:
        try:
            prune_missing_bundles(force=True)
            mark_game_state()
        except Exception:
            pass
    try:
        drop_caches("init")
        global _INDEX, _CHARS
        _INDEX = None
        _CHARS = None
        _PARTS.clear(); _ENVS.clear(); _BASELINE.clear(); _SRC.clear()
    except Exception:
        pass


def act_init_status(req=None):
    return _init_snapshot()


def _free_mb(path):
    try:
        return shutil.disk_usage(path).free // (1024 * 1024)
    except Exception:
        return -1


# 解包临时目录的前缀（全是可再生的，删了下次跑会重建）
_TMP_PREFIXES = ("cloth_scan_", "cloth_enum_", "cloth_tune_", "cloth_", "fade_unvoid_")


def _dir_mb(path):
    total = 0
    for root, dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total // (1024 * 1024)


def cache_estimate_mb(workers=0):
    """估算这一轮扫描/枚举大概要多少空间，返回 {need, free, bundles, biggest}。

    临时文件峰值 ≈ 进程数 × 最大包的 1/4（一个包分段解，同时只留一段在盘上）；
    索引和预览缓存是常数（实测 physics/ 下 json 合计约 2MB，留 60MB 余量）。
    """
    workers = auto_scan_workers(workers)
    biggest = 0
    count = 0
    for root in ROOTS:
        try:
            with os.scandir(root) as it:
                for e in it:
                    if not e.name.endswith(".r"):
                        continue
                    try:
                        size = e.stat().st_size
                    except OSError:
                        continue
                    count += 1
                    biggest = max(biggest, size)
        except OSError:
            continue
    tmp_peak = int(workers * max(biggest, 8 * 1024 * 1024) * 0.25 // (1024 * 1024))
    need = tmp_peak + 60
    # 临时文件写在系统临时目录（常常在别的盘），所以要按那块盘算，不是插件盘
    return {"need": need, "free": _free_mb(_TMP_ROOT), "free_phys": _free_mb(DATA),
            "tmp": _TMP_ROOT, "bundles": count,
            "biggest": biggest // (1024 * 1024), "workers": workers}


def cleanup_temp_dirs(min_age=30):
    """删掉插件自己产生的可再生临时目录，返回释放的 MB。

    只动前缀在白名单里的目录，别的一律不碰；min_age 秒内的目录可能正在用，跳过。
    """
    roots = {tempfile.gettempdir(), _TMP_ROOT, os.path.join(DATA, "tmp")}
    freed = 0
    now = time.time()
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for e in entries:
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
                if not e.name.startswith(_TMP_PREFIXES):
                    continue
                if now - e.stat().st_mtime < min_age:
                    continue
                freed += _dir_mb(e.path)
                shutil.rmtree(e.path, ignore_errors=True)
            except OSError:
                continue
    return freed


def act_clean_cache(req=None):
    """面板/命令行手动清一次插件缓存（只清可再生的临时目录）。"""
    freed = cleanup_temp_dirs(min_age=0)
    return {"ok": True, "freed": freed, "free": _free_mb(DATA)}


def _init_preflight():
    """扫之前先看能不能扫：路径不对/密钥没填，扫完只会得到 0 个角色。

    实测：没配置时 setup_index.py 只打一行 "一个 manifest 都没找到"，rc=0、DONE 0 个角色，
    面板看起来像"初始化成功但空的"，最难查。
    """
    cfg = CFG.load()
    game = (cfg.get("gameDir") or "").strip()
    if not game or not os.path.isdir(game):
        return ("还没有设置游戏根目录（设置 → 游戏）：%s" % (game or "空"))
    est = cache_estimate_mb()
    free = est["free"]
    if 0 <= free < est["need"] + 200:
        # 先自己清可再生的临时目录，清完还不够才报错让人来决定
        freed = cleanup_temp_dirs(min_age=0)
        free = _free_mb(DATA)
        if 0 <= free < est["need"] + 200:
            return ("磁盘空间不够：这轮扫描大约要 %d MB 临时空间（%d 个包，最大 %d MB，"
                    "%d 个进程并行），临时目录 %s 所在盘只剩 %d MB（已清掉 %d MB 可再生缓存）。"
                    "请手动腾空间，或减少并行进程后再试。"
                    % (est["need"], est["bundles"], est["biggest"], est["workers"],
                       est["tmp"], free, freed))
    bundles = ROOTS[0]
    if not os.path.isdir(bundles):
        return "在游戏目录下没找到包体：%s" % bundles
    if not CFG.unitycn_bytes():
        return "还没有填 UnityCN 密钥（设置 → 密钥）：没有它解不开包体，扫出来会是 0 个角色"
    try:
        names = [n for n in os.listdir(bundles) if n.endswith(".r")]
    except OSError:
        names = []
    if not names:
        return "包体目录里没有 .r 文件：%s" % bundles
    return ""


def act_init_run(req=None):
    snap = _init_snapshot()
    if snap["running"]:
        return snap
    if not os.path.exists(INIT_SCRIPT):
        return {"ok": False, "error": "找不到 indexer/setup_index.py：%s" % INIT_SCRIPT}
    blocked = _init_preflight()
    if blocked:
        snap = _init_snapshot()
        snap.update({"ok": False, "error": blocked, "running": False, "stage": "blocked"})
        return snap
    try:
        with _INIT_LOCK:
            _INIT.update({"started": time.time(), "ended": 0.0, "rc": None, "full": False,
                          "lines": [], "stage": "start", "done": 0, "total": 0, "error": "",
                          "last_line": time.time(),
                          "space": None})
        try:
            os.remove(INIT_PROGRESS)
        except OSError:
            pass
        try:
            os.makedirs(os.path.dirname(INIT_LOCK), exist_ok=True)
            with open(INIT_LOCK, "w", encoding="utf-8") as f:
                f.write(str(int(time.time())))
        except OSError:
            pass
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        full = bool(req and (req.get("full") or req.get("deep")))
        build_script = os.path.join(os.path.dirname(HERE), "indexer", "build_index.py")
        first = [sys.executable, INIT_SCRIPT, "--progress", INIT_PROGRESS]
        rest = []
        if full and os.path.exists(build_script):
            # 完整扫描：先 100% 扫一遍包（漏包就跑这个），再生成角色表
            first = [sys.executable, build_script, "--full"]
            rest = [[sys.executable, INIT_SCRIPT, "--progress", INIT_PROGRESS]]
        # 上次被 kill 掉的分片会把临时目录留在盘上（实测累计到 55GB 把 F: 塞满过），
        # 开跑前先清掉 10 分钟前的残留；正在跑的目录 mtime 很新，不会误删。
        try:
            freed = cleanup_temp_dirs(min_age=600)
            est = cache_estimate_mb()
            est["freed"] = freed
            with _INIT_LOCK:
                _INIT["space"] = est
                _INIT["lines"].append(
                    "SPACE 预计临时文件 %d MB，%s 剩余 %d MB（顺带清掉旧残留 %d MB）"
                    % (est["need"], est["tmp"], est["free"], freed))
        except Exception:
            pass
        proc = subprocess.Popen(first, cwd=os.path.dirname(HERE), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env)
        threading.Thread(target=_init_watchdog, args=(proc,), daemon=True).start()
        with _INIT_LOCK:
            _INIT["proc"] = proc
            _INIT["full"] = full
        th = threading.Thread(target=_init_pump, args=(proc, rest), daemon=True)
        th.start()
        with _INIT_LOCK:
            _INIT["thread"] = th
    except Exception as e:
        return {"ok": False, "error": "起初始化失败：%s" % e}
    return _init_snapshot()


def act_init_cancel(req=None):
    with _INIT_LOCK:
        proc = _INIT["proc"]
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
        with _INIT_LOCK:
            _INIT["error"] = "已中止"
    return _init_snapshot()


def act_chars(req=None):
    chars = load_chars()
    return {"ok": True, "chars": sorted(chars),
            "systems": sorted({v["system"] for v in chars.values()})}


def act_rescan(req):
    global _INDEX, _CHARS
    _INDEX = None
    _CHARS = None
    _PARTS.clear(); _ENVS.clear(); _BASELINE.clear(); _SRC.clear(); _MD5.clear()
    index = load_index()
    return {"ok": True, "bundles": len(index),
            "hits": sum(1 for i in index.values() if i.get("offsets")),
            "chars": len(load_chars())}


def act_curves(req):
    """读出某个组件全部曲线：value / useCurve / 关键帧。

    读的是**现包**（用户要能"改完再打开对得上"，以前读 .orig 会显示出厂值）。
    """
    return _curves_of(req)


def act_curves_all(req):
    """一个角色的所有组件 × 所有曲线，一次读完（导出用）。

    逐组件读也行，但导出 50+ 角色时会变成几百次请求；包解析本身有缓存，
    这里一次循环就能拿全。
    """
    char = req.get("char")
    if not char:
        return {"ok": False, "error": "缺少 char"}
    out = []
    for c in components_of(char):
        r = _curves_of({"char": char, "target": c["name"]})
        if not r.get("ok"):
            continue
        out.append({"name": c["name"], "suffix": c.get("suffix") or "",
                    "component": r.get("component"), "curves": r.get("curves") or []})
    return {"ok": True, "char": char, "components": out}


def _curves_of(req):
    char = req.get("char")
    target = req.get("target")
    if not char:
        return {"ok": False, "error": "缺少 char"}
    def _is_target(c):
        if target is None:
            return True
        if c["name"] == target:
            return True
        return any(str(x.get("name", "")) == target for x in (c.get("copies") or []))

    picked = [c for c in components_of(char) if _is_target(c)]
    if not picked:
        return {"ok": False, "error": "找不到组件 %s" % target}
    c = picked[0]
    cps = [x for x in (c.get("copies") or []) if x]
    cp = None
    for x in cps:
        if str(x.get("name", "")) == c["name"] or str(x.get("name", "")).startswith("ast_"):
            cp = x
            break
    cp = cp or cps[0]
    root = None
    try:
        tag, src = current(cp["bundle"])
        off_map = off_map_pristine_to(src, cp["bundle"])
        new_off = off_map.get(int(cp["off"]), int(cp["off"]))
        comps, _baselines = env_of_src(src, new_off, tag)
        for o, tt, name, r, mode in comps:
            if name == cp["name"] or name == c["name"]:
                root = r
                break
    except Exception as e:
        return {"ok": False, "error": "读现包失败：%s" % e}
    if root is None:
        return {"ok": False, "error": "读不到组件树"}
    out = []
    for key, label, path in CURVES:
        val, ok = ct.get_path(root, path + ".value")
        use, ok2 = ct.get_path(root, path + ".useCurve")
        keys, ok3 = ct.get_path(root, path + ".curve.m_Curve")
        if not (ok and ok2 and ok3):
            continue
        out.append({
            "key": key, "label": label, "path": path,
            "value": float(val) if val is not None else None,
            "useCurve": int(use) if use is not None else 0,
            "keys": [{"t": round(float(k["time"]), 5),
                      "v": round(float(k["value"]), 5),
                      "inSlope": round(float(k["inSlope"]), 4),
                      "outSlope": round(float(k["outSlope"]), 4)} for k in keys],
        })
    return {"ok": True, "char": char, "component": c["name"],
            "source": "live", "curves": out}


# ---------------------------------------------------------------- 按块的档位（v2）
# 旧的两套硬编码阶梯（通用 LADDER / 胸部 CHEST_LADDER）已删除：
# 档位现在由 tier_model 按"这块布的几何量 + 布型"现算，不查表。

_GEO_CACHE = {}


def _parse_sel(tt):
    """从 selectionData 读粒子几何：点数 / 钉点数 / 包围盒 / 点间距 / 杠杆长度。"""
    sd = (tt or {}).get("selectionData") or {}
    pos = sd.get("positions") or []
    if not pos:
        return None
    attrs = [a.get("Value") for a in (sd.get("attributes") or [])]
    pts = [(float(p["x"]), float(p["y"]), float(p["z"])) for p in pos]
    n = len(pts)
    pinned = [i for i, a in enumerate(attrs) if a == 1] if attrs else []
    xs = [q[0] for q in pts]
    ys = [q[1] for q in pts]
    zs = [q[2] for q in pts]
    bbox = (max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs))
    maxconn = float(sd.get("maxConnectionDistance") or 0.05)

    # 最近邻均值 = 点间距
    nn = []
    for i in range(n):
        best = 1e9
        for j in range(n):
            if i == j:
                continue
            dd = _dist3(pts[i], pts[j])
            if dd < best:
                best = dd
        nn.append(0.0 if best > 1e8 else best)
    d_avg = sum(nn) / n if n else maxconn

    # 杠杆长度：从钉点出发，沿连接图（边长 ≤ max(maxConn*1.25, 点间距*1.5)）
    # 到最远自由点的测地距离。钉点越少/布越长，杠杆越长 = 晃得越明显。
    limit = max(maxconn * 1.25, d_avg * 1.5)
    srcs = pinned or list(range(n))
    dist = [float("inf")] * n
    for i in srcs:
        dist[i] = 0.0
    done = [False] * n
    for _ in range(n):
        u = -1
        best = float("inf")
        for i in range(n):
            if not done[i] and dist[i] < best:
                best = dist[i]
                u = i
        if u < 0:
            break
        done[u] = True
        for v in range(n):
            if done[v] or u == v:
                continue
            dd = _dist3(pts[u], pts[v])
            if dd <= limit and dist[u] + dd < dist[v]:
                dist[v] = dist[u] + dd
    reach = [d for i, d in enumerate(dist) if i not in srcs and d < float("inf")]
    lever = max(reach) if reach else max(bbox) if bbox else d_avg
    # 包围盒中心：用来看这块在身上的位置（y 高的多半是胸口，z 正的是正面）。
    # 排查"改了参数却没效果"时必须先确认改的是不是可见那块。
    center = ((max(xs) + min(xs)) / 2.0,
              (max(ys) + min(ys)) / 2.0,
              (max(zs) + min(zs)) / 2.0)
    return {
        "n": n,
        "pinned": len(pinned),
        "n_free": n - len(pinned),
        "bbox": [round(x, 4) for x in bbox],
        "c": [round(x, 4) for x in center],
        "d": round(d_avg, 4),
        "maxConn": round(maxconn, 4),
        "L": round(lever, 4),
    }


def _dist3(a, b):
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5


def geo_of(comp):
    """某一块的几何量（带缓存）。读不到返回 None。"""
    cp = (comp.get("copies") or [None])[0]
    if not cp:
        return None
    key = (cp["bundle"], cp["off"], cp["name"])
    if key in _GEO_CACHE:
        return _GEO_CACHE[key]
    tt = None
    try:
        for o, tree, name, r, mode in env_of(cp["bundle"], cp["off"]):
            if name == cp["name"]:
                tt = tree
                break
    except Exception:
        tt = None
    if tt is None:
        return None
    geo = _parse_sel(tt)
    if geo is None:
        return None
    # 布料类型读**内层**那份：资产包副本的顶层还有个同名字段，但它不参与运行时
    # 分支（实测把内层 1→10 生效、顶层停在 1 也照样生效），这里优先内层。
    inner = tt.get("clothSerializeData") or tt.get("serializeData") or {}
    ct_val = inner.get("clothType")
    geo["clothType"] = ct_val if ct_val is not None else tt.get("clothType")
    geo["magic"] = int(tt.get("magicClothType") or 0)
    geo["block"] = comp["name"]
    _GEO_CACHE[key] = geo
    return geo


def _block_of(char, block):
    """按组件名（短名/全名/后缀）找一块。"""
    comps = components_of(char)
    for c in comps:
        if block in (c["name"], c.get("suffix")):
            return c
        for cp in c.get("copies") or []:
            if str(cp.get("name")) == block:
                return c
    return None


def act_geo(req):
    """一块布的几何量（面板上"这块有多大、几个点"就是它）。"""
    char, block = req.get("char"), req.get("block")
    if not char or not block:
        return {"ok": False, "error": "缺少 char / block"}
    c = _block_of(char, block)
    if not c:
        return {"ok": False, "error": "找不到组件 %s" % block}
    geo = geo_of(c)
    if not geo:
        return {"ok": False, "error": "这块读不到粒子（%s）" % c["name"]}
    return {"ok": True, "block": c["name"], "suffix": c.get("suffix"),
            "clothType": c.get("clothType"), "geo": geo,
            "kind": "骨骼弹簧" if geo.get("magic", 0) >= 2 else "网格布"}


def act_curve_dump(req):
    """浏览器把曲线草稿整份传上来，落到 physics/curve_drafts.json（只用于排查角标）。

    "未写入"角标到底是真差异还是误判，光看截图分不清；有这份草稿就能逐字段对。
    """
    drafts = req.get("drafts")
    if not isinstance(drafts, dict):
        return {"ok": False, "error": "drafts 必须是对象"}
    out = os.path.join(DATA, "curve_drafts.json")
    try:
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
                       "drafts": drafts}, f, ensure_ascii=False, indent=1)
    except Exception as e:
        return {"ok": False, "error": "写不进 %s：%s" % (out, e)}
    return {"ok": True, "file": out, "chars": len(drafts)}


def _load_base():
    """读基准值；文件不存在/坏了就用默认（101010 那组），绝不因为配置文件坏掉而报错。"""
    try:
        with open(BASE_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    return TM.base_of(raw if isinstance(raw, dict) else {})


def act_base_get(req):
    """读基准值 + 默认值 + 键顺序（面板画输入框用）。"""
    return {"ok": True, "base": _load_base(), "default": dict(TM.DEFAULT_BASE),
            "keys": list(TM.BASE_KEYS), "file": BASE_FILE}


def act_base_set(req):
    """保存基准值。非法值夹边界、认不出的键丢掉；保存后自动分档立刻用新基准。"""
    patch = req.get("base")
    if not isinstance(patch, dict):
        return {"ok": False, "error": "base 必须是对象"}
    cur = _load_base()
    merged = dict(cur)
    merged.update(patch)
    base = TM.base_of(merged)
    try:
        tmp = BASE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(base, f, ensure_ascii=False, indent=1)
        os.replace(tmp, BASE_FILE)
    except Exception as e:
        return {"ok": False, "error": "写不进 %s：%s" % (BASE_FILE, e)}
    return {"ok": True, "base": base, "default": dict(TM.DEFAULT_BASE),
            "keys": list(TM.BASE_KEYS), "file": BASE_FILE}


def act_base_reset(req):
    """恢复默认基准（= 1_07_101010 那组）。"""
    try:
        if os.path.exists(BASE_FILE):
            os.remove(BASE_FILE)
    except Exception as e:
        return {"ok": False, "error": "删不掉 %s：%s" % (BASE_FILE, e)}
    return {"ok": True, "base": dict(TM.DEFAULT_BASE), "default": dict(TM.DEFAULT_BASE),
            "keys": list(TM.BASE_KEYS)}


def act_tiers(req):
    """按块算三档：几何 → 目标 → 参数（不回写，纯计算，很快）。"""
    char, block = req.get("char"), req.get("block")
    if not char or not block:
        return {"ok": False, "error": "缺少 char / block"}
    c = _block_of(char, block)
    if not c:
        return {"ok": False, "error": "找不到组件 %s" % block}
    geo = geo_of(c)
    if not geo:
        return {"ok": False, "error": "这块读不到粒子（%s）" % c["name"]}
    size = int(req.get("size") or 0)
    base = _load_base()
    plans = []
    for lv in range(len(TM.LEVELS)):
        plan = TM.plan(geo, lv, size, base=base)
        clean, fixes = _sanitize_params(dict(plan["params"]))
        plan["params"] = clean
        plan["fixes"] = fixes
        plan["predict"] = TM.predict(clean, {"L": plan["geo"]["L"],
                                             "n": geo["n"], "n_free": geo["n_free"],
                                             "d": geo["d"], "magic": geo["magic"]})
        plan["ok"] = True
        plans.append(plan)
    # clothType 决定运行时走哪条模拟路径：骨骼弹簧（magic≥2）只有 clothType=10 那条路
    # 才真的吃 springConstraint 的参数。1_05_107002/cloth_014_XX 是 type=1 + magic=3
    # 的唯一一例，写进去的弹簧参数完全不生效（2026-12-04 实测）。这里把它报给面板。
    # 注意（2026-12-04 22:1x 更正）：原先以为 clothType=1 会让弹簧参数完全不生效，
    # 用户实测**是生效的、只是明显更弱**。所以这里只提示"偏弱"，不再说"不生效"。
    ct = geo.get("clothType")
    warn = None
    if ct == 1 and geo.get("magic", 0) >= 2:
        warn = ("这块 clothType=1（骨骼数据挂在网格布路径上），同样参数的视觉效果明显比"
                "clothType=10 的胸部块弱（不是不生效）。已知补偿配方（1_05_107002 实测，"
                "改完是明显的跳动）：blendWeight→1.0、distance→0.05、angleRestore→0.10，"
                "其余按档位给。模型不做自动补偿，需要时手动填。")
    return {"ok": True, "block": c["name"], "suffix": c.get("suffix"),
            "kind": "骨骼弹簧" if geo.get("magic", 0) >= 2 else "网格布",
            "clothType": ct, "warning": warn,
            "size": size, "sizeNames": TM.SIZE_NAMES,
            "geo": geo, "plans": plans}


def act_predict(req):
    """参数 + 这块的几何 → 手感预测（面板曲线/指标的唯一来源）。"""
    char, block = req.get("char"), req.get("block")
    params = req.get("params") or {}
    geo = None
    if char and block:
        c = _block_of(char, block)
        if c:
            geo = geo_of(c)
    if not geo:
        geo = {"L": req.get("L") or TM.REF_L, "n": req.get("n") or TM.REF_N,
               "n_free": req.get("n_free") or TM.REF_N, "d": TM.REF_D,
               "magic": int(req.get("magic") or 0)}
    return {"ok": True, "predict": TM.predict(params, geo), "geo": geo}


def act_config_get(req):
    """读本机配置（密钥脱敏，只回尾 4 位）。"""
    return {"ok": True, "config": CFG.masked()}


def act_config_set(req):
    """写本机配置；写完立刻套用到当前进程（fade_unvoid / 路径常量）。"""
    patch = req.get("patch")
    if not isinstance(patch, dict):
        return {"ok": False, "error": "patch 必须是对象"}
    clean = {}
    if isinstance(patch.get("indexFill"), str):
        v = patch["indexFill"].strip()
        if v in ("slow", "full"):
            clean["indexFill"] = v
    for key in ("gameDir", "launcherDir", "cacheDir", "glbDir", "python"):
        if key in patch and isinstance(patch[key], str):
            clean[key] = patch[key].strip()
    # 预筛门槛：前端是输入框，可能是 "50" 这样的字符串，统一收成正整数
    for key in ("scanNodes", "scanNodeMax"):
        if key not in patch:
            continue
        if not str(patch[key]).strip():
            continue          # 留空 = 不改，用当前值
        try:
            v = int(str(patch[key]).strip())
        except (TypeError, ValueError):
            return {"ok": False, "error": "%s 要填正整数（现在填的是 %r）" % (key, patch[key])}
        if v <= 0:
            return {"ok": False, "error": "%s 要大于 0" % key}
        clean[key] = v
    if patch.get("clearUnityCnKey"):
        clean["unityCnKey"] = ""
    elif patch.get("clearKey"):
        clean["aesKey"] = ""
    elif isinstance(patch.get("aesKey"), str) and patch["aesKey"].strip():
        clean["aesKey"] = patch["aesKey"].strip()
    # 日服包体真正用的是 UnityCN 段密钥（16 字节 hex），首次初始化向导填的就是这个
    if isinstance(patch.get("unityCnKey"), str) and patch["unityCnKey"].strip():
        key = patch["unityCnKey"].strip().replace(" ", "")
        if len(key) != 32 or any(c not in "0123456789abcdefABCDEF" for c in key):
            return {"ok": False, "error": "UnityCN 密钥要 32 位十六进制（现在是 %d 位）" % len(key)}
        clean["unityCnKey"] = key.lower()
    try:
        CFG.save(clean)
    except Exception as e:
        return {"ok": False, "error": "写配置失败: %s" % e}
    # 刚存了 unityCnKey：解包模块手里还是旧密钥（甚至是"没配"），要它重读
    if "unityCnKey" in clean or "aesKey" in clean:
        try:
            F.reload_key()
        except Exception:
            pass
    try:
        _apply_config()
    except Exception as e:
        return {"ok": True, "config": CFG.masked(), "warn": "配置已存，但套用失败: %s" % e}
    return {"ok": True, "config": CFG.masked()}


def act_config_detect(req=None):
    """找游戏装在哪：扫各盘符里的 *_Data（带 .res/default_package 的才算）。

    新机器最烦的一步就是填路径。装上在哪个盘、哪个目录名都不固定，
    所以给个"自动查找"，只在盘符下扫两三层，跳过系统目录，总耗时封顶 6 秒。
    """
    skip = {"windows", "program files", "program files (x86)", "programdata",
            "$recycle.bin", "system volume information", "perflogs", "users",
            "node_modules", "appdata"}
    found = []
    t0 = time.time()
    deadline = t0 + (int((req or {}).get("budget") or 10) if isinstance(req, dict) else 10)

    def is_game_data(path):
        try:
            return os.path.isdir(os.path.join(path, ".res", "default_package"))
        except OSError:
            return False

    def emit(data_dir):
        # 游戏根目录是 *_Data 的**父目录**（代码按 <gameDir>\\*_Data 找包），
        # 不是去掉 _Data 后缀那个（实测差点填成 ...\\AzurPromiliaJP）
        game = os.path.dirname(data_dir) if data_dir.endswith("_Data") else data_dir
        if any(x["data"] == data_dir for x in found):
            return
        launcher = ""
        try:
            for name in os.listdir(os.path.dirname(game)):
                low = name.lower()
                if "launcher" in low and not name.endswith("_Data"):
                    cand = os.path.join(os.path.dirname(game), name)
                    if os.path.isdir(cand):
                        launcher = cand
                        break
        except OSError:
            pass
        found.append({
            "game": game, "data": data_dir, "launcher": launcher,
            "bundles": os.path.join(data_dir, ".res", "default_package", "BundleFiles"),
            # 国服/日服目录名不同；只提示，不替他选
            "jp": "jp" in data_dir.lower(),
        })

    # 广度优先、逐层扫，别一头扎进某个大目录：任何一层超时就带着已有结果返回
    roots = [d + ":\\" for d in "FEDGHCI" if os.path.isdir(d + ":\\")]
    frontier = roots
    for _level in range(3):
        if time.time() > deadline:
            break
        nxt = []
        for base in frontier:
            if time.time() > deadline or len(nxt) > 6000:
                break
            try:
                entries = os.scandir(base)
            except OSError:
                continue
            with entries:
                seen = 0
                for entry in entries:
                    seen += 1
                    if seen > 300:      # 单个目录最多翻 300 项，够覆盖正常安装位置
                        break
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    low = entry.name.lower()
                    if low in skip or low.startswith("."):
                        continue
                    if entry.name.endswith("_Data"):
                        if is_game_data(entry.path):
                            emit(entry.path)
                        continue
                    nxt.append(entry.path)
        frontier = nxt
    # 日服优先排前面
    found.sort(key=lambda x: (not x.get("jp"), x["data"].lower()))
    return {"ok": True, "found": found[:10], "sec": round(time.time() - t0, 1)}


def act_config_test(req):
    """检查游戏路径 / 缓存目录 / AES Key 是否可用（拿真包试解密）。"""
    cfg = CFG.load()
    checks = []

    def add(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    game = cfg.get("gameDir") or ""
    add("游戏目录", os.path.isdir(game), game)
    bundles = ROOTS[0]
    add("游戏包目录", os.path.isdir(bundles), bundles)
    try:
        names = [n for n in os.listdir(bundles) if n.endswith(".r")] if os.path.isdir(bundles) else []
        add("包文件", len(names) > 0, "%d 个 .r" % len(names))
    except Exception as e:
        names = []
        add("包文件", False, str(e))

    cache = cfg.get("cacheDir") or ""
    try:
        os.makedirs(cache, exist_ok=True)
        probe = os.path.join(cache, ".write_probe")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
        add("缓存目录", True, cache)
    except Exception as e:
        add("缓存目录", False, "%s: %s" % (cache, e))

    if names:
        sample = names[0]
        try:
            with open(os.path.join(bundles, sample), "rb") as f:
                data = bytearray(f.read())
            h = F.read_header(data, 0)
            if not h:
                add("UnityCN 密钥", False, "%s 不是 UnityFS" % sample)
            else:
                _u, _metas, plains = F._part_bytes_and_blocks(data, h)
                add("UnityCN 密钥", len(plains) > 0,
                    "%s · 解出 %d 字节明文" % (sample, len(plains)))
        except Exception as e:
            add("UnityCN 密钥", False, "%s 解密失败: %s" % (sample, e))
    else:
        add("UnityCN 密钥", False, "没有包可试")

    return {"ok": all(c["ok"] for c in checks), "checks": checks, "config": CFG.masked()}


# ---------------------------------------------------------------- 预览骨架

def act_bone(req):
    """返回预览用的骨架 + 布料粒子（首次会从包体重建并写缓存）。"""
    import preview_cache as PC
    char = (req.get("char") or "").strip()
    if not char:
        raise ValueError("缺少参数 char")
    try:
        data = PC.build(char, refresh=False)
    except RuntimeError as e:
        # "这个角色没解析出资源包" 是正常情况，不该在日志里炸成一堆 traceback
        return {"ok": False, "error": str(e)}
    return {"ok": True, "builtAt": data.get("builtAt"), "preview": data}


def act_bone_refresh(req):
    """强制重建预览缓存（包更新、或者怀疑缓存脏了）。"""
    import preview_cache as PC
    char = (req.get("char") or "").strip()
    if not char:
        raise ValueError("缺少参数 char")
    try:
        data = PC.build(char, refresh=True)
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "builtAt": data.get("builtAt"), "preview": data}



ACTIONS = {
    "state": act_state, "chars": act_chars, "components": act_components,
    "initStatus": act_init_status, "initRun": act_init_run, "initCancel": act_init_cancel,
    "cleanCache": act_clean_cache,
    "budget": act_budget, "apply": act_apply, "applyFit": act_apply_fit,
    "applyGrow": act_apply_grow, "installGrown": install_grown,
    "prefabSync": act_prefab_sync,
    "install": act_install,
    "revert": act_revert, "restore": act_restore, "setLabel": act_set_label,
    "geo": act_geo, "tiers": act_tiers, "predict": act_predict,
    "curves": act_curves,
    "baseGet": act_base_get, "baseSet": act_base_set, "baseReset": act_base_reset,
    "curveDump": act_curve_dump, "draftWipe": act_draft_wipe,
    "curvesAll": act_curves_all,
    "draftSave": act_draft_save, "draftLoad": act_draft_load,
    "fileValues": act_file_values, "ledger": act_ledger,
    "rebuildTable": act_rebuild_table,
    "rescan": act_rescan,
    "bone": act_bone, "boneRefresh": act_bone_refresh,
    "configGet": act_config_get, "configSet": act_config_set,
    "configDetect": act_config_detect,
    "configTest": act_config_test,
}


_HEAVY_ACTIONS = {"state", "components", "budget", "apply", "applyFit",
                  "applyGrow", "tiers", "geo", "predict", "install", "installGrown",
                  "revert", "restore"}
_COMMIT_FLOOR_MB = 700          # 低于这个值，重量级动作直接拒绝


def _avail_commit_mb():
    """系统可用提交内存（MB）；拿不到返回 -1（视为不限）。"""
    _LAST_SKIPPED.clear()
    try:
        import ctypes

        class _M(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = _M()
        m.dwLength = ctypes.sizeof(_M)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return m.ullAvailPageFile / 2 ** 20
    except Exception:
        return -1


_GAME_PROC = "AzurPromiliaJP.exe"    # 只认日服进程；国服 AzurPromilia.exe 不算


def _jp_running():
    """日服客户端是否在运行。开着改包会被判损坏并删包，必须拦住。"""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq " + _GAME_PROC],
                             capture_output=True, text=True, errors="replace").stdout
    except Exception:
        return None                      # 查不到就别拦，但要知道是未知
    return _GAME_PROC.lower() in (out or "").lower()


def _running_refusal():
    state = _jp_running()
    if state:
        return {"ok": False, "game_running": True,
                "error": "日服客户端（%s）正在运行，先完全退出再安装——"
                         "开着改包会被判文件损坏并删包" % _GAME_PROC}
    return None


def _ensure_disk_space(need_mb=500, protect=None):
    """产物要写 55MB 的 manifest 和几 MB 的包，盘满会写到一半截断，
    表现为"落盘后 md5 与演算不一致"这种莫名其妙的错误。宁可先腾地方。"""
    try:
        free_mb = shutil.disk_usage(OUT_DIR).free / 2 ** 20
    except Exception:
        return
    if free_mb >= need_mb:
        return
    root = os.path.join(OUT_DIR, "grow_apply")
    if not os.path.isdir(root):
        return
    dirs = [os.path.join(root, d) for d in os.listdir(root)
            if os.path.isdir(os.path.join(root, d)) and d != protect]
    dirs.sort(key=lambda p: os.path.getmtime(p))
    for path in dirs:
        if shutil.disk_usage(OUT_DIR).free / 2 ** 20 >= need_mb:
            break
        shutil.rmtree(path, ignore_errors=True)
        sys.stderr.write("[cloth_api] 磁盘紧张，清理旧产物 %s\n" % os.path.basename(path))


def _memory_refusal(action):
    """内存不够时给出的拒绝信息；够就返回 None。"""
    if action not in _HEAVY_ACTIONS:
        return None
    avail = _avail_commit_mb()
    if avail < 0 or avail >= _COMMIT_FLOOR_MB:
        return None
    return ("系统可用提交内存只剩 %.0f MB（操作需要约 %d MB）。\n"
            "请先关掉浏览器/游戏/QQ 等大程序再试——"
            "内存不足时强行跑会把 DSH 渲染器一起拖崩。" % (avail, _COMMIT_FLOOR_MB))


# ---------------------------------------------------------------- 日志

LOG_DIR = os.path.join(CFG.ROOT, "logs")
WORKER_LOG = os.path.join(LOG_DIR, "worker.log")
_LOG_MAX = 4 * 1024 * 1024


def _wlog(record):
    """一条 JSONL；超过 4MB 轮转一份。写日志绝不能让请求失败。"""
    try:
        if not os.path.isdir(LOG_DIR):
            os.makedirs(LOG_DIR, exist_ok=True)
        if os.path.exists(WORKER_LOG) and os.path.getsize(WORKER_LOG) > _LOG_MAX:
            try:
                os.replace(WORKER_LOG, WORKER_LOG + ".1")
            except Exception:
                pass
        record.setdefault("t", datetime.datetime.now(datetime.timezone.utc)
                          .isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        with open(WORKER_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _where_in_code(tb_text):
    """把 traceback 收敛成 'cloth_api.py:1234 in act_x'，方便直接跳行。"""
    for line in reversed(tb_text.strip().splitlines()):
        m = re.match(r'\s*File "([^"]+)", line (\d+), in (\S+)', line)
        if m:
            name = os.path.basename(m.group(1))
            return "%s:%s in %s" % (name, m.group(2), m.group(3))
    return "?"


def dispatch(req):
    action = req.get("action")
    trace_id = str(req.get("trace") or "-")
    fn = ACTIONS.get(action)
    if fn is None:
        _wlog({"lvl": "error", "ev": "未知 action", "action": action, "trace": trace_id})
        return {"ok": False, "error": "未知 action: %s" % action, "trace_id": trace_id}
    refuse = _memory_refusal(action)
    if refuse:
        _wlog({"lvl": "warn", "ev": "内存不足拒绝", "action": action, "trace": trace_id})
        return {"ok": False, "error": refuse, "low_memory": True, "trace_id": trace_id}
    started = time.time()
    _fn_ms = None
    prof = None
    if req.get("timings"):
        # 调试用：把这一次调用里最耗时的那几段带回来，省得再开 profile
        import cProfile
        prof = cProfile.Profile()
        prof.enable()
    try:
        _t_fn = time.time()
        res = fn(req)
        _fn_ms = int((time.time() - _t_fn) * 1000)
    except ValueError as e:
        # 参数问题（缺 char、包不对）是调用方的错，别在日志里留 traceback
        _wlog({"lvl": "warn", "ev": "参数错误", "action": action,
               "trace": trace_id, "msg": str(e)[:300]})
        return {"ok": False, "error": str(e), "trace_id": trace_id}
    except Exception as e:
        import traceback
        tb_text = traceback.format_exc()
        where = _where_in_code(tb_text)
        _wlog({"lvl": "error", "ev": "动作抛异常", "action": action, "trace": trace_id,
               "where": where, "msg": str(e), "type": type(e).__name__,
               "traceback": tb_text.splitlines()[-12:]})
        return {"ok": False, "error": str(e), "trace": tb_text[-900:],
                "traceback": tb_text.splitlines()[-12:], "where": where,
                "trace_id": trace_id}
    ms = int((time.time() - started) * 1000)
    if _fn_ms is not None:
        sys.stderr.write("[timing] dispatch %s fn=%dms 其余=%dms\n"
                         % (action, _fn_ms, ms - _fn_ms))
        sys.stderr.flush()
    if prof is not None:
        prof.disable()
        import pstats
        import io as _io
        buf = _io.StringIO()
        pstats.Stats(prof, stream=buf).sort_stats("tottime").print_stats(14)
        if isinstance(res, dict):
            res["_timings"] = buf.getvalue().splitlines()[-18:]
    if isinstance(res, dict):
        res.setdefault("trace_id", trace_id)
        rec = {"lvl": "info" if res.get("ok") else "warn", "ev": "action",
               "action": action, "trace": trace_id, "ms": ms, "ok": bool(res.get("ok"))}
        if not res.get("ok"):
            rec["msg"] = str(res.get("error"))[:400]
            rec["where"] = res.get("where")
        elif action in ("budget", "apply", "applyGrow", "install", "installGrown"):
            rec["spare"] = res.get("spare")
            rec["grew"] = res.get("grew")
            rec["hit"] = res.get("hit")
            rec["installed"] = bool(res.get("installed"))
        _wlog(rec)
    return res


def _self_rss_mb():
    """当前进程工作集（MB）；取不到返回 -1。"""
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        psapi = ctypes.WinDLL("psapi")
        k32 = ctypes.WinDLL("kernel32")
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        p = PMC()
        p.cb = ctypes.sizeof(PMC)
        if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(p), p.cb):
            return -1
        return p.WorkingSetSize / 2 ** 20
    except Exception:
        return -1


# 宿主在 1200 MB 会直接重启 worker（index.js 的 MAX_WORKER_RSS_MB）。
# 这里取 900：留出余量，又能避开"解析一帧的瞬时峰值"——600 时几乎每个请求都越线，
# 日志被刷成一堵墙，真正的错误反而看不见（实测）。
_CACHE_LIMIT_MB = 900


def _trim_caches_if_fat(tag=""):
    """worker 常驻，缓存（解压段、UnityPy 环境）会越攒越多。超过阈值就清掉。"""
    rss = _self_rss_mb()
    if rss < 0 or rss < _CACHE_LIMIT_MB:
        return 0
    freed = 0
    for name, cache in (("_PARTS", globals().get("_PARTS")),
                        ("_ENVS", globals().get("_ENVS"))):
        if isinstance(cache, dict):
            freed += len(cache)
            cache.clear()
    if not freed:
        # 缓存本来就是空的：占用是解析时的瞬时峰值，不是缓存攒出来的。
        # 以前这里照样打日志，600 MB 阈值下几乎每个请求都刷一行，纯噪音。
        return 0
    import gc
    gc.collect()
    sys.stderr.write("[cloth_api] 内存 %.0f MB 超过 %d MB，已清理缓存 %d 项 %s\n"
                     % (rss, _CACHE_LIMIT_MB, freed, tag))
    sys.stderr.flush()
    return freed


def _utf8_stdio():
    """宿主每行一个 JSON。Windows 下 stdio 默认按本地代码页解码，
    中文（快照说明、组件备注）会整串变乱码，甚至进到目录名里。统一 UTF-8。"""
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def serve():
    _utf8_stdio()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            out.write(json.dumps({"ok": False, "error": "不是 JSON: %s" % e}) + "\n")
            out.flush()
            continue
        started = time.time()
        res = dispatch(req)
        res["_ms"] = int((time.time() - started) * 1000)
        if "__id" in req:
            res["__id"] = req["__id"]
        try:
            res["_rss_mb"] = round(_self_rss_mb())   # 宿主据此监控，超限重启 worker
        except Exception:
            pass
        out.write(json.dumps(res, ensure_ascii=False) + "\n")
        out.flush()
        try:
            _trim_caches_if_fat(req.get("action", ""))
        except Exception:
            pass
    for tmp in _TMPS:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    if "--serve" in sys.argv:
        serve()
        return
    _utf8_stdio()
    raw = sys.stdin.read()
    try:
        req = json.loads(raw) if raw.strip() else {}
    except Exception as e:
        sys.stdout.write(json.dumps({"ok": False, "error": "参数不是 JSON: %s" % e}))
        return
    sys.stdout.write(json.dumps(dispatch(req), ensure_ascii=False))


if __name__ == "__main__":
    main()
