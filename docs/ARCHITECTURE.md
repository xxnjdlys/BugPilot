# BugPilot 架构与边界

## 运行拓扑

- **进程分工与存储**：CLI 本机直连 SQLite，负责可信的仓库注册与服务管理；Web 只能选择已在本机登记的仓库，不能把任意目录变成执行目标。FastAPI 同源提供预构建 SPA 和 `/api`，SQLite WAL 短写事务；首次启动以单独的 `schema.lock` 串行化 WAL 初始化。数据根 `~/Library/Application Support/BugPilot/`（测试用 `BUGPILOT_HOME`），0700 仅本用户可访问，分离数据库、附件、日志、证书与版本化程序；升级只替换程序和服务定义。
- **双入口隔离与自动重绑**：局域网 Caddy `:8443` → `127.0.0.1:18761`；Cloudflare Tunnel 仅指向 `127.0.0.1:18762`。以不同进程标记入口，不依赖可伪造的代理头。Caddy 只绑定回环和安装时选定的私有 IPv4（证书预先列入该地址），配置保存在数据根 `caddy/Caddyfile`。地址离开本机后，`start`、`restart` 与每分钟定时任务调用安装器 `rebind`：仅当原地址已不在网卡上且当前有私有 IPv4 时，重新探测、校验并原子改写包装脚本与配置，再重启 Caddy 和两个后端，不重装程序，也不改写仍有效的显式绑定。
- **鉴权与内容安全**：外网全站验证 Access JWT 签名、签发方、有效期、受众及邀请邮箱；每次读取（包括图片和运行历史）重新检查项目访问模式与成员。邀请码以散列校验登录，同时在 0700 数据根的 `users.code` 保存明文，供管理员在成员列表或 `bugpilot admin` / `bugpilot code` 查看；登录后使用同源 HttpOnly 会话，所有写操作拒绝跨源。附件解码、限制大小（10 MiB、2400 万像素、静态 PNG/JPEG/WebP）并重新编码，文件路径不来自原名。

## 数据模型与成员权限

- **持久化与项目删除**：项目、仓库、托管开发规范（`repo_guides`）、用户、成员、会话、Bug、事件、附件、运行记录分开持久化，以「项目编号 + 单内编号」定位，状态转换与事件同事务。项目编号单调递增，历史最高值保存在 `settings`，删除后不复用。删除项目在单写事务内按外键顺序清除事件、运行记录、附件记录、Bug、成员关系、待运行请求与托管开发规范（变更关联仓库时同步清理已解绑仓库的 `repo_guides`），删除不再属于任何项目的成员会话与身份（仍被其他项目 Bug 引用的提报人保留），提交后再删除截图和二维码文件；有运行中任务时拒绝。
- **前端架构与设置中心**：前端只依赖 FastAPI 生成的 OpenAPI 契约。页面分为会话壳、工作台（`/`）、跨项目状态筛选列表（`/issues`）、项目列表（`/p/:pid`）、提报表单与图片选择器、详情时间线与复测操作、运行记录（`/runs`、`/p/:pid/runs`）、项目设置表单，以及按「个人 / 管理员」分区的设置中心（`/settings`：个人账号与企业微信通知对所有人开放；团队成员 `/settings/team`、全局通知 `/settings/global` 与 Agents `/settings/agents` 仅管理员可见，成员直达退回工作台，旧路径 `/agents` 跳转至 Agents 分类）。Pinia 管理共享登录与项目，子组件接收类型化 props 并 emit 意图。
- **成员身份与团队管理**：成员身份按邮箱唯一：`users` 一行是一位成员、持唯一邀请码，`members` 记录其可访问项目。团队接口 `/api/team/*` 与 `/api/agents` 均要求 `Context.require_admin()`。团队名单只列仍保有项目授权的成员；移除收回全部授权并清会话（未被问题引用的身份随即删除，被引用的保留，同邮箱再次受邀沿用并换新码）；保存授权收回项目时清会话，只新增时不打断登录。项目设置里的按项目邀请按邮箱复用已有身份，不填邮箱时各建一份。旧库升级时 `db.setup()` 在 `schema.lock` 内把同邮箱重复身份并到最早一份（授权取并集、提报改挂、企业微信绑定缺省时沿用），其余码作废。管理员码不经网页下发。仅正式实例的本机回环请求在无管理员时由 `GET /api/me` 返回首次创建提示头。换码需交互确认，写事务复查已有管理员，避免首次创建并发轮换。

## 通知双渠道流水线

