# 本地修复执行器、隔离预览与合入基线

`bugpilot.repair.repair()` 由串行 Worker 调用，不负责认领任务、敏感提单预判或直接写库。

- **阶段与输出**：阶段事件依次为 `prepare`、`agent`、`validate`、`commit`（旧记录里的 `codex` 为历史阶段名），提前退出时后续阶段不出现。结果为 `modified`、`more` 或 `manual`，附分析、摘要、逐条验证记录、`仓库名: 提交哈希` 与脱敏错误；需要本机解阻的错误可附 `blocker`。每成功更新一个本地分支调用一次可选 `on_commit(提交字符串)` 供 Worker 持久化部分进度。
- **日志与耗时**：Pi 的 stdout/stderr 不进入运行记录；stdout 的 JSONL 事件流实时写入数据根 `logs/agent/run-<编号>.log`（0600），进程结束后在末尾追加 stderr 尾部 64 KiB，可用 `bugpilot log [编号]`（`-f` 实时跟随）查看。运行记录 `tests` 末尾附一行阶段耗时：准备、Agent（模型轮次、工具调用次数、bash 总耗时、tokens）、校验、提交。

## 工作树与本地提交

- **基线与目录**：原仓库使用登记的主分支（本地基线）：默认依次取 `develop`、`master`、`main`，否则取 `git branch` 顺序首个本地分支（`bugpilot` 与 `bugpilot/*` 不参与，不看检出分支；若存在同名 `bugpilot` 分支则预检阻塞并提示重命名）；管理员可在「项目设置」改选（`projects.main_branch`，空串表示默认），多仓库项目的每个仓库都必须有该分支。工作树位于 `~/.bugpilot/worktrees/<task>/<repo>`（测试可设 `BUGPILOT_WORKTREES`），`~/.bugpilot` 与 `worktrees` 须为当前用户独占真实目录（0700、拒绝符号链接）。多仓库须在同级物理父目录下且目录名不冲突，保留 `../<repo>` 相对访问。每次新建 `bugpilot/...` 分支与任务目录，不复用或删除既有工作树（仅当 `worktree add` 尚未检出任何内容且任务目录为空时回收空壳目录）；早期 `codex/bug-*` 分支保持原样，不迁移、不删除，合入回写亦不识别。
- **Git 安全限制**：拒绝符号链接、子模块、共享对象路径、禁止的 Git 本机配置及 macOS 路径折叠冲突。原 checkout、index 和现有分支不变（Git 仅在原 `.git` 中写入工作树、专用引用与必要对象）；禁用 hooks、外部传输、自动维护和签名，不执行推送、合并、部署或发布。
- **统一 Agent 路径与开发规范注入**：所有仓库走同一条 Agent 路径，登记里的 `checks`（含旧版 `verify="checks"`）不再执行也不传给 Agent，提示词仅告知 Agent 用各仓库自带命令自行验证。`repair._guides()` 按从仓库根到 `guide_dir` 的层级实时检查主分支已跟踪树（`repo.tracked`）中的 `AGENTS.override.md`、`AGENTS.md`、`CLAUDE.md` 与 `.github/copilot-instructions.md`；仅当某仓库在主分支上无有效已跟踪规范时，才回退注入 `repo_guides` 中的本机托管开发规范（同样受 6000 字符截断与 `_SECRET` 凭据拦截约束）。接入期可通过 `bugpilot guide verify` 在主分支 `git archive` 临时快照与同一套 `isolation.bash_profile`/`bash_env` 沙箱中预演验证命令并预热 `~/.bugpilot/cache`，不触碰原业务仓库工作区。

## Pi Agent 与边界

