# 参数对照（官方文档口径）

字段名与官方 `ClothSerializeData` 一一对应，出处：

- API 字段与 `[Range]` 默认值：<https://magicasoft.jp/en/mc2_api_clothserializedata/>
- 面板基线与推荐值：<https://magicasoft.jp/en/mc2_baseline/>
- 另外几页：Self Collision <https://magicasoft.jp/en/mc2_magicacloth_selfcollision/>、
  Shape Restoration <https://magicasoft.jp/en/mc2_magicacloth_shaperestoration/>、
  Self-collision setting <https://magicasoft.jp/en/mc2_selfcollision/>

> **面板里每个参数悬停即可看到同样的五段**：官方字段路径、官方区间与默认值、面板轨道换算、官方说明、调参提示。
> 本文件是完整版（含未接入的字段与原因）。
> “官方范围”取自 C# 的 `[Range]`，“出厂值”是这套资源里 `cloth_016_XX` 的实际值。

---

## 基础

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 这套里的出厂值 |
|---|---|---|---|---|
| 强度 blend | `blendWeight` | 原始姿势与模拟结果的混合比例 | 0~1，默认 1.0 | 0.2 |
| 阻尼 damping | `damping`（CurveSerializeData） | 空气阻力 | 默认 0.05 | 0.30 |
| 重力 gravity | `gravity` | 重力大小 | 0~10，默认 5.0 | 0.0 |
| 结构刚度 distance | `distanceConstraint.stiffness` | 顶点与相连顶点之间保持恒定距离的强度。官方：一般保持 1.0；裙摆端部想更软可以用曲线削弱 | 0~1 | 0.242 |
| 拉扯 tether | `tetherConstraint.distanceCompression` | 顶点能靠近自身基准线起点的**最大缩小限界**。0=完全不缩小，1=可自由靠近 | 0~1，默认 1.0 | 0.099 |
| 摩擦 friction | `colliderCollisionConstraint.friction` | 摩擦力，动摩擦与静摩擦合用 | 0~0.5 | 0.20 |
| 减速 atten | `angleRestorationConstraint.velocityAttenuation` | 回正过程中施加在顶点上的速度衰减 | 0~1，默认 0.6 | 0.60 |
| 惯性平滑 smooth | `inertiaConstraint.movementInertiaSmoothing` | 世界移动影响的平滑程度 | 0~1 | 0.40 |
| 角度回正 angle | `angleRestorationConstraint.stiffness` | 恢复力（把边拉回相对基准线的原始角度） | 0~1 | 0.40 |
| 姿态比 pose | `animationPoseRatio` | 初始姿势与动画姿势的混合比 | 0~1，默认 0 | 0.50 |

## 弹簧与弯曲

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 出厂值 |
|---|---|---|---|---|
| 弹簧强度 springPower | `springConstraint.springPower` | 弹簧强度。**值越小晃动越大** | 0.001~0.2 | 0.04 |
| 弹簧范围 springLimit | `springConstraint.limitDistance` | 粒子可离开原位置的最大距离 | — | 0.10 |
| 法线限制比 springNormal | `springConstraint.normalLimitRatio` | 法线方向上的限制比例 | — | 1.0 |
| 弹簧噪声 | `springConstraint.springNoise` | 弹簧噪声，给弹簧加细微抖动 | — | 0.0 |
| 弯曲刚度 bend | `triangleBendingConstraint.stiffness` | 三角弯曲/体积的恢复力 | 0~1 | 0.241 |

## 惯性与碰撞

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 出厂值 |
|---|---|---|---|---|
| 移动速度上限 moveLimit | `inertiaConstraint.movementSpeedLimit` | 世界移动速度制限（m/s） | — | 1.0 |
| 粒子速度上限 particleLimit | `inertiaConstraint.particleSpeedLimit` | 粒子速度制限（m/s） | — | 4.0 |
| 旋转速度上限 | `inertiaConstraint.rotationSpeedLimit` | 世界旋转速度制限（deg/s） | — | 360 |
| 传送判定距离 | `inertiaConstraint.teleportDistance` | 超过这个位移就按 `teleportMode` 处理 | — | 0.5 |
| 碰撞半径 radius | `radius` | 粒子半径 | 默认 0.02 | 0.02 |
| 世界惯性 inertiaWorld | `inertiaConstraint.worldInertia` | 世界移动影响（0~1） | 0~1 | 1.0 |
| 局部惯性 inertiaLocal | `inertiaConstraint.localInertia` | 局部惯性影响（0~1） | 0~1 | 0.1 |
| 风力 wind | `wind.influence` | 风整体影响率，1.0=100% | 0~2，默认 1.0 | 0.2 |

