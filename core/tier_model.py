# -*- coding: utf-8 -*-
"""按块算档位（自动分档 v2）。

设计要点
--------
1. **按块算**，不按"选中集合"：每块用自己的几何量（点数 / 杠杆长度 / 点间距）
   和布型（网格布 vs 骨骼弹簧），各算各的。
2. **不查表**：档位是一组"可解释的目标"（阻尼比 + 允许的活动范围），参数由公式反解，
   再由 predict() 算回频率/阻尼比/稳定时间。
3. `predict()` 和 `plan()` 是互逆的一对：plan 反解参数，predict 再把参数算回手感指标。

⚠️ 2026-12-04 实测教训（第一版写进去"完全看不出来"，已改）：
   引擎里的 `motionConstraint.maxDistance` 和 `springConstraint.limitDistance`
   **不是"这块布该晃多少米"，而是"最多允许离开原位多远"的上限**，出厂值几乎所有块
   都是 `maxDistance=0.30 / limitDistance=0.10`（4 点的胸和 80cm 的裙子一模一样）。
   第一版把 `maxDistance` 按"幅度 = 比例 × 杠杆长度"算成 7mm，等于给运动套了个
   7mm 的罩子 → 表现就是"和出厂没区别，甚至更僵"。
   现在的做法：**上限类参数留在引擎尺度**（0.30 量级），"多软"由 `springPower` /
   `damping` / `blendWeight` 决定；块的尺寸只做**有界修正**，不再当绝对幅度用。
"""

import math

REF_L = 0.10          # 参考杠杆长度 10cm（只用于频率换算）
REF_D = 0.08          # 参考点间距
REF_N = 12            # 参考自由点数
LN20 = math.log(20.0)  # 衰减到 5% 的倍数

# ---- 三档。数值单位 = 引擎单位（和出厂值同一把尺子）：
#   spring      骨骼弹簧刚度（出厂 0.04；越小越晃）
#   springLimit 弹簧可伸展距离（出厂 0.10）
#   maxDistance 离开原位的上限（出厂 0.30，**别往小调**）
#   damping     阻尼（出厂 0.05~0.30）
#   blend       混合权重（出厂 0.17~0.20；胸部别超过 0.6，会塌）
#   gravity     重力（胸部出厂 0）
# 2026-12-04 第二轮实测校准（用户反馈）：
#   柔和 sp=0.045/damp=0.45 → 接近出厂，仅多一点点跳动
#   弹   sp=0.006/damp=0.08 → 跳动出来了但"很硬"，3~4 次就停
#   标准 sp=0.020/damp=0.22 → 4 点块"完全没效果"
# 结论：骨骼弹簧的可见区间比预想低一个量级，标准必须压到 sp≈0.01、弹压到 sp≈0.003。
# 2026-12-04 第三轮实测（用户反馈）：
#   弹  sp=0.0035 damp=0.04 limit=0.30 blend=0.55 → "变化很大但有很强的粘滞感"
#   柔和 sp=0.045 damp=0.45 → 接近出厂；103002 整轮没动、表现也完全没变（写入是按块的，稳）
# 判定"粘滞"来源：阻尼太低（0.04）+ 允许离开原位太远（limit 0.30）+ 混合权重太高（0.55）
# → 粒子会长时间拖着不归位，观感像在糖浆里。标准档按这个方向压：
# 标准档 = 用户实测最满意的那组（`1_07_101010` / cloth_006_XX，2026-12-04 定稿）。
# 柔和/弹 都是在这组上"减/加"，不再按布型另开一套 —— 那样换个角色就像换了个人。
# 基准值 = 自动分档的"锚"。默认就是 1_07_101010 那组（用户 2026-12-04 定稿）。
# 现在这份可以改：面板里"基准值"保存后写进 physics/base.json，plan() 会用它现算档位。
# 顺序有意义：面板按这个顺序排。
BASE_KEYS = ["spring", "springLimit", "maxDistance", "damping",
             "blend", "gravity", "atten", "distance", "angleRestore", "tether"]