- **进程与凭据边界**：修复 Agent 统一为 Pi（`@earendil-works/pi-coding-agent`，`PATH` 中的 `pi` 或 `~/.n/bin/pi`，由 node 启动）。Pi 进程在沙箱外运行：凭据（`~/.pi/agent/auth.json`）、模型目录（`pi --list-models`）与服务商连接全部交给 Pi，BugPilot 不解析凭据、不注入 API Key、不设代理。`agents.ready()` 仅执行 `pi auth check --provider X --json --no-refresh`，从不取凭据也不刷新 OAuth。目录与离线等全局选项须通过 `PI_CODING_AGENT_DIR`、`PI_OFFLINE=1` 环境变量传入（放在 `auth` 子命令前的 CLI 参数会导致 Pi 无法识别子命令）。各服务商一律平等，就绪即可列出和调用。
- **固定调用参数**：`--agent-dir ~/.pi/agent --mode json --print --no-session --no-extensions --no-skills --no-context-files --no-prompt-templates --no-mcp --no-approve --offline -e bugpilot_guard.ts --tools read,grep,find,ls,edit,write,bash,bugpilot_report --provider P --model M @附件…`，提示词经 stdin 传入；用户 settings 中的 packages、skills、全局 AGENTS.md、MCP 与扩展均不加载，`defaultThinkingLevel` 仍生效。图片由 Pi 进程读取（不在沙箱内），BugPilot 只传自存的附件副本。
- **守卫扩展四项职责（`src/bugpilot/pi/bugpilot_guard.ts`）**：
  - `bash`：每条命令通过 `/usr/bin/sandbox-exec -f <profile> /bin/bash -c <命令>` 执行，环境变量用白名单整体替换，命令留在 Pi 进程组内，本轮结束统一清理。
  - 文件工具（`read`/`edit`/`write`/`grep`/`find`/`ls`）：在 `tool_call` 中按 Pi 规则归一化路径（Unicode 空格、前导 `@`、`~`、`file://`、相对 cwd），对最近存在的祖先做 `realpath` 并拼接剩余部分，结果须落在任务目录内且不含 `.git`，越界即拒绝并返回原因。
  - 直接启动浏览器拦截：拒绝启动浏览器应用包可执行文件（`Contents/MacOS`）、浏览器命令（`google-chrome`/`chromium`/`chrome-headless-shell`/`safaridriver` 等）与打开浏览器/网址的 `open`（沙箱内读不到登录钥匙串会导致「Keychain Not Found」弹窗卡死一轮）；仅作参数的浏览器名不受影响。此为常见写法绊线，非硬边界。
  - `bugpilot_report`：Agent 唯一结束方式，参数（`status`、`analysis`、`summary`、`verification`、`subjects`）即报告，`terminate` 阻止后续模型请求。
- **Seatbelt 策略与环境白名单**：
  - `isolation.bash_profile()` 为尽力而为的 allow-default 策略：拒绝读取 SSH、GPG、云凭据、各 CLI 私有目录（含 `~/.pi` 与 Pi agent 目录）、登录钥匙串、BugPilot 数据根及 `~/.bugpilot/worktrees` 下其他任务目录；祖先目录仅放行 `lstat` 等只读元数据。可写范围仅限当前任务目录、临时 HOME/TMPDIR、`/private/tmp`、`/private/var/tmp`、`/dev`、`~/.bugpilot/cache`，以及原仓库 `.git` 下的 `objects`、`worktrees`、`refs/heads/bugpilot` 及其日志。可读系统大部分文件、可联网、可派生子进程。
  - 环境变量为白名单：临时 `HOME`/`TMPDIR`，不加载用户/系统 Git 配置，无 Git 凭据和 SSH 密钥；各包管理器缓存（`npm_config_cache`、`PIP_CACHE_DIR`、`GOMODCACHE`、`GOCACHE`、`GRADLE_USER_HOME`、`PUB_CACHE`、`XDG_CACHE_HOME`）指向持久的 `~/.bugpilot/cache/<工具>`（0700，跨轮复用、不进 Git）。`NODE_PATH` 指向全局 `lib/node_modules`，`PLAYWRIGHT_BROWSERS_PATH` 指向服务用户的 `Library/Caches/ms-playwright`；界面截图验证只用 Playwright（自带 `--use-mock-keychain`）。
