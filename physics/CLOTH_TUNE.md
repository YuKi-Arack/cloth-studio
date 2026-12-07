# 布料物理调节 (MagicaCloth2)

## 关键发现：PV 预制体里的组件是死的

第一次实验改的是 `Assets/Program/Avatar/PV/Prefab/pre_1_07_101010.prefab` 里 17 个内联组件，
游戏里**毫无变化**。原因：这些组件 `m_Enabled = 0`（禁用），只是模板。

运行时真正生效的是
`Assets/Program/Avatar/MagicaCloth2/Component/ast_<角色>_<服装>_MagicaCloth(...)_<部位>.asset`
（`m_Enabled = 1`，参数在 `clothSerializeData`）。
对应关系靠**名称**：prefab 里的 GameObject 名 = 资产名去掉 `ast_<角色>_` 前缀。

这些 .asset 全在 `2z58n0ahffxrs7kkp9nqa.r`（5,104,172 B，158 个子包，171 个组件）。

## 胸部为什么没有物理

`_XX`（胸部）组件和别的部位参数完全不同：

| 参数 | 头发 / 尾巴 | 胸部 XX |
|---|---|---|
| 类型 | BoneCloth | **MeshSpring** |
| `blendWeight` | 0.17–0.2 | 0.2 |
| `damping` | 0.05–0.1 | **0.3** |
| `gravity` | 5–7 | **0** |
| `angleRestoration.stiffness` | — | 0.4 + 曲线 |

模拟结果只应用 20%，阻尼是别处的 3–6 倍，没有重力，再加一条强回正曲线。
物理一直在跑，只是被压到看不见。

## 两次实验

| # | 目标 | 改动 | 结果 |
|---|---|---|---|
| 1 | PV prefab 17 个组件 | pose 0.5 / blend 1.0 / velAtt 0.5 / spring 0.08 | **无效**（组件禁用） |
| 2 | `ast_1_07_*_XX` 4 个资产 | blend 1.0 / damp 0.05 / stiff 0.05（关曲线） | 有效，但幅度偏小 |
| 3 | 同上 + 结构约束 | 再加 damp 0 / grav 3 / dist 0.05 / tether 0.5 / stiff 0 | 已安装 |

第 2 次只解开了"应用权重"，真正压住幅度的是结构约束：
`distanceConstraint.stiffness` 0.242（形状刚性）、`tetherConstraint.distanceCompression` 0.099
（允许向根部压缩的量）。第 3 次把这两个也放开，并加上重力 3（9.8 压不进去）。

## 等长补丁的约束

包里的数据块原本**都恰好压到块表上限**（游戏用 LZ4 HC level 12，和
`lz4.block.compress(high_compression, compression=12)` 逐字节一致）。任何改动都会破坏块内长匹配，
压回去必然变大——必须先找到一组"压得回来"的值。

工具在写文件前逐块试压，塞不进去就报差值退出，不会写半成品。
第二次实验选的值恰好是 `0 / -2 / -3 / -7`，四个块都压得进。

## 工具

```
python cloth_tune.py list  --bundle asset --char 1_07
python cloth_tune.py patch --bundle asset --char 1_07 --target XX \
    --set blendWeight=1.0 --set damping.value=0.05 \
    --set angleRestorationConstraint.stiffness.value=0.05 \
    --set angleRestorationConstraint.stiffness.useCurve=0
python cloth_tune.py revert --bundle asset
```

`--bundle asset` 改运行时配置，`--bundle prefab` 改 PV 模板（基本没用）。
只写 `output/*.patched`，`revert` 才动游戏目录。

## 备份 / 原版 MD5

| 文件 | 原版 MD5 |
|---|---|
| `backup/2z58n0ahffxrs7kkp9nqa.r.orig` | `3e58c9313ce24ff354c518ff4f481c88` |
| `backup/poue8dc9jnpldxlstaq.r.orig` | `c7a20ced0fdee2a93621f8ad2efe7d19` |

## 注意

- 这两个都是角色展示 / 通用 Avatar 资源，战斗里如果走别的 prefab 可能不含这些组件。
- 客户端更新会覆盖这两个包。
- 纯本地修改，违反 EULA 条款的风险自负。

## 变长方案：试过，走不通（2026-12-02）

目标：摆脱「补丁必须等长」的约束，好让胸强、耳尾温和的混合配置生效。

