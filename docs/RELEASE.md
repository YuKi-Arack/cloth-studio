# 发版与安装

本插件以 **npm 包（`.tgz`）** 形式分发，由使用方自己的 DSH 安装；仓库不提供安装脚本，
也不代改对方的 profile 配置。

## 依赖（由使用方自装）

- Python 3.12+，以及 `UnityPy`、`lz4`、`numpy`、`Pillow`（见 `requirements.txt`）
- Node.js 18+（DSH 自带）
- 游戏本体：日服包体 + 用户自备的 UnityCN 密钥（不进包、不进仓库）

插件启动时会自检，缺依赖会在面板里直接报缺哪个，不会静默失败。

## 打一个包

```bash
python tools/build_release.py --name cloth-studio --version X.Y.Z
```

产物 `dist/cloth-studio-X.Y.Z.tgz`，脚本最后打印 `SHA256:`，附到发版说明里。

脚本取 **git HEAD** 的内容（工作区里未提交的改动不会进包），按 `package.json` 的 `files`
**逐文件**白名单挑：`locale/*.json` 走通配符，`docs/DETAIL.md` 只带这一个文件。
维护者自己用的东西（`tools/push_api.py`、`tools/build_release.py`、`docs/PUSH.md`、`qa/`）
不进包；运行期产物（`cache/`、`logs/`、`physics/output/`、`physics/backup/`、`physics/*.json`）
与 `local.config.json` 也不进包。

发版前把 `package.json` 的 `version` 改好，并在 `CHANGELOG.md` 记一条。

## 使用方怎么装

1. 拿到 `cloth-studio-<版本>.tgz` 和对应的 SHA256，先核对哈希；
2. 在 DSH 的插件管理里安装这个 `.tgz`（本地包直链，不走 registry）；
3. 重启 DSH，打开 `/cloth-studio`（发行版插件名是 `cloth-studio`）；
4. 面板里填游戏目录与 UnityCN 密钥，点「开始初始化」。

## 版本号

`0.x` 阶段：`minor` 可以带不兼容变更，`patch` 只修缺陷。每次发版打 tag `vX.Y.Z`，
tag 名与 tgz 文件名里的版本一致。