## 重力与稳定

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 出厂值 |
|---|---|---|---|---|
| 重力方向 X/Y/Z | `gravityDirection` | 重力世界方向 | 默认 (0,-1,0) | (0,-1,0) |
| 重力衰减 | `gravityFalloff` | **初始姿势**的重力衰减率。1.0=初始姿势重力变 0；0.0=任何姿势都 100% 重力 | 0~1，默认 0 | 0.0 |
| 回正重力衰减 | `angleRestorationConstraint.gravityFalloff` | 回正的重力方向衰减。**官方特别注明：即使 gravity=0，这个衰减也会发生** | 0~1，默认 0 | 0.0 |
| 复位稳定时间 | `stablizationTimeAfterReset` | 重置后的速度稳定时间（秒），抑制速度突变 | 0~1，默认 0.1 | 0.1 |

## 角度限制

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 出厂值 |
|---|---|---|---|---|
| 角度限制开关 | `angleLimitConstraint.useAngleLimit` | 是否启用角度限制 | bool，默认关 | 0 |
| 角度限制上限° | `angleLimitConstraint.limitAngle` | 限制角度（deg） | — | 15 |
| 角度限制刚度 | `angleLimitConstraint.stiffness` | 基准刚度，限制的硬度 | 0~1 | 0.5 |

## 自碰撞与碰撞距离

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 出厂值 |
|---|---|---|---|---|
| 自碰撞模式 | `selfCollisionConstraint.selfMode` | 0=None，2=FullMesh（点-三角 + 边-边 + 相交）；1 已废弃 | 0/2，默认 0 | 0 |
| 自碰撞厚度 | `selfCollisionConstraint.surfaceThickness` | 判定只用这个厚度，顶点半径不参与；**厚度双方相加**，0.005m 实际间隔 0.01m | 默认 0.005 | 0.005 |
| 布料质量 | `selfCollisionConstraint.clothMass` | 布料自身重量，越大越重；避免小配件把大裙子推下去 | 0~1，默认 0 | 0 |
| 碰撞模式 | `colliderCollisionConstraint.mode` | 0=None，1=Point，2=Edge | 默认 1 | 1 |
| 碰撞距离限 | `colliderCollisionConstraint.limitDistance` | 顶点被碰撞体推离原点的最大距离。**官方注明目前只有 BoneSpring 用到** | 默认 0.05 | 0.05 |

## 运动约束（最大位移 / 背挡）

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 出厂值 |
|---|---|---|---|---|
| 最大位移开关 | `motionConstraint.useMaxDistance` | 是否启用最大移动范围 | bool | 0 |
| 最大位移 maxDist | `motionConstraint.maxDistance` | 最大移动范围 | — | 0.3 |
| 防穿透 backstop | `motionConstraint.useBackstop` | 是否启用背挡 | bool | 0 |
| 背挡半径 | `motionConstraint.backstopRadius` | 背挡球半径 | 0.1~10 | 10 |
| 背挡距离 | `motionConstraint.backstopDistance` | 顶点到背挡球的距离 | — | 0 |
| 运动约束刚度 | `motionConstraint.stiffness` | 斥力强度 | 0~1，默认 1.0 | 1.0 |

## 风细节

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 出厂值 |
|---|---|---|---|---|
| 风频率 | `wind.frequency` | 摇晃周期，值越大周期越快 | 0~2，默认 1 | 1.0 |
| 风湍流 | `wind.turbulence` | 湍流率 | 0~2，默认 1 | 1.0 |
| 风混合 | `wind.blend` | 正弦波与噪声波的混合率，0=正弦 1=噪声 | 0~1，默认 0.7 | 0.7 |
| 风同步 | `wind.synchronization` | 按基准线的同步率 | 0~1，默认 0.7 | 0.7 |
| 风深度权重 | `wind.depthWeight` | 深度影响率 | 0~1，默认 0 | 0.0 |
| 移动风速 m/s | `wind.movingWind` | 移动时的风速 | 0~10，默认 0 | 0.0 |

## 弹簧噪声与根部

| 面板 | 官方字段 | 官方说明 | 官方范围 / 默认 | 出厂值 |
|---|---|---|---|---|
| 弹簧噪声 | `springConstraint.springNoise` | 见上，弹簧附加抖动 | — | 0.0 |
| 根部旋转插值 | `rotationalInterpolation` | BoneCloth 中 Transform 的旋转插值：0=跟随父级，0.5=中间，1=跟随子级 | 0~1，默认 0.5 | 0.5 |
| 根部旋转分配 | `rootRotation` | 根 Transform 的旋转插值：0=根不旋转，0.5=中间，1=跟随子级 | 0~1，默认 0.5 | 0.5 |

## 开关

| 面板 | 官方字段 | 官方说明 | 出厂值 |
|---|---|---|---|
| 弹簧开关 | `springConstraint.useSpring` | 是否启用弹簧 | 1 |
| 回正开关 | `angleRestorationConstraint.useAngleRestoration` | 是否启用角度回正 | 1 |
| 角度曲线与 | `angleRestorationConstraint.stiffness.useCurve` | 为 1 时数值被曲线覆盖 | 1 |
| 阻尼曲线与 | `damping.useCurve` | 同上 | 0 |
| 结构曲线与 | `distanceConstraint.stiffness.useCurve` | 同上 | 0 |
| 防穿透 backstop | `motionConstraint.useBackstop` | 是否启用背挡 | 0 |
| 最大位移开关 | `motionConstraint.useMaxDistance` | 是否启用最大位移 | 0 |

