# 国服（CN）适配说明

> **本插件只针对日服（JP）开发和测试，作者不提供任何形式的国服支持。**
> 这份文档不是「国服使用指南」，而是给「想自己动手把插件改造成国服版」的人（或让 DSH 来改）用的：
> 把两边**实测差异**、**要改哪几处**、**按什么顺序验证**列全。差异是只读核对过的，不是推测。

---

## 0. 先看风险

- 作者**从未对国服做过任何测试**，下面的差异只能保证「结构上对得上」，不保证任何功能可用。
- 未改造就直接改国服包体：**轻则客户端判损坏、重下几十 GB，重则触发反作弊/封号**，后果自负。
- 游戏每次更新都会覆盖包体，补丁要重打；manifest 版本号也会换。
- 本文的盘符、路径只是例子，照抄会填错。
- **任何密钥都不要发到仓库、issue、聊天里**，也不要拿别人的 key 试。

---

## 1. 实测差异（2026-12-08，只读核对国服 1.0.1.1 客户端）

| 项 | 日服（JP） | 国服（CN） |
| --- | --- | --- |
| 数据目录 | `AzurPromiliaJP_Data` | `AzurPromilia_Data` |
| 游戏进程 | `AzurPromiliaJP.exe` | `AzurPromilia.exe` |
| 清单文件名 | `0release_default_package_<版本>.bytes` | `00_default_package_<版本>.bytes`（前缀不同） |
| 清单所在位置 | 更新层 `.res\default_package\ManifestFiles\`；内置层 `StreamingAssets\.res\default_package\`（直接放包目录） | **同样两处**，命名规则见上一行 |
| 更新层目录项 | `BundleFiles`、`ManifestFiles`、`TempFiles`、`UnpackManifestFiles` | **完全相同** |
| 内置层目录项 | `BuildinCatalog.bytes` + `BuildinCatalog.json` | **完全相同** |
| `.r` 结构 | 分段 UnityFS，块表 + LZ4HC | 相同（抽样一个包：41 段、块表首块 `us=131072 cs=12798 fl=259`） |
| 清单表结构 | 包表 48B/条、段表 56B/条，自动定位 | 相同（`locate` 通过：包表 `0x3471fa1`×9362、段表 `0x100b355`×402841、不变量 1.0000、`verified=1`） |
| 加密 | UnityCN，密钥在 `local.config.json` 的 `unityCnKey` | 同一套结构；用日服密钥能解开国服样包的第一块（解压成功、含 `Assets/`、可打印率 0.94）——**只证明格式一致，不代表建议这么做，也不代表整个包体都能解** |

结论：**国服不是另一种引擎，差异集中在「路径名、进程名、清单文件名」这三类字符串上**，核心解包/重切/清单逻辑可以复用。

---

## 2. 要改的代码（插件自身路径，共 5 处）

| # | 位置 | 现在 | 国服要改成 |
| --- | --- | --- | --- |
| 1 | `core/dsh_config.py:188`（`data_res()`） | `gameDir/AzurPromiliaJP_Data/.res` | `AzurPromilia_Data` |
| 2 | `core/dsh_config.py:192`（`stream_res()`） | `gameDir/AzurPromiliaJP_Data/StreamingAssets/.res` | 同上 |
| 3 | `core/cloth_api.py:82`（`_apply_config` 里的 `F.GAME_DIR`） | `gameDir/AzurPromiliaJP_Data` | 同上 |
| 4 | `core/cloth_api.py:310`（`_game_pkg_dir()`） | 同上 + `/.res/default_package` | 同上 |
| 5 | `core/cloth_api.py:6868`（`_GAME_PROC`） | `AzurPromiliaJP.exe` | `AzurPromilia.exe` |

再加一条**正则**（不改的话清单永远找不到，报「候选目录都是空的」或「一个 manifest 都没找到」）：

| # | 位置 | 现在 | 国服要改成 |
| --- | --- | --- | --- |
| 6 | `physics/manifest_layout.py:754`（`_MANIFEST_RE`） | `^0release_default_package_(\d+)\.bytes$` | 能匹配 `00_default_package_<版本>.bytes` 的版本，**注意 `group(1)` 被当成版本号用**（排序靠它），`00_` 前缀本身不是版本号，别把前缀塞进分组 |

`_buildin_manifests()`（`core/cloth_api.py:4498`）用的是宽松匹配（文件名含 `default_package`），国服能命中，不用改。

**建议的改法**：把「数据目录名 / 进程名 / 清单前缀」提成 `local.config.json` 的字段，不要再散在 5 个地方——否则下次国服改目录名又得重新找一遍。

---

## 3. 命令行工具另有硬编码（用 CLI 才需要改）

| 位置 | 问题 |
| --- | --- |
| `physics/apply_all.py:275` | 新清单名写死 `0release_default_package_%d.bytes` |
| `physics/grow_verify.py:53` | 默认清单路径写死 `0release_default_package_3299062.bytes` |

面板路径（插件 worker）不经过这两处：它用的是「找到的那份清单」的文件名，不自己拼。

---

## 4. 验证顺序（务必按这个来，前 4 步都不写游戏目录）

1. **只读验清单**（不启动插件）：
   ```bash
   python physics/manifest_layout.py info "<国服清单>.bytes"
   ```
   期望：`verified` 为真、`seg_invariant` 约 `1.0000`。失败说明清单/正则还没对上，后面不用试。
2. **填配置**：`gameDir` 填国服游戏根目录（`*_Data` 的**父目录**，例如 `G:\AzurPromilia\AzurPromilia_Game`）；
   `cacheDir` **单独给一个新目录**，别和日服共用（索引指纹会串）；`unityCnKey` 填自己的。
3. **初始化**（只读）：面板「开始初始化」→ 生成索引。这一步只读包体，不写游戏。
4. **预览/试算**：能读出组件和参数，说明解包链路对了。
5. **演习安装**：走 `install_grown` 的 `dest_root` 参数装到一个假游戏目录，核对三个文件成套（`.r` + 清单 + `.hash`，且 `.hash == md5(清单)`、清单里包 size 与 `.r` 一致）。
6. **最后才真装**：先完全退出游戏，备份 `.r` / 清单 / `.hash` 三个文件；装完核对，出问题按备份还原。

---

## 5. 已知会踩的坑

- **清单正则不改 → 全盘失败**：`scan_manifests()` 只认 `0release_`，国服清单被当成「不是清单」直接跳过。
- **自动查找不认国服是「首选」**：`configDetect` 能扫到国服目录（判据是 `*_Data` 下有 `.res/default_package`），但只有路径里带 `jp` 的才会被标成日服、自动填入。
- **两个目录别共用缓存**：日服/国服切换时 `cacheDir` 不分开，索引和备份记录会互相污染。
- **`UnpackManifestFiles` / `TempFiles` 目前代码完全不碰**：日服/国服都有这两个目录，改造后如果装完客户端仍报文件损坏，先看里面是不是还有一份需要同步的清单。
- **`_GAME_PROC` 不改 → 防呆失效**：`_GAME_PROC` 只管「游戏在跑就拒绝写盘」，不改的话国服运行时依然会放行，容易写出半新半旧的包。

---

## 6. 免责

以上是公开可见的结构事实 + 需要改的代码位置，**不构成对国服的任何支持承诺**。
改坏了、被封了、更新后失效了，都请自行处理；作者不回答国服相关的问题。
