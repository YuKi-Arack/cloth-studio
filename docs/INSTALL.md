# 安装与首次使用

这个插件不是「解压就能跑」：它要读游戏包体，第一次得先把包索引扫出来。
按下面的顺序做一遍，后面就都能用了。

## 0. 需要自备的东西

| 东西 | 说明 |
| --- | --- |
| **游戏本体**（日服） | 需要 `.Data/StreamingAssets/.res/default_package` 与 `.Data/.res/default_package/BundleFiles` 两个目录 |
| **UnityCN 段密钥** | 32 位十六进制（16 字节），`unityCnKey` 填这个。包体里的 UnityFS 段是 UnityCN 加密的，没有它一段都解不开。**需要自备，不在安装包里** |
| Python | 3.12+（实测 3.12 + UnityPy 1.25.4 / lz4 4.4.5 / numpy 2.3.5 / Pillow 12.3.0） |
| DeepSeek Harness | 插件跑在它的 Web 服务里 |

## 1. 装依赖

```bash
pip install -r requirements.txt     # 等价于 UnityPy lz4 numpy Pillow
```

换机器时最省事的自检（不装插件也能跑）：

```bash
cd cloth-studio
python core/cloth_api.py --serve <<< '{"action":"state"}'   # 返回 {"ok":true,...} 就说明依赖和配置都通了
python indexer/setup_index.py --limit 3                        # 先小跑一遍确认包体能解开
```

## 2. 把插件注册进 DSH

在 `~/.dsh/profiles/<profile>/package.json` 里加依赖，并把包名加进 plugins 列表：

```json
{
  "dependencies": {
    "@local/cloth-studio-dev": "link:D:/path/to/cloth-studio"
  },
  "plugins": [ "@local/cloth-studio-dev" ]
}
```

开发用 `link:` 时包名是 `@local/cloth-studio-dev`；装了发行包（`.tgz`）的话名字是
`cloth-studio`，由 DSH 的插件管理写进 profile，不用手改。

**两种安装方式的面板地址不一样**：

| 安装方式 | 插件名 | 面板地址 | 标题 |
| --- | --- | --- | --- |
| 发行包 `.tgz`（插件管理里装） | `cloth-studio` | `/cloth-studio` | 布料工作台 |
| 源码 `link:`（本仓库） | `@local/cloth-studio-dev` | `/cloth-studio-dev` | 布料工作台（测试） |

两个可以同时装，互不干扰（路由和数据目录都分开）。

然后重载 profile（或重启 DSH）。插件启用时会在后台拉起常驻 python worker（走 stdin/stdout，
不占端口）；禁用它时 worker 会被收掉。

## 3. 填配置

复制模板，填真实值：

```bash
cp local.config.example.json local.config.json
```

```json
{
  "gameDir": "D:\\Games\\AzurPromiliaJP",
  "launcherDir": "D:\\Games\\AzurPromiliaJP_Launcher",
  "cacheDir": "D:\\cloth-cache",
  "unityCnKey": "<32 位十六进制>",
  "python": "C:\\...\\python.exe",
  "pythonPath": []
}
```

- **`cacheDir` 一定要改**：默认在 C 盘用户目录，插件跑起来后组件缓存 + 预览临时件 +
  扩容产物会累计到几个 GB（改过的包越多越大）。指到空间够的盘，随时可以整个删掉重来。
- 环境变量优先级更高：`CLOTH_GAME_DIR` / `CLOTH_LAUNCHER_DIR` / `CLOTH_CACHE_DIR` / `CLOTH_KEY` /
  `CLOTH_UNITYCN_KEY` / `CLOTH_PYTHON`
- `local.config.json` 已经在 `.gitignore` 里，**不要提交**
- 运行期数据（索引/标签/补丁表/备份）放在数据目录：开发目录里是 `physics/`，
  装了发行包则是 `%LOCALAPPDATA%\cloth-studio\data`；要换位置用环境变量
  `CLOTH_DATA_DIR`（代码目录用 `CLOTH_PHYSICS_DIR`）。新机器不用配置，跑完第 4 步就有数据。