DEFAULT_BASE = {"spring": 0.005, "springLimit": 0.26, "maxDistance": 0.37,
                "damping": 0.06, "blend": 0.45, "gravity": 0.40, "atten": 0.35,
                "distance": 0.25, "angleRestore": 0.40, "tether": 0.10}

# 兼容旧名（老代码/老测试引用 STD）
STD = DEFAULT_BASE


def base_of(base=None):
    """用户给的基准值 → 合法值。认不出的键忽略，超界的夹到边界里。"""
    out = dict(DEFAULT_BASE)
    if isinstance(base, dict):
        for k in BASE_KEYS:
            if k not in base:
                continue
            try:
                v = float(base[k])
            except (TypeError, ValueError):
                continue
            if k == "spring":
                v = clamp(v, 0.001, 0.20)
            elif k in ("springLimit", "maxDistance"):
                v = clamp(v, LIMIT_MIN, LIMIT_MAX)
            elif k == "blend":
                v = clamp(v, 0.05, BLEND_CAP)
            elif k in ("damping", "atten", "gravity", "tether"):
                v = clamp(v, 0.0, 1.0)
            else:
                v = clamp(v, 0.0, 1.0)
            out[k] = round(v, 5)
    return out

# 档位 = 在标准上调（倍数），只动"有多软/多久停/多大范围"，不碰 blend（它管变形）
TIER_SHIFT = {
    0: {"spring": 2.20, "damping": 2.20, "springLimit": 0.80, "maxDistance": 0.92,
        "gravity": 0.50, "atten": 1.30, "blend": 0.85, "grid_k": 0.45},
    1: {"spring": 1.00, "damping": 1.00, "springLimit": 1.00, "maxDistance": 1.00,
        "gravity": 1.00, "atten": 1.00, "blend": 1.00, "grid_k": 0.32},
    2: {"spring": 0.85, "damping": 0.80, "springLimit": 1.15, "maxDistance": 1.06,
        "gravity": 1.20, "atten": 0.86, "blend": 1.00, "grid_k": 0.15},
}
TIER_NAMES = ["柔和", "标准", "弹"]

def levels(base=None):
    """三档 = 基准值 × 档位倍数。基准值改了，三档跟着整体平移，倍数关系不变。"""
    b = base_of(base)
    out = []
    for _i in range(3):
        _sh = TIER_SHIFT[_i]
        out.append({
            "name": TIER_NAMES[_i],
            "spring": round(b["spring"] * _sh["spring"], 5),
            "springLimit": round(b["springLimit"] * _sh["springLimit"], 4),
            "maxDistance": round(b["maxDistance"] * _sh["maxDistance"], 4),
            "damping": round(b["damping"] * _sh["damping"], 4),
            "blend": round(b["blend"] * _sh["blend"], 4),
            "gravity": round(b["gravity"] * _sh["gravity"], 4),
            "atten": round(b["atten"] * _sh["atten"], 4),
            "grid_k": _sh["grid_k"],
        })
    return out


# LEVELS 在 BLEND_CAP / LIMIT_MIN 定义之后再算（见文件下方）
BLEND_CAP = 0.48      # 实测超过这个值，2 点全钉块的皮肤会被撕出明显折痕

# ---- 手动指定尺寸：0=自动，1=小，2=中，3=大
# 尺寸只缩放"允许的活动范围"（springLimit / maxDistance），不动频率公式里的 L。
SIZE_NAMES = ["自动", "小", "中", "大"]
SIZE_SCALE = {0: 1.00, 1: 0.75, 2: 1.00, 3: 1.30}

# 胸口参考杠杆 ≈ 6.5cm：1_05(6.0cm)/1_07(7.0cm) 实测就是"标准手感"的锚点。
# 大于它的块 → 更软更慢更明显；小于它 → 更快更干脆。这样"大小"才真的影响观感。
FEEL_L_REF = 0.065