- **双渠道共线**：覆盖 17 个生命周期节点（含隔离/静态预览启动失败 `preview.web_failed`、Android 安装包就绪与失败 `preview.apk_ready`/`preview.apk_failed`，以及自动合入等待本地改动 `merge.waiting`）。企业微信走 `notifications`（`wecom-cli` `message aibot send`，二维码先 `media upload`）；企业邮箱走 `mail_notifications`（`mail send`，收件人为已绑定成员的企业微信 `userids`，项目群不抄送），开关 `settings.notify_mail_enabled` 默认关闭。
- **入队与派发**：状态写入的同一事务内调用 `notify.enqueue`，按渠道开关、项目事件开关与责任人规则入队（严格遵守操作者本人不收；应收提报人但无有效绑定时兜底转管理员并注明），再由 `notify.wake` 拉起后台派发（每分钟定时任务兜底）。派发持 `notify.lock`，回收崩溃遗留的 `sending` 记录，单表最多 4 轮有界循环并带 `0.25s` 轻量节流。
- **退避与熔断**：普通错误按 30 秒、120 秒、600 秒重试，三次后标失败；通道授权错误（`850003`、`853004`）按 15 分钟退避且 24 小时后放弃，企业无权限（`853006`）立即失败，频控错误短退避 60 秒；上述三类均触发同表本轮熔断并延期剩余记录，互不影响另一渠道。
- **锁外调用与安全**：同步调用 `wecom-cli` 的绑定与测试接口均采用只读鉴权与锁外调用（扫码绑定轮询通过 `candidate_chat_id` 原子占位并带 2 秒会话缓存，前端串行防重入），避免阻塞 SQLite 写锁。邮件在入队时渲染为内联 HTML，提报与 Agent 输出一律转义，收件人/主题/正文均不由网页指定。隔离预览副本（`BUGPILOT_PREVIEW_ID`）不入队也不发送；`wecom-cli` 只从固定受信任路径启动。

## 调度、认领与执行

- **定时与手动调度**：工作台通过 `GET /api/scan-schedule` 查询下次扫描时间（仅向正式实例的已登录用户返回，不读取模型目录）。SQLite `settings` 只保存组合 ID、收藏、间隔与下次到期时间，程序路径、密钥、网络出口和命令参数不由网页指定。`launchd` 每分钟唤醒 Worker，在全局锁内先执行确认后的本地合并，再消费 `run_requests` 手动请求，最后检查定时到期时间（无请求且未到期不领取普通队列，错过多次只补一轮）。`POST /api/projects/{pid}/run` 仅接受管理员对已启用、无阻塞且有 pending Bug 项目的请求，每项目唯一键合并、最多处理 3 单，且不调用 `schedule.take_turn`、不推迟定时轮次。
- **认领、快照与提交**：写事务轮询可执行项目并认领、心跳、异常回收，只回填仍属本次租约的任务，领取时快照当前模型组合。附图提单以 `uploading=true` 创建并暂处待补充，最后一张上传成功后由提交者触发 `retry` 才可入队；提交后新增附件和评论以本轮领取快照为界。跨局域网/外网的仓库共享注册受服务端限制。
- **分权与追溯**：按基线创建 `~/.bugpilot/worktrees/<任务名>/<仓库名>` 与分支 `bugpilot/bug-<项目编号>-<轮次>`（轮次项目级唯一）。不可信提单仅为数据，模型无权直接提交、推送或部署；无本地基线或仓库 Git 异常时暂停，其余由 Agent 带工具修复和验证，由 Worker 受控本地提交并立即记录哈希。提交与写库的极窄间隙若异常退出，保留分支并转人工核查，不自动补交。运行记录只写中文分类原因，Pi 的 JSONL 事件流实时写入数据根 `logs/agent/`（0600，`bugpilot log` 查看，结束追加 stderr 尾部）。

## 预览、合并与 Pi 隔离边界

以下为架构级边界摘要，完整执行流程、守卫机制与校验细则见 [docs/REPAIR.md](REPAIR.md)：

