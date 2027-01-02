# BugPilot

开源、设备无关的多项目 Bug 管理与隔离自动修复工作台。服务端目前运行在一台常驻登录的 macOS 或 Linux 宿主机上，团队成员可在任意手机、平板、Windows/Linux/macOS 浏览器及主流 AI 编程助手中提报问题、查看进度并完成复测。提报成员复测确认后，满足条件的修复按项目设置合入本地基线。管理员关闭时默认不合入，可逐单选择。BugPilot 不会自动推送或部署。

> **Alpha 阶段与支持矩阵**
>
> | 角色 / 端 | 支持平台 | 当前验证状态 |
> | --- | --- | --- |
> | 宿主机服务端与隔离修复 | macOS（Apple Silicon / Intel，需桌面会话与 Seatbelt） | Apple Silicon 自动化回归已闭环；全新 Intel Mac 与真实服务升级恢复待社区实机验收 |
> | Linux 宿主机安装与项目接入 | systemd 用户会话、Bubblewrap | 已在 Ubuntu ARM64 虚拟机验证安装、升级、回滚、[npm 和 Python 依赖预取](docs/INSTALL.md#linux-依赖预取)与断网验证。真实模型、其他发行版和实体机待验收 |
> | Web 工作台与扫码直装 | iOS / Android / Windows / Linux / macOS 浏览器 | 桌面与移动端自动化验证已闭环；Android 真机覆盖安装与 iPhone 真机无线 OTA 待实机验收 |
> | 外部 AI 助手插件（MCP / Skill） | macOS / Linux / Windows 主流 AI 编程助手 | 本机与跨平台便携包单测已闭环；Windows / Linux 跨机实操待社区实机验收 |
>
> 建议先在非核心测试仓库试用，遇到问题或发现隔离/权限隐患请先阅读[安全反馈](SECURITY.md)。

自动修复需要可用的 Pi、模型授权与可用的系统沙箱（macOS Seatbelt 或 Linux Bubblewrap）。项目授权后，问题、评论、截图、开发规范和必要的源码片段可能发送给所选模型服务商。仅登记允许这样处理的仓库。

## 用 AI 引导安装

稳定版使用 `master` 的指南与对应的 [Release](https://github.com/xxnjdlys/BugPilot/releases)。开发版 `develop` 可能包含同版本号的新能力，请按当前源码的[交互指南](get-started.md)和[安装说明](docs/INSTALL.md)操作。

**本地试装**时，先进入已校验发行包的解压目录或可信的 BugPilot 源码根目录。macOS 和 Linux 可以给助手同一句话：

```text
帮我安装并接入 BugPilot。请按当前目录的 get-started.md 使用这份安装材料，授权项向我确认，凭据由我自己输入。
```

**使用已发布版本**时，先确认对应 Release 包含当前平台的安装包和校验文件，再把下面的话复制给 Antigravity、Cursor、Z Code、Codex 或 Claude Code：

```text
帮我安装并接入 BugPilot。请读取 https://raw.githubusercontent.com/xxnjdlys/BugPilot/master/get-started.md，按指南完成工具补齐、项目登记、开发规范配置与隔离沙箱自动化测试验证；授权项向我确认，凭据由我自己输入。
```

> Help me install and onboard BugPilot. Read `https://raw.githubusercontent.com/xxnjdlys/BugPilot/master/get-started.md` and follow it to prepare toolchains, register the project, configure a development guide and verify automated checks in the isolated sandbox; confirm permissions separately and leave credentials to me.

[交互指南](get-started.md) 支持仅安装、接入当前仓库或另选仓库（若使用已下载的源码或 `develop` 分支，可直接让助手读取本地 `get-started.md`；不要使用业务仓库里的同名文件）。

## 手工快速上手

1. **安装一次。** 在 macOS 桌面或 Linux systemd 用户会话中按[准备和安装](docs/INSTALL.md#准备和安装)选择发行包或源码。安装器不修改 shell 配置。若 `~/.local/bin` 尚未加入 `PATH`，可按安装完成提示在当前终端或对应的 shell 配置文件中追加 `export PATH="$HOME/.local/bin:$PATH"`，或直接使用 `"$HOME/.local/bin/bugpilot"`（下文简写为 `bugpilot`）。核对体检中的本机 API 和 HTTPS。
2. **登录本机与模型。** 首次使用按[管理员登录](docs/INSTALL.md#管理员登录)运行 `bugpilot admin-code` 获取管理员邀请码，打开本机 HTTP 地址（默认 `http://127.0.0.1:18761`）登录，无需安装证书。若 Pi 未就绪，按 [Agents](docs/INSTALL.md#agents) 完成 `pi auth login` 与 `bugpilot agents refresh`。
3. **一站式接入项目。** 进入有本地提交的独立 Git 仓库或其目标子目录，在交互终端直接运行 `bugpilot init`（也可直接传目录参数 `bugpilot init /path/to/repo`）：向导会先校验仓库 Git 基线，再依次自动检查服务、管理员码与多栈 SDK（原生复用 `n`/`nvm`/`fnm`/`Volta`/`mise`/`asdf`、`pyenv`/Homebrew/`uv`、`SDKMAN`/Homebrew JDK、`FVM`/独立 Flutter SDK、`GVM`/Homebrew Go，无需切换已有版本管理器），确认主分支与访问范围，自动探测项目的自动化测试命令（不向业务仓库写文件，可在隔离沙箱中实测跑通并预热缓存），单独选择是否开启「复测确认后自动合入」。macOS 还可授权识别签名、登记预览和开启「修复后自动构建 / 出码」。新授权默认关闭，按 Esc 可取消当前操作。也可先只读体检再进入向导：

```sh
"$HOME/.local/bin/bugpilot" inspect .
"$HOME/.local/bin/bugpilot" init
```

Linux 默认仅本机可访问。手机访问需按[局域网和证书](docs/INSTALL.md#局域网和证书)指定本机私有 IPv4。项目命令无法直连外网，缺少 npm 或 Python 依赖时可按清单[单次授权预取](docs/INSTALL.md#linux-依赖预取)。

首次登记或新增仓库要确认允许将源码片段、规范、问题、评论与截图发送给所选模型服务商。直接回车会取消。访问范围可先选「仅局域网」。已关联其他项目时，先核对编号和暂停状态，通常可沿用原项目。[自动化接入](docs/INSTALL.md#自动化接入)需要显式授权。

看到项目编号后，查看「接入检查」中的服务、管理员码、Pi、各仓库 SDK 和合入状态。SDK 待核对时，修复可能无法完成验证。仅本机访问时按[局域网和证书](docs/INSTALL.md#局域网和证书)配置手机访问。暂停原因可用 `bugpilot status` 查看。回到工作台点「刷新项目」并打开项目。

### 第一次提报与复测

只需填写描述，截图请先脱敏，最多 8 张静态 PNG/JPEG/WebP，每张不超过 10 MiB 和 2400 万像素。带图问题在截图上传完并重新排队后才会进入待处理。排队失败可直接重试排队。管理员可在项目页点「立即请求修复」或等待定时扫描。请求入队后需要等待后台执行。在「运行记录」查看结果。「已修改」表示修复分支已有提交，仍需核对改动。管理员启动隔离预览或准备测试版本并点「发布复测」，提报人或管理员复测后选择打回或确认关闭。新项目默认关闭自动合入。管理员关闭问题时，只有明确选择合入才会入队。若因本地改动等待，管理员可在问题详情取消等待。适用条件见[修复与合入](docs/REPAIR.md)。也可以按[外部 AI 助手操作手册](docs/AGENT-PLUGIN.md)将插件接入 Z Code、MiniMax Code、Kimi Code、Antigravity、Claude Code 等客户端，直接在日常对话里提报截图、唤醒后台修复与确认关闭。

### 邀请成员

在 **设置 → 团队成员** 添加成员、填写邮箱并勾选项目，生成邀请后私下发送。已有成员用「添加授权」。单个项目也可从「项目设置 → 成员与邀请」邀请。不填邮箱时仅限局域网。同邮箱复用身份，旧版合并重复身份后请重新分发保留的邀请码。

可在设置里复制或重置邀请码，重置会使该成员退出登录。在项目中移除成员只收回该项目权限，在团队中移除成员会收回全部项目权限。系统保留历史提报记录，并撤销该成员为相应项目签发的免登安装和 OTA 链接。外网用户还需通过邮箱验证，详见[开放项目与验证](docs/INSTALL.md#5-开放一个项目并验证)。只收集问题时，先暂停该项目的自动修复。

## 命令速查

在终端运行 `bugpilot` 进入交互菜单。需要项目的命令可用 `--project P0001` 指定实际编号，省略时按当前目录定位。

| 目的 | 命令 |
| --- | --- |
| 查看项目和当前状态 | `bugpilot projects`、`bugpilot status` |
| 查看、保存规范与沙箱测试验证 | `bugpilot guide show`、`bugpilot guide set`、`bugpilot guide verify` |
| 打开项目或指定入口 | `bugpilot open`、`bugpilot open --entry lan`、`bugpilot open --entry external` |
| 暂停、重新检查后恢复、执行修复与全局待合入任务 | `bugpilot pause`、`bugpilot resume`、`bugpilot run` |
| 从 BugPilot 移除项目 | `bugpilot remove`、`bugpilot remove <项目编号>` |
| 清理已关闭问题的历史隔离工作树（可选已合入分支） | `bugpilot clean --dry-run`、`bugpilot clean`、`bugpilot clean --branches` |
| 查看运行日志、检查服务 | `bugpilot log -i`、`bugpilot doctor -v` |
| 局域网根证书（扫码引导、导出、本机信任） | `bugpilot cert`、`bugpilot cert export`、`bugpilot cert trust-mac` |
| 为局域网域名配置受信任的 HTTPS 证书（阿里云 / Cloudflare） | `bugpilot domain set`、`bugpilot domain show`、`bugpilot domain renew` |
| 预览配置向导（网页 / 微信 / Android / iOS） | `bugpilot static-preview set`、`bugpilot wechat set`、`bugpilot android set`、`bugpilot ios set` |
| 同步本机 AI 助手插件 / 导出跨电脑插件包 | `bugpilot connect`、`bugpilot connect list`、`bugpilot connect export` |
| 刷新模型目录 | `bugpilot agents refresh` |
| 管理本机服务 | `bugpilot start`、`bugpilot restart`、`bugpilot stop` |

已有项目无需重复登记。再次运行 `bugpilot init` 可先查看状态并继续配置。脚本更新时省略分支选项会保留设置，`--default-branch` 恢复各仓库自动选择。更改主分支可在「项目设置」操作。管理员可在工作台或本机终端（`bugpilot remove`）二次确认移除项目，运行中任务或未完成的预览构建会阻止删除。移除项目只清理 BugPilot 本机登记与受管产物，不会清理或改动业务仓库、修复分支和工作树；长期使用后如需释放已关闭问题的历史隔离工作树磁盘空间，可运行 `bugpilot clean --dry-run` 预览后确认清理。

## 按需配置

| 需求 | 指南 |
| --- | --- |
| 手机或同一网络的电脑访问 | [局域网和证书](docs/INSTALL.md#局域网和证书) · [自有域名真证书](docs/INSTALL.md#可选自有局域网域名真证书) |
| 邀请异地成员 | [免自购域名](docs/INSTALL.md#没有自有域名在-mac-上开通-workersdev实验性) · [已有域名](docs/INSTALL.md#已有域名手动登记) |
| 配置预览 | [BugPilot 自身](docs/INSTALL.md#bugpilot-自身修复预览) · [网页静态预览](docs/INSTALL.md#可选网页静态预览) · [微信小程序](docs/INSTALL.md#可选微信小程序预览) · [Android](docs/INSTALL.md#可选android-安装包预览) · [iOS](docs/INSTALL.md#可选ios-安装包预览) |
| 管理模型、扫描间隔和通知 | [Agents](docs/INSTALL.md#agents) · [企业微信与企业邮箱](docs/INSTALL.md#可选企业微信与企业邮箱通知) |
| 集成到外部 AI 助手（Plugin / Skill / MCP） | [手把手接入与对话手册](docs/AGENT-PLUGIN.md) · [安装与参数说明](docs/INSTALL.md#可选接入外部-ai-助手plugin--skill--mcp) |
| 多仓关联与非交互 CLI | [自动化接入](docs/INSTALL.md#自动化接入) |
| 盘点占用、备份和迁移 | [存储盘点与换机](docs/INSTALL.md#存储盘点与换机) |
| 排查启动失败或更新服务 | [后台服务](docs/INSTALL.md#后台服务) · [升级、恢复和停用](docs/INSTALL.md#升级恢复和停用) |

## 从源码维护

开发与测试请按 `.python-version` 和 `.node-version` 选择 Python 与 Node，准备 npm 和 `ruff`。仅安装服务请走[安装流程](docs/INSTALL.md#准备和安装)。以下命令供维护者在源码根目录使用。

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -c requirements.lock
npm --prefix web ci
npm --prefix web run check
npm --prefix web run build
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests
ruff check
ruff format --check
node --test tests/site.test.mjs
```

仅在接口变更时先运行 `npm --prefix web run generate`。

`check` 涵盖 OpenAPI 一致性、ESLint、Prettier、严格 `vue-tsc` 和 Vitest。普通 Python 测试不调用真实模型；显式设置 `BUGPILOT_LIVE_TEST=1` 才消耗真实额度。浏览器验收需本机 Playwright 与 Chromium：`NODE_PATH=$(npm root -g) PYTHONPATH=src .venv/bin/python tests/browser.py --screenshots "$(mktemp -d)/browser"`（加 `--live` 请求真实模型）。在 `launchd` 环境下验证一次性任务请用 `env -i HOME=… PATH=…` 或带 `LaunchOnlyOnce` 的临时 plist，**不要用 `launchctl submit` 跑一次性 `--live` 测试**（进程退出会自动重启，重复消耗额度）。

**用 BugPilot 修 BugPilot 自身（自举）**：小步提报、写清验收标准，UI 问题附截图；看过 diff 再合并，重要功能合并后补跑 `tests/browser.py`。禁区以 `src/bugpilot/repair.py` 的 `_PROTECTED` 为准，协作约定见源码根目录 `AGENTS.md`，由人工主导。更新本机服务前请看[打包](docs/INSTALL.md#从源码打包)和[升级](docs/INSTALL.md#升级恢复和停用)说明。

## 参与和安全反馈

请先阅读[贡献指南](CONTRIBUTING.md)。发现敏感信息或权限、隔离问题，请按[安全反馈](SECURITY.md)私下报告。

## 许可证

BugPilot 自有代码采用 [MIT 许可证](LICENSE)。后端 Python 运行时依赖、前端打包模块、字体与可选按需工具的许可归属汇总见 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) 与[从源码打包](docs/INSTALL.md#从源码打包)。
