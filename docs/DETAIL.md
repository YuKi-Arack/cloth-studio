# 布料调参 · 技术细节

面板 UI 的用法见 `README.md`。这里记的是**实现口径**，改代码前先看这一份。

---

## 1. 数据模型

```
backup/<bundle>.orig          原始基线（永不覆盖，一切计算都以它为准）
patches.json                  值表：{"<bundle>|<off>|<组件全名>": {字段: 值}}
output/<bundle>.patched       等长重渲染产物
output/grow_apply/<char>/     扩容产物 + grow_last.json
output/install_backup_*/      每次安装前的三件套快照
```

- **键**：`bundle|段偏移|组件全名`。组件全名是资产里的名字（`ast_1_05_cloth_016_MagicaCloth(...)_XX`），
  面板上的逻辑名（`cloth_016_XX`）是 `MESH_RE` + 后缀拼出来的。两者不能混用——
  `act_install` 就踩过这个坑（把资产全名当逻辑名传下去，得到“没有匹配到组件”）。
- **出厂值**：`components_of()` 返回的 `params` 会被值表覆盖，所以另给一份 `defaults`，
  面板每行的 `↺` 就还原到这一份。
- **不能以当前包为底**：包已经被改过时若拿它当基准，补丁会被当成出厂值读出来。
  `base()` 只认 `backup/*.orig`，缺失才退化成当前包并打警告。
- **`clothType` 是结构字段，不是手感参数**：进 `PARAMS`（路径 `clothType`，相对内层
  `serializeData` / `clothSerializeData`），但不进任何滑条组，只由组件卡的「物理类型」
  下拉框写。值域只有 `1`（骨链，只有左右摆）和 `10`（骨弹簧 BoneSpring，骨骼带弹簧位移，有上下形变）；
  `_sanitize_params` 会拒绝其它值——写错会让组件不初始化。
  资产包副本的 MonoBehaviour 顶层还有一个同名 `clothType`，**不参与运行时分支**，
  不用写；三份副本的内层都要写（2026-12-09 实测，见 TECH.md §41）。
- **参数按布型置灰**：`PARAM_TYPE_OFF`（`client.js`，`CLOTH_TYPES` 下面）是唯一真源，
  `10` 禁重力/背挡/自碰撞/`colliderMode`（BoneSpring 官方 Limitations），
  `1` 禁 `springPower`/`springLimit`/`springNormal`/`springNoise`（spring 只对 BoneSpring 生效）。
  只影响 UI，不下发、不改包内值；面板判定用**当前下拉框的值**，所以切类型立刻重算。

---

## 2. 两条写盘路径

### 2.1 等长（`act_apply` / `act_budget`）

块表里每块容量 `cs` 固定。改完的内容压一遍得到自然长度 `natural`，
余量 `headroom = cs - natural`：

- `headroom >= 0`：`fit_lz4` 把短的部分补成字面量，精确补齐到 `cs`
- `headroom < 0`：压不进，报差多少字节

### 2.2 扩容（`act_apply_grow`）

1. 找出放不下的块 → 把该块所在**段**拉长
2. `recut` 重切块，让新空间真正落到块上
3. 同步 `.r` 段头、manifest 段表、bundle size、段表 `+24`、CRC32、`.hash`

只把包最后一个段拉长没用：`cs` 在段内块表里，段尾补 0 不会让块变宽。

安装时用 `_merge_manifest` 把产物清单合进游戏里现有那份，只替换本次改的包，
否则会把别的补丁的 size/CRC 冲回出厂。

---

## 3. 缓存（最容易出隐蔽 bug 的地方）

`cloth_api` 里按“原始备份”缓存了 `_SRC` / `_PARTS` / `_BASELINE` / `_ENVS` / `_TIER_CACHE` / `_VALUE`。

`_BASELINE`（每个组件的原始明文）**只由 `env_of()` 填充**，而 `env_of()` 的返回值缓存在 `_ENVS`。
`drop_caches()` 曾经清了 `_BASELINE` 却没清 `_ENVS`：

> 安装之后 `_BASELINE` 空了，`_ENVS` 还在 → 下次计算直接命中旧对象、不再重填基线 →
> 每个组件都因“拿不到基线”被跳过 → 0 个块 → 面板显示「无改动（和现有文件一致）」。

