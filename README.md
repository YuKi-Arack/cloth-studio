# cloth-studio

MagicaCloth2 布料参数工作台（DeepSeek Harness 插件）。左边是**2D 点阵**物理预览，右边是参数面板；改完可以试算、智能适配（扩容）并写回游戏的资源包。

> ## ⚠️ 只支持日服（JP），国服（CN）未做任何测试
>
> - **作者没对国服做过任何形式的测试**：所有实测、调参、预览、安装验证都基于日服客户端。
> - **在没改造插件的情况下直接改国服包体，会出现难以预料的情况**：轻则包体判损坏、客户端重下几十 GB，重则触发反作弊/封号。后果由操作者自己承担，作者不负责。
> - **作者情况特殊，不提供任何形式的国服支持**：不解答、不指导、不接受国服相关 issue/私信。
> - 但插件是开源的，**附带的手册足够让 DSH 自己把插件改造成国服版**：国服与日服的差异、要改哪几处、按什么顺序验证，都写在 [`docs/CN-PORTING.md`](docs/CN-PORTING.md) 里（差异是只读核对过的，不是猜的）。

> ## ⛔ 版本警告：`0.1.62` / `0.1.63` 有严重 BUG，**不推荐下载**
>
> - **故障**：智能安装会把**内置归档 `3nli0ssvzg5g6wngxndaxw.r`** 一起写长（实测 +2208 字节），
>   并把主清单的段偏移改到与内置名录不再一致。
> - **游戏里的表现**：`Unable to read header from archive file …3nli….r` →
>   `Failed to load buildin asset bundle file` → 剧情 Timeline 加载失败 → **剧情被跳过、过场黑屏**。
>   游戏只读 `StreamingAssets` 里那份副本，插件改的却是更新层副本，所以修不回来，只能整体回退包体。
> - **为什么**：`0.1.62` 起，同一批布料组件在 `3nli`（PV/过场预制体）里也有同名副本，
>   组件枚举把它们一起收了进来；写盘时对内置归档扩容 → 包体被写坏。
> - **0.1.64 已修**：内置归档**整只过滤**（不读、不写、不重切、不进值表；判据取自
>   `StreamingAssets` 的 `BuildinCatalog.json`／同名副本／启动器清单，**不写死包名**，
>   游戏更新后包名变了判定自动跟着变），
>   其余安装行为与 `0.1.62` 保持一致。**请用 `0.1.64` 或更新版本。**
>
> **只想装插件？** 不用 clone，去 [Releases](../../releases) 下 `cloth-studio-X.Y.Z.tgz`，在 DSH 的插件管理里装即可；源码安装看下面这份文档。

## 第一次用？先看 [`docs/INSTALL.md`](docs/INSTALL.md)

四步，缺一步会有明确报错：

1. `pip install -r requirements.txt`
2. 把插件注册进 DSH（profile 的 `package.json` 里 `link:` 一下）
3. `cp local.config.example.json local.config.json`，填 `gameDir` 和 `unityCnKey`
4. 打开 `/cloth-studio` —— **首次初始化在面板里自己做**：会自动扫包体生成索引
   （参数栏显示「开始初始化」和进度，冷跑约 7 分钟，之后热跑 1 秒）

想在命令行跑也行：`python indexer/setup_index.py`（详见 `docs/INSTALL.md` 第 4 节）。


## 目录

```
cloth-studio/            插件本体（宿主 index.js + 客户端 client.js + Python 后端 core/）
physics/                 后端复用的资源包处理模块（段变长、manifest 表定位、CRC 同步）
fade/                    包体解密 / 段重切的底层实现
indexer/                 索引生成：setup_index（角色/预制体表）、build_index（扫包）、
                         scan_shard / enum_shard（分片子进程）
docs/                    INSTALL.md（安装与首次使用）、DETAIL.md（实现口径）、
                         PARAMS.md（参数全表）、RELEASE.md（发版与安装）、
                         CN-PORTING.md（国服差异与改造清单，非支持承诺）
```

`core/dsh_config.py` 顶部的 `PHYSICS_DIR` 决定 `physics/`、`fade/` 从哪加载（默认取同级目录，换位置用环境变量 `CLOTH_PHYSICS_DIR` 覆盖），所以这几个目录要保持同级。

## 环境要求

- Windows（游戏与包体工具链都在 Windows 上）
- Python 3.12+，第三方库四个：

  | 库 | 用来干什么 |
  | --- | --- |
  | `UnityPy` | 解 `.r` 包体、读 SerializedFile（组件参数、骨架、粒子） |
  | `lz4` | 块压缩与重压（等长补丁、扩容后重切块）。**必须装**：缺了 worker 一起来就退出，面板表现是"卡在预热中，然后初始化窗口自己消失" |
  | `numpy` | 网格与点阵计算、扩容验算 |
  | `Pillow`（代码里是 `PIL`） | 预览贴图的缩放 |

  ```
  pip install -r requirements.txt     # 等价于 UnityPy lz4 numpy Pillow
  ```

  UnityPy 1.25.4、lz4 4.4.5、numpy 2.3.5、Pillow 12.3.0 可用。插件会自动在
  `CLOTH_PYTHON` → 配置里的 `python` → DSH 自带运行时 → PATH 里挑一个**能 `import lz4`** 的解释器，
  都不行才报错，所以大多数情况不用手动指定。
- Node.js 18+（插件宿主；DSH 自带，不用另装）
- DeepSeek Harness（本插件通过它的 Cordis 插件机制加载）

## 配置

复制 `cloth-studio/local.config.example.json` 为 `cloth-studio/local.config.json`，填自己的路径。**优先级：环境变量 > `local.config.json` > 内置默认**（路径类字段默认留空，由首次启动向导或设置窗口填）。