---

## 没接进面板的字段（及原因）

| 字段 | 官方作用 | 为什么不接 |
|---|---|---|
| `cullingSettings.*` | 相机/距离剔除，远处不模拟或暂停 | 只影响性能与远处表现，改错会让远处布料“冻住” |
| `updateMode` / `disableMode` | 模拟更新时机 / 组件失活时重置或保留 | 环境相关，默认 AnimatorLinkage 最稳 |
| `reductionSetting.*` | 减面（AABB 距离百分比） | 构建期参数，改了要重建，运行期无效 |
| `customSkinningSetting.*` | 自定义蒙皮 | 构建期 |
| `paintMode` / `paintMaps` / `paintMapUvChannel` | 顶点绘制（固定/移动/忽略） | 构建期，且依赖贴图资源 |
| `connectionMode` / `rootBones` / `sourceRenderers` | BoneCloth 连接方式与根骨骼 | 拓扑结构，改了直接坏 |
| `normalAxis` / `normalAlignmentSetting` | 法线轴与法线对齐方式 | 影响建模期法线，运行期风险高 |
| `inertiaConstraint.anchorInertia` / `depthInertia` / `centrifualAcceleration` / `localMovementSpeedLimit` / `localRotationSpeedLimit` / `teleportMode` / `teleportRotation` | 惯性细节 | 官方给的是 0 的默认值，实际收益小；需要时再加 |
| `selfCollisionConstraint.syncMode` / `syncPartner` | 两件布料互相碰撞 | 需要配对组件，单角色调参用不到 |
| 各约束的 `*Curve` 曲线点 | 按深度改值 | 面板没有曲线编辑器，只有“是否用曲线”的开关 |

## 这套资源里没有的东西

在 `2z58`（5 MB）里搜过组件名：`MagicaSphereCollider` / `MagicaPlaneCollider` /
`MagicaRenderDeformer` / `MagicaMeshSpring` / `MagicaBoneCloth` 出现次数都是 **0**，
`MagicaCapsuleCollider` 只有一处脚本名字符串（不是组件），
所有部件的 `colliderList` / `colliderHashList` 都是空的。

结论：**没有碰撞体、没有风区、没有 DynamicBone**，能干的全在上面的参数字段里。

---

## 自动纠正规则（覆盖所有写入路径）

写参数前会跑 `_sanitize_params()`，改动会以 `fixes` 返回并显示“已自动纠正 N 处”。
2026-12-03 复查后收紧到三条强制 + 一组与面板一致的区间：

| 参数 | 行为 | 原因 |
|---|---|---|
| `springUse` | 强制 1 | 设 0 物理完全不动（实测两次） |
| ~~`angleCurve`~~ | 2026-12-03 起**不再强制** | 曲线已可读可调，`angleCurve=1` 是有效设置 |
| `useAngleRestore` | 仅当 `angleRestore > 0` 时强制 1 | 否则回正数值无效；`angleRestore = 0` 时允许关 |
| `moveLimit` / `particleLimit` | 仅当值仍是出厂默认 1.0 / 4.0 时抬到 5.0 / 12.0 | 默认低于走速会丢动量；其它值原样尊重 |
| `damping` / `springPower` / `springLimit` / `radius` / `blendWeight` / `angleRestore` | 按面板区间钳制（0~1、0.001~0.2、0~1、0~0.2、0~1、0~1） | 与滑轨一致，避免静默改动 |

---

## 曲线（AnimationCurve）

每条带曲线的参数（`damping`/`radius`/`distance`/`angleRestore`/`angleLimit`/`maxDistance`/
`backstopDistance`/`colliderLimit`/`selfThickness`）结构都是：

```
{ value, useCurve, curve: AnimationCurve{ m_Curve[关键帧...] } }
```

- 实际生效值 = `value × curve(t)`，`t` 是沿基线的深度比例（0=根部，1=末端）
- 这套资源里 **9 条曲线全部 2 个关键帧**，抽 60 个组件验证：关键帧数一律是 2
- 因此"末端倍率"（`m_Curve[1].value`）可以直接当普通参数写：改 float、序列化长度不变
- 面板新增 4 个末端倍率参数：`angleCurveTip` / `distCurveTip` / `dampCurveTip` / `radiusCurveTip`
- 面板"资源里的曲线"卡片会画出全部 9 条真实曲线（蓝框 = `useCurve=1` 正在生效）

抽样 60 个组件的开关分布：

| 曲线 | 关键帧 | useCurve=1 的组件数 |
|---|---|---|
| angleRestore | 全部 2 | **59 / 60** |
| angleLimit | 全部 2 | 57 / 60 |
| distance | 全部 2 | 1 / 60 |
| 其余 6 条 | 全部 2 | 0 / 60 |