- **已接受的残余风险与已知边界**：
  - 文件工具的路径检查与随后读写分两步，沙箱内并发命令若在中间替换为指向外部的软链接仍可能绕过；Pi 与扩展运行在沙箱外（后续可加固为文件工具入沙箱）。
  - 提单、评论、图片与仓库材料均视为不可信数据，仓库约定文件经脱敏筛选后入提示词（非通用防泄漏工具，截图须先脱敏）。
  - 钥匙串被拒导致依赖签名身份的构建会失败；本机代理及其他本地服务可达，若 Agent 另行取得凭据仍可能推送；Pi 的 find/grep 离线依赖服务 `PATH` 上的 `fd`。
- **工作树收集、禁区与敏感校验**：Agent 结束后以 Git 状态为准：Agent 自行提交过的先 `reset --soft` 回基线再收集改动。满足以下任一条件则该仓库不提交、转人工：
  - BugPilot 自身仓库（基线跟踪 `src/bugpilot/repair.py`）触及 `_PROTECTED` 禁区清单（与 `AGENTS.md` 第 1 节一致，大小写不敏感完整路径匹配；业务仓库同名文件不受影响）；
  - 命中 `_SENSITIVE` 路径（`settings` 已移出词表；`.d.ts` 与 CSS/SCSS 经 `_INERT` 豁免路径名检查）；
  - 命中疑似凭据（仅扫描 Agent 新增内容：未跟踪新文件查全文，已跟踪文件查相对基线新增行；顶层 `docs/` 豁免内容扫描但仍受路径名约束；测试路径仅拦截 `sk-`/`ghp_`/PEM/JWT 等真实凭据格式，其余文件同时启用赋值启发式）；
  - 包含符号链接、超过 5 MiB 的文件或超过 500 个路径。
  - `__pycache__`、`.DS_Store`、日志等构建残留不纳入提交。其余改动由 BugPilot 按路径暂存并在 `bugpilot/…` 上做一次单父本地提交（主题取自 `subjects`，清洗反引号/`*`/空白与控制字符并截断至 72 字符，缺省为 `Fix BugPilot ticket`；正文固定「BugPilot 自动修复，未经独立验证」）。暂存后若仍有未纳入改动则保留现场并暂停项目；多仓库无原子事务，后续仓库失败时标 `manual` 并保留已成功哈希与工作树。
- **报告约束与失败分类**：
  - 报告由 Pydantic 校验：`status` 仅限 `modified`/`more`/`manual`；分析、摘要、每条验证与每条提交主题各 ≤ 4000 字，验证 ≤ 20 条，含疑似凭据视作无报告。提示词要求全程简体中文纯文本、先给结论不寒暄、代码/命令/路径/报错保持原文、每条验证带完整命令和结果；`subjects` 按仓库名各一行并遵循仓库提交约定（默认简体中文、不含工单号与句号）。未声明 `modified` 时工作树改动不提交；运行记录标注「未经独立验证，由 Agent 自行修复和验证」及截断至 300 字的自述验证清单。
  - 失败只记中文原因：Pi 非零退出或事件流服务商报错（如 401 时退出码仍为 0）记「Agent 未能完成：…」；超 1800 秒记超时（先 SIGTERM 10 秒后 SIGKILL）；未调用 `bugpilot_report` 记「Agent 没有调用 bugpilot_report 提交报告」。工作树留有改动时仍以工作树为准；结束时统一结束 Pi 进程组，不留后台残留进程。

## 隔离预览与验收后合并