| 字段 | 环境变量 | 含义 |
| --- | --- | --- |
| `gameDir` | `CLOTH_GAME_DIR` | 游戏安装目录 |
| `launcherDir` | `CLOTH_LAUNCHER_DIR` | 启动器目录（读 `app.asar` 里的校验清单） |
| `cacheDir` | `CLOTH_CACHE_DIR` | **缓存目录（会很大，务必指到空间够的盘）**：组件缓存、预览临时件、解包产物都落这里 |
| `unityCnKey` | `CLOTH_UNITYCN_KEY` | **UnityCN 密钥**（32 位十六进制，解 `.r` 里的 UnityFS 段）；没填就解不开包体，扫描会失败 |
| `python` | `CLOTH_PYTHON` | 指定解释器，留空用宿主默认 |
| `pythonPath` | `CLOTH_PYTHONPATH` | 额外依赖目录（`sys.path` 追加），留空不追加 |
| `scanNodes` | `CLOTH_SCAN_NODES` | 包预筛：节点数门槛，出厂 50（调低圈得更全、首跑更慢） |
| `scanNodeMax` | `CLOTH_SCAN_NODE_MAX` | 包预筛：最大节点字节门槛，出厂 500000（和上一个「或」） |
| `scanWorkers` | `CLOTH_SCAN_WORKERS` | 扫包时开几个进程，出厂 0 = 按核数和可用内存现场算（别写死） |
| `indexFill` | `CLOTH_INDEX_FILL` | 包索引补全方式：`slow`（默认，每次启动最多扫 15 秒慢慢补）/ `full`（一次跑完，首次可能几十分钟，之后启动不用再补） |

> ⚠️ **缓存目录别用默认值，会吃掉很多空间。**
> 组件缓存、预览时解出来的骨架/网格、扩容产物、临时解包文件都落在 `cacheDir`，
> 单个角色几 MB 起，改过几个包之后累计可以到**几个 GB**；
> 装机版默认落在 `%LOCALAPPDATA%\cloth-studio\cache`（也就是 C 盘用户目录）。
> 建议第一次用就在向导里把 `cacheDir` 指到空间充足的盘（和游戏同盘最好，还能少一次跨盘拷贝），
> 空间紧张时直接清空这个目录就行——里面的东西都能重新生成，不影响已装好的补丁。

两个预筛门槛决定「首跑要扫多少包」，实测数据见 `docs/INSTALL.md` 第 4 节；面板的设置窗口里也能改（高级页签）。


## 能做什么

**预览（左）**

- 2D 点阵：真实弹簧模拟，支持缩放/拖拽/特写，可对比"原版 / 修改"
- 6 档运动预设：静止 / 待机 / 甩一下 / 转身 / 走 / 跳；可叠骨骼显示看骨架怎么被带动

**参数（右）**

- 读游戏里的 MagicaCloth2 组件参数，按布料/头发分组展示，每个参数带实测口径说明
- 档位：按这块布的几何量 + 布型现算弱/中/强三档，可"套用这档"
- 参数曲线：给弹簧类参数画响应曲线、拖末端
- 试算：算得下就直接写，算不下给块余量明细
- 智能适配并安装：先尝试**扩容**（拉长放不下的段再重切块，不牺牲任何组件）；扩不出来才退回"牺牲非胸部组件换空间"
- 批量安装：一批角色逐个智能适配并写回，串行、失败不打断、后端连续失败会熔断
- 参数 JSON 导入导出（可按角色 ID 指定），草稿保存/丢弃，保存基准
- 还原：还原该组 / 还原这个角色 / 还原原始文件
- 装完自动清理旧的安装快照（只保留最近 20 份，且只在缓存目录内操作）
- 三层日志（浏览器/宿主/后端共用一条 trace）+ 面板里的诊断按钮

## 文档

- `docs/DETAIL.md` — 实现口径
- `docs/PARAMS.md` — 参数全表：每个字段对应哪个 MagicaCloth2 属性、范围、出厂值、实测值
- `physics/GROW.md` — 扩容（把段拉长再重切块）的原理与上限
- `physics/CLOTH_TUNE.md` — 调参速查与已验证的手感预设
- `docs/RELEASE.md` — 发版（怎么打 `.tgz`）与使用方怎么安装

## 注意

- 写包前请完全退出游戏；工具自身也会检测游戏是否在运行并拒绝执行。
- 绝大多数包被压到零余量，普通"试算"多数会失败并给出差额，这属于预期；用智能适配（扩容）才走得通。
- 所有临时产物都在 `physics/output/` 下，可随时删除重建。
- Python worker 是常驻的：改完 `core/*.py` 要重启 worker 才生效（杀掉进程即可，下次请求自动拉起）；改 `index.js`（宿主）要重载插件。

## 游戏更新后怎么办

**重跑一次初始化**，不要手工去修索引。

游戏热更会换清单版本号、删掉一批旧包、加一批新包。插件里所有"这个组件在哪个包、第几段"
的映射都是按旧包扫出来的，热更之后必须重扫：

1. 面板状态栏出现黄字「游戏更新过了」——点右边的 **「重新初始化」**（也可以到「设置 → 初始化」点）。
2. 这是**增量**重扫：只重扫指纹（大小/修改时间）变了的包，通常一两分钟，不是那个 25 分钟的「完整扫描」。
3. 扫完再打开角色调参。

插件自己也会收拾大部分烂摊子：清单里已删掉的包会从包索引、角色目标、预制体索引、备份记录里清掉；
`orig_manifests` 里过期的清单会挪进 `_stale`；装补丁时如果发现产物是按旧版本清单算的，会直接拒绝并
提示重扫。但这些只是兜底——**大版本更新之后，重跑初始化才是可靠的做法**。