表现就是“装完一次之后，怎么改都显示没改动”。**新增缓存一定要同时进 `drop_caches`。**

---

## 4. 动作表（worker 的 action 注册表）

全表就是 `core/cloth_api.py` 末尾的 `ACTIONS`，按用途分五组：

| 组 | action | 作用 |
|---|---|---|
| 读 | `state` | 角色列表、包状态、是否已打补丁 |
| 读 | `chars` / `components` | 角色配置 / 组件与参数 |
| 读 | `geo` / `curves` / `curvesAll` / `curveDump` | 几何量、响应曲线、曲线导出 |
| 读 | `predict` / `fileValues` / `ledger` | 预测、文件现值、值表账本 |
| 写 | `budget` | 只算余量，不写盘（`_compute(dry=True)`） |
| 写 | `apply` | 等长写入 |
| 写 | `applyFit` | 扩容失败时的牺牲版（改别的组件的值来腾空间） |
| 写 | `applyGrow` | 扩容写入，`install: true` 时直接装 |
| 写 | `installGrown` | 把 `grow_last.json` 里的产物装进游戏 |
| 写 | `prefabSync` | 同步预览副本（**当前无效**，见下） |
| 写 | `install` | 重装值表补丁；检测到已扩容会自动走扩容路径 |
| 还原 | `revert` / `restore` | 还原这个角色 / 还原原始三件套 |
| 档位 | `tiers` | 按这块布的几何量 + 布型现算弱/中/强三档（`tier_model.py`；旧名 `autotier` 已废弃） |
| 基准 | `baseGet` / `baseSet` / `baseReset` | 读取 / 保存 / 还原每组的基准值 |
| 草稿 | `draftSave` / `draftLoad` / `draftWipe` | 面板草稿的存 / 读 / 清 |
| 预览 | `bone` / `boneRefresh` | 骨架数据与重读 |
| 配置 | `configGet` / `configSet` / `configTest` | 本机配置的读 / 写 / 连通性测试 |
| 杂项 | `setLabel` / `rescan` / `rebuildTable` | 部位标签 / 重扫资源包 / 重建值表 |

不走 worker 的还有三个（宿主直接处理）：`clientLog`（前端日志落盘）、`clientError`（前端错误上报）、`diag`（三层日志尾部 + worker 状态）。

---

## 5. 启动器校验（预览副本为什么改不了）

启动器 `app.asar` → `LocalGameStartCheck` → `checkStat()` 只比
`fileStat.size !== parseInt(item.size)`，不哈希；清单来自**服务端**现拉，不是本地 `manifest.json`。

- `BundleFiles/2z58…r`（战斗/大地图）不在清单里 → 可以扩容
- `StreamingAssets/…/3nli0…r`（预览预制体）在清单里 → **长度一个字节都不能变**

`3nli0` 里要写的段 `@3412920` 长 54480 = 头 208 + 块 40963 + 13309，尾部余量 0；
改 1 个浮点后该块需要 +18~83 字节；用 lz4hc-12 重压未改动的块精确回到原大小 → 没有字节可借。
所以等长补丁在该段不可能，预览同步默认关闭。

细节与实测数据见 `physics/CLOTH_TUNE.md` 的「等长补丁的约束」一节。

---

## 6. 前端（`client.js`）几个必须守住的不变量

- **试算范围 = 勾选的组件 ∪ 面板上已改过值的组件**。只按勾选算会出现
  “看着的是 XX、勾的是别的”，后端回「无改动」，看着像改值没反应。
- **改值自动勾选**正在编辑的组件。
- `budget` 请求按**内容签名**去重（相同 payload 不重复发），否则渲染抖动会自激成无限重算。
- 忙碌状态用**计数器**管，不能按 ticket 清：新请求把 ticket 顶掉后，老请求的 `finally`
  会永远清不掉，界面卡在「计算中…」。
- 结果按 ticket 丢弃过期项，但显示只读真实状态（`budgetBusy` / `budget`），不要用“值改过没有”猜。

---

## 6.5 日志与错误捕获（三层，共用一个 trace）