# ---- 档位里固定不动的部分
BASE = {
    "springUse": 1,
    "useAngleRestore": 1,
    "angleCurve": 0,
    # speedLimit 会截断粒子速度：截得越狠，动量丢得越多，"跑一下就停"就越没惯性。
    # 出厂是 1.0/4.0（低于正常走路速度），上一轮调到 5/12 只解决了走路，
    # 跑步（速度更高）仍然被截断 → 改成 15/30。
    "moveLimit": 15.0,
    "particleLimit": 30.0,
    "wind": 0.0,
    "bend": 0.25,
    # 角度上限：给软弹簧兜底，防止骨骼转过头把皮肤折出折痕（实测单独开无效，
    # 但和 blendWeight 0.45 一起用是安全网）。
    "angleLimitUse": 1.0,
    "angleLimitAngle": 30.0,
    "angleLimitStiff": 1.0,
    # 0.40 是出厂值，会把慢跑那种小加速度抹掉大半 → 小力输入激不起摆动。
    # 实测"跳一下明显、跑停没反应"就是它；降到 0.25 让小的加速度也传进去。
    "smoothing": 0.25,
    "maxDistUse": 1,          # 用 motionConstraint.maxDistance 当上限（部分布型没有 useMaxDistance）
    # localInertia：相对骨骼的惯性量（出厂 0.1）。这才是"身体停了布还在走"的来源。
    # 2026-12-04 实测 0.1 → 0.5：跑动后停止的甩动"出来了"（pose 试错无效，这个有效）。
    "inertiaLocal": 0.50,
}

GRID_SPRING = 0.04                 # 网格布的弹簧是固定偏移，不参与反解（= 出厂值）
SPRING_DAMP_W, SPRING_ATTEN_W = 0.40, 0.10
GRID_DAMP_W, GRID_ATTEN_W, GRID_SMOOTH_W = 0.90, 0.30, 0.08

# 上限类参数的硬边界：低于下限就是把运动掐死（第一版就是这么翻车的）
LIMIT_MIN, LIMIT_MAX = 0.06, 0.45

# 兼容旧引用：默认基准下的三档（必须在 BLEND_CAP / LIMIT_MIN 之后算）
LEVELS = levels()


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _geo(geo):
    g = dict(geo or {})
    g["n"] = max(1, int(g.get("n") or REF_N))
    # n_free 可以是 0（整块全钉点，骨骼弹簧块常见）。用 `or` 会把 0 当成缺省，
    # 之前踩过：2 点全钉的块被当成 2 个自由点，走了"有自由点"的分支。
    nf = g.get("n_free")
    g["n_free"] = 0 if nf is None else max(0, int(nf))
    g["L"] = max(0.005, float(g.get("L") or REF_L))
    g["d"] = max(0.002, float(g.get("d") or REF_D))
    g["magic"] = int(g.get("magic") or 0)
    return g


def rho_of(geo):
    """约束密度：点越密/布越短 → 越刚。参考块 = 1.0。"""
    g = _geo(geo)
    return (max(1, g["n_free"]) / REF_N) * (REF_L / g["L"]) ** 2