- 插件定位：宿主按 `index.js` 自己所在目录找 `core/cloth_api.py`，clone 到哪个盘都行；
  也可以用 `CLOTH_HOME` 显式指定。
- 不想填 `python` 也可以：用 `CLOTH_PYTHON` 环境变量，或者让 PATH 里的 `python` 可执行。

> ⚠️ **手改 `local.config.json` 之后要重启 worker**。游戏目录、包目录是在 worker 启动时
> 一次性算好的，改完文件不重启，面板还会按旧路径报「没找到包体」。做法：禁用再启用插件，
> 或杀掉那个 python 进程（下次请求自动拉起）。在面板的设置窗口里改则不用操心，宿主会自己重启。

## 4. 首次初始化（面板里的向导，两步）

角色列表来自 `physics/characters.json`，只能从包体里扫出来。

打开面板会先盖上一整屏向导：

1. **第 1 步：填路径和密钥**——游戏根目录（有「自动查找」，会扫各个盘符找 `*_Data`）、
   启动器目录（可选）、UnityCN 密钥、缓存目录（可选）。点「保存并开始初始化」会先存进
   `local.config.json`，再跑一次自检（游戏目录 / 包文件 / 缓存可写 / 密钥能解包），
   全绿才开始扫。配置已经填好的人可以直接「跳过」。
2. **第 2 步：扫包**——进度条 + 阶段名（`枚举预制体 · 120/2546 · 已用 42s`），
   跑完再显示「正在载入角色数据」，直到角色真的进了面板才放开。

没在扫的时候可以关掉（右上角 ×），之后在**设置 → 索引**里重新打开。
初始化用的是 `indexer/setup_index.py`，日志同时写到 `physics/init_progress.json`。

命令行等价（不想开面板 / 想自己控进度时用）：

```bash
# 一步到位：扫包建索引 + 生成角色表与预制体表
python indexer/setup_index.py

# 想先把包索引单独建出来（预筛 + 并行扫）再跑上面那条，也行：
python indexer/build_index.py --auto
```

下面这些是冷跑的实测数据，用来估时间：

```bash
# 第一步：包索引。结构预筛（不读数据、不解密）圈出候选，再并行扫候选
python indexer/build_index.py --auto

# 第二步：从包索引生成角色表 / 预制体表
python indexer/setup_index.py
```

实测（日服 9694 个包、12 核，10 个扫描进程）：

| 命令 | 覆盖 | 耗时 |
| --- | --- | --- |
| `build_index.py --auto`（默认） | 94%（预筛圈出 2546 个候选） | ≈ 11 分钟（预筛 2 分钟 + 扫 9 分钟） |
| `build_index.py --full`（兜底） | 100%（实测 9665 个包全扫） | ≈ 19 分钟 |
| `setup_index.py`（面板初始化跑的就是它） | — | ≈ 7.3 分钟（冷跑）；**热跑 ≈ 1 秒** |
| **热跑**（包没变，两个都一样） | — | **≈ 2 秒**（结构特征缓存命中，0 个包要扫） |

只跑 `--quick` 可以只出候选清单、不扫描（冷跑约 2 分钟，热跑 1 秒），用来先看看圈了多少。

预筛结果按「包大小 + mtime_ns」缓存在 `struct_cache.json`，扫描结果按同样的指纹
缓存在 `bundles_index.json`。所以第一次才要跑十来分钟，之后每次游戏更新只重扫
真正变过的包（热更一般几十个包，十几秒）。

### 角色表收谁

`setup_index.py` 只收**有启用布料组件（`m_Enabled=1`）**的预制体段：

- 角色主预制体 `pre_<体系>_<模型>.prefab` —— 100% 组件启用
- 技能过场 `*_skill1_cutin.prefab` —— 实测 387/387 启用，同一个角色会多一份 target
- 剧情 `pre_story_*`（0/4 启用）、时间线 `pre_timeline_*`（28% 启用）、
  结算界面 `pre_dungeon_results` —— 一律不算：那里要么组件禁用、要么只是显示用模型

