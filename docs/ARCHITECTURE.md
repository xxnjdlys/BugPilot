# BugPilot 架构与边界

## 运行拓扑

- **进程分工与存储**：CLI 本机直连 SQLite，负责可信的仓库注册与服务管理；Web 只能选择已在本机登记的仓库，不能把任意目录变成执行目标。FastAPI 同源提供预构建 SPA 和 `/api`，SQLite WAL 短写事务；首次启动以单独的 `schema.lock` 串行化 WAL 初始化。数据根 `~/Library/Application Support/BugPilot/`（测试用 `BUGPILOT_HOME`），0700 仅本用户可访问，分离数据库、附件、日志、证书与版本化程序；升级只替换程序和服务定义。
- **双入口隔离与自动重绑**：局域网 Caddy `:8443` → `127.0.0.1:18761`；Cloudflare Tunnel 仅指向 `127.0.0.1:18762`。以不同进程标记入口，不依赖可伪造的代理头，并由 `/api/me` 与 `/api/login` 返回服务端权威的 `entry`（`lan` / `external`）供前端判断局域网与外网能力（不硬编码 `.workers.dev`）。Caddy 只绑定回环和安装时选定的私有 IPv4（证书预先列入该地址），配置保存在数据根 `caddy/Caddyfile`。局域网入口提供免登录的公开根证书引导页 `/cert` 及 `.mobileconfig`/`.crt`/`.cer` 下载（`cert.py` 仅只读固定路径 `root.crt`，绝不访问私钥，外网入口一律返回 404）；另支持通过 `domain.py`（`bugpilot domain`）为自有局域网域名以 DNS-01 签发/续期公开可信真证书并切入 Caddy（私有 IP 与自有域名由 `db.lan_url()` 统一生效）。地址离开本机后，`start`、`restart` 与每分钟定时任务调用安装器 `rebind`：仅当原地址已不在网卡上且当前有私有 IPv4 时，重新探测、校验并原子改写包装脚本与配置，再重启 Caddy 和两个后端，不重装程序，也不改写仍有效的显式绑定。
- **鉴权与内容安全**：外网全站验证 Access JWT 签名、签发方、有效期、受众及邀请邮箱；每次读取（包括图片和运行历史）重新检查项目访问模式与成员。邀请码以散列校验登录，同时在 0700 数据根的私有 SQLite 数据库（0600）中以 `users.code` 保存明文，供管理员在成员列表或 `bugpilot admin` / `bugpilot code` 查看；登录后使用同源 HttpOnly 会话，所有写操作拒绝跨源。附件解码、校正 EXIF 方向、限制大小（10 MiB、2400 万像素、静态 PNG/JPEG/WebP）并按实际透明通道重新编码（无透明通道截图保持 `RGB` 不膨胀为 `RGBA`），文件路径不来自原名；修复暂存阶段在保留原始归档附件不变的前提下，按单轮图片数量自适应生成 `4:4:4` 高清晰度视觉副本供 Pi 读取。
- **外部 AI 助手插件与 MCP 边界（`mcp_server.py` 与 `agent_connect.py`）**：服务端内置零新增依赖的无状态 Streamable HTTP MCP 端点 `POST /api/mcp`（单请求上限 16 MiB 兼容截图 Base64 上传，外网网关 `site.mjs` 同步转发 `Authorization` 与 16 MiB 限额，支持 `bugpilot site --update` 平滑更新已部署网关脚本），强制通过 `Authorization: Bearer <个人邀请码>` 鉴权并拒绝仅凭会话 Cookie 调用（外网入口叠加验证 Cloudflare Access JWT 邮箱一致性），严格复用 `operations.Context` 的项目可见性与管理员权限，仅暴露已登记项目内的问题提报、附图、状态流转（兼容 `platform="static"` 单槽映射）、请求修复与多端预览/直装链接工具，绝不暴露宿主机目录扫描、仓库登记或签名配置。常驻宿主机通过 `bugpilot connect` 将完整 Plugin（`plugin.json` + 双 `SKILL.md` + `bugpilot mcp` 本机 stdio，内存态读取受管管理员码、配置文件零明文密钥）同步到本机各 AI 助手；其他 Windows / Linux / Mac 电脑由已登录成员从 `/api/agent-plugin.zip`（或 `bugpilot connect export`）下载脱敏插件包（不含邀请码与任何私钥，仅局域网自签入口附带公开 `root.crt`），通过纯 Python 标准库 `bugpilot_mcp_bridge.py`（在线优先拉取服务端最新 `tools/list`，离线回退本地目录）与 `install_plugin.py`（含 `--path` 自定义技能目录支持）完成跨平台接入。