| 层 | 文件 | 记什么 |
|---|---|---|
| 浏览器 `client.js` | `logs/client.log` | 动作流水（`→/← 动作 耗时`）、`window.error`、`unhandledrejection`、渲染崩溃（组件栈）、`fetch` 失败 |
| 宿主 `index.js` | `logs/host.log` | 每个请求 `trace/action/入参摘要/耗时/ok`、worker 启停与退出码与 stderr、宿主未捕获异常、前端上报的错误原文 |
| 后端 `cloth_api.py` | `logs/worker.log` | 每个 action 的 `trace/ms/ok`，抛异常时 `where`（`cloth_api.py:1234 in act_x`）+ 类型 + 最后 12 行栈 |

- 请求体带 `trace`（前端生成 `c-xxx`，宿主缺省补 `srv-xxx`），响应回填 `trace_id`，三份日志可按同一 id 串起来
- 日志都是 JSONL；单文件超 4MB 轮转，留 3 份
- 宿主对 `groups` 之类的大字段只记摘要（键数 + 名字），要完整值看 `worker.log` 里失败时的记录
- 不走 worker 的三个动作：`clientLog`（前端日志落盘）、`clientError`（前端错误上报）、`diag`（返回三层日志尾部 + worker 状态）
- 前端 `ErrorBoundary` 兜住渲染崩溃：红色卡片 + trace + 复制按钮，并明确写"游戏文件没被动过"
- `render_probe.mjs` 支持类组件（错误边界只能用类写），否则自检过不了

---

## 7. 宿主（`index.js`）

- 注册 `/cloth-studio` 路由（`ROUTE` 常量），转发 JSON 行给常驻 Python worker；一次请求一个 JSON 行
- worker 超内存（默认 1200MB）会重启；`dispose` 时整棵进程树结束
- 日志写 `host.log`；`budget` 与 `apply/applyGrow` 会记录 payload 摘要，
  `budget` 还记完整 `groups`，用于确认“前端到底发了什么”
- 客户端槽位：`settings.section`（窄面板）、`shell.overlay`（宽窗口）、
  `sidebar.footer.action`（侧边栏按钮）。后两个注册用 try 包住，老版本缺槽位也不影响加载。

---

## 8. 备份与回滚

- 每次安装前把游戏目录现有的 `.r` + manifest + `.hash` 复制到 `output/install_backup_<时间戳>/`，
  备份后校验 md5，不一致就中止（一个字节都不写）
- 写入过程中失败会立刻回滚三件套（半新半旧会被游戏判损坏并删包）
- 整体还原：面板「还原原始文件」，或手动 `physics/output/restore_orig_*/`

---

## 9. 静默失败的三道闸（2026-12-05）

背景：查「剧情/详情布料改不动」时踩到两个坑——索引里的段偏移过期、以及「命中组件但一个字段
都没写进去」被当成成功（`apply_fields` 只认 `serializeData` 根，遇到 `clothSerializeData`
静默零写入）。两者都不报错，只能靠进游戏肉眼看。现在全部改成硬失败。

### 9.1 索引带指纹，过期就按内容重扫

- 索引每条记录存 `size` + `mtime_ns`；打开时比对，变了就重扫该包（老格式缓存只补指纹、
  不重扫，避免第一次升级把 9000 多个包全扫一遍）
- 扫描按**底稿**（有 `.orig` 用 `.orig`）算偏移，和 `part_of`/`base` 同一口径
- 候选段逐条用头校验；只要有一条对不上，就整包按内容重扫（`_rescan_index`），
  **不做逐条"猜偏移"**——多个段都含同一角色前缀，猜错就会改到别的角色的数据上
- 索引和底稿对不上时会打一条 `[cloth] … 按内容重扫` 到 stderr，并记进 `_RELOC_NOTES`

### 9.1.1 首次建索引：预筛门槛是配置项

全库整包扫描的代价是 UnityCN 解密（状态机式，纯 Python ~1.8 MB/s，实测 1.2 秒/包）。
所以 `indexer/build_index.py --auto` 先用 `struct_features()` 只读包头部结构圈候选：
`nodes`（节点数）和 `node_max`（最大节点字节）任一超过门槛就进候选，14 ms/包。

