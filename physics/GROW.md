# grow.py / grow_verify.py — 段变长 + manifest 段表同步（2026-12-02）

`.r` 是多段 UnityFS 顺序拼接的 YooAsset 2.3 ArchiveFile。段长不存盘，运行时由 manifest
段表推出（`统一 size[i] = off[i+1] - off[i]`，末段 `= bundle.size - off[last]`），所以
"让某段变长"必须同时改 `.r` 的段头 size、manifest bundle 表 size、manifest 段表偏移，
并重算 `.hash`。工具只读游戏目录，产物全部写到 `physics/output/`。

## 文件

| 文件 | 作用 |
|---|---|
| `physics/grow.py` | 实现 + CLI（`--dry` 只演算） |
| `physics/grow_verify.py` | 6 项验证（+ `.hash` 检查），全过才返回 0 |
| `physics/output/grow_verify_seg56.log` / `_seg59.log` | 两次验证的完整输出 |

## API

```python
from grow import grow_segment
res = grow_segment(r_path, manifest_path, hash_path, seg_index, extra_bytes, out_dir)
# -> {"r_path","r_md5","manifest_path","manifest_md5","hash_path","hash_md5",
#     "bundle_index","seg_index","seg_off","seg_size_old","seg_size_new",
#     "changed_offsets","changed_fields", ...}
```

## CLI

```bash
PY=python                                # 装了 UnityPy/lz4 的解释器
$PY physics/grow.py --dry                 # 只演算，不写文件
$PY physics/grow.py                       # 默认 2z58 第 56 段（off=1758914）+64
$PY physics/grow.py --seg 59 --extra 64 --out physics/output/seg59
$PY physics/grow_verify.py                # 主产物
$PY physics/grow_verify.py --grown-r physics/output/seg59/grown_2z58n0ahffxrs7kkp9nqa.r \
    --manifest physics/output/seg59/manifest_grown.bytes \
    --hash physics/output/seg59/manifest_grown.hash --seg 59 --extra 64
```

## 产物（`extra_bytes=64`）

**主产物 = 第 56 段（off=1758914，1_01_cloth_005 布料段）**，即 `off=1758914` 对应的段：

| 产物 | 大小 | md5 |
|---|---|---|
| `physics/output/grown_2z58n0ahffxrs7kkp9nqa.r` | 5,104,236 | `e2752cdbc508da3ed1aa358589819726` |
| `physics/output/manifest_grown.bytes` | 55,589,846 | `2152d20d8441f852c3d01f9a58a4815f` |
| `physics/output/manifest_grown.hash` | 32 | `4f1bb6a8f847f2dc6f843b51e165bcd0`（内容=`2152d20d…815f`） |

**备用产物 = 第 59 段（off=1784595，1_02_cloth_001 布料段）**，放在 `physics/output/seg59/`：

| 产物 | 大小 | md5 |
|---|---|---|
| `physics/output/seg59/grown_2z58n0ahffxrs7kkp9nqa.r` | 5,104,236 | `e5ff8730be7ff47a7e8fceb1695b2e5e` |
| `physics/output/seg59/manifest_grown.bytes` | 55,589,846 | `d03b0f86ee9d47e18a3cf631155bf037` |
| `physics/output/seg59/manifest_grown.hash` | 32 | `ed1515f15d038ed39e226feb3e063ecb`（内容=`d03b0f86…f037`） |

> **"第 59 段"与 `off=1758914` 对不上**：2z58 的 158 段里 `off=1758914` 是**第 56 段**
> （第 59 段是 `off=1784595`）。所有 2z58 变体（`.r.orig` / `before_recutonly` / `recut_test` /
> `grow_test`）里 1758914 都落在 56 号段，manifest 段表 158/158 也一致。两套产物都做了、
> 都过 7/7 验证，装哪套都只改一处段长（+64）。

## 段表 `+24` 变体（`plus24/` 与 `plus24_self/`）

主产物按"只动 size 与段偏移"的要求保留了段表 `+24` 的旧值。这一对变体把 `+24` 也按新布局重算，
用来判定游戏是否校验它。**三套的 `.r` 是同一个文件**（md5 都是 `e2752cdbc508da3ed1aa358589819726`），
差别只在 manifest。

### `+24` 到底是什么（实测，2026-12-02）

对着线上 manifest 全表 402,779 条记录算：

