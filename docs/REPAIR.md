# 本地修复执行器、隔离预览与合入基线

`bugpilot.repair.repair()` 由串行 Worker 调用，不负责认领任务、敏感提单预判或直接写库。

- **阶段与输出**：阶段事件依次为 `prepare`、`agent`、`validate`、`commit`（旧记录里的 `codex` 为历史阶段名），提前退出时后续阶段不出现。结果为 `modified`、`more` 或 `manual`，附分析、摘要、逐条验证记录、`仓库名: 提交哈希` 与脱敏错误；需要本机解阻的错误可附 `blocker`。每成功更新一个本地分支调用一次可选 `on_commit(提交字符串)` 供 Worker 持久化部分进度。
- **日志与耗时**。用 `bugpilot log [编号]` 查看活动，加 `-f` 实时跟随。新修复在数据根的 `logs/agent/run-<编号>.log`（0600）只记已知工具名、报告状态和退出码，省略命令参数、文件内容、模型消息及原始错误。Pi 标准输出仅用匿名临时文件解析，标准错误丢弃。工单文字、规范、报告和错误信息均检查常见凭据格式。运行记录另存校验后的摘要、验证说明、工具统计与阶段耗时。
- **清理与轮换**。历史日志可能含完整事件或标准错误，构建日志和备份也可能含项目数据。读取时逐级拒绝链接跳转，只接受当前用户的单链接普通文件。终端过滤不能清理原文件。限制数据根和备份访问，勿直接转发日志。按本机留存要求核对运行编号，确认任务结束且无需保留后再由管理员清理对应旧日志与备份副本。怀疑凭据泄露时先在服务商侧吊销并轮换，再更新本机授权。

## 提单预检与单次确认

Worker 在选择模型前检查提单和最近 15 条评论、重新排队说明及复测打回记录。命中敏感词时转入「待人工确认」。例如“隐藏退款按钮”也会命中“退款”。只有最近一次修复在这一步停下，正式实例的管理员才能在问题详情核对原文，点「确认风险，允许 AI 修复」并确认一次。普通重新排队和 MCP 操作均不授予此权限。

确认后按正常队列调度。服务端保存确认人和所审核的版本，时间线记录确认与使用情况。领取时在同一写事务内消耗授权，复核管理员身份、拦截记录、项目仓库、问题内容、反馈与截图。领取前新增评论或截图会使确认失效。退出队列、运行中断或重试均不沿用授权。该操作只放行提单预检，仍执行模型可用性、隔离、代码禁区、凭据与提交检查，合入规则不变。

## 工作树与本地提交