## 入口与共享操作

- CLI 保留 `python -m bugpilot` 入口与命令分发。`cli/parser.py` 负责参数，`cli/onboarding.py` 负责接入步骤，`cli/diagnostics.py` 负责状态、体检和清理。平台配置操作由主入口传给向导，导入模块不执行接入或授权。
- HTTP 和 MCP 分别验证会话与 Bearer 凭据。`operations.py` 共用项目范围与角色检查、发布复测、关闭授权及预览操作，`project_views.py` 按角色组装项目与详情。`db.project` 保留原调用入口。项目撤权和团队授权变更通过 `projects.set_grants` 在同一事务内处理成员关系、令牌、待发通知和会话。
- `attachments.py` 先核对身份、问题与数量，再在事务外读取、解码和重编码截图，独占写入私有暂存文件。取得写锁后重新验证身份、成员范围、状态与八张上限。附件、事件和 MCP 最后一张触发的重新排队同事务提交。提交前用硬链接发布文件，失败按文件身份回收。API 启动时只处理符合命名和权限要求的遗留暂存文件，跳过仍被占用的文件，保留已提交引用。请求结果不确定时先核对时间线，重复上传同一图片仍按多张处理。

## 列表与分页

`lists.py` 在每次请求的读事务中按当前入口和用户重算可见范围、计数和筛选结果。保留原有 `GET /api/projects/{pid}/bugs` 和 `GET /api/runs`。问题列表默认每页 10 条（允许 1 至 100 条，网页提供 10、50、100 条/页切换），运行记录分页默认每页 50 条（允许 1 至 100 条）。

- `GET /api/bugs` 可按项目、状态、优先级、提报人和搜索词过滤。按更新时间降序、问题编号降序、项目编号升序排列。网页端按 `page`（1 至 10000）与 `limit` 翻页跳转，MCP 等增量调用方可继续传 `cursor=next_cursor`（末页为空字符串，`cursor` 与 `page>1` 互斥）。提报人选项限于可见范围。可见问题不超过当前每页条数时保留即时本地筛选，更多时由服务端筛选。
- `GET /api/runs/page` 可按项目过滤，按运行编号倒序。下一页传 `before=next_before`，末页为 `null`。工作台只取最近四条，运行中数量按整个可见范围统计。
- 游标只标识排序位置，不授予访问权。页面之间没有固定快照，问题更新后可能移到游标前方。更换筛选条件或核对最新情况时从第一页开始。

在源码根执行 `PYTHONPATH=src:tests .venv/bin/python -c 'from test_lists import benchmark; benchmark()'` 可用临时 SQLite 对比全量和分页首屏。两组样本分别为 2 个项目各 10 条、20 个项目各 500 条问题，每条有一次运行。使用 TestClient、最多 6 个并发请求，预热一次后取 7 次中位数。计入响应体字节与本地 API 耗时，项目目录加载、真实网络和浏览器渲染另计。

## 数据模型与成员权限

- **持久化与项目删除**：项目、仓库、托管开发规范（`repo_guides`）、用户、成员、会话、Bug、事件、附件、运行记录分开持久化，以「项目编号 + 单内编号」定位，状态转换与事件同事务。项目编号单调递增，历史最高值保存在 `settings`，删除后不复用。删除项目在单写事务内按外键顺序清除事件、运行记录、附件记录、Bug、成员关系、待运行请求与托管开发规范（变更关联仓库时同步清理已解绑仓库的 `repo_guides`），删除不再属于任何项目的成员会话与身份（仍被其他项目 Bug 引用的提报人保留），提交后再删除截图和二维码文件；有运行中任务时拒绝。
- **前端架构与设置中心**：前端只依赖 FastAPI 生成的 OpenAPI 契约。页面分为会话壳、工作台（`/`）、跨项目状态筛选列表（`/issues`）、项目列表（`/p/:pid`）、提报表单与图片选择器、详情时间线与复测操作、运行记录（`/runs`、`/p/:pid/runs`）、项目设置表单，以及按「个人 / 管理员」分区的设置中心（`/settings`：个人账号、企业微信通知与局域网证书 `/settings/cert` 对所有人开放；团队成员 `/settings/team`、全局通知 `/settings/global` 与 Agents `/settings/agents` 仅管理员可见，成员直达退回工作台，旧路径 `/agents` 跳转至 Agents 分类）。Pinia 管理共享登录与项目，子组件接收类型化 props 并 emit 意图。
- **成员身份与团队管理**：成员身份按邮箱唯一：`users` 一行是一位成员、持唯一邀请码，`members` 记录其可访问项目。团队接口 `/api/team/*` 与 `/api/agents` 均要求 `Context.require_admin()`。团队名单只列仍保有项目授权的成员；移除收回全部授权并清会话（未被问题引用的身份随即删除，被引用的保留，同邮箱再次受邀沿用并换新码）；保存授权收回项目时清会话，只新增时不打断登录。项目邀请按邮箱复用已有身份。成员尚有其他项目授权时保留原码，所有授权均已收回时换新码。不填邮箱时各建一份。旧库升级时 `db.setup()` 在 `schema.lock` 内把同邮箱重复身份并到最早一份（授权取并集、提报改挂、企业微信绑定缺省时沿用），其余码作废。管理员码不经网页下发。仅正式实例的本机回环请求在无管理员时由 `GET /api/me` 返回首次创建提示头。换码需交互确认，写事务复查已有管理员，避免首次创建并发轮换。