- **Pi 隔离边界**：Pi 进程在沙箱外运行并自行持有 `~/.pi/agent` 凭据，BugPilot 不解析凭据、不注入 API Key、不设代理，仅以 `--no-*` 开关并加载随包守卫扩展调用 Pi。`bash` 工具进入放宽的 Seatbelt 策略（隔离凭据目录、数据根与其他 worktree，仅任务目录/临时目录/缓存与修复分支 Git 数据可写）；文件工具按真实路径限定在任务目录内并拒绝 `.git`；报告经专用 `bugpilot_report` 工具返回。
- **多端预览隔离**：
  - BugPilot 自身单仓工单修复完成后自动排队并由监督进程从 `git archive` 构建快照到 `~/.bugpilot/previews/`（`BUGPILOT_PREVIEWS`），逐表只读脱敏复制当前项目、换发预览专用码并禁用 Agent，独立 Caddy 提供动态 LAN HTTPS。
  - 已登记的单仓 Vue/Vite 项目可由管理员手动启动本机静态预览，配方保存在受管数据根，复用 Web 预览单槽，断网构建并仅在 `127.0.0.1` 托管产物。
  - 单仓小程序项目走独立微信预览阶段与执行器（不占 Web 单槽），支持根单包、标准 npm workspaces 与 `--dir` 子目录工程，隔离构建、可选 `--restore` 只读挂回、`--build-network none|https`、`--watch` 路径过滤与 1–30 `robot` 池出码。
  - Android 安装包预览与微信预览并存：按端登记（`build_configs`，支持可选 `--watch` 路径过滤）、按端排队（`runs.stage='build'` + `build_runs`），每个问题每个端至多一个活动或就绪的运行，停止与重建只作用于所选端；详情接口以 `Preview.platforms` 按端返回，`preview.settle` 统一重算待复测状态与测试版本。单仓库项目的「项目设置」对未登记的预览端紧凑折叠展示本机 CLI 登记命令。
  - 已登记构建配方的 Android 项目由独立执行器（`bugpilot android-worker`，全局串行）从修复提交快照隔离构建：受控联网安装依赖，把登记的被忽略路径只读挂回快照，执行构建命令（这一步可联网并访问本机回环，签名口令对构建命令可读，不承诺无源码外发），最后在断网沙箱内复核包名与签名证书指纹等于登记值才登记为就绪。修复提交改动了依赖清单或 Gradle 构建控制面、多仓库工单一律不予构建。
  - 管理员上传的安装包先流式落到数据根 `apks/`（0700），由 build-tools 在断网 Seatbelt 沙箱内校验包名与签名证书指纹后入暂存（`apk_uploads`），再随「发布复测」在同一写事务挂到发布记录（`apks.run_id`）。下载与二维码沿用会话鉴权，仅项目成员可用；局域网上限 512 MiB，外网入口的 Worker 定长缓冲转发，另限 100 MB。
- **验收后合入基线**：任一预览端就绪或管理员发布复测（写 `stage='release'` 绑定分支与 OID）把 `modified` 推进到 `retest`。项目 `auto_merge` 开启时，`close` 在同事务内核对绑定后排入 `stage='merge'` 队列；Worker 持全局锁执行本地基线更新（未漂移等价 fast-forward，漂移以 `merge-tree` 预检并保留原修复 OID；仅无冲突未暂存文本草稿阻塞时记 `waiting` 自动重试，其余不安全情形转 `manual`），永不推送或部署。

## 项目识别与工具链探测