两个门槛是配置项（`scanNodes` / `scanNodeMax`，出厂 50 / 500000），
面板设置窗口、`local.config.json`、环境变量、命令行 `--nodes/--node-max` 都能改；
生效顺序是 env > 配置文件 > 出厂默认，命令行只在这一次运行里覆盖。

量的口径：已知 110 个含魔法布的包 + 1500 个随机普通包。出厂档命中 94%、要扫 25% 的包；
漏掉的 7 个包不被现有角色引用。收紧到 60/500KB 会漏掉一个装角色组件的包 →
8 个角色「找不到组件」，所以别再往上收。放宽到 20/200KB 是 99%，但要扫 44% 的包。
`--full` 是不看门槛的全量兜底（实测 9665 个包 / 1165 秒 / 10 进程）。

冷跑之外都是热的：结构特征按 `(大小, mtime_ns)` 缓存在 `struct_cache.json`，扫描结果
按同样指纹缓存在 `bundles_index.json`，包没变就只花列目录的时间（全库热跑 0.8 秒预筛、
整条 `--auto` 1.6 秒）。`--no-cache` 可以强制重算预筛。

### 9.2 零写入 = 硬错误

`_render` / `_compute` 里以前有 4 处静默 `continue`，最后仍返回 `ok: True`。现在：

| 情况 | 以前 | 现在 |
|---|---|---|
| 组件名对不上 | 静默跳过 | `ok: False` + 缺哪些字段 |
| 字段路径不存在 | 静默跳过 | `ok: False`，`missing` 列出 `组件:字段` |
| 值本来就一样（幂等重装） | 报告 0 块 | `ok: True` + `noop: True` + `same` |
| 找不到原始字节 / 定位不到 | 静默跳过 | `ok: False` + 计数 |

空跑（dry）同样走这套判定，所以面板上的"预算"就能提前暴露这类问题。

### 9.3 产物回读校验（值真的落地了才行）

`_check_product` 只管结构（段数/偏移/size/可解）。默认走快路（`full=False`）：不解析 55MB 产物清单、只解本次扩过的段（`only_offsets=[]` 表示没扩段，一段都不解），失败才回落到全量解密复查——清单与段表的一致性由安装前对合并清单的 `_pick_bundle` 保证，字节一致性由 `install_grown` 的逐文件 md5 保证。新增 `verify_entries`：出产物后按值表
逐组件、逐字段回读，和请求值比对（浮点容差 1e-4），不一致直接失败并列出
「组件.字段 期望 x 实际 y」；`verified_fields` 回报校验了多少个字段。
偏移要按 `_product_off_map` 合成（原始→现包→产物），否则扩过段就全错位。

安装路径再加一道：装上去的 `.r` 必须和产物**逐字节相同**，否则报"装上去的包与产物不一致"。

### 9.4 回归

- `qa/api_qa.mjs` 全绿（默认角色）；组件数/预览块数/错误路径都对得上（`qa/` 是本机脚本，不进仓库也不进发行包）
- 手工用例：
  - 组件名写错 → `ok: False`（以前静默 0 块）
  - 请求值 = 当前值 → `ok: True, noop: True`
  - 改一个值出产物 → `ok: True, verified_fields: 661`
  - 故意把期望值写成 0.99 → 校验报 `期望 0.99 实际 0.2`
- 游戏里 `2z58` 全程未被写（md5 `fa7d62d1…`）

> 注意：Python worker 是常驻的，改完 `core/*.py` 必须重启 worker 才生效
> （杀掉 worker 进程即可，下次请求会自动拉起）。

---

## 10. 安装耗时：26218 ms → 7003 ms（2026-12-06）

一次 `applyGrow`（点「安装」）原先 26 秒，主要花在**重复劳动**上，不是真实工作量。
用 `[timing]` 探针 + `CLOTH_PROFILE=1` 的 cProfile 逐段量出来的：