每个项目拥有独立的「确认后自动合入本地基线」开关（`projects.auto_merge`，默认关闭；首次微信登记经管理员确认时可开启；升级迁移时 BugPilot 自身项目自动开启）。验收凭证包括 BugPilot 自身隔离预览、本机静态预览、微信小程序预览、Android 安装包预览，或管理员「发布复测」绑定的测试版本；多仓库工单仍转人工合并。

合入目标为项目主分支（即修复工作树起点）：在「项目设置」改选主分支后，之后领取的修复从新主分支创建并合回新主分支；已有修复分支与验收记录按领取基线校验（新主分支不是领取基线后代时转人工）。显式选择在 `resume` 和重复 `init` 时保留；未选择项目在默认解析结果变化时 `resume` 暂停提示重新 `init` 或改选；旧库升级按默认重算。

### 状态流转与验收绑定

```text
modified ──修复完成自动启动预览（仅 BugPilot 自身；管理员可手动启动）──▶ modified(starting)
                                             ├─ 构建/健康检查失败 → modified + failed
                                             └─ 就绪 → retest(ready)
modified ──管理员发布复测（任意项目，可附上传的安装包）──▶ retest，写 release 记录绑定修复提交
retest ──带新安装包的发布复测（替换管理员上传的包）──▶ retest，旧包与它的发布记录作废
modified ──微信出码或 Android 构建就绪（任一端）──▶ retest，测试版本取最近就绪的一端
retest ──提报人/管理员二次弹窗确认 close──▶ 项目开关已开？──是──▶ closed + merge(queued) ──Worker──▶ merged / waiting（无冲突草稿自动重试） / manual
                                                          └─否──▶ closed，修复分支留给人工
       └─reopen─────────────────────────▶ pending，停止全部预览，不合入
```