| 假设 | 命中 |
|---|---|
| `+24[row] == 本段 size` | 3,951 / 402,779（0.98%，纯巧合） |
| **`+24[row] == 下一条记录那段的 size** | **402,778 / 402,778（100.00%）** |
| bundle 末条 `+24` == 下一 bundle 首段 size | 9,346 / 9,346 |

即**每条记录的 `+24` 描述的是"下一条记录那段"**（错位一条，跨 bundle 边界也成立）。
所以"被增长段 8175"的 size 记在**前一条记录**（行 402586）的 `+24` 里，而不是它自己那条
（行 402587 的 `+24`=9047 是下一段的 size，本来就对）。据此做了两个口径：

### `plus24/` —— 保持全表既有约定（**建议先测这套**）

只改 1 个 u32：行 402586 `@0x259B1E2` `+24` 8111 → 8175。
改完全表 402,778/402,778 条 `+24` 仍等于下一条的 size，本 bundle 158/158 自洽。

| 产物 | 大小 | md5 |
|---|---|---|
| `physics/output/plus24/grown_2z58n0ahffxrs7kkp9nqa.r` | 5,104,236 | `e2752cdbc508da3ed1aa358589819726` |
| `physics/output/plus24/manifest_grown.bytes` | 55,589,846 | `8f3294f251f19a6c7f9e6bc4d45a23c2` |
| `physics/output/plus24/manifest_grown.hash` | 32 | `37b53b3d3c8c5fa361b32e9cd437c9ba`（内容=`8f3294f2…23c2`） |

与主产物的差异只有这一个字段（`physics/output/plus24/DIFF_vs_main.txt`）：

```
402586  0x0259B1E2  8111 -> 8175
```

### `plus24_self/` —— 按"每条 +24 = 本段 size"的字面公式（实验）

每条记录 `+24` 写成它**自己**那段的 size（末段 = `bundle.size − 末段偏移` = 209658），
本 bundle 158/158；实际改写 155 条（3 条原值恰好相同）。**注意**：这与全表其它
402,621 条记录的既有约定不同，属于换口径，只在"游戏其实按本段 size 校验"时才成立。

| 产物 | 大小 | md5 |
|---|---|---|
| `physics/output/plus24_self/grown_2z58n0ahffxrs7kkp9nqa.r` | 5,104,236 | `e2752cdbc508da3ed1aa358589819726` |
| `physics/output/plus24_self/manifest_grown.bytes` | 55,589,846 | `a614c91e2f5cbacffb53a8a206d221ac` |
| `physics/output/plus24_self/manifest_grown.hash` | 32 | `7b1631d9666b956d0b04e4c5200d1d87`（内容=`a614c91e…21ac`） |

差异清单（155 条）在 `physics/output/plus24_self/DIFF_vs_main.txt`。

### 验证（两套都 9/9 PASS）

```
[7] +24 约定    plus24 : next 口径：本 bundle 158/158 条 +24 == 下一条的 size；全表 402778/402778 条一致
                plus24_self : self 口径：本 bundle 158/158 条 +24 == 本段 size（末段 = 209658）
[8] 与主产物差异 plus24 : 1 条记录、1 个 +24 字段（行 402586）；+24 之外的差异字节 0
                plus24_self : 155 条记录、155 个 +24 字段（行 402531..402688）；+24 之外的差异字节 0
[4] 其余字节不动 plus24 : 改动字节 133 个（主产物 132 + 新增 1），全在允许区，越界 0
                plus24_self : 改动字节 455 个，全在允许区，越界 0
```

完整日志：`physics/output/grow_verify_plus24_next.log`、`..._plus24_self.log`。
其余 6 项（段结构 / 段偏移 / bundle size / 全段可解 / 其它记录 / `.hash`）与主产物一致。

### 安装

备份与回滚步骤与主产物**完全相同**（见下两节），只把 manifest 的来源换掉，`.r` 用同一份即可：

```bash
# 想测 next 口径：
cp "$OUT/plus24/manifest_grown.bytes"      "$GAME/ManifestFiles/0release_default_package_3299062.bytes"
cp "$OUT/plus24/manifest_grown.hash"       "$GAME/ManifestFiles/0release_default_package_3299062.hash"
# 想测 self 口径：换成 plus24_self/ 那两个；.r 仍是 grown_2z58n0ahffxrs7kkp9nqa.r
```

## 验证（两套都是 7/7 PASS）

```
[1] 段结构      段数 158==158；首段 0；末段结束 5104236==文件长；空洞 0 处；段头 size 8111->8175；插入点 1767025 处 64 个 0，其后整体 +64
[2] manifest段偏移 158/158 逐条相等（bundle 下标 1471）
[3] bundle size  bundle[1471].size=5104236 == 文件长
[4] 其余字节不动   改动字节 132 个，全落在允许区（size 8B + 该 bundle 每条记录 +4 的 8B），越界 0
[5] 全部段可解     158/158 可解，失败 0；段内明文与原件逐字节一致 158 段
[6] 其它记录不动   段表 402779 条 / bundle 9346 条不变；+16 计数链连续；其它 bundle 逐字节相同
[H] .hash == md5(新 manifest)
```

独立交叉验证（`manifest_chunks.py verify` 用新 manifest + 新 `.r`）：

```
file        physics/output/grown_2z58n0ahffxrs7kkp9nqa.r
bundle idx  1471  declared size 5104236  real size 5104236
segments    real=158 manifest=158
offsets match: True
```

## 安装（主产物；备用产物把源路径换成 `physics/output/seg59/`）

```bash
GAME=<游戏目录>/AzurPromiliaJP_Data/.res/default_package
OUT=<自己的工作目录>/physics/output
BK=$OUT/install_backup_$(date +%Y%m%d_%H%M%S)
mkdir -p "$BK"