def predict(params, geo):
    """参数 + 几何 → 手感预测（面板上的频率/阻尼比/稳定时间）。"""
    g = _geo(geo)
    p = params or {}

    def num(k, d):
        try:
            v = p.get(k, d)
            return float(d if v is None else v)
        except (TypeError, ValueError):
            return float(d)

    distance = num("distance", 0.30)
    angle_restore = num("angleRestore", 0.30)
    tether = num("tether", 0.10)
    damping = num("damping", 0.10)
    attenuation = num("attenuation", 0.40)
    smoothing = num("smoothing", 0.40)
    gravity = num("gravity", 1.5)
    blend = num("blendWeight", 0.20)
    spring_power = num("springPower", 0.04)
    spring_limit = num("springLimit", 0.10)
    max_distance = num("maxDistance", 0.30)
    rho = rho_of(g)
    lever = g["L"] / REF_L

    if g["magic"] >= 2:
        # 骨骼弹簧：频率由弹簧刚度 + 杠杆长度决定；点数很少，阻尼效果弱
        freq = (0.5 + 7.0 * math.sqrt(max(0.0, spring_power))) / math.sqrt(lever)
        zeta = SPRING_DAMP_W * damping + SPRING_ATTEN_W * attenuation
        reach = min(max_distance, spring_limit * 1.6)
    else:
        # 网格布：结构刚度决定频率，约束密度按 ρ^0.25 修正
        k_eff = 0.45 * distance + 0.35 * angle_restore + 0.20 * tether
        freq = (1.20 + 9.0 * min(1.0, k_eff)) * (rho ** 0.25)
        zeta = (GRID_DAMP_W * damping + GRID_ATTEN_W * attenuation
                + GRID_SMOOTH_W * (1.0 - clamp(smoothing, 0, 1)))
        reach = max_distance

    zeta = clamp(zeta, 0.02, 3.0)
    omega = 2.0 * math.pi * max(0.01, freq)
    settle = LN20 / (zeta * omega)
    cycles = (omega * math.sqrt(max(0.0, 1 - zeta * zeta)) * settle
              / (2 * math.pi)) if zeta < 1 else 0.0
    sag = gravity / (0.6 + 3.0 * distance + 2.0 * tether + angle_restore) if gravity > 0 else 0.0
    # 注意：reach 是**引擎单位**的"允许活动范围"，不是米。
    # 出厂几乎每块都是 maxDistance=0.30 / limitDistance=0.10，面板上只做横向比较。
    amp = round(reach, 4)
    return {
        "freq": round(freq, 3),
        "zeta": round(zeta, 3),
        "settle": round(settle, 3),
        "cycles": round(cycles, 2),
        "sag": round(sag, 3),
        "amp": amp,
        "wobble": round(clamp(blend, 0, 1), 2),
        "rho": round(rho, 3),
        "omega": round(omega, 3),
        "tau": round(0.02 + clamp(smoothing, 0, 1) * 0.20, 3),
    }