- **凭据与撤权**。项目成员关系同时约束 30 分钟安装链接与 5 分钟 OTA 令牌。签发与读取时核对项目和签发者，撤权、重新授权及身份合并时清理失去授权的令牌，其他成员和项目互不影响。管理员在项目成员列表按需查看单个邀请码。重置会撤销旧会话。便携插件将凭据绑定至已保存的服务端点，详见[插件手册](AGENT-PLUGIN.md)。

## 通知双渠道流水线

- **双渠道共线**：覆盖 19 个生命周期节点（含隔离/静态预览启动失败 `preview.web_failed`、Android 安装包就绪与失败 `preview.apk_ready`/`preview.apk_failed`、iOS 安装包就绪与失败 `preview.ipa_ready`/`preview.ipa_failed`，以及自动合入等待本地改动 `merge.waiting`）。企业微信走 `notifications`（`wecom-cli` `message aibot send`，二维码先 `media upload`）；企业邮箱走 `mail_notifications`（`mail send`，收件人为已绑定成员的企业微信 `userids`，项目群不抄送），开关 `settings.notify_mail_enabled` 默认关闭。
- **入队与派发**。状态写入的同一事务内调用 `notify.enqueue`，按渠道开关、项目事件与责任人规则入队。操作者本人不收，应收提报人无有效绑定时转管理员并注明。提交后由 `notify.wake` 拉起后台派发，每分钟定时任务兜底。派发持 `notify.lock`，单表最多 4 轮，每轮默认取 50 个候选，逐条认领，批内间隔 0.25 秒。领取前、发送前和二维码上传后检查有效期，入队满 24 小时即终止，包括冷却和中断期间。
- **通知撤权**。入队时保存用户编号与原企业微信绑定，项目群单独标识。移除授权、换绑、变更群聊或订阅时，同一事务内取消失效的排队及已认领消息，混合邮件只保留仍有权限的原收件人。每次发送和重试前核对成员资格、原绑定、事件、群聊与渠道，上传二维码后再次核对。旧库缺少收件人身份依据的待发消息取消，已完成记录保留。重新授权不会补发旧消息。外部调用在事务外，已经交给发送程序的消息无法撤回。
- **回执与中断**。解析标准输出和错误输出的 `errcode` 与 `error.code`。仅在正常退出、回执完整且无冲突时确认成功，消息要求 `success=true`，邮件要求非空字符串 `mail_id`。回执缺失、调用超时、结果矛盾或崩溃遗留的 `sending` 均按结果未知终止，避免重复发送。其余未认领记录仍可正常派发。
- **退避**。DNS 等明确失败分别在 30 秒、120 秒后重试，普通失败累计 3 次终止。授权异常（`850003`、`853004`）暂停 15 分钟，企业无权限（`853006`）还会终止当前记录。短时频控暂停 60 秒，`45009` 明确日额度用尽时优先遵守有效的 `retry_after` 秒数，未提供时本地等待 6 小时再试，不推定配额或重置时刻。渠道退避不扣普通重试次数。企业微信和邮件各自在 SQLite 的 `settings` 中保存冷却截止时间与依据，跨批次、新入队和重启均生效。
- **群拒收与诊断**。仅群消息发送明确返回 `93001` 时暂停该群绑定、终止同群排队消息。管理员可解除或更换绑定，重存同群名称或订阅不恢复派发。每个渠道只保留最近尝试、成功和失败的时间、固定分类原因与当前退避信息。管理端和 CLI 不读取旧错误原文，近 24 小时失败数只统计已终止记录。诊断与业务队列分开，后者仍需保存通知内容和原收件人。
- **扫码绑定**。以首次查询到的每个单聊的最新消息时间为基线。只对新增或时间更新的单聊发码，查询后复核绑定有效期，通过 `candidate_chat_id` 原子占位。轮询使用 2 秒会话缓存，前端串行请求。验证码送达未知时保留原码供核验。明确的权限、限流或拒收错误会结束本次绑定，避免轮询反复发码。
- **锁外调用与安全**。同步调用 `wecom-cli` 的绑定与测试接口均采用只读鉴权与锁外调用，避免阻塞 SQLite 写锁。邮件在入队时渲染为内联 HTML，提报与 Agent 输出一律转义，收件人、主题和正文均不由网页指定。隔离预览副本（`BUGPILOT_PREVIEW_ID`）不入队、不发送、不上传媒体。`wecom-cli` 只从 `host.version_manager_bins` 等固定受信任路径启动。