做法：解出块表 → 重压并改写每块 `cs` → 重压块表得到新 `cbis` → 改段头 `size` → 后续段整体顺延。
两份产物都通过自校验（158 段全可解析、154 段字节不变、参数回读正确）：

| 产物 | 总大小 | 结果 |
|---|---|---|
| `output/*.grown`（原样变长） | −17 B | 进度条走完卡在读取 |
| `output/*.grown` + 尾部补零 | 与原文件完全一致 | 同样卡在读取 |

两次都卡，而等长补丁任意改内容一直正常，可排除 CRC/哈希校验：**`.r` 内部各段是按固定偏移访问的**，
不依赖顺序扫描；只要长度变化，后续段全部错位。

结论：变长要连清单里的偏移表一起改（55 MB、加密、包名无明文）。投入产出不划算，放弃。
补丁一律等长。

附带结论：等长模式下「胸强 + 其余温和」的混合配置需要 +29 字节，压不进去；
可行的组合是五部位统一取值，靠整体强度调节。

## 容器预算（点数）

`cloth_api.py` 的 `budget` 动作把「能不能压进去」变成可读的数字：

| 字段 | 含义 |
|---|---|
| `capacity` | 受影响块的压缩后容量之和（块表里的 `cs`） |
| `used` | 改动后按 level 12 压出来的自然长度之和 |
| `spare` | `min(cs − natural)`，最紧那块还剩多少 |
| `blocks[]` | 每块的 `cs / used / headroom` |

1 点 = 1 字节。`spare ≥ 0` 就能塞回去（短的补字面量），`spare < 0` 就是差这么多。

实测同一角色 1_07、同一组目标部位：

- 五部位统一中等（blend 0.75）：容量 37863 / 占用 37742 / **+5 点**
- 同样参数把 blend 提到 0.8：占用 37918 / **−37 点**
- 只把胸 blend 提到 0.9：占用 37877 / **−5 点**

也就是说这个角色的余量只有个位数到几十字节，参数动一点点就翻负。

## 插件端到端验证（2026-12-02）

用 GUI 插件（`cloth-gui/`，走 `cloth_api.py` 常驻进程）对 `1_07` 单独下胸部配置，
全程不碰命令行工具，验证接口链路可靠。

值取自第 3 次实验：`blendWeight 1.0 / damping 0 / gravity 3 / distance 0.05 /
tether 0.5 / angleRestoration.stiffness 0`，只作用在 4 个 `_XX` 组件上。

| 步骤 | 耗时 | 结果 |
|---|---|---|
| 读组件 | 0.14 s | 27 个 |
| 试算 | 0.02 s | 4 个命中，余量 `+0 / +4 / +6 / +10` |
| 应用并安装 | 0.23 s | MD5 `bfd6bd19000523648048eb98898aa079` |
| 查状态 | 0.10 s | isPatched=true |

安装后直接解析游戏目录里的文件：

- 大小 5,104,172 字节，与原版一致
- 158 个段全部解析通过，0 失败
- 4 个 `_XX` 组件读回：`blend 1.00 / damp 0.00 / grav 3.0 / dist 0.050 / tether 0.50 / angle 0.00`
- 与备份逐组件对比：**只有 4 个 `_XX` 变了，其余 23 个（含 4 组头发、其它部位）完全一致**

还原：面板「还原原版」，或 `python cloth_tune.py revert`。

## 全量扫描：其实只有 8 个角色（2026-12-02）

扫了 `default_package` 全部 402 个 UnityFS 包（2.3 GB，10 进程，212 秒），
**只有 `2z58n0ahffxrs7kkp9nqa.r` 含 MagicaCloth2 组件**，8 个角色 171 个组件。

`raw_base_package`（`CPMV`）、`raw_streaming_package`（`AKPK`）是自定义容器，
里面没有 UnityFS，不是布料所在。

接口已改成多包索引（`bundles_index.json`），启动时增量扫描新出现的 `.r`，
游戏后续下载新角色会自动出现在插件里。工具：`python scan_bundles.py --jobs 10`。

余量实测（全组件走阶梯档）：1_01 7/7、1_02 7/7、1_03 7/7、1_04 5/7、1_15 3/7。
只有 1_15 真紧（弱档要到 L3 才有空间），其余都能到强档。
注意：混着各自原值随手微调最容易超，统一圆整档位反而压得最狠。