# 0. 先完全退出游戏、断网（失败时 YooAsset 会删 .r 并可能重新下载）

# 1. 备份要覆盖的三个文件（必须，缺一不可）
cp -p "$GAME/BundleFiles/2z58n0ahffxrs7kkp9nqa.r" "$BK/"
cp -p "$GAME/ManifestFiles/0release_default_package_3299062.bytes" "$BK/"
cp -p "$GAME/ManifestFiles/0release_default_package_3299062.hash" "$BK/"
# 备份基线：.r  md5 4807e049c7d4244b811e5375c8ffaf75
#           man md5 147c72c69c7cde66fc727bb2d9925c06
#           .hash 内容 147c72c69c7cde66fc727bb2d9925c06

# 2. 安装（覆盖同名三个文件）
cp "$OUT/grown_2z58n0ahffxrs7kkp9nqa.r" "$GAME/BundleFiles/2z58n0ahffxrs7kkp9nqa.r"
cp "$OUT/manifest_grown.bytes" "$GAME/ManifestFiles/0release_default_package_3299062.bytes"
cp "$OUT/manifest_grown.hash"  "$GAME/ManifestFiles/0release_default_package_3299062.hash"

# 3. 校验安装结果（必须分别等于 e2752… 、2152d2… 、内容 2152d2…）
md5sum "$GAME/BundleFiles/2z58n0ahffxrs7kkp9nqa.r" \
       "$GAME/ManifestFiles/0release_default_package_3299062.bytes" \
       "$GAME/ManifestFiles/0release_default_package_3299062.hash"

# 4. 进含 1_01 角色的场景（主产物动的是 1_01_cloth_005 段；备用产物是 1_02_cloth_001）
```

日志判定（`%LOCALAPPDATA%Low\YostarJP\AzurPromiliaJP\Player.log`）：

- 正常进场景、布料正常 → 段表就是唯一权威，段移位可行。
- `Unable to read header from archive file: .../2z58n0ahffxrs7kkp9nqa.r`
  / 卡读取 / `Find corrupted asset bundle file and delete` → 失败，按下面回滚。

## 回滚

```bash
GAME=<游戏目录>/AzurPromiliaJP_Data/.res/default_package
BK=<上面创建的 install_backup_ 目录>

cp "$BK/2z58n0ahffxrs7kkp9nqa.r" "$GAME/BundleFiles/2z58n0ahffxrs7kkp9nqa.r"
cp "$BK/0release_default_package_3299062.bytes" "$GAME/ManifestFiles/0release_default_package_3299062.bytes"
cp "$BK/0release_default_package_3299062.hash" "$GAME/ManifestFiles/0release_default_package_3299062.hash"

md5sum "$GAME/BundleFiles/2z58n0ahffxrs7kkp9nqa.r"   # 必须是 4807e049c7d4244b811e5375c8ffaf75
```

- 失败通常伴随 `.r` 被删：回滚第一步的 `cp` 就是把它补回来，所以**备份不能省**。
- 若 manifest 被判定损坏，`.bytes` + `.hash` 一起还原即可；游戏里原本装的就是 recut 版，
  还原后立即可进。
- 另有 `physics/output/restore_manifest/` 是更早那份原版三件套，可作为第二重兜底。

## 注意（残留风险）

1. 段表 `+24` 字段实测 = **下一条记录那段的大小**（错位一条，全表 402,778/402,778 条如此）。
   增长后行 402586 的 `+24`（`@0x259B1E2`）仍写 8111，实际第 56 段已是 8175 → 该字段陈旧。
   主产物按任务要求保留原值；要连 `+24` 一起同步就用 `plus24/`（同口径，只改这一条）
   或 `plus24_self/`（字面口径，改 155 条），见上面「段表 +24 变体」。
2. bundle 表 `+12` CRC32 原本就已陈旧（盘上是 recut 版，记录 `1f79b991` vs 实际 `dbbd9a2f`）
   而游戏能进 → 运行时不校验 CRC，本工具也不改它。
3. `grow.py` 会先验证 `.hash == md5(manifest)`、bundle size == 文件实际长度，不满足就报错退出，
   不会生成坏产物。