一个角色可以有 2~6 份 target（主预制体 + 过场各一份布料），装参数时每份都会跟着改。
日服实测 36 个角色，全部能定位到包。

### 预筛门槛（首跑快慢全看它）

预筛只读包头部结构（不读数据、不解密，14 ms/包），两个门槛满足任一条就进候选：

| 门槛 | 配置字段 | 出厂值 | 命中含魔法布的包 | 要扫的包 | 首跑 |
| --- | --- | --- | --- | --- | --- |
| 宽松 | `scanNodes` / `scanNodeMax` | 20 / 200000 | 99% | 44% | ≈ 24 分钟 |
| **默认** | 同上 | **50 / 500000** | **94%** | **25%** | **≈ 15 分钟** |
| 收紧 | 同上 | 60 / 500000 | 93% | 23% | ≈ 13 分钟（会漏掉 8 个角色的组件） |

「命中」是用已知 110 个含魔法布的包、在 1500 个随机普通包上量的。默认档漏的 7 个包
都不被现有角色引用；再往上收紧就会漏掉装角色组件的包，那 8 个角色在面板上会显示
「找不到组件」。

三种改法，优先级从高到低：

1. 面板 → 设置 → 高级 → 「包预筛」，填完保存
2. `local.config.json` 里的 `scanNodes` / `scanNodeMax`
3. 命令行临时改：`python indexer/build_index.py --auto --nodes 20 --node-max 200000`

- 怎么都怕漏：`python indexer/build_index.py --full` 全量扫一遍（100% 覆盖，约 19 分钟）
- 想强制重算预筛（换了机器/时间戳乱了）：`python indexer/build_index.py --auto --no-cache`
- 命令都按行输出（`STATUS` / `PROGRESS` / `DONE`），可以接进度条
- 索引按「包大小 + mtime」记指纹：游戏更新只会重扫变动的包，不会从头再来
- 只想先试试：`python indexer/build_index.py --auto --limit 600`

### 4.1 索引补全方式（`indexFill`）

包索引（`physics/bundles_index.json`）是本地缓存：记录每个包的段表与组件标记，不碰游戏文件。
它按「包大小 + mtime」记指纹，所以游戏更新后只会重扫变动的包。

问题出在**补全**：`load_index()` 里有个启动保护，每次最多扫 15 秒就收手，
索引没补全时每次重启插件后第一次操作都要再补一轮（实测 `[cloth] 新扫 21/6893 个包，15.3s`）。

| 值 | 行为 |
| --- | --- |
| `slow`（默认） | 每次启动最多 15 秒，后台慢慢补齐；启动不卡，但每次重启后第一次操作多等十几秒 |
| `full` | 不设上限一次跑完（首次可能几十分钟），之后启动就不用再补 |

面板 → 设置 → 高级 → 「包索引补全方式」；也可以写 `local.config.json` 或环境变量 `CLOTH_INDEX_FILL`。
跟安装速度无关（安装只重算被装的那几个包的条目），纯粹是一次性把「重启后的十几秒」填平。

## 5. 打开面板

DSH Web 里的 `/cloth-studio`。第一次进来如果索引还没建好，面板会提示缺什么、要多久。

## 常见报错

| 现象 | 原因 |
| --- | --- |
| `UnityCN 密钥没配` | `unityCnKey` 没填或格式不对（要 16 字节十六进制） |
| 角色列表空白 | 没跑过 `indexer/build_index.py --auto` + `indexer/setup_index.py` |
| 参数能读但安装报错 | `gameDir` 指到了国服/其他版本；**只支持日服包体**，国服未测试、不提供支持（想自己改造看 [CN-PORTING.md](CN-PORTING.md)） |
| 改了配置不生效 | worker 是常驻的，禁用再启用插件（或重启 DSH） |