## 调度、认领与执行

- **提报前整理**。管理员在 Agents 中选择 Pi 目录里已就绪的模型，单独保存在 `settings.description_model`，不改修复配置和扫描计划。`/api/projects/{pid}/description-assist` 按项目鉴权，暂停自动修复时仍可用，隔离预览副本内禁用。GET 只返回服务商名称或空值。POST 核对服务商、拦截疑似凭据后，从标准输入向 Pi 传入描述。使用固定提示、关闭工具和扩展、跳过上下文与会话保存，调用限时 8 秒。返回值仅用于预览，不创建问题或修复任务。
- **定时与手动调度**：工作台通过 `GET /api/scan-schedule` 查询下次扫描时间（仅向正式实例的已登录用户返回，不读取模型目录）。SQLite `settings` 只保存组合 ID、收藏、按模型能力向下优先映射的思考档位（默认 `medium`）、单次修复超时分钟数（默认 15，范围 5–30）、间隔与下次到期时间，程序路径、密钥、网络出口和命令参数不由网页指定。`launchd` 每分钟唤醒 Worker，在获取 `worker.lock` 之前先执行预览恢复、通知派发、域名维护与独立 `merge.lock` 下的本地合并队列（不被长耗时修复阻塞）；再在 `worker.lock` 内消费 `run_requests` 手动请求，最后检查定时到期时间（无请求且未到期不领取普通队列，错过多次只补一轮）。`POST /api/projects/{pid}/run` 仅接受管理员在正式实例对无阻塞且有 pending Bug 项目的请求（即使项目已暂停自动修复，也允许按需执行一轮而不改暂停状态；定时扫描与全局 `bugpilot run --all` 仍严格跳过已暂停项目），每项目唯一键合并、最多处理 3 单，且不调用 `schedule.take_turn`、不推迟定时轮次。命令行指定项目运行时仍处理全局合入队列，结果带项目、阶段和运行编号，后续日志按编号定位。
- **认领、快照与提交**：写事务轮询可执行项目并认领、心跳、异常回收，只回填仍属本次租约的任务，领取时快照当前模型组合、思考档位与修复超时上限。附图提单以 `uploading=true` 创建并暂处待补充，最后一张上传成功后由提交者触发 `retry` 才可入队；提交后新增附件和评论以本轮领取快照为界。跨局域网/外网的仓库共享注册受服务端限制。
- **分权与追溯**：按基线创建 `~/.bugpilot/worktrees/<任务名>/<仓库名>` 与分支 `bugpilot/bug-<项目编号>-<轮次>`（轮次项目级唯一）。不可信提单仅为数据，模型无权直接提交、推送或部署；无本地基线或仓库 Git 异常时暂停，其余由 Agent 带工具修复和验证，由 Worker 受控本地提交并立即记录哈希。提交与写库的极窄间隙若异常退出，保留分支并转人工核查，不自动补交。单仓受控合入本地主分支成功（`stage='merge'`、`result='merged'`）落库后，Worker 在数据库锁外调用 `repair.cleanup_merged_repair` 自动回收该已关闭问题的受管隔离工作树（含 `git worktree prune`），并在实时复核问题已关闭、无活跃/等待运行且 `git merge-base --is-ancestor` 通过后以 `git branch -d` 安全删除本次已合入的 `bugpilot/*` 分支（清理异常仅记日志不回滚合入结果，`runs.commits` 仍完整保留提交哈希）；未合入主分支（含多轮重修未合入的旧轮次分支）、`waiting`、`manual`、多仓库项目、未关闭问题及预览副本（`BUGPILOT_PREVIEW_ID`）的工作树与分支均保留不自动清理，历史残留工作树与手工合并后的 `bugpilot/*` 分支继续由 `bugpilot clean [--branches]`（`repair.clean_worktrees`）经二次确认后兜底清理。运行记录只写中文分类原因，Pi 的 JSONL 事件流实时写入数据根 `logs/agent/`（0600，`bugpilot log` 查看，结束追加 stderr 尾部）。