- **基线与目录**：原仓库使用登记的主分支（本地基线）：默认依次取 `develop`、`master`、`main`，否则取 `git branch` 顺序首个本地分支（`bugpilot` 与 `bugpilot/*` 不参与，不看检出分支；若存在同名 `bugpilot` 分支则预检阻塞并提示重命名）；管理员可在「项目设置」改选（`projects.main_branch`，空串表示默认），多仓库项目的每个仓库都必须有该分支。工作树位于 `~/.bugpilot/worktrees/<task>/<repo>`（测试可设 `BUGPILOT_WORKTREES`），`~/.bugpilot` 与 `worktrees` 须为当前用户独占真实目录（0700、拒绝符号链接）。多仓库须在同级物理父目录下且目录名不冲突，保留 `../<repo>` 相对访问。修复阶段每次新建 `bugpilot/...` 分支与任务目录，不复用或删除既有工作树（仅当 `worktree add` 尚未检出任何内容且任务目录为空时回收空壳目录；受控合入成功后的自动回收见下文[单仓库合并规则与 Worker 恢复](#单仓库合并规则与-worker-恢复)）；早期 `codex/bug-*` 分支保持原样，不迁移、不删除，合入回写亦不识别。
- **Git 安全限制**：拒绝符号链接、子模块、共享对象路径、禁止的 Git 本机配置及 macOS 路径折叠冲突。原 checkout、index 和现有分支不变（Git 仅在原 `.git` 中写入工作树、专用引用与必要对象）；禁用 hooks、外部传输、自动维护和签名，不执行推送、合并、部署或发布。
- **统一 Agent 路径与依赖写时复制预热**：所有仓库走同一条 Agent 路径，登记里的 `checks`（含旧版 `verify="checks"`）不再执行也不传给 Agent，提示词指导 Agent 在前 1–2 轮合并并行只读检索（`grep`/`find`/`read`）、按改动范围匹配最小充分验证命令。工作树检出后，`repair._preseed_worktree_dependencies()` 在 macOS APFS 上对基线与原工作区 `package.json` 及锁文件字节完全一致且无越界符号链接的根目录与常见子目录 `node_modules`，执行写时复制（`cp -cR`）并在提示词载荷 `preseeded_node_modules` 中标记，让 Agent 直接复用而跳过耗时的全量 `npm ci`；同时按 `pubspec.lock` SHA-256 校验克隆宿主 `~/.pub-cache/hosted` 包、按 `gradle-wrapper.properties` 克隆已就绪的 Gradle Wrapper 分发包至 `~/.bugpilot/cache`。
- **规范来源**。`bugpilot guide show` 与隔离修复按仓库根到 `guide_dir` 的顺序检查主分支跟踪的 `AGENTS.override.md`、`AGENTS.md`、`CLAUDE.md`、`.github/copilot-instructions.md` 及已登记的规范。跳过空白、超过 32 KiB、二进制、非 UTF-8 和含疑似凭据的文件。没有可用仓库规范时才回退到本机托管规范，托管内容也须有效且不超过 6,000 字符。仅工作区里有的文件无法参与修复。
- **多仓输入**。单份自动输入最多 6,000 字符，合计最多 96,000 字符。先为每个有规范的仓库分配第一份，再轮流加入其他规范。最多 16 份，多于 16 个仓库时放宽份数到仓库数，总字符预算不变。逐仓的 `guide_status` 标明来源、截断及遗漏路径，选择单仓查看时也按整个项目估算。修改前须补读未完整输入的已跟踪规范。托管规范无法从工作树补读。提交前依据本轮实际输入核对所有改动仓库，任何一个所用的托管规范不完整就整单转人工，仅未改动的仓库有缺失时不影响其他仓库。
- **接入预演**。经授权后，`bugpilot guide verify` 在主分支 `git archive` 临时快照与同一套 `isolation.bash_profile`、`bash_env` 中预演验证命令并预热包缓存。预演命令不能读写原仓库。

## Pi Agent 与边界

- **进程与凭据边界**：修复 Agent 统一为 Pi（`@earendil-works/pi-coding-agent`，`PATH` 中的 `pi` 或受信任 Node 管理器 `n`/`nvm`/`fnm`/`Volta`/`mise`/`asdf`/Homebrew 中的 `pi`，由 node 启动）。Pi 进程在沙箱外运行：凭据（`~/.pi/agent/auth.json`）、模型目录（`pi --list-models`）与服务商连接全部交给 Pi，BugPilot 不解析凭据、不注入 API Key、不设代理。`agents.ready()` 仅执行 `pi auth check --provider X --json --no-refresh`，从不取凭据也不刷新 OAuth。目录与离线等全局选项须通过 `PI_CODING_AGENT_DIR`、`PI_OFFLINE=1` 环境变量传入（放在 `auth` 子命令前的 CLI 参数会导致 Pi 无法识别子命令）。各服务商一律平等，就绪即可列出和调用。
- **固定调用参数与多图视觉缩放**：`--agent-dir ~/.pi/agent --mode json --print --no-session --no-extensions --no-skills --no-context-files --no-prompt-templates --no-mcp --no-approve --offline --thinking <档位> -e bugpilot_guard.ts --tools read,grep,find,ls,edit,write,bash,bugpilot_report --provider P --model M @附件…`，提示词经 stdin 传入；用户 settings 中的 packages、skills、全局 AGENTS.md、MCP 与扩展均不加载。`agents.py` 通过离线查询 Pi 本地 `ModelRuntime`（不读取 `auth.json`）识别各模型真实支持的思考档位，默认档位为 `medium`，当前模型不支持所选档位时按优先向更轻档位降级（`medium → low → minimal → high → off`）映射，避免静默升入慢速重度推理。图片由 Pi 进程读取（不在沙箱内），BugPilot 保留原始归档附件不变，在暂存给模型前按单轮图片总数（`1–2` / `3–4` / `5–8` 张）自适应缩放并优选 `4:4:4` 全色度 JPEG（`subsampling=0`）或优化 PNG，对手机长滚屏截图单独保护短边（`>= 640px`、长边 `<= 2000px`）以确保 UI 文字与 1px 细节清晰。
- **守卫扩展四项职责（`src/bugpilot/pi/bugpilot_guard.ts`）**：
  - `bash`：每条命令通过 `/usr/bin/sandbox-exec -f <profile> /bin/bash -c <命令>` 执行，环境变量用白名单整体替换，默认单命令超时 180 秒（上限 420 秒，超时即终止并返回非交互修正提示），命令留在 Pi 进程组内，本轮结束统一清理。
  - 文件工具（`read`、`edit`、`write`、`grep`、`find`、`ls`）按 Pi 规则归一化路径，再逐层检查已存在的路径分量。只能访问当前任务，拒绝 `.git`（不区分大小写）、符号链接、多个硬链接指向的文件和特殊文件。
  - 直接启动浏览器拦截：拒绝启动浏览器应用包可执行文件（`Contents/MacOS`）、浏览器命令（`google-chrome`/`chromium`/`chrome-headless-shell`/`safaridriver` 等）与打开浏览器/网址的 `open`（沙箱内读不到登录钥匙串会导致「Keychain Not Found」弹窗卡死一轮）；仅作参数的浏览器名不受影响。此为常见写法绊线，非硬边界。
  - `bugpilot_report` 与收尾软预算：`bugpilot_report` 是 Agent 唯一结束方式，参数（`status`、`analysis`、`summary`、`verification`、`subjects`）即报告，`terminate` 阻止后续模型请求；当轮次接近软上限（30 轮）或剩余时间接近单次修复时限时，守卫自动向工具结果追加收尾提醒，引导 Agent 立即汇总已验证结论并调用 `bugpilot_report`。
- **Seatbelt 策略与环境白名单**：
  - 仅适用于可信宿主、可信项目和受控缓存。缺少可用的 macOS Seatbelt 即停止。命令默认看不到真实主目录、凭据目录、BugPilot 数据根、其他任务及预览、原工作区和系统共享临时目录。例外包括当前任务、受支持的工具链目录、Playwright 浏览器缓存、Gradle 依赖只读缓存、已授权仓库的 Git 元数据及必要的祖先目录元数据。
  - 按项目声明使用选定的 JDK（`JAVA_HOME`）和 Flutter SDK（`FLUTTER_ROOT`），多模块版本冲突时按模块指定。只读放行 SDKMAN 初始化脚本、运行库、候选和平台信息，以及 FVM 启动器、FVM 全局包与已安装版本。私人配置和其他全局 Dart 包保持隐藏。缺少受支持的工具链或命令依赖被拒时，记录未验证项，禁止为此关闭隔离或改用未授权版本。
  - 写入仅限当前任务、会话临时 HOME 与 TMPDIR、`/dev`、受管包缓存、原仓库 `.git` 下的 `objects`、`worktrees`、`refs/heads/bugpilot` 及对应分支日志。受信任 Flutter SDK 只按精确路径放行 `bin/cache/{engine.stamp,engine.realm,lockfile}` 的启动写入。
  - 网络允许出站端口 443、53、系统 DNS 解析，以及本机地址的测试监听和连接。Seatbelt 的本机地址包括本机各网卡。额外拒绝到本机 BugPilot API、局域网入口和外网入口配置端口的连接。禁止 Apple Events 及一组宿主操作工具。命令仍可读取不少系统文件、启动子进程并使用上述端口联网，不能把此策略当成断网环境。
  - 环境变量为白名单：临时 `HOME`/`TMPDIR`，不加载用户/系统 Git 配置，无 Git 凭据和 SSH 密钥；默认注入 `CI=true`、`CONTINUOUS_INTEGRATION=true`、`npm_config_yes=true` 与 `PW_TEST_HTML_REPORT_OPEN=never` 防止测试监听模式或交互确认挂死；各包管理器缓存（`npm_config_cache`、`PIP_CACHE_DIR`、`GOMODCACHE`、`GOCACHE`、`GRADLE_USER_HOME`、`PUB_CACHE`、`CP_HOME_DIR`、`XDG_CACHE_HOME`）指向持久的 `~/.bugpilot/cache/<工具>`（0700，跨轮复用、不进 Git），同时在宿主存在 `~/.gradle/caches/modules-2` 时只读暴露 `GRADLE_RO_DEP_CACHE`。暴露只读的 `N_PREFIX`、`PYENV_ROOT`、`SDKMAN_DIR` 与 `FVM_CACHE_PATH`；Flutter 项目自动注入 `PUB_HOSTED_URL`/`FLUTTER_STORAGE_BASE_URL`（官方 `pub.dev` 握手超时且无代理时回退至官方镜像 `pub.flutter-io.cn`），并在临时 `HOME/.config/flutter/settings` 显式锁定匹配的 `JAVA_HOME`（避免 Flutter CLI 误选 Android Studio 自带的高版本 JBR）。`NODE_PATH` 指向全局 `lib/node_modules`，`PLAYWRIGHT_BROWSERS_PATH` 指向服务用户的 `Library/Caches/ms-playwright`；界面截图验证仅限可直接到达的网页或仓库自带浏览器检查（最多尝试 2 次失败即止损，且只用 Playwright，自带 `--use-mock-keychain`），小程序、原生端与需登录/引导/多步状态的页面以仓库静态/单测/构建检查及 BugPilot 预览复测为准。
- **已接受的残余风险与已知边界**：
  - Pi 与文件工具运行在命令沙箱外。路径检查与读写分两步，仍有并发替换路径的风险。不要在同一宿主运行来源不可信的项目。
  - 提单、评论、图片与仓库材料均视为不可信数据，仓库约定文件经脱敏筛选后入提示词（非通用防泄漏工具，截图须先脱敏）。
  - 钥匙串被拒导致依赖签名身份的构建会失败；本机代理及其他本地服务可达，若 Agent 另行取得凭据仍可能推送；Pi 的 find/grep 离线依赖服务 `PATH` 上的 `fd`。
- **工作树收集、禁区与敏感校验**：Agent 结束后以 Git 状态为准：Agent 自行提交过的先 `reset --soft` 回基线再收集改动。满足以下任一条件则该仓库不提交、转人工：
  - BugPilot 自身仓库（基线跟踪 `src/bugpilot/repair.py`）触及 `repair.py` 中 `_PROTECTED` 唯一定义的禁区路径。按完整路径匹配，忽略大小写。业务仓库同名文件不受该清单限制。迁移安全实现前须先保护新路径，更新覆盖测试并确认运行中的守卫已生效。
  - 命中 `_SENSITIVE` 路径（`settings` 已移出词表；`.d.ts` 与 CSS/SCSS 经 `_INERT` 豁免路径名检查）或改动 `pubspec.yaml`/`pubspec.yml`：仅对基线已跟踪的 `pubspec.yaml`/`pubspec.yml`（仅顶层第 0 列 `version:` 单行变更合法 SemVer 且其余行字节一致）与非敏感目录下的 `package.json`（严格 JSON 解析无重复键、仅顶层 `"version"` 变更合法 SemVer 且其余键值完全一致）放行，其余依赖/脚本/钩子等改动均拒绝并转人工；
  - 命中疑似凭据。新文件查全文，已跟踪文件查相对基线的新增行。顶层 `docs/` 和测试目录仍检查完整令牌、私钥等高可信格式，允许普通赋值示例。顶层文档另允许简短、无专用前缀的模拟 `sk-` 示例。其他文件还检查敏感键值赋值。内容检查不能代替人工脱敏。
  - 包含符号链接、超过 5 MiB 的文件或超过 500 个路径。
  - `__pycache__`、`.DS_Store`、日志等构建残留不纳入提交。其余改动由 BugPilot 按路径暂存并在 `bugpilot/…` 上做一次单父本地提交（主题取自 `subjects`，清洗反引号/`*`/空白与控制字符并截断至 72 字符，缺省为 `Fix BugPilot ticket`；正文固定「BugPilot 自动修复，未经独立验证」）。暂存后若仍有未纳入改动则保留现场并暂停项目；多仓库无原子事务，后续仓库失败时标 `manual` 并保留已成功哈希与工作树。
- **报告约束与失败分类**：
  - 报告由 Pydantic 校验：`status` 仅限 `modified`/`more`/`manual`；分析、摘要、每条验证与每条提交主题各 ≤ 4000 字，验证 ≤ 20 条，含疑似凭据视作无报告。提示词要求全程简体中文纯文本、先给结论不寒暄、代码/命令/路径/报错保持原文、每条验证带完整命令和结果；`subjects` 按仓库名各一行并遵循仓库提交约定（默认简体中文、不含工单号与句号）。未声明 `modified` 时工作树改动不提交；运行记录标注「未经独立验证，由 Agent 自行修复和验证」及截断至 300 字的自述验证清单。
  - 失败只记中文原因：Pi 非零退出或事件流服务商报错（如 401 时退出码仍为 0，或自动重试耗尽 `auto_retry_end.success=false`）记「Agent 未能完成：…」；超过配置的修复时限（默认 15 分钟，可在 5–30 分钟调整）记超时（先 SIGTERM 10 秒后 SIGKILL）；未调用 `bugpilot_report` 记「Agent 没有调用 bugpilot_report 提交报告」。上述异常中断、未调用 `bugpilot_report` 或报告校验失败时，即便工作树留有未完成改动也绝不自动提交或标为 `modified`，而是保留工作树现场并转 `manual` 供人工查看或重试；结束时统一结束 Pi 进程组，不留后台残留进程。

## 项目预览

管理员在「项目预览」按端启动网页静态预览、微信测试出码、Android APK 或 iOS IPA 构建。只支持已登记并启用对应构建配方的单仓库项目。不要求有问题、启用自动修复或开启自动构建，不应用修复后的 `--watch` 过滤。启动、重新构建、取消任务、停止和移除仅限管理员。

- 在网页上，项目成员和管理员都可以「刷新预览码」。仅限已启用、已就绪且仍匹配主分支的微信测试构建。刷新复用当前构建包和运行编号，成功时替换所有成员看到的二维码，失败时保留旧码。距上次成功出码或刷新请求须满 60 秒。生成或刷新前均须确认向微信发送测试包。移除当前预览会清理本机产物，无法撤回已发往微信的包或已保存的二维码。
- 成员提交的刷新请求在处理期间绑定发起人。收回项目权限时，同一事务取消该成员在本项目的待处理请求，重新授权不会恢复。执行器在外发前和替换二维码前复核成员权限及请求时间。已经交给出码程序的请求无法撤回，迟到的结果不会替换旧码或影响后续请求。
- 网页使用 `GET /api/projects/{pid}/preview?include_progress=true` 获取进度和可用操作。成员只看到共享端，当前主分支头和仓库诊断仅管理员可见。成员调用 `GET /api/projects/{pid}/runs/{run_id}/log` 仅可读取各端当前可见项目预览的脱敏摘要，包含时间、阶段、结果和分类原因。不可读取脚本输出、历史运行、仅本机预览或问题日志。MCP 的项目预览操作和日志仍仅限管理员。
- 默认 `GET /api/projects/{pid}/preview` 只给成员返回已就绪产物。`POST` 在写事务内按端核对 `expected_run_id`（首次为 `null`），启动还须匹配 `expected_commit`。网页取消、停止或移除时还会回传确认时的 `expected_status`，状态变化则返回 409，保留当前产物，需重新确认。未传此字段的旧客户端仍按运行编号核对。只接受本机登记的分支，不允许指定任意仓库、分支或构建命令。主分支变化时，已就绪的产物仍标明原始来源，旧微信码须由管理员重新构建。
- 执行器从固定提交归档，领取后及就绪前复核主分支与提交，微信外发前再次检查。主分支本身即基线，允许首次提交和合并提交，不做下文针对修复增量的父提交差异比较。其余隔离、受控挂回、控制面复核、签名校验与下载鉴权均与同端问题预览一致。
- 停止或重新构建只针对本项目对应端。网页静态预览与问题的 Web 预览共用一个运行位置，占用时需要等待或由管理员先停止旧预览。运行记录、登录扫码链接指向 `/p/{pid}/preview`，不写问题时间线或发送问题通知，不作为下述验收凭证。

## 隔离预览与验收后合并

每个项目拥有独立的「确认后自动合入本地基线」开关（`projects.auto_merge`，默认关闭；首次微信登记经管理员确认可开启；仅从缺少开关的旧库迁移时保留 BugPilot 自身项目的合入行为）。普通成员在待复测态确认关闭时，须同时满足项目已开启自动合入且存在验收凭证（BugPilot 自身隔离预览、本机静态预览、微信小程序预览、Android 安装包预览、iOS 安装包预览，或管理员「发布复测」绑定的测试版本）；管理员关闭问题时始终默认不合入。普通修复只要存在单仓库唯一修复提交即可按次显式选择合入本地主分支，无需先开启项目开关或绑定预览。冲突修复须经原提报人重新验收。多仓库工单仍转人工合并。

合入目标为项目主分支（即修复工作树起点）：在「项目设置」改选主分支后，之后领取的修复从新主分支创建并合回新主分支；已有修复分支与验收记录按领取基线校验（新主分支不是领取基线后代时转人工）。显式选择在 `resume` 和重复 `init` 时保留；未选择项目在默认解析结果变化时 `resume` 暂停提示重新 `init` 或改选；旧库升级按默认重算。

### 预览执行与产物恢复

四端共同使用监听路径判定。静态网页保留独立的单槽、断网构建与托管规则。微信、Android、iOS 共用运行认领、心跳与撤权检查，微信独立处理出码、刷新和外发。Android 和 iOS 共用构建恢复和受控的文件收取，按目录逐级检查路径，不沿符号链接读取。各端的签名、身份校验、构建网络和安装权限分别执行。

管理员上传 APK 和 IPA 时，读取请求体和离线检查都在数据库事务外。写入前复核当前管理员、项目、仓库与签名登记。暂存和发布在同一受管目录创建硬链接，提交成功后清理来源，失败仅回收本次目标。双端发布的任一端失败时，保留原暂存凭证，可在有效期内重试。上传中断后，下次同端上传会核对数据库、暂存名称和文件身份，清理过期或失去关联的文件。构建中断恢复时只回收能确认属于对应运行且没有安装包绑定的产物。

### 状态流转与验收绑定

```text
modified ──修复完成自动启动预览（仅 BugPilot 自身；管理员可手动启动）──▶ modified(starting)
                                             ├─ 构建/健康检查失败 → modified + failed
                                             └─ 就绪 → retest(ready)
modified ──管理员发布复测（任意项目，可附 Android / iOS 安装包）──▶ retest，写 release 记录绑定修复提交
retest ──带新安装包的发布复测（替换管理员上传的包）──▶ retest，对应端的旧包（或单端旧发布）作废
modified ──微信出码或 Android / iOS 构建就绪（任一端）──▶ retest，测试版本取最近就绪的一端
retest ──提报人二次弹窗确认 close──▶ 项目开关已开且已绑定验收？──是──▶ closed + merge(queued) ──Worker──▶ merged / waiting（无冲突草稿自动重试） / manual
                                                          └─否──▶ closed，修复分支留给人工
任意可关闭态 ──管理员二次弹窗确认 close──▶ 默认不合入（保留修复分支）；单仓有唯一修复提交时可显式选 merge=true ──▶ closed + merge(queued) ──Worker──▶ merged / waiting / manual
       └─reopen─────────────────────────▶ pending，停止全部预览，不合入
```

- **受管 `node_modules` 写时复制快照复用（`previews/shared.py`）**：BugPilot 自身隔离预览、网页静态预览（`node` 模式）、微信小程序预览与 Android 隔离构建在首次沙箱 `npm ci` 成功并校验无越界符号链接后，按「预览端 + 项目编号 + Node 版本 + 锁文件与清单 SHA-256」在 `~/.bugpilot/cache/nm-snapshots/` 保存 APFS 写时复制快照（每作用域 LRU 最多保留 2 份）；锁文件未变时下一轮预览直接克隆恢复并复核符号链接边界，跳过重复 `npm ci`（克隆异常自动回退完整 `npm ci`）。
- **BugPilot 自身隔离预览（`preview.py`）**：限单仓库、最新修复有唯一裸 OID 的工单。修复进入 `modified` 后 Worker 自动排队并唤起监督进程（管理员可手动启动/重试），从 `git archive <fix_oid>` 在 `~/.bugpilot/previews/`（`BUGPILOT_PREVIEWS`）构建快照与脱敏数据库（逐表只读复制当前项目，不复制 sessions/settings/run_requests/正式码，换发预览专用码并禁用 Agent）。分支头变化、依赖清单变化、缺少 Node.js `>=24.20.0 <25` 或不安全路径均失败。构建复用 `isolation.bash_profile`/`bash_env`，应用禁止主动外连，独立 Caddy 提供动态 LAN HTTPS，Cookie 独立；单槽运行，关闭/打回/停止/崩溃或本机停服（`preview-stop`）均清理进程与凭据；宿主机局域网 IP 换址、服务重启、自有域名/证书续期或活跃进程异常退出时由 `preview-rebind`（及定时任务只读巡检 `lan_binding_stale()`）自动停止旧绑定预览并按新绑定重建（工单多端并存处于 `retest` 态时亦允许重新入队）；预览副本（`BUGPILOT_PREVIEW_ID`）内自动合入强制关闭。
- **网页静态预览（`previews/static.py`）**：单仓库网页项目显式登记配方，与 BugPilot 自身预览共享单槽，支持三类模式：`direct`（纯静态 HTML 免构建直出）、`script`（断网 Seatbelt 沙箱运行登记脚本如 `build.sh` 并校验产出目录）与 `node`（Vue/React/Vite/Astro/Svelte/Nuxt/Next 静态导出/CRA/uni-app H5 等，支持 `--dir` 子目录、受控 443+DNS 或离线依赖安装、安装后复核控制面防篡改、保留 `package.json` 纯顶层合法 SemVer `version` 放行，以及默认断网编译）；修复提交篡改登记的构建脚本或 Node 构建/依赖控制面时拒绝自动构建。产物净化复制并校验 `index.html` 后，按配置以仅本机 `127.0.0.1` HTTP（链接仅管理员本机可见、不入共享摘要）或局域网 HTTPS（复用 BugPilot 自签 CA，项目成员可见并提供 `/preview/qr.png` 手机扫码复测，随宿主机停服自动清理并在局域网 IP 换址、自有域名/证书变更或异常退出时自动重绑重建）托管，支持 `spa`/`no-spa`、标准/严格 CSP、修复后自动构建（单槽空闲时自动拉起，被占用记时间线提示手动启动）、`--watch` 路径过滤与管理员查看脱敏构建日志（`logs/static/run-<编号>.log`）。旧式 `static_preview` 配置保持原离线 `vite build` 与本机回环行为兼容。使用步骤见 [docs/INSTALL.md](INSTALL.md#可选网页静态预览)。
  - **Node 安装目录**。只接受单一 `package-lock.json` 和兼容的 npm 声明。子工程有独立锁时，静态和微信构建都用 `--prefix` 将安装与编译限定在已校验目录，独立目录的依赖快照与旧版本分开。静态预览仅在子工程无锁时可共用仓库根锁。根包即使没有脚本，也要校验依赖来源和工作区链接，并检查子工程到根之间的包管理器声明、锁和配置。遇到多锁、其他管理器或危险钩子就停止。
  - **静态导出边界**。pnpm 或 Yarn 项目可显式登记已有的、自足的离线 `script`，不会自动安装这些工具或下载依赖。Next.js 只识别静态导出。构建结束后只托管文件，不运行 `start`、SSR 服务或 API 反代。
  - **自动预览反馈**。修复完成后根据实际变更、当前配方和运行位置决定是否启动。监听路径未命中、没有唯一修复提交或位置被占用时，在问题时间线说明原因。若没有其他端接手，补发一次修复完成通知。已排队但启动失败时清理本次请求并按预览失败处理。通知仍受项目事件选择和收件人授权限制。
- **微信小程序预览（`previews/wechat.py`）**：单仓库小程序工单的验收凭证，独立阶段（`runs.stage='wechat'`）、执行器与目录，不占 Web 单槽；预览副本内禁止生成。CLI 登记见 [docs/INSTALL.md](INSTALL.md#可选微信小程序预览)，核心边界如下：
  - **范围与控制面**：支持单仓库 npm 工程（`package-lock.json`、公共 HTTPS 源），兼容标准 npm `workspaces`（仅允许指向工程内安全相对路径的本地 workspace `link`，禁止越界）及 `--dir` 子目录工程；`.npmrc` 仅放行 `save-exact`、`engine-strict` 等无害白名单选项，拒绝任何 `registry`、认证凭据、代理、脚本钩子、`.pnpmfile.cjs`、`pnpm-workspace.yaml`、私有/SSH/Git 依赖与多锁文件。修复提交改动任意位置的 `package.json`（仅顶层 `"version"` 合法 SemVer 变更且其余键值一致时豁免）、锁文件、Node 版本声明、包管理配置或 `vite.config.*`（以及配置了 `--restore` 或 `--build-network https` 时的 `scripts/`）时拒绝构建，安装后编译前二次校验防生命周期脚本篡改；工具与项目构建各自解析固定可信布局内的 Node.js，不共享依赖目录。
  - **隔离构建与出码**：独立执行器从 `git archive` 解包（限路径/链接/大小/数量），Seatbelt 内先受控联网安装（仅 443 出站与 DNS、禁回环，失败最多重试 3 次；允许生命周期脚本执行，不承诺该阶段无源码外发）；安装并复核控制面后才将登记的 `--restore` 路径以及自动识别的本地未入库配置文件（`shared.auto_link_ignored_inputs`，排除构建产物、包缓存、符号链接与微信上传 `.key` 私钥；修复提交触及 `scripts/` 时不自动关联）以单文件符号链接只读挂回快照（安装阶段读不到，父目录在快照内保持真实可写），再按 `--build-network` 策略执行编译（默认 `none` 断网，显式登记 `https` 时仅放行 443 与 DNS、禁回环）；父进程净化 `dist/`、重写最小 `project.config.json`（保留 `minifyWXML`/`minifyWXSS`/`bigPackageSizeSupport`/`libVersion` 以及包内安全的 `packOptions.ignore` 与 `packOptions.include`，剔除根路径与 `project.private.config.json`，拒绝 `ext.json`）并生成清单摘要。出码子进程通过 stdin 内存直传私钥给锁定版 `miniprogram-ci`，重编码为静态 PNG，外发至微信/COS 不可撤回。
  - **队列、Robot 池、监听过滤与权限**：每问题最多一个活动/就绪微信运行；执行器全局串行，解除同 AppID 全局单槽限制，多问题可并存待复测。可选 `--watch` 配置相对路径前缀后，修复完成自动出码仅在提交改动命中监听路径时触发（未命中记时间线并跳过，不影响手动生成）。`--robot` 支持 1–30 单值或区间（默认 `1-30`，高编号优先分配，超容按 LRU 复用，刷码优先沿用原 `robot`）。就绪后测试版本置为 `微信预览 #<运行编号>` 并进 `retest`。刷码后台串行、60 秒冷却、不改验收运行编号；正式构建仅管理员可生成/重建/刷码（失败绝不回退测试构建），二维码对全体项目成员可见。
  - **目录与日志**：托管私钥、工具与脱敏日志位于数据根 `wechat/<项目编号>/<AppID>.key`（0600）、`tools/miniprogram-ci/` 与 `logs/wechat/run-<编号>.log`（0600、8 MiB 上限）；预览目录位于 `~/.bugpilot/previews/wechat/<项目编号>/run-<编号>/`（就绪前清理 `source/`、`home/`、`tmp/`），项目级 npm 缓存位于 `isolation.cache_home()/wechat/<项目编号>/`。
- **Android 安装包预览（`previews/android.py`）**：与微信预览并存的构建端，独立阶段（`runs.stage='build'`，`build_runs` 记录端、来源与当前步骤），不占 Web 单槽；预览副本内禁止生成。登记信息保存在 `build_configs`（包名、签名证书指纹与构建配方只能由管理员在 Mac 上用命令行登记），网页只能切换「启用 Android 预览」与「修复后自动构建」，已启用时不能新增关联仓库。登记步骤见 [docs/INSTALL.md](INSTALL.md#可选android-安装包预览)。
  - **按端模型**：详情接口按端返回预览视图（`Preview.platforms`，顺序 微信 → Android → iOS；兼容预留空槽 `package_name=''` 标记 `reserved=true`）。每个问题每个构建端至多一个排队、构建、上传或就绪的运行，新运行在同一写事务内替换同端旧运行；停止与重建只作用于所选端，关闭与打回作用于全部端（先停就绪的，再取消未就绪的构建）。
  - **隔离构建（执行器 `bugpilot android-worker`）**：修复完成的那个事务里（开关打开且未设 `--watch` 或修复改动命中监听路径时；未命中记时间线并跳过）或管理员在卡片上构建时入队，入队只做不碰 Git 的检查（仅配置 `--watch` 时只读读取本轮提交改动文件列表）；Worker 在队列有变化和每分钟巡检时唤起独立执行器，全局串行。领取时复核运行仍为排队且授权未撤回（项目停用、关闭自动构建、预览副本内一律中止），然后依次：`git archive` 取唯一修复提交的快照（限路径、链接、大小与数量，不碰业务仓库工作区）；快照里有 `package-lock.json` 时按仓库声明的 Node.js 在 Seatbelt 内 `npm ci`（仅 443 出站与 DNS、禁回环，失败最多试三次，安装后复核控制面未变）；快照里有 `pubspec.yaml` 时先静态校验 `pubspec.lock`（仅允许 `sdk`、仓内安全相对 `path` 与携带 64 位 SHA-256 摘要的白名单公共 HTTPS `hosted` 包源，拒绝 `git` 与私有源），在单次运行目录内建立轻量 Flutter SDK 隔离镜像（支持 FVM 与独立 Flutter SDK，复制 `bin/` 包装脚本与 `packages/flutter_tools/gradle` 源码并符号链接 `bin/cache` 等其余目录，确保 Gradle `includeBuild` 不写入宿主机 Flutter SDK 目录，同时只读放行本机 `.pub-cache` 包子目录供 `flutter_tools` 自检且排除凭据文件），按 `pubspec.lock` SHA-256 校验后用 APFS 写时复制按需复用宿主 `~/.pub-cache/hosted` 已缓存包（绝不读取 `credentials.json`，缺失包照常联网下载），在仅 443 与 DNS 的沙箱内执行 `flutter pub get --enforce-lockfile`（必要时断网跑 `gen-l10n`）并复核控制面；随后把显式 `--restore` 路径以及自动识别的本地未入库签名/配置文件（如 `android/key.properties`、`*.jks`/`*.keystore`、`.env*`、`google-services.json` 等，自动跳过 `local.properties`、`gradlew`、`build/`、`.dart_tool/`、`.gradle/` 等框架生成物与符号链接，按单文件只读授权且快照父目录可写）挂回快照，并在登记指纹匹配本机 `~/.android/debug.keystore` 时单文件置入临时 `ANDROID_USER_HOME`；按工程 Gradle `VERSION_*` / `jvmToolchain` 声明从受信任 JDK（SDKMAN / mise / asdf / Homebrew OpenJDK / 系统 JVM 等）优先选择匹配 JDK（Flutter 工程同步写入隔离 `HOME/.config/flutter/settings` 锁定 `jdk-dir`）；Gradle 缓存采用跨 Android 预览项目共享的受管 `GRADLE_USER_HOME`（`~/.bugpilot/cache/android/gradle-home`），优先只读挂载宿主 `~/.gradle/caches/modules-2` 作为 `GRADLE_RO_DEP_CACHE`（绝不暴露 `~/.gradle/gradle.properties`、`init.d` 或写权限）并用 APFS 写时复制按需克隆本机已就绪的 Gradle Wrapper 分发包，缺包时自动联网下载；当仓库自身声明 `maven.aliyun.com` 或直连 Maven Central 探活失败时按需在受管 `init.d/bugpilot-mirror.gradle` 前置阿里云镜像（保留官方源兜底并兼容 `FAIL_ON_PROJECT_REPOS`），否则清理该文件；构建全程传入 `GRADLE_OPTS=-Dorg.gradle.daemon=false` 关闭常驻 Gradle Daemon，并在步骤结束时连同 `shared.leftovers(run)` 清理脱离进程组的编译守护进程；在放行 HTTPS 与本机回环的沙箱里执行登记的构建命令（**这一步可以联网并访问本机端口，签名口令对构建命令可读，不承诺无源码外发**）；按产物规则恰好收集一个文件并删除快照，再在断网沙箱里用 `aapt2` 与 `apksigner` 复核包名与签名证书指纹等于登记值，不符即删除产物并判失败。修复提交改动了 npm、`pubspec.yaml`/`pubspec.lock`/`.fvmrc`/`l10n.yaml`，或 Gradle 构建脚本与依赖声明时拒绝构建（`pubspec.yaml` 与 `package.json` 仅顶层 `version` 合法 SemVer 变更且其余内容完全一致时豁免）。就绪事务复核运行、授权与修复提交未变后置 `ready`、登记 `apks` 并 `preview.settle`。单轮上限 35 分钟（安装 15 分钟、构建 20 分钟）；停止、替换、关闭与打回向执行器发 `SIGUSR1`，运行目录 `~/.bugpilot/previews/android/<项目编号>/run-<编号>/` 结束后删除，脱敏日志在数据根 `logs/android/run-<编号>.log`。
  - **验收绑定**：`preview.settle` 在每次端状态变化后统一重算——任一端就绪或存在当前发布即为 `retest`，测试版本取最近就绪的一端（`Android 预览 #<运行编号>`），否则回到 `modified`；关闭与合入取「与最新修复提交一致」的最近一条就绪运行或当前发布。
  - **接口**：`transition` 的 `start_preview`/`stop_preview`/`refresh_qr` 用 `platform` 指定端；项目登记了多个构建端且 Web/static 单槽不可用而未指定时返回 `422`，只登记一个构建端时沿用该端；Web/static 单槽可用时未指定仍操作单槽。`GET /api/projects/{pid}/runs/{run_id}/log` 向管理员返回微信或 Android 运行的脱敏日志尾部。
  - **随发布附上的安装包（管理员上传）**：`POST /api/projects/{pid}/apk` 把原始请求体流式写入数据根 `apks/`（≤ 512 MiB，超过即中断并删除；外网入口另限 100 MB），写完后在事务外校验，再在短写事务内复核权限和登记信息并入暂存（`apk_uploads`，令牌 24 小时内有效，可 `DELETE` 撤回）。校验用 build-tools 的 `aapt2 dump badging` 与 `apksigner verify --print-certs`，在断网 Seatbelt 沙箱内运行，除安装包与工具自身外读不到任何目录（业务仓库、数据根、主目录一律被拒）；包名须等于登记值，签名证书指纹须等于登记值，读不出包名与版本、签名校验不通过或缺工具都拒绝，不跳过校验。`transition release` 带 `apk` 时在同一写事务内把暂存包挂到发布记录（`apks.run_id`），时间线记「附安装包」。发布复测只从 `modified` 出发；唯一的例外是替换安装包：待复测下只有上传的包在提供（其余端至多就绪）时，带新包的发布在同一写事务里让旧包连同它那次发布一起作废（`revoke(…, "已替换")`），再挂上新包。任一端在排队、构建或出码时照常拒绝；被拒不影响暂存包，停掉那一端后同一份上传可直接发布。校验的两个子进程在线程池里运行（各限时 120 秒），不占事件循环。
  - **视图与下载**：带安装包的发布在 Android 卡片上显示为就绪（来源「管理员上传」），带应用名、版本、版本号、大小、SHA-256、包名与签名证书指纹。`GET /api/projects/{pid}/runs/{run_id}/apk` 沿用会话鉴权并支持 Range；`…/apk/qr.png` 的二维码内容是问题详情页链接（`?apk=<运行编号>`），登录后由页面自动下载。两者仅该项目成员可用，其他项目的成员与未登录请求一律 `404`。
  - **替换与清理**：「停止并移除」把仅含该端安装包的发布置为 stopped（若同一次发布仍挂载另一端存活安装包则保留发布记录仅移除当前端）并移除安装包，问题按其余端重新判定；「替换安装包」是待复测下带新包的一次发布，旧包随它作废；确认关闭与打回（`relinquish`，各记一条时间线）和重新构建（`enqueue(retire=…)`）都会移除旧包。文件在事务提交后由后台任务删除，`apks` 行保留 `removed_at` 作为记录；删除项目一并删除其安装包与暂存。过期暂存以及回滚或中断遗留的文件，在下一次上传时清理。`bugpilot android remove` 在项目有进行中的构建或仍在提供的安装包时拒绝。
- **iOS 安装包预览（`previews/ios.py`）**：与微信和 Android 并存的构建端（`build_configs.platform='ios'`，`package_name` 存 Bundle ID，独立执行器 `bugpilot ios-worker`，单轮上限 40 分钟：安装 15 分钟、编译归档 25 分钟）。登记步骤见 [docs/INSTALL.md](INSTALL.md#可选ios-安装包预览)，核心边界如下：
  - **控制面与两阶段隔离构建**：修复提交改动了 Flutter 控制面或 `Podfile`、`Podfile.lock`、`*.podspec`、`Info.plist`、`*.entitlements`、`ExportOptions*.plist`、`*.xcodeproj`、`*.xcworkspace`、`scripts/`、`native/` 时拒绝构建（`pubspec.yaml` 与 `package.json` 仅顶层 `version` 合法 SemVer 变更且其余内容完全一致时豁免）。执行器从 `git archive` 解包后，先在仅 443 出站与 DNS 且**不挂载钥匙串与 `--restore`** 的沙箱内完成 `flutter pub get --enforce-lockfile`（必要时断网 `gen-l10n`）与 `pod install`，复核不可变清单与签名配置未被改写后，才只读接入本机 `Library/Keychains`、显式 `--restore` 路径与自动识别的本地未入库配置文件（自动跳过 `Pods/`、`Generated.xcconfig`、`App.framework`/`Flutter.framework`、`.last_build_id` 等生成物），并将本机描述文件复制进隔离 `HOME/Library` 真实目录（兼容 Xcode `DVTProvisioningProfileManager`）；编译沙箱对 `xcrun`/`ibtool`/Foundation 所需的 Darwin 临时与缓存目录采用「放行 → 二次 `deny` 受保护目录 → 放行显式运行目录」夹层，确保数据根、其他预览与业务仓库不可读写。
  - **断网校验（`inspect`）**：安全解包 `.ipa`（拦截路径穿越、绝对路径、越界符号链接、单文件 > 512 MiB、总解包 > 1.5 GiB 或条目 > 40000，校验 `Payload/*.app` 唯一），在 `network="none"` 且隔离真实用户目录的沙箱内依次执行 `codesign --verify --deep --strict`、`codesign -d --extract-certificates` 与带临时空钥匙串的 `/usr/bin/security cms -D` 解析 `embedded.mobileprovision`：核对 Bundle ID 与签名证书 SHA-256 匹配登记值、描述文件未过期，并分类为 `development`、`ad-hoc` 或 `enterprise`；无描述文件的模拟器包或无法真机直装的 App Store 分发包一律拒绝。
  - **双通道分发与 5 分钟无线 OTA 令牌**：`GET/HEAD /api/projects/{pid}/runs/{run_id}/ipa` 与 `…/ipa/qr.png`（指向详情页 `?ipa=<运行编号>`）沿用会话鉴权并支持 `Range`。因 iOS 系统 `appstored` 执行 `itms-services://` 无线安装时不携带浏览器会话 Cookie 或 Cloudflare Access 凭据，`POST /api/projects/{pid}/runs/{run_id}/ipa/ota-token` 仅在局域网 HTTPS 入口下为已登录项目成员签发 5 分钟有效、绑定单次 `run_id` 的随机令牌（`ipa_ota_tokens` 仅存 SHA-256 哈希），返回 `itms-services://?action=download-manifest&url=…`；`manifest.plist` 与 `.ipa` 端点凭有效 `token` 常量时间比对放行，本机回环 HTTP 与外网入口请求 `ota-token` 返回 `409`。
- **验收校验与旧页面防护**：
  - 网页弹窗和 MCP 助手在发布、关闭或打回前保存所见的 `preview.revision`，原样回传为 `expected_revision`。它绑定项目、问题、状态、修复运行、修复分支和唯一提交、仓库实际身份、目标主分支、验收运行与自动合入设置，不包含目标分支当前 HEAD。写事务内重新计算。绑定修复的发布与触发合入的关闭缺少该值时拒绝操作。普通查看、评论、不合入的关闭和无提交绑定的文字版本兼容旧客户端。
  - 关闭和打回还应传 `expected_run_id=preview.acceptance_run_id`，显式 `null` 表示查看时无验收记录，与省略字段不同。停止、重建或刷码使用对应端的运行号。快照不符返回 409，重新查看并确认，不自动重试。
  - 关闭事务将 `runs` 中的项目、问题、分支和提交与 `merge_authorizations` 中的授权类型、修复运行、验收运行、仓库身份和主分支一起保存。管理员显式授权可没有验收运行。成员必须绑定有效就绪预览或复测发布。预览副本不复制合入授权或未完成的合入任务。

### 局域网免登安装

成员可为有权访问的就绪安装包生成 30 分钟免登链接。链接只用于向可信测试者分享对应产物。问题详情里换新直装码时，成员只作废本人为该端该次运行签发的旧码，管理员会作废该端该次运行的全部旧码。项目预览页重新生成时不主动撤销其他成员的链接。iOS 无线安装使用另行签发的 5 分钟 OTA 令牌。每次解析都复核原签发者的项目授权和对应产物。移除成员、收回项目权限时同步清理相应令牌，重新授权不会恢复旧链接。撤权无法收回已下载的文件。

### 单仓库合并规则与 Worker 恢复

1. 重跑 Git 元数据与 `_SAFE_CONFIG` 检查。基线与修复分支必须是无歧义的直接引用。修复分支须在 `refs/heads/bugpilot/`，分支头等于验收 OID，普通修复提交须仅有唯一领取基线父提交。下文的冲突候选另按登记的两个父提交核对。
2. 基线已包含修复则幂等返回当前 tip；未漂移时等价 fast-forward。
3. 已漂移时要求当前基线为领取基线后代，以 `git merge-tree --write-tree -z <tip> <fix>` 预检。冲突、历史倒退或异常转 `manual`。无冲突则用 `commit-tree` 生成双父提交（依次为当前 tip 与原修复 OID），保留原修复提交在基线历史中。
4. 基线在原仓库检出时先做 `read-tree --dry-run` 只读预检：仅未暂存普通文本草稿阻塞且临时三方合并无冲突时记 `waiting`（不触碰工作区/暂存区/stash）；其他不安全情形转 `manual`。实际应用使用 `merge --ff-only --no-overwrite-ignore`；未检出时以带旧值的 `update-ref` 原子更新；在其他 worktree 检出则转人工。
5. Git 使用 `_git_env`（忽略用户/系统配置，禁用 hooks/签名/维护/外部传输）；提交消息为 `Merge <修复分支> into <基线> (<项目> #<Bug>)`。合入写入本身只更新本地基线，不推送、不部署（落库成功后的受管工作树与已合入分支自动回收见第 8 条）。
6. **执行与恢复**：本地基线合并走独立 `merge.lock` 与 `runs.serial_merge`（与 AI 修复的 `worker.lock` / `runs.serial_worker` 解耦，关闭确认后由 `bugpilot run --drain-merges` 立即执行，定时扫描也在 `worker.lock` 之前无阻塞消费合并队列），合入任务之间仍严格全局串行。新排队任务先执行，`waiting` 任务每次唤醒最多重试一次，持续阻塞不重复写时间线。每次执行及最终写入 Git 前重新核对授权、问题关闭状态、修复和验收记录、仓库目录身份及目标分支。收回提报人的项目权限会使其确认的合入授权失效，重新授权不恢复。已经过最后核对并开始执行的 Git 写入无法撤回。证据不足、心跳过期或目标变化时转人工。升级时缺少授权的历史排队和等待任务也转人工，不解析展示文案。
7. **停止等待**。等待期间不得变更目标仓库和主分支。管理员可在问题详情按合入运行编号取消等待，保留修复分支、草稿和关闭状态。停用自动合入会撤销尚在排队或等待的成员授权，重新开启不恢复，管理员逐单明确授权不受影响。成员合入已开始执行时，须待该次结束再停用。
8. **合入后自动清理与保留边界**。单仓受控合入本地主分支成功（`stage='merge'`、`result='merged'`）的写事务提交后、数据库锁外，Worker 调用 `repair.cleanup_merged_repair` 自动回收该已关闭问题的受管隔离工作树（含本次合入分支、冲突修复涉及的原修复分支与候选分支，以及该问题无活跃运行的其他旧轮次受管工作树；严格核验 `worktrees` 根与目标目录归当前用户所有、非符号链接且解析路径严格位于根下）并在隔离 `HOME` 下执行 `git worktree prune`；随后实时查库复核问题仍为 `closed`、无任何活跃或 `waiting` 运行及未决人工冲突修复、对应工作树已移除且 `git merge-base --is-ancestor` 通过后，仅对本次已合入的 `bugpilot/*` 分支以 `git branch -d` 安全删除（绝不用 `-D`；任何清理异常仅记录日志，绝不回滚合入结果或影响 `merge.done` 事件与通知）；`runs.commits` 仍完整保留提交哈希供追溯与回退。未合入主分支（含同一问题多轮重修中未合入的旧轮次 `bugpilot/*` 分支）、等待中（`waiting`）、转人工（`manual`）、多仓库项目、未关闭问题以及预览副本（`BUGPILOT_PREVIEW_ID`）的工作树与分支均保留不自动清理；历史残留工作树与手工合并后的 `bugpilot/*` 分支继续由 `bugpilot clean [--branches]`（`repair.clean_worktrees`）兜底清理。

问题列表和详情页会核对已关闭问题的合入状态，项目暂停时也会检查。对单仓库的唯一修复提交，若本地登记的基线历史已包含该提交，且没有成功、排队中或执行中的自动合入记录，页面显示「已手动合入」。运行记录和工作台「最近运行」同步标记最新一次待人工确认的合入，展开运行记录仍可查看原冲突原因。识别只读 Git，不改变运行记录、等待队列或原授权。压缩合并或挑选提交后若不保留原提交，页面不会根据相似的文件内容推断已合入。

### 由管理员发起隔离解决合入冲突

1. **检查冲突。** 在正式实例的问题详情中展开最新一条「合入基线分支」运行，点击「AI 隔离解决冲突」。仅限已关闭、合入结果待人工确认、原合入授权仍可核对的单仓库问题。历史记录须能查到原授权。取消等待、缺少凭证或预检失败时由人工处理。根据 Git 的冲突阶段和消息类型核对路径、模式及文本内容。仅接受双方在同一路径修改普通文本的冲突，混入新增同名文件、删除、重命名、二进制或受保护文件时整单停止。
2. **排队。** 确认弹窗列出真实冲突文件和两条分支。提交 `resolve_conflict` 时仅带合入运行编号和预检版本。服务端再次核对，原问题回到待处理，清空当前测试版本。旧运行、评论和提报人保留。`merge_repairs` 记录当前授权来源、原分支、原提交、基线、合并输入、路径和候选，预览副本不复制这份记录。MCP 不提供发起冲突修复的动作。
3. **隔离执行。** Worker 领取时重做预检，在新的受管工作树中展开 Git 的合并结果。冲突任务的 Agent 可以编辑文件和自测，Git 元数据只读。先解决冲突，只有自测发现关联问题时才可补改原修复范围内的必要文件。补改时验证记录前两项以「首次失败：」「补改原因：」开头，最后一项以「自测通过：」开头。依赖缺失、超时或复验失败转人工。Worker 分别核对 Agent 相对预合并结果的改动和最终相对基线的改动，复用原有敏感文件和凭据检查。自测仍标明「未经独立验证」。
4. **重新验收。** Worker 在临时修复分支创建唯一候选，父提交依次为本轮基线和原修复（后续同步时为上一轮候选）。网页、微信、Android、iOS 沿用各自授权和监听路径，按第一父提交计算差异。新预览就绪或管理员发布绑定候选的测试版本后，原提报人才能确认或打回。打回保留反馈、停止各端预览，重新排队。关闭时仍按项目自动合入设置执行，提报人是管理员时需显式选择合入。
5. **基线变化。** 确认及合入时核对实际提交历史。原修复、冲突和关联文件中任一路径有新改动，即使后来还原，也须重新复测。能干净合并时排队生成新候选，无需再次调用模型。再有冲突时停止，符合条件的可由管理员重新发起。只有无关文件变化且预检通过时可以沿用本次验收。
6. **两次写入。** 在合入队列内先快进原修复分支，再将验收结果按上节规则合入本地基线。若原分支已检出，只能更新归属可验证、干净且未进行其他 Git 操作的受管工作树。分别记录原分支实际更新和预期基线提交。中断后仅在两者都与记录一致时补记成功。部分完成时保留原分支进度，保护待核查工作树，不强行回退或重复写入；两者均完成并落库 `merged` 后，按上节第 8 条一并回收候选分支与原修复分支的受管工作树及已合入分支。

## 可重复检查

在 Python 3.13.13 和 Pydantic 2.13.4 下从项目根运行：

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_pi_agent.py -v
```

- `tests/test_pi_agent.py`：用真实 Pi、随包守卫扩展和模拟 OpenAI 兼容服务验证工具报告、无全局 AGENTS.md、简体中文与提交主题约束、路径越界及链接拦截、活动日志最小化、Seatbelt 沙箱与环境白名单、4 种浏览器启动拦截、`NODE_PATH`/`PLAYWRIGHT_BROWSERS_PATH`、自定义 agent 目录隔离、超时与进程组清理、401 与无报告分类。
- `tests/pi_stub.py`：提供 Pi 替身，供 `test_agents_api.py`、`test_worker.py`、`test_cli.py` 与浏览器验收隔离运行，不触碰真实 `~/.pi/agent`。
- `tests/test_agent_isolation.py` 与 `tests/test_repair.py`：验证 `bash_profile`/`bash_env` 边界、本机保留端口、受保护清单、凭据扫描与多仓规范预算、沙箱内自提交折叠与提交主题清洗回退，以及合入后受管工作树与已合入分支自动回收边界。
- `tests/test_apk.py`：发布复测附安装包——上传校验（替身工具带探针，证明沙箱内读不到被拒目录）、随发布入库、被拒、替换与移除、关闭打回的清理、下载鉴权与 Range、二维码内容、删除项目、校验期间不阻塞其他请求，以及 `bugpilot android set/show/remove`。
- `tests/test_android_preview.py`：Android 隔离构建的执行器。构建命令是替身脚本，在真实 Seatbelt 沙箱里产出替身安装包（不真的执行 npm ci、Gradle 或联网）——就绪、下载与通知，依赖、Flutter `pubspec.lock` SHA-256/包源与 Gradle 控制面拒绝，按工程声明选择 JDK，产物与登记不符或不是恰好一个，挂回被忽略路径（真实临时 Git 仓库），步骤标记，依赖安装三次重试与超时，构建中停止、替换与关闭打回的清理，单轮超时，崩溃恢复与目录清理，执行器锁与唤醒，三种网络规则，命令行配方登记，安装脚本的忙碌检测与停服等待，以及修复完成后的自动入队钩子。
- `tests/test_ipa.py` 与 `tests/test_ios_preview.py`：iOS 安装包断网校验与无线 OTA 分发（ZIP 穿越与越界符号链接拒绝、替身探针证明断网沙箱读不到数据库与业务仓库、App Store 与过期描述文件拒绝、单次发布同时附 APK + IPA 并按端独立撤回、5 分钟局域网 HTTPS OTA 令牌签发、`manifest.plist` 与 `Range` 拉取、回环 HTTP 与外网 `409` 拦截、`bugpilot ios set/show/remove`），以及 `ios-worker` 隔离构建执行器（就绪、控制面改动拒绝、构建中停止与清理、三端微信 + Android + iOS 并存互不干扰）。
- `tests/test_mergeback.py`、`tests/test_preview.py`、`tests/test_preview_flow.py`、`tests/test_static_preview.py`、`tests/test_wechat_preview.py`、`tests/test_build_preview.py` 与 `tests/test_release_merge.py`：覆盖 fast-forward、无冲突漂移合并、冲突、草稿 `waiting` 自动重试、多仓库/无绑定转人工、合入成功后工作树与已合入分支自动清理及未合入旧分支保留、主分支改选与旧库迁移、Web/静态/微信预览隔离与生命周期、微信与 Android 按端并存（任一端就绪即可关闭、停掉一端不影响另一端、只登记微信的界面不变）、预览副本禁合入与禁 hooks。真实模型与真实构建闭环属独立验收项。