- **登记行为与多栈只读体检（`detect.py`、`inspect_env.py` 与 `projects.classify`）**：`detect(Path)` 只读识别，不执行仓库代码，拒绝非 Git 工作树、裸仓库与不可解析路径；识别 uni-app（含根 `package.json` 声明的标准 `workspaces` 子包依赖，不重复归类为 Vue）、Vue、React、Go、Python、Android 多模块与 Flutter（含内嵌 Android），收集从 Git 根到请求目录的 `AGENTS.override.md`、`AGENTS.md`、`CLAUDE.md` 与 `.github/copilot-instructions.md`。面向开源引导与外部 AI Agent 的 `inspect_env.inspect_project()`（`bugpilot inspect [--json]`）在此基础上只读扫描单栈、多栈同仓（Monorepo）与子目录工程，对照可信安装源输出五大推荐版本管理器（Node `n`、Java/Gradle `SDKMAN`、Python `pyenv`、Flutter `FVM`、Go `GVM`）的 SDK 诊断。单值版本文件最多读 256 字节，非法声明仅输出诊断信息。仅对可验证的版本与固定工具生成参数数组，复杂声明与其他语言交给人工确认。扫描优先目标路径、工作区和常用子目录，最多选取 48 个目录，超限标记不完整。以只读连接查询已有登记，不改动业务仓库。
- **项目归属与接入授权**。体检与 CLI 按 Git 根匹配主仓和关联仓，优先主仓，仅多个关联项目时不代选。首次登记和实际新增仓库需取得模型数据授权，仓库跨项目共享另行确认。CLI 以 Git 元数据目录身份、真实目标目录和关联记录生成快照，写入前复核。网页提交新增路径与共享项目编号，写事务内按实际归属复核。两端通过 `projects.repository_settings` 统一检查共享、分支、预览和自动合入规则，外网项目禁止共享。保存原始规范目录，重复从根登记和恢复修复时沿用。接入诊断只报告就绪情况，SDK 缺失不改变项目开关。命令契约见[自动化接入](INSTALL.md#自动化接入)。
- **主分支解析**：主分支即本地基线（修复起点与合入目标），默认依次取 `develop`、`master`、`main`，都没有时取 `git branch` 顺序首个本地分支（`bugpilot` 与 `bugpilot/*` 不参与，不看检出分支，不拉远端）。仓库若存在与 `bugpilot/` 命名空间冲突的本地分支 `bugpilot`（忽略大小写），预检直接记为阻塞且拒绝选为主分支。管理员可在项目设置通过 `GET /api/projects/{pid}/branches` 改选并要求各仓库均存在该分支；显式选择在 `resume` 与重复 `init` 时保留，未选择的项目在默认结果变化时 `resume` 暂停。只要存在本地基线分支，`projects.classify()` 一律记为 `verify="agent"` 并清空候选 `checks`/`unverified` 与工具链类 `blockers`，仅保留分支命名空间冲突等 Git 阻塞；缺少基线或 Git 异常时暂停自动修复。
- **宿主机抽象与运行时安全探测（`host.py` 与 `tool_env`）**：`host.py` 集中封装平台探测、桌面服务会话核验、沙箱后端状态与五大版本管理器（含 GVM `~/.gvm/gos/go*/bin` 非交互展开、SDKMAN Java/Gradle/Maven 与 FVM）的统一 `PATH` 目录，作为渐进跨平台边界（当前正式支持 macOS `launchd` + Seatbelt，非受支持环境显式报错而不降级裸跑）。`detect.py` 只采信固定安装布局（n、pyenv、GVM/Go SDK、SDKMAN、FVM、系统与 Homebrew），真实路径须留在对应安装范围内，拒绝指向仓库或外部目录的符号链接，环境变量不能扩大信任范围（`N_PREFIX` 仅优先 `~/.n`、`/usr/local`、`/opt/homebrew`，FVM 仅查 `~/fvm/versions` 与 `~/.fvm/versions`）。能静态识别时不启动程序；必须执行 Node/Python `--version` 时在非项目目录通过 macOS `sandbox-exec` 无网无写沙箱运行，失败不降级裸执行。`tool_env(Path)` 不复制 `HOME`、凭据或代理配置，不切换全局版本，不自动安装或升级运行时与依赖。
- **修复命令的版本选择与托管规范（`guides.py`）**：Pi 进程优先使用 n 缓存的兼容 Node 24。每次修复在实际工作树按 `inspect_env` 的同一套规则选择工具（仓库自身缺少版本声明文件时，可采用 `bugpilot guide set --toolchain` 登记的受信任兜底版本；沙箱环境同时暴露只读的 `N_PREFIX`/`PYENV_ROOT`/`SDKMAN_DIR`），将唯一匹配的工具目录排在隔离命令 PATH 前，按需设置 `JAVA_HOME`、`FLUTTER_ROOT`、Android SDK 目录及 `GOTOOLCHAIN=local`。仓库主分支未跟踪任何标准规范文件（`AGENTS.override.md`、`AGENTS.md`、`CLAUDE.md`、`.github/copilot-instructions.md`）时，可通过本机 `bugpilot guide set` 在 SQLite `repo_guides` 保存托管开发规范（≤ 6000 字符、写入与注入双重凭据拦截，主分支新增规范后自动以主分支为准，隔离预览副本不复制），并用 `bugpilot guide verify` 在主分支 `git archive` 快照与同款 Seatbelt 沙箱中实测验证测试命令并预热包缓存。登记诊断复用跨仓工具选择逻辑，当前提交与登记基线不一致时标记待核对。实际工作树版本可能与当前工作区不同。多个模块要求不同版本、需手动指定深层子目录或扫描被截断时，不保证自动选中。

## 验收隔离

业务项目只做只读识别，不对真实业务仓库启动破坏性测试或测试用 Worker。所有破坏性与闭环测试均使用临时 Git 仓库、独立数据目录（`BUGPILOT_HOME`、`BUGPILOT_WORKTREES`、`BUGPILOT_PREVIEWS`）和隔离端口。测试严格区分单元/替身边界、真实模型（`BUGPILOT_LIVE_TEST=1` / `--live`）、真实网络与多设备手工验收；当前状态记入 `docs/PROGRESS.md`，具体改动、检查命令与验证结果记入提交正文（历史查 `git log`）。