## 预览、合并与 Pi 隔离边界

以下为架构级边界摘要，完整执行流程、守卫机制与校验细则见 [docs/REPAIR.md](REPAIR.md)：

- **Pi 隔离边界**：Pi 进程在沙箱外运行并自行持有 `~/.pi/agent` 凭据，BugPilot 不解析凭据、不注入 API Key、不设代理，仅以 `--no-*` 开关并加载随包守卫扩展调用 Pi。`bash` 工具在 Seatbelt 内运行，隔离真实用户目录、业务检出、服务凭据与控制文件。只对所需工具和运行时授予读取权限，写入限任务、临时目录、受管缓存和修复分支 Git 数据。修复及验证允许 443、DNS 与本机测试服务，阻止访问 BugPilot 的服务端口，保留模型服务与仓库的信任前提；文件工具按真实路径限定在任务目录内并拒绝 `.git`；报告经专用 `bugpilot_report` 工具返回。
- **多端预览隔离**：
  - 项目预览（`/p/:pid/preview`）与问题预览共用按端执行器、运行记录和安装包交付链路。`runs.number` 在项目级网页静态预览、微信、Android 与 iOS 构建时为空，表示项目主分支运行；`install_tokens.number` 随之可空。项目外键与原问题复合外键并存。项目预览不创建问题、不参与复测或合入，来源与权限见 [项目预览](REPAIR.md#项目预览)。
  - BugPilot 自身单仓工单修复完成后自动排队并由监督进程从 `git archive` 构建快照到 `~/.bugpilot/previews/`（`BUGPILOT_PREVIEWS`），逐表只读脱敏复制当前项目、换发预览专用码并禁用 Agent，独立 Caddy 提供动态 LAN HTTPS。
  - 已登记的单仓网页静态项目（支持纯静态直出 `direct`、本地打包脚本 `script` 如 `build.sh`，以及 Vue/React/Vite/Astro/Svelte/Nuxt/Next 静态导出/CRA/uni-app H5 等 `node` 构建，含 `--dir` 子目录与 `--watch` 路径过滤）由 CLI 登记配方并保存在受管数据根（网页可切换启用与自动构建开关），复用 Web 预览单槽；隔离构建（控制面防篡改 + 可选受控依赖安装 + 断网编译）并按登记选择本机 `127.0.0.1` HTTP 或局域网 HTTPS（复用 BugPilot 自签 CA，支持手机扫码复测）托管产物。
  - 单仓小程序项目走独立微信预览阶段与执行器（不占 Web 单槽），支持根单包、标准 npm workspaces 与 `--dir` 子目录工程，隔离构建、可选 `--restore` 只读挂回、`--build-network none|https`、`--watch` 路径过滤与 1–30 `robot` 池出码。
  - Android 与 iOS 安装包预览与微信预览并存：按端登记（`build_configs`，支持可选 `--watch` 路径过滤）、按端排队（`runs.stage='build'` + `build_runs`），每个问题每个端至多一个活动或就绪的运行，停止与重建只作用于所选端；详情接口以 `Preview.platforms` 按端返回（顺序 微信 → Android → iOS），`preview.settle` 统一重算待复测状态与测试版本。单仓库项目的「项目设置」对未登记的预览端紧凑折叠展示本机 CLI 登记命令。
  - 已登记构建配方的 Android 与 iOS 项目分别由独立执行器（`bugpilot android-worker` 与 `bugpilot ios-worker`，各自全局串行）从修复提交快照隔离构建：先在仅放行 443 与 DNS 的沙箱内按锁文件安装依赖（npm `package-lock.json`、Flutter `pubspec.lock` SHA-256 完整性校验及 CocoaPods），复核控制面未变后才把登记的 `--restore` 被忽略路径（以及 iOS 构建所需的登录钥匙串与暂存描述文件）暴露给编译步骤，产物最后在断网沙箱内复核包名 / Bundle ID 与签名证书指纹等于登记值（iOS 同时用 `codesign` 与临时空钥匙串 `security cms` 核验描述文件有效期并拒绝 App Store 分发包）才登记为就绪。修复提交改动依赖清单或 Gradle / Flutter / CocoaPods / Xcode 控制面、多仓库工单一律不予构建。
  - 管理员上传的安装包先流式落到数据根 `apks/` 或 `ipas/`（0700），在断网 Seatbelt 沙箱内校验通过后入暂存（`apk_uploads` / `ipa_uploads`），再随「发布复测」在同一写事务挂到发布记录（`apks.run_id` / `ipas.run_id`，单次发布可同时附双端包且支持按端独立撤回）。直接下载与申请二维码均需项目成员登录。服务已配置局域网地址时，成员从局域网或外网入口都可申请指向局域网 HTTPS 地址的 30 分钟免登单包直装链接（`previews/install_page.py`）。外网入口不提供免登安装页或免登下载。iOS 无线 OTA 安装通过 `ipa_ota_tokens` 仅在局域网 HTTPS 入口签发 5 分钟单运行短期令牌（存 SHA-256 哈希），供无会话 Cookie 的 iOS `appstored` 拉取 `manifest.plist` 与 `.ipa`（支持 `HEAD` 与 `Range`），本机回环 HTTP 与外网入口拒绝签发 OTA 令牌。局域网单次上传上限 512 MiB，外网入口 Worker 定长缓冲转发另限 100 MB。
- **验收后合入基线**：任一预览端就绪或管理员发布复测（写 `stage='release'` 绑定分支与 OID）把 `modified` 推进到 `retest`。普通成员在 `retest` 态确认关闭时，若项目 `auto_merge` 开启且存在与最新修复提交绑定的验收记录，在同事务内排入 `stage='merge'` 队列；管理员关闭问题时始终默认不合入，只要非隔离预览实例且存在单仓库唯一修复提交（`preview.can_merge_on_close`），可在弹窗或接口/MCP 中显式传 `merge=true` 排入本地主分支合入队列（写入管理员确认标记，不受项目 `auto_merge` 开关或预览绑定限制；普通成员禁止传 `merge`）。Worker 持独立 `merge.lock`（`runs.serial_merge` 保证合入之间全局串行，不与 AI 修复的 `worker.lock` 互相阻塞）执行本地基线更新（未漂移等价 fast-forward，漂移以 `merge-tree` 预检并保留原修复 OID；仅无冲突未暂存文本草稿阻塞时记 `waiting` 自动重试，其余不安全情形转 `manual`），并在 `result='merged'` 写事务提交后于锁外自动回收受管工作树与本次已合入的 `bugpilot/*` 分支（详见 [docs/REPAIR.md](REPAIR.md#单仓库合并规则与-worker-恢复)），永不推送或部署。

## 项目识别与工具链探测

- **登记行为与多栈只读体检（`detect.py`、`inspect_env.py` 与 `projects.classify`）**：`detect(Path)` 只读识别，不执行仓库代码，拒绝非 Git 工作树、裸仓库与不可解析路径；识别纯静态 HTML（`static-html`）、uni-app（含根 `package.json` 声明的标准 `workspaces` 子包依赖，不重复归类为 Vue）、Vue、React、Go、Python、Android 多模块、Flutter（含内嵌 Android 与 iOS，不把内嵌 `ios/`/`macos/` 重复归类为独立 Swift 栈，也不把内嵌 `web/index.html` 误归类为 `static-html`）及 Swift/Xcode，收集从 Git 根到请求目录的 `AGENTS.override.md`、`AGENTS.md`、`CLAUDE.md` 与 `.github/copilot-instructions.md`。面向开源引导与外部 AI Agent 的 `inspect_env.inspect_project()`（`bugpilot inspect [--json]`）在此基础上只读扫描单栈、多栈同仓（Monorepo）与子目录工程，解析专用版本文件、`.tool-versions` 与 `(.)mise.toml`，对照多管理器受信任安装源（Node `n`/`nvm`/`fnm`/`Volta`/`mise`/`asdf`/Homebrew、Java/Gradle/Maven `SDKMAN`/`mise`/`asdf`/Homebrew OpenJDK/系统 JVM/Android Studio JBR、Python `pyenv`/`uv`/`mise`/`asdf`/Homebrew、Flutter `FVM`/独立 SDK、Go `GVM`/`mise`/`asdf`/Homebrew）及 Xcode / CocoaPods 输出 SDK 诊断，并按本机实际已装管理器自适应生成补齐动作；`guides.detect_validation_commands` 按 `npm`/`pnpm`/`yarn`/`bun` 锁文件生成验证命令。单值版本文件最多读 256 字节，非法声明仅输出诊断信息。仅对可验证的版本与固定工具生成参数数组，复杂声明与其他语言交给人工确认。扫描优先目标路径、工作区和常用子目录，最多选取 48 个目录，超限标记不完整。以只读连接查询已有登记，不改动业务仓库。
- **项目归属与接入授权**。体检与 CLI 按 Git 根匹配主仓和关联仓，优先主仓，仅多个关联项目时不代选。首次登记和实际新增仓库需取得模型数据授权，仓库跨项目共享另行确认。CLI 以 Git 元数据目录身份、真实目标目录和关联记录生成快照，写入前复核。网页提交新增路径与共享项目编号，写事务内按实际归属复核。两端通过 `projects.repository_settings` 统一检查共享、分支、预览和自动合入规则，外网项目禁止共享。保存原始规范目录，重复从根登记和恢复修复时沿用。接入诊断只报告就绪情况，SDK 缺失不改变项目开关。命令契约见[自动化接入](INSTALL.md#自动化接入)。
- **主分支解析**：主分支即本地基线（修复起点与合入目标），默认依次取 `develop`、`master`、`main`，都没有时取 `git branch` 顺序首个本地分支（`bugpilot` 与 `bugpilot/*` 不参与，不看检出分支，不拉远端）。仓库若存在与 `bugpilot/` 命名空间冲突的本地分支 `bugpilot`（忽略大小写），预检直接记为阻塞且拒绝选为主分支。管理员可在项目设置通过 `GET /api/projects/{pid}/branches` 改选并要求各仓库均存在该分支；显式选择在 `resume` 与重复 `init` 时保留，未选择的项目在默认结果变化时 `resume` 暂停。只要存在本地基线分支，`projects.classify()` 一律记为 `verify="agent"` 并清空候选 `checks`/`unverified` 与工具链类 `blockers`，仅保留分支命名空间冲突等 Git 阻塞；缺少基线或 Git 异常时暂停自动修复。
- **宿主机抽象与运行时安全探测（`host.py` 与 `tool_env`）**：`host.py` 集中封装平台探测、桌面服务会话核验、沙箱后端状态、多管理器（`n`/`nvm`/`fnm`/`Volta`/`mise`/`asdf`/`pyenv`/`uv`/`GVM`/`SDKMAN`/`FVM`/独立 Flutter SDK 与 Homebrew）的统一 `PATH` 与服务 Node 解析，以及严格限制在官方白名单（`pub.dev` 直连超时且未配置代理时自动切 `pub.flutter-io.cn`）的 Flutter Pub 包源探测，作为渐进跨平台边界（当前正式支持 macOS `launchd` + Seatbelt，非受支持环境显式报错而不降级裸跑）。`detect.py` 只采信固定安装布局（各受信任管理器、独立 Flutter 常见根、`/Library/Java/JavaVirtualMachines`、系统与 Homebrew），真实路径须留在对应安装范围内，拒绝指向仓库或外部目录的符号链接，环境变量不能扩大信任范围（`N_PREFIX` 仅优先 `~/.n`、`/usr/local`、`/opt/homebrew`，`FLUTTER_ROOT` 经合法目录与符号链接校验）。能静态识别时不启动程序（JDK 静态读取 `release` 文件）；必须执行 Node/Python `--version` 时在非项目目录通过 macOS `sandbox-exec` 无网无写沙箱运行，失败不降级裸执行。`tool_env(Path)` 不复制 `HOME`、凭据或代理配置，不切换全局版本，不自动安装或升级运行时与依赖。
- **修复命令的版本选择与托管规范（`guides.py`）**：Pi 进程优先使用任一受信任管理器或 Homebrew 中的兼容 Node 24（`>=24.20.0 <25`）。每次修复在实际工作树按 `inspect_env` 的同一套规则选择工具（仓库自身缺少版本声明文件时，可采用 `bugpilot guide set --toolchain` 登记的受信任兜底版本；沙箱环境同时暴露只读的 `N_PREFIX`/`PYENV_ROOT`/`SDKMAN_DIR`），将唯一匹配的工具目录排在隔离命令 PATH 前，按需设置 `JAVA_HOME`、`FLUTTER_ROOT`、Android SDK 目录及 `GOTOOLCHAIN=local`。仓库主分支没有有效的非空规范文件（`AGENTS.override.md`、`AGENTS.md`、`CLAUDE.md`、`.github/copilot-instructions.md`）时，可通过本机 `bugpilot guide set` 在 SQLite `repo_guides` 保存托管开发规范（≤ 6000 字符、写入与注入双重凭据拦截，主分支新增规范后自动以主分支为准，隔离预览副本不复制），并用 `bugpilot guide verify` 在主分支 `git archive` 快照与同款 Seatbelt 沙箱中实测验证测试命令并预热包缓存。登记诊断复用跨仓工具选择逻辑，当前提交与登记基线不一致时标记待核对。实际工作树版本可能与当前工作区不同。多个模块要求不同版本、需手动指定深层子目录或扫描被截断时，不保证自动选中。

- **只读诊断**。`inspect`、`doctor` 和其他只读命令不初始化数据库，不执行升级或写入 Pi 目录快照。诊断、修复与预览共用可信工具候选并按任务匹配版本。安装器预检和后台受管路径见[安装说明](INSTALL.md)，规范选择与截断见[修复流程](REPAIR.md)。

## 验收隔离

业务项目只做只读识别，不对真实业务仓库启动破坏性测试或测试用 Worker。所有破坏性与闭环测试均使用临时 Git 仓库、独立数据目录（`BUGPILOT_HOME`、`BUGPILOT_WORKTREES`、`BUGPILOT_PREVIEWS`）和隔离端口。测试严格区分单元/替身边界、真实模型（`BUGPILOT_LIVE_TEST=1` / `--live`）、真实网络与多设备手工验收；当前状态记入 `docs/PROGRESS.md`，具体改动、检查命令与验证结果记入提交正文（历史查 `git log`）。

### Linux 宿主可行性

在维护者控制的 Linux 测试机上以普通用户运行 `sh tests/linux_host.sh`。脚本在独立临时目录验证 Git 工作树与基线隔离，使用限时 systemd 用户单元测试启动、切版重启、回退和数据保留。随后以 `bwrap` 验证基线只读、私有哨兵不可见、输出可写以及独立网络命名空间只有回环接口。退出时按工作目录核对并清理单元和临时文件。

三项都通过才返回 0。缺工具或任一检查失败返回非零，不能降级到无隔离执行。脚本只运行固定样例，不接收项目路径，不安装软件，不随发行包分发。通过也只代表该机器满足这些前置条件。正式宿主仍限定 macOS，Linux 上的真实升级与恢复、守卫、凭据和断电重启需另行验收，不承诺 iOS 构建。

### 预览与通知的扩展条件

[静态导出规则](REPAIR.md#状态流转与验收绑定)保持不变。原生包管理器需分别验证受信任的工具版本、冻结锁、生命周期钩子、缓存隔离和断网失败。动态预览需独立验证进程回收、网络与端口限制、身份隔离和停止后撤权。现有预览不为此开放代理。

通知目标仍限已授权的企业微信与邮件，企业微信标识不能填回调 URL。若有通用 Webhook 需求，先单独验证接收方授权、目的地址限制、最小化载荷、签名密钥托管、重试去重与撤权。网页、微信、Android、iOS 均需回归就绪和失败事件的个人、群组与邮件路由。

### 修复队列测量与回放

在源码根用指定版本执行 `PYTHONPATH=src .venv/bin/python tests/test_queue_study.py`。临时 SQLite 同时放入四个可领取项目各三单，其中两个项目共享一个仓库。用真实的 `worker.claim` 和 `finish` 逐单处理，固定的 Python 编译样例代替修复。不读取常驻实例，不启动并行 Worker，也不调用模型或外发通知。

- 实测等待从整批可领取到领取事务返回，含领取开销。报告等待中位数、最近秩 P95（12 单时即最大值）和总耗时。CPU 是样例子进程的累计用时，内存是其中最大的单进程峰值 RSS。
- 回放仅使用领取后到完成的耗时，按项目轮转、优先级和编号选择任务。同项目或有共同仓库的任务互斥，峰值内存按整段任务占用。对比单槽、同预算双槽及双预算双槽。回退时先排空已有任务，再按串行游标继续。
- 只在回放组之间比较。它假设并行不改变耗时，忽略扫描间隔、定时领取延迟、每轮上限、手动指定项目和共享资源争用。实际样本应按 Git 公共目录归并仓库，分开计算不可领取、等待调度及因其他任务占用而排队的时间。只有持续排队且模型配额、CPU、内存、磁盘与缓存隔离都满足要求，才考虑改变全局串行策略。