| 问题 | 代价 | 修法 |
| --- | --- | --- |
| 装完 `drop_caches()` 把 `_INDEX` 置空，下次任何操作都要全量比对 + 重扫 | **15.3s**（`[cloth] 新扫 21/6893`） | `refresh_index()` 只重算被装的包；`drop_caches_for()` 按包失效 |
| `drop_caches*` 里主动 `clear_manifest_cache()`，一次安装解析 55MB 清单 3 遍 | 2.3s/次 | 缓存本来按 `(路径, 大小, mtime)` 做键，写回后自然 miss，主动清纯属白扔 |
| 装完重扫索引时把刚写的包整包解密 | ~1.6s | `refresh_index_shifted()`：扩段不改段数，按段序号平移旧偏移，**零解密** |
| 产物自检 `_check_product` 逐段解密（158 段） | 2.3s | `full=False` 快路：只解本次扩过的段；`only_offsets=[]` 表示没扩段，**一段都不解**；报错才走全量 |
| 装后 `sync_table_to_file()` 无条件回读 | ~1.1s | 只有真发生牺牲/圆整才回读 |

踩过的坑（都写在这里免得再犯）：

- `_render(collect_plain=True)` 返回的是 **dict，且只含被改过的段**，不是整包明文——
  拿它当「整包明文」去省解密，段数对不上会静默回落到解密路径，白改一轮；
- `only_offsets` 传 `[]`（本次没扩段）时，`if not only_offsets` 为真 → **解全部 158 段**。
  必须区分 `None`（没给范围，保守全解）和 `[]`（没动过，跳过）；
- `phases` 里每个数字是**该段独立耗时**（`_t` 每段前重置），不是累计；
  拿它跟 `真实` 对账时别把它们相加当成总时间。

remaining（真 IO，2026-12-06 最新一次 7003ms）：grow 1.2s（重切块演算）、
crc 0.6~1.0s（写 55MB 清单）、install 2.8s（备份 11MB 包 + 写出清单 + 索引落盘）、
清单冷解析 ~2.8s（每个新进程第一次必付）。

## 11. manifest 定位：两种布局都要看（2026-12-08）

扩容必须先找到「和这份 `.r` 配套的原始 manifest」，靠它读段表。以前只在**更新层**
找：

```
AzurPromiliaJP_Data\.res\default_package\ManifestFiles\0release_default_package_<版本>.bytes
```

但**首装机器**上这份清单根本不在那儿，YooAsset 把它直接放在内置层的包目录里，
没有 `ManifestFiles` 子目录：

```
AzurPromiliaJP_Data\StreamingAssets\.res\default_package\0release_default_package_<版本>.bytes
```

于是从没热更过的机器：包在 StreamingAssets 里（初始化照常能跑），清单却谁都看不见，
`_manifest_pairs()` 返回空 → 扩容每次都失败 → 只能退回「牺牲非胸部组件」。

修法（`core/cloth_api.py`）：

| 位置 | 改了什么 |
| --- | --- |
| `_manifest_dirs()` | 新增函数，候选目录统一从这里出：更新层 `ManifestFiles`、更新层包目录、内置层 `ManifestFiles`、内置层包目录、`orig_manifests`、`baseline_*`、`restore_manifest`（去重） |
| `_pristine_manifest()` | 按上面次序排候选（游戏当前那份仍排第一）；报错改为列出「每个候选目录的状态」（目录不存在 / 没有 .bytes+.hash / 几份可用），用户反馈没日志时也能定位 |
| `_current_manifest_rec()` | 新增；`install_grown` 判断「产物是不是按旧清单算的」、以及 `_merge_manifest` 找合并基准，都改用它（优先安装目标目录，其次游戏目录，最后内置层） |
| `install_grown` | 首装机器更新层里**一份清单都没有**时，允许在 `ManifestFiles` 里新建清单/.hash（目标目录已有别的清单时仍然拒绝，免得旁边多塞一份不同版本号） |

验证：把 `.res` 指向空目录、游戏目录指向空壳（模拟首装机），`_pristine_manifest`
能靠内置层那份清单定位成功（bundle_index 正确、段数对得上）；`install_grown`
在假游戏目录里成功写出 `BundleFiles/<包>.r` + `ManifestFiles/<清单>.bytes/.hash`。
正常机器（更新层有清单）行为不变，仍优先用 3386147 那份。

