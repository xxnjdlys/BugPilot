# BugPilot 协作约定

本文件有两类读者：**交互式开发 Agent**（在会话里与用户协作）和 **BugPilot 修复 Agent**（Pi，自举修复本仓库工单，无法询问用户）。未注明的规则两者都要遵守。

## 1. 安全边界与禁区

以下文件是安全边界，`src/bugpilot/repair.py` 的 `_PROTECTED` 用代码强制执行同一清单：修复 Agent 的改动只要触及其中任何一个，就整单转人工，不会提交。

- `src/bugpilot/`：`repair.py`（修复校验与提交）、`host.py`（宿主机能力与工具链路径抽象）、`isolation.py`（Seatbelt 沙箱）、`pi_agent.py` 与 `pi/bugpilot_guard.ts`（Agent 适配与守卫）、`agents.py`（模型与凭据路径）、`mcp_server.py` 与 `agent_connect.py`（外部 Agent MCP 协议服务、本机一键连接与跨平台插件包构建）、`plugin_assets/` 下的 `plugin.json`、`.claude-plugin/plugin.json`、`assets/logo.svg`、`skills/bugpilot/SKILL.md`、`skills/bugpilot-onboard/SKILL.md`、`bin/bugpilot_mcp_bridge.py` 与 `bin/install_plugin.py`（内置跨平台插件清单、Skills 与标准库桥接安装脚本）、`cert.py`（局域网公开根证书只读解析、`.mobileconfig` 打包与引导页）、`domain.py`（自有局域网域名 DNS-01 真证书签发与续期）、`worker.py`（租约与调度）、`security.py`（认证与跨站防护）、`api.py`（登录、权限、邀请）、`projects.py`（项目访问与仓库登记）、`guides.py`（托管开发规范、工具链兜底与沙箱验证）、`site.py` 与 `site.mjs`（外网入口）、`db.py`（建表与迁移）、`mergeback.py`（合并回基线）、`notify.py`（企业微信通知派发）、`preview.py`（运行修复预览）、`detect.py` 与 `inspect_env.py`（只读识别与可信工具链探测）、`__main__.py` 与 `cli_ui.py`（CLI 与接入授权）。
- 本机静态预览（配方登记、断网构建与回环托管）：`src/bugpilot/previews/static.py`。
- 微信小程序预览（队列、隔离构建、出码与私钥托管）：`src/bugpilot/previews/` 下的 `__init__.py`、`shared.py`、`wechat.py`、`ci_preview.cjs`、`placeholder_qr.py`，以及内置锁定清单 `miniprogram-ci/package.json` 与 `miniprogram-ci/package-lock.json`。
- Android 构建预览（按端登记、队列与视图，与微信并存）：`src/bugpilot/previews/android.py`。
- iOS 构建预览（按端登记、队列、断网校验与无线 OTA 安装，与微信及 Android 并存）：`src/bugpilot/previews/ios.py`。
- 局域网 30 分钟免登直装令牌与独立安装页：`src/bugpilot/previews/install_page.py`。
- `scripts/install.py`、`scripts/package.py`（安装、升级与发行）。
- 规则与供应链：`get-started.md`、`docs/AGENT-PLUGIN.md`、`docs/INSTALL.md`、`README.md`、`AGENTS.md`、`.gitignore`、`requirements.txt`、`web/package.json`、`web/package-lock.json`。
- 边界测试：`tests/` 下的 `test_repair.py`、`test_host.py`、`test_detect.py`、`test_inspect_env.py`、`test_guides.py`、`test_cli.py`、`test_cli_ui.py`、`release.py`、`test_agent_isolation.py`、`test_pi_agent.py`、`test_worker.py`、`test_api.py`、`test_install.py`、`test_site.py`、`test_mergeback.py`、`test_preview.py`、`test_preview_flow.py`、`test_static_preview.py`、`test_release_merge.py`、`test_agents_api.py`、`test_cert.py`、`test_domain.py`、`test_mcp.py`、`test_agent_connect.py`、`test_install_link.py`、`test_notify.py`、`test_wechat_preview.py`、`test_build_preview.py`、`test_apk.py`、`test_android_preview.py`、`test_ipa.py`、`test_ios_preview.py`、`site.test.mjs`、`pi_stub.py`。不得删除或弱化其中的断言来让改动通过。