- **BugPilot 自身隔离预览（`preview.py`）**：限单仓库、最新修复有唯一裸 OID 的工单。修复进入 `modified` 后 Worker 自动排队并唤起监督进程（管理员可手动启动/重试），从 `git archive <fix_oid>` 在 `~/.bugpilot/previews/`（`BUGPILOT_PREVIEWS`）构建快照与脱敏数据库（逐表只读复制当前项目，不复制 sessions/settings/run_requests/正式码，换发预览专用码并禁用 Agent）。分支头变化、依赖清单变化、缺少 Node.js `>=24.20.0 <25` 或不安全路径均失败。构建复用 `isolation.bash_profile`/`bash_env`，应用禁止主动外连，独立 Caddy 提供动态 LAN HTTPS，Cookie 独立；单槽运行，关闭/打回/停止/崩溃均清理进程与凭据；预览副本（`BUGPILOT_PREVIEW_ID`）内自动合入强制关闭。
- **Mac 本机静态预览（`previews/static.py`）**：单仓库 Vue/Vite 显式登记配方，与 BugPilot 自身预览共享单槽，默认关闭且仅管理员手动启动。入口固定根 `vite build`，缺锁文件或本机 npm 缓存即失败。从唯一修复 OID 取快照，Seatbelt 断网安装与编译且禁用依赖生命周期脚本，校验并复制 `dist` 后仅在 `127.0.0.1` 托管；不启动业务后端、不复制库、不发邀请码，本机链接不入共享摘要或时间线。使用步骤见 [docs/INSTALL.md](INSTALL.md#可选mac-本机-vuevite-静态预览)。
- **微信小程序预览（`previews/wechat.py`）**：单仓库小程序工单的验收凭证，独立阶段（`runs.stage='wechat'`）、执行器与目录，不占 Web 单槽；预览副本内禁止生成。CLI 登记见 [docs/INSTALL.md](INSTALL.md#可选微信小程序预览)，核心边界如下：
  - **范围与控制面**：支持单仓库 npm 工程（`package-lock.json`、公共 HTTPS 源），兼容标准 npm `workspaces`（仅允许指向工程内安全相对路径的本地 workspace `link`，禁止越界）及 `--dir` 子目录工程；`.npmrc` 仅放行 `save-exact`、`engine-strict` 等无害白名单选项，拒绝任何 `registry`、认证凭据、代理、脚本钩子、`.pnpmfile.cjs`、`pnpm-workspace.yaml`、私有/SSH/Git 依赖与多锁文件。修复提交改动任意位置的 `package.json`、锁文件、Node 版本声明、包管理配置或 `vite.config.*`（以及配置了 `--restore` 或 `--build-network https` 时的 `scripts/`）时拒绝构建，安装后编译前二次校验防生命周期脚本篡改；工具与项目构建各自解析固定可信布局内的 Node.js，不共享依赖目录。
  - **隔离构建与出码**：独立执行器从 `git archive` 解包（限路径/链接/大小/数量），Seatbelt 内先受控联网安装（仅 443 出站与 DNS、禁回环，失败最多重试 3 次；允许生命周期脚本执行，不承诺该阶段无源码外发）；安装并复核控制面后才将登记的 `--restore` 被忽略路径以符号链接只读挂回快照（安装阶段读不到），再按 `--build-network` 策略执行编译（默认 `none` 断网，显式登记 `https` 时仅放行 443 与 DNS、禁回环）；父进程净化 `dist/`、重写最小 `project.config.json`（保留 `minifyWXML`/`minifyWXSS`/`bigPackageSizeSupport`/`libVersion` 以及包内安全的 `packOptions.ignore` 与 `packOptions.include`，剔除根路径与 `project.private.config.json`，拒绝 `ext.json`）并生成清单摘要。出码子进程通过 stdin 内存直传私钥给锁定版 `miniprogram-ci`，重编码为静态 PNG，外发至微信/COS 不可撤回。
  - **队列、Robot 池、监听过滤与权限**：每问题最多一个活动/就绪微信运行；执行器全局串行，解除同 AppID 全局单槽限制，多问题可并存待复测。可选 `--watch` 配置相对路径前缀后，修复完成自动出码仅在提交改动命中监听路径时触发（未命中记时间线并跳过，不影响手动生成）。`--robot` 支持 1–30 单值或区间（默认 `1-30`，高编号优先分配，超容按 LRU 复用，刷码优先沿用原 `robot`）。就绪后测试版本置为 `微信预览 #<运行编号>` 并进 `retest`。刷码后台串行、60 秒冷却、不改验收运行编号；正式构建仅管理员可生成/重建/刷码（失败绝不回退测试构建），二维码对全体项目成员可见。
  - **目录与日志**：托管私钥、工具与脱敏日志位于数据根 `wechat/<项目编号>/<AppID>.key`（0600）、`tools/miniprogram-ci/` 与 `logs/wechat/run-<编号>.log`（0600、8 MiB 上限）；预览目录位于 `~/.bugpilot/previews/wechat/<项目编号>/run-<编号>/`（就绪前清理 `source/`、`home/`、`tmp/`），项目级 npm 缓存位于 `isolation.cache_home()/wechat/<项目编号>/`。
- **Android 安装包预览（`previews/android.py`）**：与微信预览并存的构建端，独立阶段（`runs.stage='build'`，`build_runs` 记录端、来源与当前步骤），不占 Web 单槽；预览副本内禁止生成。登记信息保存在 `build_configs`（包名、签名证书指纹与构建配方只能由管理员在 Mac 上用命令行登记），网页只能切换「启用 Android 预览」与「修复后自动构建」，已启用时不能新增关联仓库。登记步骤见 [docs/INSTALL.md](INSTALL.md#可选android-安装包预览)。
  - **按端模型**：详情接口按端返回预览视图（`Preview.platforms`，顺序 微信 → Android → iOS；iOS 仅留位，不能构建）。每个问题每个构建端至多一个排队、构建、上传或就绪的运行，新运行在同一写事务内替换同端旧运行；停止与重建只作用于所选端，关闭与打回作用于全部端（先停就绪的，再取消未就绪的构建）。
  - **隔离构建（执行器 `bugpilot android-worker`）**：修复完成的那个事务里（开关打开且未设 `--watch` 或修复改动命中监听路径时；未命中记时间线并跳过）或管理员在卡片上构建时入队，入队只做不碰 Git 的检查（仅配置 `--watch` 时只读读取本轮提交改动文件列表）；Worker 在队列有变化和每分钟巡检时唤起独立执行器，全局串行。领取时复核运行仍为排队且授权未撤回（项目停用、关闭自动构建、预览副本内一律中止），然后依次：`git archive` 取唯一修复提交的快照（限路径、链接、大小与数量，不碰业务仓库工作区）；快照里有 `package-lock.json` 时按仓库声明的 Node.js 在 Seatbelt 内 `npm ci`（仅 443 出站与 DNS、禁回环，沿用微信的范围检查；失败最多试三次，已下载的包留在缓存里；安装后比对 `package.json`、锁文件与构建配置未被改写）；把登记的被忽略路径用符号链接只读挂回快照，业务仓库的其余部分仍被拒绝；在放行 HTTPS 与本机回环的沙箱里执行登记的构建命令（Gradle 需要回环端口，JVM 强制 IPv4 栈，临时文件写在本轮运行目录内——macOS 上的 Java 不认 `TMPDIR`；SDKMAN 安装的 Gradle 可读，项目常把它链接进自己的工具目录；**这一步可以联网并访问本机端口，签名口令对构建命令可读，不承诺无源码外发**）；按产物规则恰好收集一个文件并删除快照，再在断网沙箱里用 `aapt2` 与 `apksigner` 复核包名与签名证书指纹等于登记值，不符即删除产物并判失败。修复提交改动了 `package.json`、锁文件、npm 配置、Node 版本声明，或 Gradle 构建脚本与依赖声明（`build`/`settings.gradle(.kts)`、`gradle.properties`、`gradle-wrapper.properties`、`gradle.lockfile`、`libs.versions.toml`）时拒绝构建。就绪事务复核运行、授权与修复提交未变后置 `ready`、登记 `apks` 并 `preview.settle`。环境变量全部显式给出（不继承代理、凭据与用户配置），`JAVA_HOME` 为 SDKMAN 当前 Java，`ANDROID_HOME` 取环境或默认路径，npm 缓存与 `GRADLE_USER_HOME` 位于 `isolation.cache_home()/android/<项目编号>/`。单轮上限 35 分钟（安装 15 分钟、构建 20 分钟，按单调时钟），超时记失败；停止、替换、关闭与打回在核对 PID、启动标识与命令行后向执行器发 `SIGUSR1`，执行器另外每两秒复核一次，当前步骤随即结束进程组。执行器崩溃遗留的构建中运行在下次巡检置为失败；运行目录 `~/.bugpilot/previews/android/<项目编号>/run-<编号>/` 在就绪、失败、停止或替换后删除，脱敏日志在数据根 `logs/android/run-<编号>.log`。
  - **验收绑定**：`preview.settle` 在每次端状态变化后统一重算——任一端就绪或存在当前发布即为 `retest`，测试版本取最近就绪的一端（`Android 预览 #<运行编号>`），否则回到 `modified`；关闭与合入取「与最新修复提交一致」的最近一条就绪运行或当前发布。
  - **接口**：`transition` 的 `start_preview`/`stop_preview`/`refresh_qr` 用 `platform` 指定端；项目登记了多个构建端且 Web/static 单槽不可用而未指定时返回 `422`，只登记一个构建端时沿用该端；Web/static 单槽可用时未指定仍操作单槽。`GET /api/projects/{pid}/runs/{run_id}/log` 向管理员返回微信或 Android 运行的脱敏日志尾部。
  - **随发布附上的安装包（管理员上传）**：`POST /api/projects/{pid}/apk` 把原始请求体流式写入数据根 `apks/`（≤ 512 MiB，超过即中断并删除；外网入口另限 100 MB），写完后在短写事务内校验并入暂存（`apk_uploads`，令牌 24 小时内有效，可 `DELETE` 撤回）。校验用 build-tools 的 `aapt2 dump badging` 与 `apksigner verify --print-certs`，在断网 Seatbelt 沙箱内运行，除安装包与工具自身外读不到任何目录（业务仓库、数据根、主目录一律被拒）；包名须等于登记值，签名证书指纹须等于登记值，读不出包名与版本、签名校验不通过或缺工具都拒绝，不跳过校验。`transition release` 带 `apk` 时在同一写事务内把暂存包挂到发布记录（`apks.run_id`），时间线记「附安装包」。发布复测只从 `modified` 出发；唯一的例外是替换安装包：待复测下只有上传的包在提供（其余端至多就绪）时，带新包的发布在同一写事务里让旧包连同它那次发布一起作废（`revoke(…, "已替换")`），再挂上新包。任一端在排队、构建或出码时照常拒绝；被拒不影响暂存包，停掉那一端后同一份上传可直接发布。校验的两个子进程在线程池里运行（各限时 120 秒），不占事件循环。
  - **视图与下载**：带安装包的发布在 Android 卡片上显示为就绪（来源「管理员上传」），带应用名、版本、版本号、大小、SHA-256、包名与签名证书指纹。`GET /api/projects/{pid}/runs/{run_id}/apk` 沿用会话鉴权并支持 Range；`…/apk/qr.png` 的二维码内容是问题详情页链接（`?apk=<运行编号>`），登录后由页面自动下载。两者仅该项目成员可用，其他项目的成员与未登录请求一律 `404`。
  - **替换与清理**：「停止并移除」把那次发布置为 stopped 并移除安装包，问题按其余端重新判定；「替换安装包」是待复测下带新包的一次发布，旧包随它那次发布一起作废；确认关闭与打回（`relinquish`，各记一条时间线）和重新构建（`enqueue(retire=…)`）都会移除旧包。文件在事务提交后由后台任务删除，`apks` 行保留 `removed_at` 作为记录；删除项目一并删除其安装包与暂存。过期暂存以及回滚或中断遗留的文件，在下一次上传时清理。`bugpilot android remove` 在项目有进行中的构建或仍在提供的安装包时拒绝。
- **验收校验与旧页面防护**：
  - 关闭时核对最新验收记录（就绪预览 `stage='preview'`/`'wechat'`/`'build'` 或发布复测 `stage='release'`）的分支、提交与最新修复一致且测试版本完全匹配，才在关闭事务排入 `stage='merge'` 队列（Git IO 不在 Web 事务内）；多仓库、多提交、开关关闭或无有效绑定仅关闭并提示手动合并。
  - 确认关闭、打回、停止预览、Android 重建及微信刷码/重建均携带当前 `expected_run_id`，服务端在写事务内按所选端比对（关闭与打回按当前绑定的验收运行），不一致返回 `409` 且网页刷新不自动重试（无有效绑定时为 `null`，旧客户端未传字段时行为不变）。

### 单仓库合并规则与 Worker 恢复

1. 重跑 Git 元数据与 `_SAFE_CONFIG` 检查；修复分支须在 `refs/heads/bugpilot/`，分支头等于验收 OID，修复提交须仅有唯一领取基线父提交。
2. 基线已包含修复则幂等返回当前 tip；未漂移时等价 fast-forward。
3. 已漂移时要求当前基线为领取基线后代，以 `git merge-tree --write-tree --name-only <tip> <fix>` 预检：冲突、历史倒退或异常转 `manual`；无冲突则用 `commit-tree` 生成双父提交（依次为当前 tip 与原修复 OID），保留原修复提交在基线历史中。
4. 基线在原仓库检出时先做 `read-tree --dry-run` 只读预检：仅未暂存普通文本草稿阻塞且临时三方合并无冲突时记 `waiting`（不触碰工作区/暂存区/stash）；其他不安全情形转 `manual`。实际应用使用 `merge --ff-only --no-overwrite-ignore`；未检出时以带旧值的 `update-ref` 原子更新；在其他 worktree 检出则转人工。
5. Git 使用 `_git_env`（忽略用户/系统配置，禁用 hooks/签名/维护/外部传输）；提交消息为 `Merge <修复分支> into <基线> (<项目> #<Bug>)`。只更新本地基线，不推送、不部署、不删除修复分支或原 worktree。
6. **执行与恢复**：Worker 持 `worker.lock` 后先处理合并队列再处理修复队列（`runs.serial_worker` 保证串行）。新排队任务先执行，`waiting` 任务每次唤醒最多重试一次并重核开关、关闭状态与验收提交（首次等待写时间线，持续阻塞不重复写）；历史 `manual` 不自动重试；心跳过期、关开关或验收变化转 `manual`，Bug 保持 `closed`。

## 可重复检查

在 Python 3.13.13 和 Pydantic 2.13.4 下从项目根运行：

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_pi_agent.py -v
```

- `tests/test_pi_agent.py`：用真实 Pi、随包守卫扩展和模拟 OpenAI 兼容服务验证工具报告、无全局 AGENTS.md、简体中文与提交主题约束、13 种越界路径拦截、Seatbelt 沙箱与环境白名单、4 种浏览器启动拦截、`NODE_PATH`/`PLAYWRIGHT_BROWSERS_PATH`、自定义 agent 目录隔离、超时与进程组清理、401 与无报告分类。
- `tests/pi_stub.py`：提供 Pi 替身，供 `test_agents_api.py`、`test_worker.py`、`test_cli.py` 与浏览器验收隔离运行，不触碰真实 `~/.pi/agent`。
- `tests/test_agent_isolation.py` 与 `tests/test_repair.py`：验证 `bash_profile`/`bash_env` 边界、受保护清单、凭据扫描、沙箱内自提交折叠与提交主题清洗回退。
- `tests/test_apk.py`：发布复测附安装包——上传校验（替身工具带探针，证明沙箱内读不到被拒目录）、随发布入库、被拒、替换与移除、关闭打回的清理、下载鉴权与 Range、二维码内容、删除项目、校验期间不阻塞其他请求，以及 `bugpilot android set/show/remove`。
- `tests/test_android_preview.py`：Android 隔离构建的执行器。构建命令是替身脚本，在真实 Seatbelt 沙箱里产出替身安装包（不真的执行 npm ci、Gradle 或联网）——就绪、下载与通知，依赖与 Gradle 控制面拒绝，产物与登记不符或不是恰好一个，挂回被忽略路径（真实临时 Git 仓库），步骤标记，依赖安装三次重试与超时，构建中停止、替换与关闭打回的清理，单轮超时，崩溃恢复与目录清理，执行器锁与唤醒，三种网络规则，命令行配方登记，安装脚本的忙碌检测与停服等待，以及修复完成后的自动入队钩子。
- `tests/test_mergeback.py`、`tests/test_preview.py`、`tests/test_preview_flow.py`、`tests/test_static_preview.py`、`tests/test_wechat_preview.py`、`tests/test_build_preview.py` 与 `tests/test_release_merge.py`：覆盖 fast-forward、无冲突漂移合并、冲突、草稿 `waiting` 自动重试、多仓库/无绑定转人工、主分支改选与旧库迁移、Web/静态/微信预览隔离与生命周期、微信与 Android 按端并存（任一端就绪即可关闭、停掉一端不影响另一端、只登记微信的界面不变）、预览副本禁合入与禁 hooks。真实模型与真实构建闭环属独立验收项。