def plan(geo, level, size=0, base=None):
    """几何 + 档位 → 参数（并把自己预测出来的手感一起返回）。

    base: 基准值（可改）。不给就用 1_07_101010 那组默认值。
    档位 = 基准值 × TIER_SHIFT，形状约束（distance/angleRestore/tether）也来自基准值。
    """
    b = base_of(base)
    level = int(clamp(int(level or 0), 0, len(LEVELS) - 1))
    size = int(clamp(int(size or 0), 0, 3))
    g = _geo(geo)
    lv = levels(b)[level]
    scale = SIZE_SCALE.get(size, 1.0)

    params = dict(BASE)
    params["gravity"] = lv["gravity"]
    params["blendWeight"] = round(clamp(lv["blend"], 0.05, BLEND_CAP), 4)
    params["attenuation"] = lv["atten"]
    params["backstop"] = 0
    # 上限类参数留在引擎尺度，只按尺寸做有界缩放
    cap_grow = scale      # 上限也只跟手动尺寸走，不掺杠杆（同模板的块不该有差别）
    params["maxDistance"] = round(clamp(lv["maxDistance"] * cap_grow, LIMIT_MIN, LIMIT_MAX), 4)
    params["springLimit"] = round(clamp(lv["springLimit"] * cap_grow, LIMIT_MIN, LIMIT_MAX), 4)
    # 大小 → 手感：**只看手动选的 小/中/大**，不掺杠杆长度。
    # 理由：1_05/1_07 的胸部是同一份模板（量出来都是 6cm 级），拿它缩放只会让
    # "最理想的那组参数"平白漂 4%（用户实测能感觉到）。自动 = 标准不动。
    feel = clamp(scale, 0.70, 2.20)
    params["damping"] = round(clamp(lv["damping"] / (feel ** 0.30), 0.0005, 0.95), 4)

    if g["magic"] >= 2:
        # 骨骼弹簧：刚度按档位给；大块的自然晃得更慢（频率里带杠杆长度）
        params["springPower"] = round(clamp(lv["spring"] / (feel ** 0.50), 0.001, 0.20), 5)
        # 有自由点 = 真网格，跟动画（pose=1）；全钉点 = 纯骨骼弹簧，交给物理（pose=0）
        params["pose"] = 1.0 if g["n_free"] > 0 else 0.0
        # localInertia：两块各自被用户实测认可过的值不同 —— 别硬统一。
        # 全钉点 0.10 时 101010 判"最理想"，但 0.10 只回不到那个甩动；
        # 0.25 过了、0.20 刚好（2026-12-04 21:44 用户逐步试出来）。
        params["inertiaLocal"] = 0.20 if g["n_free"] == 0 else 0.50
        # 形状约束统一用基准值那组（默认 = 101010 实测最好的那版）：
        # 之前给"有自由点"的块另调 0.20/0.25/0.12 并把范围压 0.75，结果同一个档位
        # 在 1_05 和 1_07 上手感差得远（1_05 显得更散）。现在不按布型分叉。
        params["distance"] = b["distance"]
        params["angleRestore"] = b["angleRestore"]
        params["tether"] = b["tether"]
        params["springNormal"] = 1.0
    else:
        # 网格布：结构刚度给合成值，按 0.45d + 0.35a + 0.20t 反推单一尺度
        rho = (max(1, g["n_free"]) / REF_N) * (REF_L / g["L"]) ** 2
        k_eff = clamp(lv["grid_k"] * (rho ** 0.25), 0.01, 1.0)
        w = 0.45 + 0.35 * 1.2 + 0.20 * 0.8
        # 网格布的结构刚度也从基准值锚定：基准调高，整块布跟着更硬
        k_ref = clamp(b["distance"] / DEFAULT_BASE["distance"], 0.20, 5.0)
        distance = clamp(k_eff / w * k_ref, 0.05, 1.0)
        params["distance"] = round(distance, 4)
        params["angleRestore"] = round(clamp(1.2 * distance, 0.05, 1.0), 4)
        params["tether"] = round(clamp(0.8 * distance, 0.0, 1.0), 4)
        params["springPower"] = GRID_SPRING
        params["springNormal"] = 1.0
        params["pose"] = 1.0

    pred = predict(params, g)
    return {
        "level": level,
        "label": "L%d·%s" % (level, lv["name"]),
        "size": size,
        "sizeLabel": SIZE_NAMES[size],
        "geo": {"n": g["n"], "n_free": g["n_free"], "L": round(g["L"], 4),
                "d": round(g["d"], 4), "magic": g["magic"], "rho": round(rho_of(g), 3)},
        "params": params,
        "predict": pred,
        "target": {"zeta": pred["zeta"], "amp": round(pred["amp"], 4),
                   "springLimit": params["springLimit"],
                   "maxDistance": params["maxDistance"]},
    }


def _selfcheck():
    cases = [
        ("1_05 112002 cloth_016_XX 4点骨骼", {"n": 4, "n_free": 2, "L": 0.060, "d": 0.060, "magic": 3}),
        ("1_07 101010 cloth_006_XX 2点骨骼", {"n": 2, "n_free": 0, "L": 0.070, "d": 0.070, "magic": 3}),
        ("1_03 108003 cloth_020_CB 12点网格", {"n": 12, "n_free": 6, "L": 0.187, "d": 0.099, "magic": 0}),
        ("1_05 112002 cloth_016_QZ 40点网格", {"n": 40, "n_free": 32, "L": 0.640, "d": 0.152, "magic": 0}),
    ]
    for name, geo in cases:
        print("\n==", name)
        for lv in range(3):
            r = plan(geo, lv)
            p, q = r["params"], r["predict"]
            print("  %-7s sp=%-6.4f damp=%-5.3f limit=%-5.3f maxD=%-5.3f blend=%-4.2f → f=%.2fHz ζ=%.2f 稳定=%.2fs 幅度≈%.1fcm"
                  % (r["label"], p["springPower"], p["damping"], p["springLimit"],
                     p["maxDistance"], p["blendWeight"], q["freq"], q["zeta"], q["settle"],
                     q["amp"] * 100))


if __name__ == "__main__":
    _selfcheck()