处理方式：

- **修复 Agent**：工单需要动以上任何文件时，不要修改，直接调用 `bugpilot_report` 报 `manual` 并说明原因。
- **交互式 Agent**：先向用户说明原因，用户同意后才能修改；增删禁区文件时，同步更新本节和 `_PROTECTED`。

禁区改动即使被误提交，也只会留在 `bugpilot/bug-*` 隔离分支上，人工审核合并时必须拒合；运行中的服务只随人工升级变化。

## 2. 隔离红线

- 业务项目只做只读识别：不向其写配置，不改变其工作区或 Git 配置。唯一例外是本地合并：项目开启“确认后自动合入”且提报人在待复测态确认关闭，或管理员在关闭单仓库且存在唯一修复提交的问题时显式选择合入（默认不合入），才更新它登记的本地基线分支（fast-forward 或预检无冲突的合并提交）。仅经只读预检证实无冲突的未暂存文本草稿可等待并重试，不动草稿；有冲突或其他不能安全应用到基线工作区的情形转人工。
- 模型输入不可信，代码执行必须隔离。只对授权项目创建专用 worktree 并做本地提交；禁止自动推送、部署、发布。本地合并只针对单仓库、唯一修复提交（普通成员在待复测态关闭时须已绑定就绪预览或管理员提供的测试版本；管理员关闭时始终默认不合入，显式确认后可合入最新单仓唯一修复提交）；多仓库工单和无唯一修复提交的工单只产生修复分支。
- 不为不兼容的旧 `bugpilot/bug-*` 分支增加兼容层；经用户确认可删除后重新提单修复。
- 测试用临时数据根和临时 Git 仓库。不覆盖已有代理配置，不输出凭据。

## 3. 环境

- `src/bugpilot/`：Python 3.13.13（`.python-version`）、FastAPI、SQLite、CLI、Worker，依赖在 `.venv`。
- `web/`：Node 24.20.0（`.node-version`）、Vue 3、TypeScript、Vite、Pinia、Vue Router、SCSS。使用 `<script setup lang="ts">`、strict、noUncheckedIndexedAccess，业务代码禁止显式 any。API 类型由 FastAPI OpenAPI 生成（`npm --prefix web run generate`），不要手改生成物。
- 选版本：`pyenv shell 3.13.13`、`N_PREFIX="$HOME/.n" n exec 24.20.0 node -v`。缺版本先询问；禁止擅自安装运行时或更新业务依赖；保留版本锁定。
- 修复 worktree 里没有 `.venv` 和 `node_modules`（都被 gitignore）：需要验证时只能在 worktree 内建立，建不起来就在报告里如实写“未运行”。

## 4. 检查

小范围改动，先复现再修；按改动范围执行对应级别检查，未跑全量或未验证的行为须在回复/报告中如实说明：

- **L0 免测**：仅修改文档且不影响运行时行为时，不跑测试，也不打包或重装升级（用户明确要求除外）。
- **L1 定向检查（日常改动与本机调试默认）**：L1 场景禁止顺手追加全量 `unittest discover`。
  - 后端局部改动：只跑受影响模块对应的测试文件及其关联集成测试（如预览端联跑 `test_build_preview.py` / `test_apk.py` / `test_ipa.py` / `test_install_link.py`，合入联跑 `test_release_merge.py`，定时扫描联跑 `test_scan_schedule_api.py`，成员权限联跑 `test_team.py`，安装/打包脚本跑 `test_install.py`），并对改动文件执行 `ruff check` 与 `ruff format --check`。若改动 `api.py` 或 `models.py` 影响 HTTP 路由或模型，须补跑 `npm --prefix web run schema:check`（schema 变更时先 `npm --prefix web run generate` 并跑完前端 `check` 与 `build`）。
  - 纯前端改动（仅 `web/`，Node 24.20.0）：跑 `npm --prefix web run check`（OpenAPI 一致性、ESLint、Prettier、vue-tsc、Vitest）和 `npm --prefix web run build`，不跑后端单测。
  - 外网入口改动（`site.mjs` / `site.py`）：跑 `node --test tests/site.test.mjs` 与 `PYTHONPATH=src .venv/bin/python -m unittest tests.test_site`。
- **L2 全量回归（仅满足其一时执行）**：① 改动公共底座（`db.py`、`models.py`、`security.py`、`api.py` 公共契约/鉴权、`host.py`、`isolation.py`、`repair.py`、`worker.py`、`detect.py`、`projects.py`、`preview.py`、`previews/shared.py`）；② 单次跨 `>= 3` 个后端模块改动；③ 准备提交或发版；④ 用户明确要求。
  - 后端全量：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests`，以及 `ruff check`、`ruff format --check`；涉及接口/前端时补跑前端 `check` 与 `build`，涉及外网入口时补跑 `node --test tests/site.test.mjs`。
- **本机生效与角色差异**：
  - **交互式 Agent**：开发调试阶段通过 L1 或 L2 检查后，默认按 `README.md` 与 `docs/INSTALL.md` 的流程升级本机安装让改动生效（提交仍需用户明确要求）。
  - **修复 Agent**：不升级本机服务；worktree 无 `.venv` 时，纯前端改动可跳过依赖 `.venv` 的 `schema:check` 而执行其余前端检查，建不起环境则在 `bugpilot_report` 如实写“未运行”。
- **浏览器与真实模型验收**：浏览器验收见 README（`tests/browser.py`）。`BUGPILOT_LIVE_TEST=1` 或 `--live` 会消耗真实模型额度，须用户明确要求才能用；隔离替身测试不算真实模型或真实公网验收。

## 5. 文档地图

各主题实行单一事实来源（SSOT），只在其归属文档中详细维护，其他文档只做简要引用：

- AI 对话步骤与中断恢复：`get-started.md`。安装命令与参数契约见 `docs/INSTALL.md`。
- 快速上手、命令速查与源码维护：`README.md`
- 产品定位、能力边界与界面术语：`PRODUCT.md`；视觉设计系统：`DESIGN.md`（本地原型不纳入版本管理）
- 整体架构、安全模型与项目识别：`docs/ARCHITECTURE.md`
- 修复执行、Pi 守卫、隔离预览与合入基线：`docs/REPAIR.md`
- 安装、升级、Agents 配置、证书与外网接入：`docs/INSTALL.md`；外部 AI 助手插件接入与对话操作手册：`docs/AGENT-PLUGIN.md`
- 当前开发状态、已知限制与待办：`docs/PROGRESS.md`（历史细节查 `git log`）

## 6. 进度回写

- **交互式 Agent**：开工前读 `PRODUCT.md`、`docs/ARCHITECTURE.md` 和 `docs/PROGRESS.md`。`PROGRESS.md` 只写当前状态（版本与安装、在途未提交、已知风险、待办），整页重写、约 2 KB 以内，不追加批次记录，不写入私有业务项目名或本地备份路径。改动、检查和缺口写进提交正文；长期决策写进产品、架构或专题文档。不单独做 `docs:` 提交来记进度。
- **修复 Agent**：不修改 `docs/PROGRESS.md`。分析、改动和验证都写进 `bugpilot_report`。

## 7. Git 与产物

- 源码分支 `develop`，修复分支 `bugpilot/bug-<项目编号>-<轮次>`。用户没有明确要求时不提交本项目。
- 提交前用 `git diff --cached --check` 查暂存内容。提交主题格式为 `feat|fix|docs|refactor|test: 中文主题`，正文说明目的、关联问题、已跑和跳过的检查。
- 遵循 PEP 8、Prettier 和现有命名；手工检查记下步骤、预期和结果。
- `evidence/`：界面改动要保留截图，但只有文档或提交信息引用的截图才加入 `.gitignore` 白名单（白名单改动属于禁区，交给人工）。
- `dist/`：发行包与 SHA-256，不含个人运行数据；打包和安装命令见 README。
