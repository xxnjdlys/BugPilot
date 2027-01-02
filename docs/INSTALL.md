# 在 macOS 和 Linux 安装 BugPilot

每台宿主机的每个登录用户安装一次，多个项目共用。安装器不登记项目，不更改系统证书信任、其他 Caddy 实例或公网设置。使用编程助手时从 [AI 接入指南](../get-started.md) 开始。

**按场景快速导航**：
- 首次必做 3 步：[准备和安装](#准备和安装) → [管理员登录](#管理员登录) → 回到 [README 登记项目](../README.md#手工快速上手)
- 手机/局域网访问：[局域网和证书](#局域网和证书) · [自有域名真证书](#可选自有局域网域名真证书)
- 异地协作与多端预览：[外网访问](#5-开放一个项目并验证) · [网页/微信/Android/iOS 预览](#bugpilot-自身修复预览)
- 运维与换机：[升级、恢复和停用](#升级恢复和停用) · [存储盘点与换机](#存储盘点与换机)

> **Alpha 验收提示**：当前自动化回归覆盖单机与临时环境全流程；全新 Intel Mac、真实常驻服务升级恢复、跨平台外部助手与真机 OTA/覆盖安装仍在持续实机验证，建议先使用测试仓库体验。

## 准备和安装

### 检查环境

用 `uname -s` 区分平台，`id -u` 应非零。只用普通登录用户安装。缺少系统沙箱、用户服务会话或遇到其他平台时停止安装。

**Linux** 需要可用的 systemd 用户会话，无需桌面。先检查以下命令，再运行安装预演。

```sh
systemctl --user show -p Version
/usr/bin/bwrap --version
git --version
python3.13 --version
python3.13 -m venv --help
caddy version
```

- 准备 Bash、coreutils、Git、tar、CA 证书、Python 3.13.x（含 venv 和 pip）、Caddy 2.x 和支持 `--disable-userns` 的 Bubblewrap。Ubuntu ARM64 实测使用 Bubblewrap 0.9.0。只需要 Caddy 可执行文件，不必启用系统级 Caddy 服务。源码构建和 Pi 还需 Node `>=24.20.0 <25` 与 npm。自动修复另需 Pi、模型授权、`fd` 和 `rg`（ripgrep）。Debian/Ubuntu 的 `fd-find` 提供 `fdfind`。若只有该命令，请先核对来源，并在用户 PATH 中为它创建名为 `fd` 的符号链接，不要覆盖已有文件。用 `fd --version`、`rg --version` 核对 Pi 离线搜索工具。
- `bwrap` 是 Bubblewrap 提供的命令，BugPilot 在 Linux 上用它隔离项目命令，安装前必须可用。精简镜像可能未预装。Debian/Ubuntu 缺失时，请管理员安装 `bubblewrap`。即使能显示版本，内核或 AppArmor 也可能拒绝创建用户命名空间。预演会实测只读挂载、私有文件隐藏、目录写入和网络隔离。失败时请管理员核对系统审计记录与发行版针对 `/usr/bin/bwrap` 的配置。安装器不会修改系统策略，不要全局关闭限制或改用 root。
- Linux 接入验证和修复命令仅有沙箱内部回环网络。缺少依赖时可按[Linux 依赖预取](#linux-依赖预取)单次授权下载。依赖 Seatbelt 的预览构建、签名和 macOS 隧道管理不在 Linux 接入范围内。

**macOS**（`Darwin`）使用 Apple Silicon 或 Intel Mac 的桌面会话，纯 SSH 无桌面会话不适用。以下两项都应成功，表中的安装示例适用于 Mac。

```sh
/bin/launchctl print "gui/$(id -u)" >/dev/null
test -x /usr/bin/sandbox-exec
```

| 用途 | 需要通过的检查 | 缺失时 |
| --- | --- | --- |
| 仓库管理 | `xcode-select -p`、`git --version` | 用户在本机运行 `xcode-select --install`，安装完成后重试 |
| 安装器和服务 | `python3.13 --version` 为 3.13.x，`caddy version` 为 2.x | 可用 `brew install python@3.13 caddy`；也可使用 `pyenv install 3.13.13` 或 `uv python install 3.13`（使用 `uv` 时若 `python3.13` 不在 `PATH`，运行 `$(uv python find 3.13) scripts/install.py`） |
| 源码构建、Pi、BugPilot 自身预览 | `node -v` 满足 `>=24.20.0 <25`，`npm -v` 可用 | 直接复用本机已有的 `n`、`nvm`、`fnm`、`Volta`、`mise`、`asdf` 或 Homebrew Node 24（新装请显式指定 `brew install node@24`），无需切换管理器 |
| 自动修复 | `fd --version`、`pi --version` | `brew install fd`，Pi 安装见下文。缺少模型登录不影响服务安装 |

安装器不会代装工具。使用 `brew` 前先确认 `brew --version` 可用，否则按 Homebrew 官方说明准备或选用已有工具。**已有满足要求的版本管理器（`n`、`nvm`、`fnm`、`Volta`、`mise`、`asdf`、`pyenv`、`uv`、`SDKMAN`、`FVM`、独立 Flutter SDK、`GVM` 或 Homebrew）时直接复用，无需更换管理器。** 安装和构建请在业务仓库外进行。

**安装 Pi**：在任意满足 `>=24.20.0 <25` 的受信任 Node 环境中执行 `npm install -g @earendil-works/pi-coding-agent`（如使用 `n`，可用 `N_PREFIX="$HOME/.n" n exec <24.x版本> npm install --global --prefix "$HOME/.n" @earendil-works/pi-coding-agent` 保留全局默认 Node），随后确认 `pi --version` 可用。

### 选择安装来源

- **预构建发行包**已含前端。按当前系统选择可信版本的 `bugpilot-0.2.0-macos.tar.gz` 或 `bugpilot-0.2.0-linux.tar.gz` 及配套 `.sha256` 放在空目录，按实际版本替换文件名。核对校验文件仅列出该包，macOS 执行 `shasum -a 256 -c bugpilot-0.2.0-macos.tar.gz.sha256`，Linux 执行 `sha256sum -c bugpilot-0.2.0-linux.tar.gz.sha256`。看到 `OK` 后再解压并进入发行目录。校验失败或来源不明时停止。助手自动下载见[发行包校验示例](../get-started.md#附录下载并校验发行包)。
- **源码**需先构建前端。将可信仓库的指定版本检出到独立目录，核对 `git rev-parse HEAD`、`.python-version` 和 `.node-version`。在源码根运行 `npm --prefix web ci`、`npm --prefix web run build`。构建会清空 `web/dist`，重新生成 `index.html`、`manifest.json`、资源与许可文件。只安装服务无需在源码根创建开发用的 `.venv`。

使用预构建包安装服务可跳过 Node、npm、Pi 和开发检查工具。两种来源均须准备 Python 3.13 和 Caddy。安装器按 `requirements.txt` 中的直接依赖和 `requirements.lock` 中的传递依赖版本安装。首次安装和每次升级都需要能获取对应架构的 Python 包。

### 预演与启动

在选定的目录运行下列命令。已有受管安装请改走[升级流程](#升级恢复和停用)。

```sh
python3.13 scripts/install.py --dry-run
python3.13 scripts/install.py
"$HOME/.local/bin/bugpilot" doctor
```

1. 预演列出架构、Python 版本、PATH 来源、Caddy 路径、数据根、服务、端口、URL 和证书路径。它会试着绑定本机地址，升级时还会通过 launchd 或 systemd 用户会话核对原服务，不写入安装目录、不执行 pip、不启停服务。**端口或服务预检警告可能伴随退出码 0**，请查看输出，处理后再预演。默认端口见[后台服务](#后台服务)。如有冲突，预演与安装都传相同的 `--api-port`、`--external-port` 或 `--lan-port`，三个端口须互异且在 1024–65535 之间。
2. 正式安装会在准备新版本前和切换前检查端口，冲突时停止安装，不接管其他服务。安装器新建独立 venv，安装依赖，校验 CLI 和 Caddy 配置，再启动登录用户的后台服务。需可用的 Python 包索引或事先准备的离线 wheel。看到 `Installed BugPilot …` 后再检查服务。
3. 体检应显示本机 HTTP API 与 HTTPS 均正常。记录实际地址。安装完成会自动检测 `~/.local/bin` 是否在当前 `PATH` 并输出首次上手 4 步清单（安装器不修改 shell 配置）。若终端找不到 `bugpilot`，可直接使用 `"$HOME/.local/bin/bugpilot"`，或按需将 `export PATH="$HOME/.local/bin:$PATH"` 加入当前 shell 的配置文件（如 `~/.zshrc` 或 `~/.bashrc`）。若仅 Pi 未就绪，继续[管理员登录](#管理员登录)和 [Agents 配置](#agents)。

### 安装位置与路径

macOS 默认数据根为 `~/Library/Application Support/BugPilot`，Linux 为 `$XDG_DATA_HOME/bugpilot`（默认 `~/.local/share/bugpilot`）。数据根仅当前用户可访问（0700）。`versions/` 保留程序、SPA 和 venv，`current` 指向生效版本。数据库、附件、日志、证书跨升级保留。自定义 `BUGPILOT_HOME` 时使用专用绝对路径，新安装不要指向非空目录。后续操作沿用同一数据根。

后台服务不依赖交互式 shell 的启动文件。首次安装会将固定工具目录（含 `n`/`nvm`/`fnm`/`Volta`/`mise`/`asdf`、`pyenv`/`uv`、`SDKMAN`、`FVM`、`GVM`、`rbenv`、Homebrew）和终端 PATH 中的绝对路径写入包装器，并在用户服务中保留有效的 `ANDROID_HOME`、`ANDROID_SDK_ROOT`、`JAVA_HOME`、`FLUTTER_ROOT`、`DEVELOPER_DIR` 及官方白名单内的 Flutter Pub 源配置。请从可信终端运行，避免混入项目工具目录。

- **受管路径**。启动、重启、局域网重绑和默认升级都完整沿用原受管 PATH，即使当前终端或版本管理器新加了工具目录。原 PATH 缺失或含相对路径时会停止操作。需要重新采集时，先核对终端环境，在预演和正式升级时都加 `--refresh-path`。
- **端口**。按命令行参数、环境变量（`BUGPILOT_API_PORT`、`BUGPILOT_EXTERNAL_PORT`、`BUGPILOT_LAN_PORT`）、原包装器、默认值的顺序取值。单独刷新 PATH 不改变端口。多网卡或地址变动见[局域网和证书](#局域网和证书)。
- **Node 选择**。Pi 优先使用管理器中符合服务版本要求的 Node。BugPilot 自身预览还要求配套的 npm，忽略 PATH 中任意同名程序和被重定向的安装目录。本机预览可通过绝对路径 `N_PREFIX` 指定可信的 n 目录。业务项目的 `bugpilot inspect --json` 从固定安装位置按项目版本声明匹配，不继承项目里的 Node。相同版本的 Homebrew 候选中，Apple Silicon 优先 `/opt/homebrew`，Intel 优先 `/usr/local`。终端可用而服务缺工具时，先核对 `bugpilot doctor` 的 Pi 和 PATH，再检查版本及安装位置。

### Linux 依赖预取

`guide verify` 默认不联网下载。先核对登记主分支的依赖清单、包名和版本，确认允许向官方源披露这些信息。只对本次命令添加 `--fetch-deps <清单相对路径>`，多份清单重复传入。交互式 `init` 会分别询问命令执行、缓存写入和各清单的下载权限。未授权时仍可使用已有缓存。不要把本次下载授权写入开发规范。

以下示例按项目选用，`ID` 是已登记的项目编号。多仓库另传 `--repo`。在非根目录的 Node 项目中同时调整清单路径与命令的工作目录。

```sh
bugpilot guide verify --project "$ID" --fetch-deps package-lock.json --command 'npm ci --offline --no-audit && npm test' --json
bugpilot guide verify --project "$ID" --fetch-deps requirements.txt --command 'python -m venv .venv && .venv/bin/python -m pip install --no-index --only-binary=:all: -r requirements.txt && .venv/bin/python -m unittest discover' --json
```

- npm 支持带官方 HTTPS 地址和 SHA-512 完整性字段的 v2/v3 `package-lock.json`。仅从 `registry.npmjs.org` 获取压缩包。导入 npm 缓存、安装脚本和测试都在断网沙箱内执行。
- Python 支持 `requirements.txt`、`requirements-dev.txt`、`requirements.lock` 等逐行固定的 `名称==版本`。需列全传递依赖，约束另存时追加 `--fetch-deps requirements.lock` 并在 pip 命令中加 `-c requirements.lock`。用 BugPilot 运行环境的 pip 选择当前 Linux 架构和 Python 3.13 兼容的 wheel。只从 `pypi.org` 获取版本元数据，从 `files.pythonhosted.org` 下载 wheel 并校验 SHA-256。建议在清单中附 `--hash=sha256:…` 独立锁定摘要。其他解释器版本的二进制包可能不匹配。
- 暂不支持自动解析版本范围、源码包、私有源、Git 或本地依赖。锁文件中出现不支持的来源、校验失败或下载超时会在执行项目前停止。单次最多 16 份清单、1500 项依赖，单包上限 64 MiB，总下载上限 512 MiB。预取和验证共享 `--timeout`。
- 需要可直连官方源的公网 IPv4 和受信任的系统 CA。下载器拒绝非公网解析、重定向和任意 URL，不继承代理、Cookie 或仓库的下载配置。使用合成 IP 的代理环境可能被拒绝，请管理员核对官方域名的解析和直连策略，不要关闭主机防护。
- 经校验的文件存放于数据根 `linux-deps/`，按仓库路径分开。Python wheel 只读挂载，npm 按完整性摘要复用受管包缓存。后续验证可省略 `--fetch-deps`。自动修复不能自行申请新下载，依赖变化时重新核对清单。仅允许可信项目使用共享工具缓存。

## 管理员登录

**只在本人的终端操作。** 首次安装时，本机登录页会提示运行 `"$HOME/.local/bin/bugpilot" admin-code` 创建管理员码。已有管理员用 `"$HOME/.local/bin/bugpilot" admin` 查看现有码。不要向助手提供邀请码、截图或终端输出。

已有管理员再次执行 `admin-code` 需要在交互终端确认。直接回车取消，非交互调用会被拒绝。确认后旧码失效，所有管理员会话退出。旧版未保留明文时也要先确认换码。

打开本机 API 地址（默认 `http://127.0.0.1:18761`），粘贴管理员码登录。使用回环 HTTP 无需信任根证书。首次没有项目时，按 [README](../README.md#手工快速上手) 在仓库目录登记。成员邀请码可在网页管理，也可由管理员在本机用 `bugpilot code` 查看。

## 自动化接入

**接入能力检查**。安装前后都用受管路径核对 `--version`。`doctor --help`、`inspect --help`、`cert --help`、`domain --help` 应支持 `--json`，`guide --help` 与 `static-preview --help` 应可用，`init --help` 应包含可选位置参数 `path` 及 `--json`、`--branch`、`--default-branch`、`--auto-merge`、`--no-auto-merge`、`--allow-model-data`、`--allow-shared-repo` 和 `--expect-registration`。用 `guide verify --help` 核对 `--command` 和 `--json`。仅 Linux 的依赖预取需要 `--fetch-deps`，macOS 不提供此参数。相同版本号可能对应不同构建。旧版缺能力时仅使用已支持的只读命令。

首次登记或实际新增仓库时，`init` 要求模型数据授权。交互终端默认取消，`--plain` 关闭样式和菜单、`--access` 指定访问范围，均保留授权确认。仅去色可用 `NO_COLOR=1`。

**交互授权**。按 Esc 取消当前操作，Ctrl+C 或输入结束会中止等待确认的操作。已完成的登记仍保留，可再次运行命令检查。首次接入时，执行仓库命令、允许下载、保存托管规范、读取签名材料、外发构建包、自动构建和确认后合入分别选择。直接回车不会打开这些新权限。命令支持的 `--json` 或 `--no-input` 模式不弹出交互确认。自有域名删除需显式传 `--yes`。密钥与令牌请勿粘贴到聊天或写入业务仓库。

- `init` 每次在沙箱预演验证命令前，先确认命令和缓存写入。macOS 需同时确认沙箱联网，Linux 按清单单独确认预取，拒绝下载时可离线验证。只有在确认过的基线提交上通过沙箱验证的命令才会写成标准检查步骤。跳过或失败时保留待核实说明。保存托管规范须另行确认。补装 SDK 经单独确认后，从用户主目录调用体检核对的管理器入口。找不到可信入口或 Python 安装根与体检不符时跳过，不改写用户配置。
- 最后一步只启用勾选的项目。已生效的自动化开关保持原状。若确认期间仓库、预览配方或所选微信出码模式发生变化，本次选择不生效，请重新核对。
- Android 和 iOS 可手动提供证书指纹。向导先征得同意才查找本机签名材料。开启自动构建时，还须分别确认允许下载依赖和读取签名材料。向导保存前复核仓库、预览配置与合入开关，有变化则中止本次保存。停用预览前若已开启自动构建，拒绝重新授权会维持停用。脚本仅传 `--enable` 无法恢复这类配置，确需恢复自动构建时请在取得授权后传 `--auto-build`。

**脚本升级注意**。使用 `--json`、`--no-input`、`BUGPILOT_NO_PROMPT=1` 或非终端输入输出时，调用方须事先取得授权并显式传 `--allow-model-data`，否则拒绝首次登记或新增仓库。不要将该参数设为全局默认。仅重复登记相同仓库无需再次授权。

**体检与登记之间的状态校验**。AI 接入时，从每次 `inspect --json` 保存 `target_path`、`scan_root` 和 `registration_snapshot`。在主仓的 `target_path` 下运行 `init --expect-registration "<主仓快照>"`。每个关联仓追加 `--repo "<目标目录>" --expect-registration "<该目录快照>"`。按主仓及参数顺序逐一对应，包含原始子目录。快照用于检查目录与项目归属，不能代替授权。脚本省略快照时只检查本次命令开始至写入间的变化。范围变化请重新体检，勿自动重试。

| 命令 | 判断结果 |
| --- | --- |
| `bugpilot doctor --json` | `ok` 汇总宿主机、SQLite、工具、模型、服务和适用的隧道检查。即使非零退出也解析报告。`external.tunnel_running` 为 `null` 表示未检查；`playwright.ready` 指示全局 Playwright 与 Chromium 是否就绪（Web UI 自动化验证可选，不影响 `ok`）。`projects` 只列编号和开关等摘要，不含项目名和阻塞详情。局域网判断见[局域网和证书](#局域网和证书)。 |
| `bugpilot inspect [目录] --json` | `ok` 表示读取完成。`registrations` 列出匹配项目，`registration` 为首选项目，未登记或有歧义时为 `null`。`stacks[]` 中 `sdk_installed`、`sdk_ready`、`agent_path_ready` 分别指检测到安装、满足可识别的声明、可为修复命令自动选中。`guides` 对比主分支与工作区的开发规范（`effective_source` 为 `repository`、`managed` 或 `none`，`uncommitted_files` 列出工作区存在但未合入主分支的规范）。读取当前工作区，`git.baseline_matches_head` 比较当前提交和已登记或默认基线，未提交的改动不代表基线内容。 |
| `bugpilot init --json` | 在目标仓库运行。`ok` 表示登记成功，`enabled` 和 `blockers` 表示修复开关和阻塞情况。`admin_initialized` 只表示本机能查看管理员码。 |
| `bugpilot guide show\|set\|export\|remove\|verify` | 按项目与关联仓库（多仓传 `--repo`）管理本机托管开发规范与沙箱工具链兜底，不改动业务仓库。`set` 支持 `--stdin` / `--file`（UTF-8、≤ 6000 字符、逐行拦截疑似凭据与 `KEY=...` 赋值占位符）及 `--toolchain <工具>=<精确版本>`（仓库无版本文件时的沙箱兜底版本）；主分支已有跟踪规范时优先使用主分支规范，内部规范自动休眠。`verify --command "<命令>" [--json]` 在主分支 `git archive` 快照中实测命令并预热缓存。macOS 使用 Seatbelt，Linux 使用 Bubblewrap，下载方式见[Linux 依赖预取](#linux-依赖预取)。`export` 默认输出至标准输出。 |

登记返回的 `readiness` 按项报告本机 API 与 HTTPS（`services_ready`）、当前模型授权（`pi_ready`）、开发规范（`guides_ready`）及各仓库 SDK（`all_sdks_ready`、`repositories[].pending_stacks`）。服务或模型检查异常可返回 `null`。所有仓库共用一次工具选择。分支提交不一致、未识别技术栈、扫描不完整或版本冲突时，SDK 待核对。查看 `repositories[].baseline_matches_head` 与 `pending_stacks`。登记成功不保证基线构建成功。

`doctor --json` 的 `projects[].readiness` 和 `init --json` 的 `readiness` 同时报告项目、自动修复、验证环境（`project_ready`、`repair_ready`、`verification_ready`）和四端 `previews`。每端分别列出是否登记、启用、就绪。环境就绪不代表测试或构建已经通过。

机器调用使用命令支持的 `--json`，读取单份 JSON 并检查退出码。参数错误为 2，操作失败或诊断未就绪为 1，取消为 130。错误对象查看 `error` 与 `error_kind`，诊断或验证失败时保留检查结果。显式 `--stdin` 仍从标准输入读取内容。只读检查不创建数据库或执行迁移。以上输出不含邀请码。`--branch` 选本地基线，`--access lan|both` 选访问范围，`--auto-merge` / `--no-auto-merge` 单独控制合入。重复登记保留暂停状态和未改的显式设置。交互时默认查看已登记项目的状态，选择继续配置可补齐后续步骤。脚本不传分支选项时保留原设置，`--default-branch` 与 `--branch` 互斥，用于恢复按仓库自动选择。自动基线可能随本地分支列表改变。

只登记独立 Git 仓库，链接工作树请改选主工作目录。登记范围为整个仓库，保留目标子目录的开发规范。`inspect` 和 `status` 按 Git 根目录匹配，优先主仓（`role=primary`），其次唯一关联仓（`linked`）。仅关联多个项目时，按候选编号运行 `status --project ID`，从选定的主仓管理。

在关联仓独立建项或将已登记仓库新增至其他项目，须另行确认共享。非交互时仅在所有重叠仓库均获准后添加 `--allow-shared-repo`。各项目独立处理修复和暂停。

`--repo` 可重复，仓库应为同级物理目录。指定统一主分支时每个仓库都须有该分支。多仓项目不能开启自动合入，追加不同仓库会关闭原开关。已启用微信、Android、iOS 或静态预览时需先停用。外网项目不得与其他项目共享仓库。网页同样执行上述规则，只能关联已登记仓库。新增时分别确认共享和模型数据范围，修改选择后重新确认。

## Agents

用 `pi auth login` 在本机登录服务商（若通过 `n` 安装在 `~/.n/bin` 且未加入 `PATH`，可用 `N_PREFIX="$HOME/.n" n exec <24.x版本> "$HOME/.n/bin/pi" auth login`）。完成后运行 `bugpilot agents refresh` 和 `bugpilot doctor`。即使目录已刷新，当前选定的模型不可用或未授权时刷新命令仍返回非零。凭据由 Pi 保管，BugPilot 通过 `pi auth check --provider <名称> --json --no-refresh` 离线检查，不读取密钥。就绪不代表已验证模型调用权限。

- **选择模型与思考强度**。首次未保存配置时优先选择已就绪的模型。管理员在「设置 → Agents」选择和收藏模型，按所选模型实际支持的档位调整思考强度（默认「均衡 `medium`」；切换到不支持该档位的模型时自动优先映射至更轻档位，避免退回重度思考拖慢简单修复）与单次修复超时上限（5–30 分钟，默认 15 分钟）。目录由本机 Pi 提供，可手动刷新。切换服务商会改变项目资料的接收方，先核实所有启用项目的授权。保存后从下一条任务起全局生效。
- **扫描与手动运行**。默认每小时整点和半点扫描，可设 1–1440 整数分钟，其他间隔从保存时计算。错过多轮只补一次。管理员在无阻塞的项目点「立即请求修复」后由后台执行（即使项目已暂停定时自动修复，也可手动触发一轮且保持暂停状态），重复请求会合并，不改变定时计划。命令行 `bugpilot run` 也不受间隔限制；指定项目时仅修复该项目（无阻塞时亦允许对已暂停自动修复的项目执行一轮），同时检查全局待合入任务，`--all` 与定时扫描仍跳过已暂停项目。按结果中的阶段、项目与运行编号区分，使用 `bugpilot log <运行编号>` 查看对应记录。
- **运行环境**。已验证 Pi 1.10.0 / 1.11.0，自动化测试基线为 1.10.0。修复不加载 Pi 用户设置里的 packages、skills、全局 AGENTS.md 或 MCP，思考档位由 BugPilot 按模型能力显式传入 `--thinking`。工具缺失时先检查服务 PATH。

## 后台服务

以下列出默认端口，自定义安装以实际配置为准。

| 服务标识 | 后台活动名 | 行为 |
| --- | --- | --- |
| `local.bugpilot.lan` | `bugpilot-lan` | `bugpilot serve --entry lan`，仅监听 `127.0.0.1:18761` |
| `local.bugpilot.external` | `bugpilot-external` | `bugpilot serve --entry external`，仅监听 `127.0.0.1:18762`，无 Access 配置时拒绝请求 |
| `local.bugpilot.scheduled` | `bugpilot-scheduler` | macOS 每分钟执行 `bugpilot run --scheduled` 检查是否到期，Linux 每次退出后等待 60 秒再执行 |
| `local.bugpilot.caddy` | `bugpilot-caddy` | 独立 Caddy，HTTPS :8443 → `127.0.0.1:18761`，读取数据根的 `caddy/Caddyfile`（安装、升级和重绑时写入），独立存储，管理接口和 HTTP 重定向关闭，不修改本机已有的代理服务或其他 Caddy 实例 |

Linux 将这四个服务写入 `$XDG_CONFIG_HOME/systemd/user`（默认 `~/.config/systemd/user`），名称追加 `.service`。需保持用户会话可用，安装器不启用退出后驻留。可用 `systemctl --user status local.bugpilot.lan.service` 检查运行状态，查看数据根的 `logs/` 和 `journalctl --user -u local.bugpilot.lan.service`。

在 macOS「登录项与扩展 → 允许在后台」中按活动名核对。无人值守需保持 Mac 已登录、唤醒并联网。诊断时运行 `bugpilot doctor`，查看 `~/Library/Application Support/BugPilot/logs/` 和 `launchctl print gui/$(id -u)/local.bugpilot.caddy`。若终端 PATH 不同，检查安装器输出的 Caddy 路径以及 `bugpilot doctor` 打印的 Pi 与 PATH。不要改动其他服务。

## 局域网和证书

配置了局域网地址后，`bugpilot init` 单独打印局域网访问链接，比如 `https://192.168.1.20:8443/p/P0001`。终端和 PNG 二维码使用同一个私有 IPv4，不需要手机解析 `.local`。已开启 `both` 的项目同时显示局域网和外网链接，二维码仍指向外网入口。

Linux 默认只监听本机回环地址。如需局域网访问，预演和安装都加 `--lan-ip <本机私有IPv4>`。macOS 安装器自动选择本机私有 IPv4，多网卡时可用 `--lan-ip` 指定地址。Caddy 只绑定回环和选中的 IPv4，不监听公网 IPv6，只接受来自私有或本机地址的请求。`<Mac 的 LocalHostName>.local` 仍可用作备用名称，可通过 `--lan-host` 指定。没有私有 IPv4 时仅能本机访问。`doctor --json` 返回 `lan.loopback_only` 和 `lan.hint`。`services.lan_https.healthy` 仅验证回环 HTTPS，不保证其他设备可达。即使 JSON 给出二维码路径，也不要把回环链接发给其他设备。

初装时仅限本机的服务会保留此设置。需要开放时，先确认所选私有 IPv4 属于本机及网络可信，经授权按[升级流程](#升级恢复和停用)在预演与正式命令中都加 `--lan-ip <本机私有 IPv4>`。复查绑定和证书，再用同网设备验证实际链接。

**Linux 换址**时，若 `lan.binding_stale` 为真，按上述升级流程显式指定新的本机私有 IPv4。重启不会自动选择另一块网卡。

**macOS 自动重绑**。绑定的地址离开本机后（切换 Wi-Fi 或 DHCP 换址），`bugpilot start`、`bugpilot restart` 和每分钟的定时任务都会检查原地址是否仍在网卡上，失效时重新探测私有 IPv4。重绑会先检查新地址的 HTTPS 端口，即使 Caddy 已经在旧地址运行。若新端口不可用，保留原配置，不同步 DNS 或重启服务。检查通过后，经 `caddy validate` 校验再改写包装脚本和数据根的 `caddy/Caddyfile`，重启 Caddy 与两个后端，并重画局域网二维码，同时重绑陈旧的活跃局域网网页/静态预览（定时任务也会在主服务在线时自愈 IP、域名、证书或进程漂移的活跃局域网预览）。仍有效的地址不会被改写（多网卡下用 `--lan-ip` 选定的地址保留），仅回环的安装也不会因此开放局域网。本机暂时没有私有 IPv4 时保持现状，`bugpilot doctor` 会指出绑定失效，联网后自动重试。

Caddy 首次成功启动后，公开 CA 证书位于[数据根](#安装位置与路径)下的 `caddy/data/caddy/pki/authorities/local/root.crt`。

BugPilot 内置了便捷的局域网根证书分发与多端安装引导（**仅提供公开根证书，绝不接触私钥，且外网入口不暴露**）：

- **扫码自助引导页**：局域网内任意手机或电脑打开 `https://<局域网IPv4>:8443/cert`（也可在工作台「设置 → 局域网证书」、问题详情页静态/iOS 预览卡片点「扫码装证书」，或在宿主机终端运行 `bugpilot cert` 直接扫终端二维码）。首次访问遇浏览器“不安全连接”拦截时，iPhone Safari 点「显示详细信息 → 访问此网站」、Android/Chrome 点「高级 → 继续前往」即可进入引导页（微信内请切到 Safari 或默认浏览器）。
- **多端最短安装路径**：
  - **iPhone / iPad**：在 Safari 下载自动打包的 Apple 描述文件 `.mobileconfig` →「设置 → 已下载描述文件」核对指纹并安装 →「设置 → 通用 → 关于本机 → 证书信任设置」开启完全信任。
  - **Android / 鸿蒙**：下载 `bugpilot-root-ca.crt` → 系统设置搜索「CA 证书」选择文件并确认「仍然安装」。
  - **macOS / Windows / Linux（其他局域网电脑）**：引导页提供内置 SHA-256 指纹强制比对的一行安装命令（免 `sudo` / 免管理员，macOS 信任当前用户登录钥匙串、Windows 导入当前用户根证书存储、Linux 导入当前用户 NSS 证书库并校验保存 CA 文件），也可下载 `.crt` / `.cer` 手动导入。已配置[自有局域网域名真证书](#可选自有局域网域名真证书)时，「设置 → 局域网证书」与 `/cert` 会自动提示当前域名已受信任、免装根证书。
- **命令行快捷操作**：
  - `bugpilot cert`：查看指纹、引导页地址并在终端打印扫码二维码（`--json` 输出结构化信息）。
  - `bugpilot cert export [目录]`：仅导出公开证书文件（`.crt`、`.cer`、`.mobileconfig` 与 `FINGERPRINT.txt`），方便通过 AirDrop 或企业微信离线发送。
  - `bugpilot cert trust-mac`（仅 macOS）：在交互终端展示指纹并经本人确认后，为本机当前用户添加登录钥匙串 SSL 信任并用 `curl` 严格验通。

如需手工操作，将**仅 `root.crt`** 通过可信渠道交给需要访问的设备，核对证书指纹后按设备策略安装并信任；不发送私钥、数据库或整个 `caddy/` 目录。安装器和 Caddy 不自动改变宿主机或访问设备的信任设置。

**Mac 浏览器仍提示 `Not secure`？** 仅导入证书不等于已信任。可运行 `bugpilot cert trust-mac` 按提示核对指纹确认，或手动核对 `openssl x509 -in "$HOME/Library/Application Support/BugPilot/caddy/data/caddy/pki/authorities/local/root.crt" -noout -fingerprint -sha256` 后在本机执行：

```sh
security add-trusted-cert -r trustRoot -p ssl -k "$HOME/Library/Keychains/login.keychain-db" \
  "$HOME/Library/Application Support/BugPilot/caddy/data/caddy/pki/authorities/local/root.crt"
/usr/bin/curl --noproxy '*' https://127.0.0.1:8443/healthz
```

这只添加当前用户的 SSL 信任，不要加 `sudo`、`-d` 或跳过 TLS 校验。完全退出浏览器后重开。其他局域网设备须各自处理信任；公网 `workers.dev` 链接或下文的自有局域网域名真证书不需要安装此 CA。

### 可选：自有局域网域名真证书

如果团队拥有托管在 **阿里云 DNS（Alidns）** 或 **Cloudflare DNS** 的自有域名，可以让 BugPilot 通过 ACME **DNS-01** 自动签发 **Let's Encrypt** 公共受信任通配符 HTTPS 证书（同时覆盖 `<域名>` 与 `*.<域名>`），并按局域网网段自动维护独立别名（如公司 `office.<域名>`、家里 `home.<域名>`）与零缓存递增代号（`lan1.<域名>`、`lan2.<域名>`…）。配置后，同一局域网内的 iPhone、Android、电脑与微信扫一扫均**无需安装任何自签根证书**即可免告警访问与无线直装，且公司与家庭 Wi-Fi 来回切换互不污染缓存。

```sh
# 交互向导配置（隐藏输入最小权限 DNS 凭据，默认签发通配符真证书、重载 Caddy 并自检解析）
bugpilot domain set

# 切换新 Wi-Fi 后直接运行 restart：首次遇到新路由器自动弹窗一键绑定 office / home 或临时 lanN（按路由器网关 MAC 精确识别，两地同网段如 192.168.31.* 也能区分）
bugpilot restart
bugpilot restart --alias office

# 也可手动查看或增删路由器/网段别名映射
bugpilot domain alias list
bugpilot domain alias set home
bugpilot domain alias remove home

# 查看证书状态与生效入口 / 手动续期 / 手动同步 A 记录 / 移除并切回自签根证书
bugpilot domain show
bugpilot domain renew
bugpilot domain sync-dns
bugpilot domain remove
```

- **最小权限凭据**（仅保存在本机 0600 权限的 `domain.toml`，绝不写入业务仓库）：
  - **阿里云 DNS**：使用仅授予该单域名 `alidns` 记录读写权限的 RAM 子账号 AccessKey（勿用主账号密钥）。
  - **Cloudflare DNS**：使用仅授予目标域名 `Zone → DNS → Edit` 单一权限的 API Token（自动设灰云 DNS-Only）。
- **防 DNS 缓存与自动维护**：
  - 证书到期前 30 天内由后台定时任务静默续期并重载 Caddy；
  - `bugpilot start`、`bugpilot restart` 与局域网自动重绑都会对齐云端 A 记录，且 `bugpilot doctor` 会真实核对本机 DNS 解析结果与当前私网 IP；
  - 同一常用网段下若 DHCP 换了新 IP 或命中旧 DNS 缓存，BugPilot 在同步别名的同时会自动递增一个全新零缓存入口（`lan1`、`lan2`…）供二维码、通知与本机立即使用，待旧缓存过期后自动切回常用别名并清理过期代号；同基域各子域之间共享局域网登录态，切换无需重新输邀请码。
- **路由器 DNS 重绑定保护**：若签发成功但局域网内设备长时间解析不到私有 IP，通常是路由器开启了「DNS 重绑定保护（DNS Rebind Protection）」，请在路由器白名单中放行该域名或调整为局域网 DNS 解析。

### 局域网连通性排查

同一局域网内个别设备可上外网但访问宿主机超时（`ERR_CONNECTION_TIMED_OUT`）时，可按以下顺序跨端排查（`<端口>` 默认为 `8443`）：

1. **区分代理 / VPN 与底层网络**：在客户端终端分别执行绕过代理与走默认环境的健康检查（未配置自有域名时，须先按上文信任根证书，或为 `curl` 加上 `--cacert <root.crt>`）：
   - macOS / Linux：`curl --noproxy '*' -i https://<域名或IP>:<端口>/healthz` 与 `curl -i https://<域名或IP>:<端口>/healthz`
   - Windows：`curl.exe --noproxy "*" -i https://<域名或IP>:<端口>/healthz` 与 `curl.exe -i https://<域名或IP>:<端口>/healthz`
   - 绕过代理返回 `200` 而默认超时，属于系统代理 / VPN 未绕过私网段或局域网域名；两者均返回 `200` 但浏览器打不开，通常为浏览器代理扩展或安全 DNS（DoH）所致。
2. **核对同一二层网络与无线隔离**：在宿主机与客户端分别运行 `arp -a`（Linux 可用 `ip neigh`）核对默认网关 MAC 是否一致，排除多台独立路由器撞用相同私网段；确认客户端未连接**访客 Wi-Fi**，路由器未开启 **AP / 客户端隔离**，且客户端（含手机）未禁止访问本地网络。若老旧无线网卡在 WPA3 / 新协议频段下出现异常丢包，可改用 WPA2/WPA3 混合加密或切换至兼容频段测试。
3. **核对端口可达性、防火墙与路由**：测试 ICMP 与 TCP 连通性（macOS / Linux：`nc -vz <宿主机IP> <端口>`、`netstat -rn` / `ip route`；Windows：`Test-NetConnection <宿主机IP> -Port <端口>`、`route print`）。ARP 可见宿主机 MAC 但端口超时，多为宿主机或客户端防火墙/安全软件拦截（Windows 需确认该 Wi-Fi 网络配置文件为「专用网络」）；ARP 无记录时排查虚拟网卡或 VPN 路由冲突。
4. **刷新客户端 DNS 缓存**：使用自有局域网域名且宿主机刚换 IP 后，如仍指向旧地址可清理客户端 DNS 缓存（macOS：`sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder`；Linux：`resolvectl flush-caches`；Windows：`ipconfig /flushdns`；手机端可重连 Wi-Fi 或开关飞行模式），并确认访问地址完整包含 `https://` 与 `:<端口>`。
5. **跨宽带 / 跨独立路由器协作**：若宿主机与成员处于未互通子网或不同宽带下，局域网直连在物理上不可达，请在「项目设置」开启外网访问并改走 [Cloudflare Tunnel + Access](#可选cloudflare-tunnel--access)。

## BugPilot 自身修复预览

> 下列预览中依赖 Seatbelt 的构建和安装包校验、需要 macOS 签名工具的步骤仅适用于 Mac。Linux 的依赖预取只用于接入验证和修复，不能用于替代这些构建环境。

预览需要已安装的 Node.js `>=24.20.0 <25`、配套 npm、Caddy 和已生成的局域网 CA。工具查找见[安装位置与路径](#安装位置与路径)，不会自动安装运行时。BugPilot 自身单仓库工单修复完成后会自动启动预览（管理员也可在详情页手动启动或重试）：系统在 `~/.bugpilot/previews/` 创建独立快照和数据，实际执行 `npm ci` 与前端构建，并在随机端口提供 `https://<局域网IPv4>:<端口>`。局域网设备仍需信任同一 BugPilot CA；预览不经过 Cloudflare，不开放公网。

详情页向提报人显示预览专用邀请码；不能使用正式邀请码代替。预览项目禁用 Agent，操作不影响正式数据库。关闭、打回或停止后进程和预览数据被清理，原修复分支保留。端口被防火墙拦截、依赖未缓存或构建失败时按运行记录处理，不关闭安全校验。

## 可选：网页静态预览

支持单仓库纯静态 HTML 站点（免构建直出或本地脚本如 `build.sh`）以及现代前端静态构建工程（Vue、React、Vite、Svelte、Astro、VitePress、Nuxt/Next 静态导出、CRA、uni-app H5 及 `web/` 等子目录工程），复用 Web 预览单槽。

```sh
# 交互向导登记（自动探测纯静态/build.sh/前端框架配方、产物目录、局域网 HTTPS 或本机回环与自动预览）
bugpilot static-preview set --project P0001

# 或非交互传参登记示例：
bugpilot static-preview set --project P0001 --mode script --script build.sh --dist dist/sites --access lan --no-spa --auto-preview
bugpilot static-preview set --project P0001 --mode node --dir web --script build --dist dist --access lan --watch web --auto-preview

bugpilot static-preview show --project P0001
bugpilot static-preview disable --project P0001
bugpilot static-preview remove --project P0001
```

在项目根目录运行 `bugpilot init` 时，第 4 步也会识别网页静态预览。首次登记时向导默认仅本机访问，不启用预览或自动构建。新 Node 配方默认只使用离线缓存，允许联网安装锁定的依赖时请在向导中确认，或显式传 `--install-network https`。原样重复登记保留已保存的设置。更换命令、目录或访问范围时需重新选择权限。

登记后可在网页「项目设置」切换启用与「修复后自动构建并启动预览」开关。选择 `lan` 局域网 HTTPS 时项目成员与手机（需已信任 BugPilot 局域网根证书）均可直接扫码复测，选择 `loopback` 时仅在当前 Mac 的 `127.0.0.1` 打开。需要动态业务后端或 SSR 进程的项目，继续用手工发布复测。

## 可选：微信小程序预览

微信预览为单仓库小程序项目（支持根目录单包、npm workspaces 与 `--dir` 子目录工程）生成开发版预览码，供测试人员在微信真机上复测；不发布体验版、不提审、不上传正式版本。管理员在 Mac 上登记，网页「项目设置」在未登记时折叠展示本机 CLI 指引，登记后可切换启用与自动出码开关。

1. 前置：固定可信安装布局内已有满足工程声明的 Node.js，仓库未声明版本时在下一步用 `--node` 登记兜底版本；不自动安装运行时。
2. `bugpilot wechat setup`：用随包锁定清单把 `miniprogram-ci` 装进数据根的受管工具目录。安装会访问 npm 公共源，在读不到业务源码、托管私钥和用户凭据的沙箱内执行；每轮预览的依赖安装同样只访问公共源。
3. 在项目仓库目录运行 `bugpilot wechat set`（不带参数时在交互终端自动进入上下选择向导：依次扫描并选择工程目录、基线构建脚本、产物目录、AppID、下载目录中的 `.key` 私钥、编译网络、监听路径与兜底 Node 版本；仓库内被 Git 忽略的本地配置文件在编译阶段自动只读关联，无需手动勾选），或直接传参非交互登记：`bugpilot wechat set --test-script <脚本名> --test-dist <产物目录> --test-appid <AppID> [--test-key <私钥文件>] [--dir <子目录>] [--restore <被忽略路径>] [--build-network none|https] [--watch <监听路径>] [--robot <1-30 或区间，默认 1-30>] [--node <版本>]`。脚本须是基线对应 `package.json` 已有的键；`--dir` 默认仓库根；编译阶段在 `npm ci` 之后自动只读关联安全的未入库本地配置（排除 `node_modules`、`dist`、瞬态缓存与 `.key` 私钥），`--restore` 保留供命令行显式指定；`--build-network` 默认 `none`（断网编译），构建期需拉取公开 HTTPS 资源时可设为 `https`（仅 443 与 DNS，禁回环）；`--watch` 可重复，留空则所有修复都触发自动出码，设置后仅改动命中监听路径前缀时才自动出码（手动生成不受限）；私钥复制进数据根的 `wechat/<项目编号>/` 后请删除下载原件（同 AppID 已有托管私钥时重新 `set` 可省略 `--test-key` 沿用旧私钥）。默认 `robot` 池为 `1-30`（高编号优先分配，避开常见外部 CI 占用），同 AppID 多问题可并存就绪，超池上限时自动复用最久未用的 `robot` 且不阻塞出码。`bugpilot wechat show` 查看登记与就绪状态，`bugpilot wechat remove` 删除登记与托管私钥。
4. 首次在交互终端运行 `bugpilot wechat set` 且真实出码预检就绪时，先确认是否启用微信预览。手动出码用问题详情页的「生成预览码」。若选择修复后自动执行构建脚本，还须分别允许联网下载依赖、使用托管私钥向微信发送测试构建包（可能经 COS）。复测确认关闭后自动合入本地基线需另行确认。新权限默认关闭。确认期间若预览配置、出码模式、仓库或合入开关已变化，登记仍保留，本次选择不生效。重复登记不会自动恢复已关闭的开关。
5. 如需离线验证，可先用占位模式：`bugpilot wechat placeholder on` 后出码不联网，不需要私钥与已安装工具，就绪卡片标明「占位二维码：未上传微信，不可扫码」。退出占位模式前，停止未结束的微信预览，并在各项目设置里关闭「修复后自动生成预览码」。已停用预览的项目也能单独关闭这个开关。拿到代码上传私钥后执行 `bugpilot wechat set … --test-key …` 和 `bugpilot wechat placeholder off`。此后出码会将测试包发往微信，按需重新授权自动出码。真实出码失败不会回退占位。

升级与 `bugpilot wechat setup`、`remove` 遇到未完成的微信预览会拒绝，先在详情页停止对应预览；`bugpilot stop` 先标记并等待出码执行器退出。隔离规则、权限边界与合入逻辑见[修复与隔离](REPAIR.md)。

## 可选：Android 安装包预览

Android 预览让测试人员在真机上安装复测。管理员登记包名与签名证书后，安装包有两种来源：修复完成后由 BugPilot 从修复提交隔离构建，或在「发布复测」时附上一份已签名的安装包。安装包只保存在这台 Mac 的数据根，下载沿用 BugPilot 登录，不经第三方分发；BugPilot 不托管签名密钥库，也不代为上架。

1. **前置**：本机有 Android SDK 的 build-tools（版本目录里同时有 `aapt2` 与 `lib/apksigner.jar`，多个版本取最高）和可用的 JDK（统一探测 `JAVA_HOME`、`SDKMAN`、`/usr/libexec/java_home`、Homebrew `openjdk`/`openjdk@*`、系统 `/Library/Java/JavaVirtualMachines`、`mise`/`asdf` 与 Android Studio JBR）。安装包由这两样工具在断网沙箱里读出包名、版本与签名证书；缺任一工具时上传与构建都被拒绝，不会跳过校验。只附上传的安装包时不需要更多工具。要隔离构建时，另外需要：使用 npm 依赖的仓库声明的 Node.js 已装好（支持 `n`/`nvm`/`fnm`/`Volta`/`mise`/`asdf`/Homebrew，未声明且无兜底则不能构建，不会代装）；Flutter 工程已安装匹配版本的 Flutter SDK（支持 `FVM`、独立 Flutter SDK、Homebrew、`mise`/`asdf`）；Android SDK 依次查找 `ANDROID_HOME`、`ANDROID_SDK_ROOT`、`~/Library/Android/sdk` 与 Homebrew `android-commandlinetools`；Gradle 等其余工具由构建命令自己使用（`GRADLE_HOME`、SDKMAN、`mise`/`asdf` 与 Homebrew 安装的 Gradle 对构建可读），BugPilot 不安装、不升级。
2. **登记**：在项目仓库目录运行 `bugpilot init`（五步一站式向导会自动引导绑定匹配的预览端）或单独运行 `bugpilot android set` 进入交互向导（自动识别包名，支持从 `android/key.properties` 密钥库、已构建 APK 或本机 `~/.android/debug.keystore` 直接提取公开 SHA-256 指纹，无需手工导出 `.cer`，预览、自动构建和合入分别选择），也可非交互传参登记：`bugpilot android set --package <applicationId> (--cert <签名证书.cer> | --cert-sha256 <64位HEX>) [--enable] [--auto-build]`。证书与密钥库只用于单次提取 SHA-256 指纹，BugPilot 不保存证书、密钥库或口令；登记指纹与本机 `~/.android/debug.keystore` 一致时，隔离构建仅在编译阶段将该 `debug.keystore` 单文件置入临时运行目录以保持新项目默认签名一致。`bugpilot android show` 查看登记、构建配方与工具就绪状态；`bugpilot android remove` 删除登记（项目有进行中的构建，或仍有随发布提供的安装包时拒绝）。已有暂存上传、进行中的构建或仍在提供的安装包时，不能修改包名或签名证书，先停止或移除相关产物；单独更新构建配方不受此限制。
3. **构建配方**（需要隔离构建时登记）：`bugpilot android set --build-command "<命令>" --apk "<产物规则>" [--restore <仓库内被忽略的路径>] [--watch <监听路径>]`。命令在修复提交快照的根目录执行；仓库内被 Git 忽略的本地签名与配置文件（如 `android/key.properties`、`*.jks`/`*.keystore`、`.env*`、`google-services.json` 等）会在依赖安装完成并复核控制面后**自动按单文件只读关联**进编译快照（自动排除 `local.properties`、`gradlew`、`build/`、`.dart_tool/` 等生成物），交互向导无需手工勾选 `--restore`（命令行仍保留可选 `--restore` 显式指定）；`--apk` 是安装包相对快照根目录的匹配规则，可重复，合起来须恰好匹配一个文件；`--watch` 可重复，设置后仅修复提交改动命中监听路径前缀时才自动构建（手动构建不受限，`--clear-watch` 清除过滤）。`--clear-build` 清除配方，回到只能附上传的安装包。
4. **隔离构建**：问题进入「已修改」且开启「修复后自动构建」时自动排队，管理员也可以在 Android 卡片里手动构建。执行器一次只构建一个：取修复提交的快照，快照里有 `package-lock.json` 时先 `npm ci`（只放行公共 HTTPS 源），挂回托管输入后执行构建命令，收集到产物再在断网沙箱里复核包名与签名证书指纹，一致才算就绪并进入「待复测」。不予构建：多仓库工单；修复提交改动了 `package.json`、锁文件、npm 配置、Gradle 构建脚本/Wrapper/`buildSrc`、`scripts/**`、`native/**` 或 Vite 配置；产物不是恰好一个；包名或签名与登记不符（产物不保留）。单轮上限 35 分钟（依赖安装 15 分钟、构建 20 分钟），可以在卡片里停止。构建命令在沙箱里运行：除挂回的路径外读不到业务仓库、数据根与用户目录的其他部分，但可以联网、访问本机端口，签名口令对它可读——登记构建命令即信任这条命令。首次构建会下载依赖，缓存在 `~/.bugpilot/cache/android/<项目编号>/`，之后复用；日志在数据根的 `logs/android/`，管理员可在卡片里查看脱敏后的尾部。
5. **附安装包发布**：问题处于「已修改」、其他端没有在生成时，点「发布复测」，填写测试版本并拖入 APK（不超过 512 MiB）。包名与签名证书指纹必须与登记值一致，否则上传被拒并说明原因。校验通过后，安装包随发布记录一起入库；详情页的 Android 卡片显示版本、大小与 SHA-256，并提供「下载安装包」「安装步骤」和二维码。
6. **手机安装**：详情页二维码默认携带 30 分钟有效的局域网免登直装链接（仅限该次构建产物，不暴露问题内容与其他项目）。同一局域网下用系统相机或手机浏览器扫码即可免登录直接下载安装（配置了[自有局域网域名真证书](#可选自有局域网域名真证书)时，微信扫一扫可直接进入直装页并按提示转默认浏览器下载；未配置时微信内置浏览器不支持直接下载 APK）。调试包会覆盖同包名的已安装版本并保留数据；设备上的版本更高时需要先卸载。外网入口单次上传上限 100 MB，更大的包请在局域网入口上传。
7. **替换与清理**：就绪的安装包可以「替换安装包…」（在待复测里直接换一份并发布，旧包随之移除，复测版本以新填的为准）或在「管理」里「停止并移除」；确认关闭、打回与重新构建同样会移除旧包。上传后没有随发布使用的安装包保留 24 小时，之后自动清理；构建目录在就绪、失败或停止后即删除。

升级、`bugpilot android remove` 与删除项目遇到未完成的 Android 构建会拒绝，`bugpilot stop` 先等待执行器退出；先在详情页停止对应构建。校验规则、隔离规则、清理时机与权限边界见[修复与隔离](REPAIR.md)。

## 可选：iOS 安装包预览

iOS 预览让测试人员在已注册的 iPhone / iPad 真机上直接无线安装或下载 `.ipa` 复测。管理员登记 Bundle ID 与签名证书后，安装包可由 BugPilot 从修复提交隔离归档导出，或在「发布复测」时附上一份已签名的 `.ipa`（支持与 Android 安装包同次发布）。安装包只保存在这台 Mac 的数据根；BugPilot 不保存开发者私钥或 Apple ID，也不代为提交 App Store / TestFlight。

1. **前置**：本机具备 `/usr/bin/codesign` 与 `/usr/bin/security`（断网校验必需，缺任一工具时上传与构建均拒绝）。需要隔离构建时，另需已安装完整 Xcode（`xcodebuild`）、受信任的 CocoaPods（含 `Podfile` 的工程，如 Homebrew `brew install cocoapods` 或 `rbenv` 下的 `pod`）、匹配的 Flutter SDK（Flutter 工程，支持 FVM、独立安装、Homebrew 或 `mise`/`asdf`），以及本机登录钥匙串中的 Apple 开发者签名身份与包含测试机 UDID 的本地描述文件（Development、Ad Hoc 或 Enterprise；**App Store 分发包无法在真机直接扫码安装，会被校验拒绝**）。在无人值守构建前，请在钥匙串访问中确认签名私钥允许 `codesign` 访问（或先在本机终端手工执行一次归档签名并点击「始终允许」），避免系统弹窗阻塞后台构建。
2. **登记**：在项目仓库目录运行 `bugpilot init`（一站式向导）或 `bugpilot ios set` 进入交互向导（自动扫描工程 Bundle ID，经授权后将本机描述文件中的可用证书与登录钥匙串有效签名身份取交集供一键选择，推荐 Flutter / Xcode 构建命令与产物规则，预览、自动构建和合入分别选择），也可传参非交互登记：`bugpilot ios set --bundle-id <BundleID> (--cert <证书.cer/.pem> | --cert-sha256 <64位HEX>) [--enable] [--auto-build]`。`bugpilot ios show` 查看登记、配方与工具就绪状态；`bugpilot ios remove` 删除登记（有进行中的构建或仍在提供的安装包时拒绝）。
3. **构建配方**（需要隔离构建时登记）：`bugpilot ios set --build-command "<命令>" --ipa "<产物规则>" [--restore <仓库内被忽略的路径>] [--watch <监听路径>]`。Flutter 工程常用 `--build-command "fvm flutter build ipa --release --no-pub --export-method development" --ipa "build/ios/ipa/*.ipa"`（或 `--export-method ad-hoc`）；原生 Xcode 工程可使用 `xcodebuild archive` 与 `-exportArchive`。仓库内未入库的本地配置文件（如 `.env*`、`GoogleService-Info.plist` 等，自动排除 `Pods/`、`Generated.xcconfig`、`*.framework` 等生成物）在依赖安装并复核控制面后自动单文件只读关联，交互向导无需询问 `--restore`（命令行仍保留可选 `--restore`）；`--watch` 可重复，仅修复改动命中监听路径前缀时才自动构建（`--clear-watch` 清除过滤，`--clear-build` 清除配方）。
4. **隔离构建**：问题进入「已修改」且开启「修复后自动构建」时自动排队，管理员也可在 iOS 卡片手动构建。执行器（`bugpilot ios-worker`）全局串行：从修复提交解包快照，在仅放行公共 HTTPS 的沙箱内执行 `flutter pub get --enforce-lockfile` 与 `pod install`（此阶段不暴露钥匙串与 `--restore`），复核控制面未变后只读接入登录钥匙串与本机描述文件执行编译导出，收集唯一 `.ipa` 后在断网沙箱内用 `codesign` 与 `security cms` 复核 Bundle ID、签名证书指纹、描述文件有效期与导出方式，通过后进入「待复测」。多仓库工单或修复改动了 `pubspec`、`Podfile`、`Info.plist`、`*.entitlements`、`ExportOptions*.plist`、`*.xcodeproj`/`*.xcworkspace`、`scripts/**`、`native/**` 时拒绝构建。单轮上限 40 分钟（依赖安装 15 分钟、编译导出 25 分钟），日志位于数据根 `logs/ios/`。
5. **附安装包发布**：问题处于「已修改」、其他端未在生成时，点「发布复测」，填写测试版本并拖入 `.ipa`（局域网上限 512 MiB，外网入口上限 100 MB；可同时附 `.apk` 与 `.ipa`）。断网校验通过后随发布入库，卡片展示版本号、Build 号、导出类型（Development / Ad Hoc / Enterprise）、已注册设备数、描述文件到期日与 SHA-256。
6. **iPhone 无线安装与直接下载**：iPhone 真机需满足两项前置——① 设备 UDID 已包含在该 `.ipa` 的 Development / Ad Hoc 描述文件中（Enterprise 除外）；② 已按[局域网和证书](#局域网和证书)信任 BugPilot 根证书 `root.crt`，或服务端已配置[自有局域网域名真证书](#可选自有局域网域名真证书)（配置真证书后手机**无需装根证书**）。详情页二维码默认携带 30 分钟局域网免登直装链接：同一局域网下用系统相机或 **Safari** 扫码（微信内按提示点右上角转 Safari）即可免登录一键拉起系统 `itms-services://` 无线安装确认框，点「安装」后回主屏幕查看进度。经本机回环 HTTP 或外网入口访问时不支持无线 OTA 直装，页面仍提供「下载 .ipa」供通过 Apple Configurator、Xcode Devices 或 Finder 有线安装。
7. **替换与清理**：与 Android 一致，支持待复测下「替换安装包…」或「停止并移除」（单次发布同时附 APK 与 IPA 时，移除一端不影响另一端）；确认关闭、打回与重新构建自动清理旧包与未过期 OTA 令牌。升级、`bugpilot ios remove` 与删除项目遇到未完成的 iOS 构建会拒绝，`bugpilot stop` 先等待执行器退出。

## 可选：企业微信与企业邮箱通知

1. 在本机受信任的工具目录安装并登录 `wecom-cli 1.3.x`（例如 `npm install -g @wecom/cli`，支持 `n`/`nvm`/`fnm`/`Volta`/`mise`/`asdf`/Homebrew 全局目录），以 `bugpilot notify status` 检查工具和授权状态。BugPilot 不接受网页指定命令路径。
2. 管理员在「设置 → 全局通知」分别开启渠道。企业微信需上传机器人名片二维码（PNG/JPEG/WebP，≤ 5 MiB），也可用 `bugpilot notify enable` 开启企业微信总开关。企业邮箱默认关闭，可单独发送测试邮件。
3. 成员在「设置 → 企业微信通知」扫码绑定，可测试和解绑。管理员在「项目设置 → 通知时机」勾选事件，两渠道共用。
4. 操作者本人不收。应通知的提报人未绑定时转给管理员并注明原因。项目群仅收企业微信，隔离预览副本不发通知。

在「设置 → 全局通知」或 `bugpilot notify status` 分别查看两个渠道的最近尝试、成功、失败原因、待发数量及下次可尝试时间。本机已授权只说明 CLI 的本地状态。实际权限和额度以服务端回执为准。冷却期间新消息也会等待，到期后由下一轮派发尝试。结果未知的通知请先核对是否送达，系统不会自动重发。

若出现群拒收 `93001`，可在「项目设置 → 通知时机」核对或解除原绑定。个人、邮件和其他群继续派发。解除后重新绑定只影响新通知。有效期与退避规则见[通知双渠道流水线](ARCHITECTURE.md#通知双渠道流水线)。

## 可选：接入外部 AI 助手（Plugin / Skill / MCP）

完整的新手分步图文式引导与日常对话指令模板见[在外部 AI 助手中接入与使用 BugPilot](AGENT-PLUGIN.md)。

BugPilot 内置标准的 **Plugin（`SKILL.md` + `MCP` 组合包）**，原生支持一键自动识别并同步至 **Antigravity、Claude Code、Claude Desktop、Codex、Cursor、Z Code、Kimi Code、MiniMax Code（`mcode`）、Qwen Code、Trae（含国内版）、OpenCode、Windsurf 与 GitHub Copilot** 共 13 类主流 AI 助手，在对话中直接提报问题（含本地截图）、请求宿主机上的 Pi 在后台修复、拉取修复根因与提交哈希辅助审查、获取 30 分钟手机直装链接并完成复测打回或确认关闭（开启自动合入时自动合入本地主分支）。

1. **常驻宿主机本机接入**（无需在配置文件中保存明文邀请码）：
   ```sh
   bugpilot connect
   ```
   脚本安装和卸载必须指定目标，旧脚本若要处理全部助手，应明确添加 `--all`。旧配置没有归属记录时请先[核对冲突项](AGENT-PLUGIN.md#支持的-ai-助手)。在交互终端直接运行 `bugpilot connect` 会弹出多选菜单（`↑↓` 移动、`空格键` 勾选具体要接入的助手、`a` 全选、`回车` 确认执行）；也可用 `bugpilot connect --all` 直接同步全部已检测到的助手、`bugpilot connect --agent <名称>`（如 `zcode`、`minimax-code`、`kimi-code`、`antigravity` 等）指定单个助手、`bugpilot connect --path <skills目录>` 同步到自定义目录，或用 `bugpilot connect uninstall` 交互勾选移除受管条目。
2. **其他电脑（Windows / Linux / 另一台 Mac）成员接入**（无需安装 BugPilot 服务端，仅需 Python 3.9+ 与个人邀请码）：
   - 成员在浏览器登录 BugPilot，进入 **「设置 → 个人账号 → AI 助手插件」** 下载 `bugpilot-agent-plugin.zip`（管理员也可在宿主机运行 `bugpilot connect export` 导出；压缩包已脱敏，不含任何邀请码或私钥，局域网自签入口自动附带公开 `root.crt`）。
   - 解压后进入 `bugpilot` 目录运行 `python3 bin/install_plugin.py`（Windows 运行 `py bin\install_plugin.py`），同样用**空格键勾选**目标助手并回车，再按提示隐藏输入个人邀请码并通过在线验证后即完成安装（个人邀请码仅以当前用户权限保存在本机配置目录）。
3. **原生 HTTP MCP 客户端直连**（如 Cursor、Windsurf、Claude Code 等支持自定义请求头的客户端）：
   - 在已信任局域网证书或已配置自有域名真证书的设备上，可直接配置无状态 Streamable HTTP 端点 `https://<服务地址>:8443/api/mcp` 与请求头 `Authorization: Bearer <个人邀请码>`。重置邀请码会同时吊销网页会话与 MCP 调用权限。

<a id="external-access"></a>

## 可选：Cloudflare Tunnel + Access

下文使用 `launchctl` 的后台托管和自动重连说明仅适用于 macOS。Linux 安装器不管理隧道。Linux 上的项目接入无需开通外网。

不需要外网时跳过本节。安装器不会安装或启动 `cloudflared`，也不会自动公开端口。任选以下一种方式。**网页上的访问范围仅控制项目是否对已认证的外网用户可见**，不负责管理你的云账号。

<a id="workers-dev"></a>

### 没有自有域名：在 Mac 上开通 workers.dev（实验性）

适合小范围试用。首次开通按下面 5 步操作。已有站点直接跳到[开放项目](#5-开放一个项目并验证)。站点地址为 `https://bugpilot-<随机串>.<账号子域>.workers.dev`。访客只需浏览器、获准邮箱和 BugPilot 邀请码。访问流量经过 Cloudflare，数据仍由这台 Mac 的服务处理，Mac 和连接器必须在线。[Workers VPC](https://developers.cloudflare.com/workers-vpc/get-started/) 目前为 Beta；[workers.dev](https://developers.cloudflare.com/workers/configuration/routing/workers-dev/) 不建议用于关键生产业务。账号额度和费用以 Cloudflare 控制台为准。

#### 1. 准备账号和 Mac

- 登录 [Cloudflare 控制台](https://dash.cloudflare.com/)，确保后续步骤使用同一账号。已开通 Zero Trust Free 并建好团队的用户无需再选套餐。进入 **Zero Trust → Integrations → Identity providers**，确认存在 **One-time PIN**。若没有，选 **Add new identity provider → One-time PIN** 并保存。[邮箱验证说明](https://developers.cloudflare.com/cloudflare-one/integrations/identity-providers/one-time-pin/)
- 进入 [Workers & Pages](https://dash.cloudflare.com/?to=/:account/workers-and-pages)，完成首次启用，在账号页确认 **Your subdomain** 已分配（如 `myteam.workers.dev`）。从 **Account Details → Account ID** 复制 32 位 ID；也可在账号首页按 `⌘K` 搜索 `Copy account ID`。不需要添加自己的域名、修改 DNS、手动部署 Worker 或建立 Tunnel。
- 在 Mac 运行 `cloudflared --version`，需要 2025.7.0+，如果未安装可自行执行 `brew install cloudflared`。网络必须允许出站 UDP 7844。保持 BugPilot 本机服务运行。

#### 2. 从 `init` 引导开通，或填写本机配置

在目标 Git 仓库的交互终端运行 `bugpilot init`，在访问范围中选择「局域网及外网」。文本提示时按 `y` 开启，回车沿用当前设置。新项目默认仅局域网。已有站点直接复用。

没有入口时，先登记局域网项目。确认要开通后，按提示输入账号 ID、管理员邮箱和可选的成员邮箱（逗号分隔）；有 `site.toml` 则复用已填项目。确认创建资源后才读取隐藏输入的 API Token 并访问 Cloudflare。交互输入不写入配置文件。首次开通成功后可选择前台连接隧道；不连接时可稍后运行 `bugpilot site --connect`。取消开通或失败时，已登记的项目保留在局域网。没有现成入口时，非交互的 `--access both` 会报错，不会自动创建云资源。

以下为可选的文件配置方式。使用引导时也可先查步骤 3 准备令牌。

仅当文件不存在时执行 `bugpilot site --init-config`。此命令拒绝覆盖已有文件。打开 `~/Library/Application Support/BugPilot/site.toml`（自定义数据根时为 `$BUGPILOT_HOME/site.toml`）。请用纯文本编辑器，保留英文引号。文件只能由当前用户读写，若编辑器改变权限，请执行 `chmod 600 "$HOME/Library/Application Support/BugPilot/site.toml"`。

| 字段 | 填写方式 |
| --- | --- |
| `account_id` | 必填，上一步的 Cloudflare Account ID，不是 Zone ID |
| `admin_email` | 必填，管理员用于接收 Access 登录验证码的邮箱，自动加入白名单 |
| `api_token` | 可填下一步的短期管理令牌，或留空，在实际开通时隐藏输入 |
| `allow_emails` | 可选；只有自己使用时填 `[]`，其他受邀者如 `["tester@example.com"]` |
| `workers_subdomain` | 可选；留空自动查询，也可填 `myteam` 或 `myteam.workers.dev` 校验账号 |
| `team` | 可选；留空自动查询，也可填 Zero Trust 团队名或 `myteam.cloudflareaccess.com`。团队名和 Workers 子域可以不同 |

不需填写应用 AUD、Tunnel ID、Tunnel Token 或 BugPilot 管理员码。不要给云端或模型发送此文件，不要在项目中填写真实值。若显式传入 `--account-id`、`--admin-email` 或 `--allow-email`，会沿用纯命令行模式，不读取文件中的令牌和白名单。

#### 3. 创建短期 Cloudflare API Token

打开 [My Profile → API Tokens](https://dash.cloudflare.com/profile/api-tokens)，选择 **Create Token → Start from scratch**（自定义令牌）。名称可填 `BugPilot setup`，选择 **Account** 类型权限，并将资源范围限制为 **Include → 这一个账号**。设置短有效期。不要使用 Global API Key。

| 账号权限 | 级别 |
| --- | --- |
| Workers Scripts | Edit（包括读取账号子域） |
| Cloudflare Tunnel | Edit |
| Access: Apps and Policies | Edit |
| Access: Organizations, Identity Providers, and Groups | Read（[读取 Zero Trust 组织](https://developers.cloudflare.com/api/resources/zero_trust/subresources/organizations/methods/list/)；只可读取身份提供方并不足够） |
| Connectivity Directory | Admin（创建和绑定 VPC Service，见 [VPC 权限](https://developers.cloudflare.com/workers-vpc/configuration/vpc-services/#required-roles)） |

若未找到所需权限，先核对账号和成员角色，不要改成全账号、全权限。创建后把令牌保存在安全位置，不要粘到命令行、聊天或截图里。文件内的 `api_token` 是明文，建议留空并在终端隐藏输入。

#### 4. 预检、开通、连接

使用 `init` 向导已开通时，跳过前两项。

1. `bugpilot site`：只检查本地文件格式、权限和工具，不访问 Cloudflare。检查通过不代表令牌有效。
2. `bugpilot site --apply`：仅在确认允许发布受保护的入口时，在交互终端执行一次。程序读取账号子域和团队名，校验选填值和邮箱登录方式，再创建专用私有隧道、仅连外网专用端口（默认 `127.0.0.1:18762`）的 VPC 服务、[受 Access 保护的 Worker](https://developers.cloudflare.com/workers/configuration/cloudflare-access/#protect-one-worker) 和邮箱白名单，关闭预览。只上传网关代码和所需配置，不上传业务仓库和数据库。不会覆盖已登记的 Access 或隧道凭据。
3. 匿名访问跳转到指定团队登录页后，程序才保存 Access 参数和数据根下的 `site.token`（0600）。这不是管理 API Token，不要删 `site.token`。若要在邀请时自动更新外网白名单，请将 `site.toml` 中的 `api_token` 换成该账号仅有 **Access: Apps and Policies → Edit** 的专用令牌，保留 `account_id`，再撤销开通时的高权限令牌。若选择手动维护，可直接撤销开通令牌并将 `api_token` 清空。此时只验证了登录入口，尚未验证隧道回源。
4. `bugpilot site --connect`：保持该终端开启，不需要再次输入 API Token。如需后台常驻托管，可在当前登录会话中运行 `launchctl submit -l local.bugpilot.tunnel -- "$HOME/.local/bin/bugpilot" site --connect`（重启或重新登录后不自启，停止时执行 `launchctl remove local.bugpilot.tunnel`）。在无痕窗口打开输出的 `https://bugpilot-<随机串>.<账号子域>.workers.dev`，应先出现 Cloudflare Access 登录页，输入允许的邮箱及验证码后才会显示 BugPilot 登录页。升级 BugPilot 版本后如需将最新外网网关脚本同步到已开通的受管站点（不重建隧道或 Access 策略），可在交互终端执行 `bugpilot site --update`。

#### 5. 开放一个项目并验证

从 Mac 上已登录的 BugPilot 管理员页面进入 **项目设置 → 访问范围 → 局域网及外网 → 保存设置**，或执行 `bugpilot access both --project P0001`（替换为实际编号）。若向导已为该项目开启外网，只需核对结果。项目设置页会分别显示可复制的局域网和外网链接。仅局域网或没有邮箱的邀请不会触发 Cloudflare 请求。双入口项目邀请填写了邮箱的成员时，BugPilot 先提交本地邀请，再用私有 `site.toml` 中的账号与令牌核对本站 Access 应用和专用 Allow 策略；只添加该邮箱，不重写本机配置，已在名单中则跳过写入。复制带邮箱的双入口邀请会带上两个链接和邀请码，须私下发送。

`allow_emails` 仅在首次开通时用于初始化，不是实时白名单。自动同步不发送 PIN，成员在登录页请求时才会发信。若同步失败或应用由手动方式登记，邀请码依然有效；在 Cloudflare **Zero Trust → Access controls → Applications → 对应应用 → Policies** 的 Allow 规则中核对或补充邮箱，无需重新邀请。移除成员或删除项目会撤销本项目权限和会话，不自动删除站点级白名单条目，以免影响其他项目或人工配置；如不再需要外网身份，可在 Cloudflare 中移除该邮箱。

手机关闭 Wi-Fi 后打开 `https://<站点主机名>/p/P0001`，依次验证邮箱 PIN、BugPilot 邀请码和项目访问权限；未受邀或仅内网项目的工单和附件应不可见。即使页面显示已发送，未获 Access 策略允许的邮箱也不会收到 PIN。先检查专用 Allow 策略是否含该邮箱，再查垃圾邮件和企业邮件网关是否拦截 `noreply@notify.cloudflare.com`。修改后重新请求，只用最新验证码。若显示回源错误，请检查连接器、Mac 睡眠状态和出站 UDP 7844。不要把隧道改为连接 18761 或 8443。

**停用和恢复：** `bugpilot open` 打开外网项目的外网链接时，检查 BugPilot 开通的隧道是否有活跃连接。`bugpilot start`、`bugpilot restart` 在本机服务就绪且至少有一个外网项目时做同样的检查，不打开浏览器。隧道已连接则不重启；仅重连本安装通过 `launchctl submit` 托管的后台任务，任务不存在且没有前台连接器时可在当前登录会话代为启动。连接未恢复时 `open` 打开局域网链接，`start` 和 `restart` 提示外网未连接、不影响本机服务启动结果。`bugpilot doctor` 只检查，不重连。手动登记的外网入口和前台进程不会被自动重启。

双入口项目执行 `bugpilot open` 时默认外网，交互终端可改选。用 `--entry lan` 直接打开局域网链接，不检查隧道。

要停用，将项目切回 `lan`，前台隧道按 `Ctrl+C` 停止，后台隧道执行 `launchctl remove local.bugpilot.tunnel`。永久撤销时先在 Cloudflare 禁用该 Worker 的公开地址，再撤销专用隧道凭据和相关资源。不要删除账号下的其他服务。

**开通失败：** 程序尝试撤销本次已确认创建的资源。若出现 `site.pending`，先确认没有其他开通过程，再按文件中的随机名称在 Cloudflare 核查残留资源。若配置已保存，优先用 `--connect`；只有确认没有可用配置、残留资源已清理后，才可移走该记录及本轮遗留的 `site.token` 重新开通。

### 已有域名：手动登记

管理员自行在 Cloudflare Zero Trust 为外部专用域名建立 **Access 应用和最小允许策略**，从 Access 取得团队标识（`TEAM.cloudflareaccess.com` 中的 `TEAM`）及应用 Audience（AUD），然后在本机填写：

```sh
bugpilot cloudflare --team TEAM --aud AUD --hostname bugs.example.com --admin-email admin@example.com
```

在 Access 已启用后，创建或选用一条 `cloudflared` 隧道，将该公开主机名的 origin 设置为外网专用地址，默认 **`http://127.0.0.1:18762`**，自定义安装用实际外网端口。不要指向局域网 API、HTTPS 端口或其他站点；不配置路由器转发，也不要把隧道 token 贴到聊天或日志。按 [Cloudflare 官方指南](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/) 安装并启动 `cloudflared`。远程托管的 Tunnel 按控制台提供的 macOS 命令操作；如采用本地管理的命名 Tunnel，请对照下例配置专用域名（不要覆盖其他现有规则）：

```yaml
ingress:
  - hostname: bugs.example.com
    service: http://127.0.0.1:18762
  - service: http_status:404
```

本地配置可用 `cloudflared tunnel ingress validate` 检查。不要用未经 Access 保护的临时链接。BugPilot 从数据库即时加载配置，重新配置会注销外网会话。外网进程只监听回环地址，即使运行中也不直接发布公网。未配置或缺少有效身份时返回 403。

只有确实需要公网受邀访问的项目才运行 `bugpilot access both --project ID`；回到纯内网用 `bugpilot access lan --project ID`。检查无 Access 身份时请求被拒绝、有身份但未受邀时看不到项目、受邀账号也不能访问仅 LAN 的项目和附件。需要撤销公开入口时，关闭隧道路由并把项目切回 `lan`。

## 存储盘点与换机

在项目目录运行 `bugpilot status` 查看数据盘剩余空间。运行 `bugpilot doctor` 查看数据库及 WAL、附件、日志、升级备份、证书与密钥、配置、安装包与二维码、缓存、预览和隔离工作树的分类占用。存储统计只读文件元数据。完整体检报告还含本机路径与服务信息，分享前需脱敏。

- `doctor --json` 的 `storage.free_bytes` 取数据根所在卷，无法读取时为 `null`。各类 `storage.usage.*.bytes` 累加文件逻辑长度，外置目录可能在其他卷。每类最多扫描 2,048 个目录项、16 层，点名的配置文件另计。遇到上限、链接、特殊文件或无法读取的路径时标记 `partial=true`。这些数值不能用来估算实际可回收空间。
- `storage.usage.backups.database_snapshots` 只统计发现的 `backups/*/bugpilot.sqlite3` 普通文件。恢复前还需核对摘要、版本和完整性。`storage.hints` 提供备份和清理提示。
- 先用 `bugpilot clean --dry-run` 预演清理历史隔离工作树。省略 `--project` 会检查全部项目。传入空值会报错。可用 `--project P0001` 限定项目，加入 `--branches` 才会检查可删除的已合入修复分支。预演不会删除文件。正式清理需交互确认，非交互或 JSON 执行需显式传 `--yes`。此命令不清理问题记录、附件、备份、证书或依赖缓存。

**换机和独立恢复**需要人工核对。当前没有一键迁移命令。以下步骤也适用于在隔离目录验证备份。

1. 在原机按项目暂停自动修复。停止新提报、后台派发、构建和预览，核对待合入任务，待活动任务结束后停止服务与外网入口。暂停项目本身不会取消待合入或外发任务。记录程序目录标识、版本、项目清单和各仓库主分支。
2. 在权限为 0700 的独立目录用 SQLite 备份接口或 `.backup` 取得一致快照。连同摘要、匹配的发行程序和同一时点的 `attachments/` 单独安全保存。按需保存二维码、安装包、受管配置和日志。邀请码、登录会话、直装令牌、证书私钥、签名材料和模型凭据按敏感资料加密保管。另行备份业务仓库、未推送的修复分支和工作区草稿。
3. 在副本核对快照摘要，执行 `PRAGMA integrity_check` 应只返回 `ok`，`PRAGMA foreign_key_check` 应无记录。升级前快照配套 `manifest.json` 中的 `previous` 程序。检查 `user_version`、`db_release`、`db_min_version` 与相应程序一致。新机先准备匹配的运行环境，保持服务、外发和自动任务停用。同版本号重装也可能改变程序目录标识，禁止直接覆盖现库、编辑版本字段或强切 `current`。
4. 在隔离环境恢复数据副本和匹配附件，按原权限核对项目、成员、提报、评论和图片。核对仓库绝对路径、Git 目录身份、主分支及本地修复提交。逐仓运行 `bugpilot inspect --json` 检查登记和工具链。另行恢复或重配模型登录、证书信任、签名、微信、通知和外网设置。不要复制运行中的锁、进程状态或依赖旧机器路径的工作树来恢复执行。
5. 用 `bugpilot doctor --json` 复查宿主机与项目。人工核对未完成的合入、通知、安装令牌和会话，确认旧机不会重复执行任务。无法证明匹配时保留原件和隔离副本，交管理员处理。经确认后再恢复服务，对已核验的仓库逐个运行 `bugpilot resume`。

## 升级、恢复和停用

**自举项目**在基线引入新的受保护路径前，先暂停 BugPilot 对自身的自动修复，等在途修复结束。升级后核实实际运行的 Worker 所用 `repair._PROTECTED` 已覆盖新路径，再恢复自举。只更新源码不会改变已安装的守卫。

**升级备份只保留最近一轮。** 需要长期保留的副本，请在升级前另存到 `backups/` 以外的私有目录。成功升级（含同版本重装）后，安装器保留本次**升级前**所有项目的整库快照、`manifest.json` 和回滚所需的原 Caddy 配置。快照对应清单中的 `previous` 程序。回滚程序不会自动覆盖现库。

安装器在迁移提交、服务检查通过并退出维护后复核新备份，再清理可验证的旧升级备份。中断后重跑也只有确认新版生效才清理。旧版仅有回滚配置时，同时核对并清理与该配置唯一配对的带日期整库快照。预演、升级失败、恢复到旧版或新备份校验异常时不清理。无法确认归属、有额外文件或含链接的目录会保留，清理异常会提示人工检查。独立手工备份、附件、证书和 `versions/` 下的程序不参与清理。

1. **核对安装**。使用可信发行目录或干净的源码副本，先按[安装来源](#选择安装来源)准备前端。在新目录运行 `python3.13 scripts/install.py upgrade --dry-run`，核对数据根、端口、PATH 来源和 Caddy 路径。预检仅跳过已有受管服务正在使用的原地址与端口，换端口或新增地址时会检查可用性。请先处理预检警告，预演和正式升级使用相同的选项与环境。已有安装执行 `install` 和 `upgrade` 均核对受管标记、`current`、程序版本和包装器，拒绝降级。同版本重装会生成新的程序目录，也执行备份、迁移检查和切换，保留旧程序与业务数据。
2. **保存文件数据**。安排维护时段，暂停人工写入和外部任务。安装器只自动备份 SQLite 与受管 Caddy 配置，保留原程序内的包装器和服务定义。请另行安全备份附件、二维码、安装包、配方、Caddy 存储与 CA、自有域名证书、微信和签名密钥等文件，保留原权限。钥匙串、外部凭据和业务仓库按各自方式备份。备份含成员和凭据，禁止对外分享。不要直接复制正在写入的 SQLite 文件。
3. **执行升级**。运行 `python3.13 scripts/install.py upgrade`。准备前和切换前检查修复、合入、通知派发与各端预览任务，遇到占用请等任务结束再试。准备程序期间原版仍可工作。切换及恢复期间持有 `worker.lock`、`merge.lock`、`notify.lock`。已有数据库至少预留库大小三倍加 16 MiB 的磁盘空间。安装器以 SQLite 备份接口取含 WAL 已提交数据的一致快照，保存到数据根 `backups/<候选目录名>/`（目录 0700、备份 0600），校验摘要、完整性和外键，再用候选程序在副本上执行迁移，并对照新库结构检查应用必需字段。
4. **验证切换**。维护期间阻止网页、CLI 和后台业务写入。受管服务通过候选版本健康检查后，在写锁内复核快照，单事务迁移原库并写入结构版本（`PRAGMA user_version`）、最低兼容程序版本（`settings.db_min_version`）与程序目录标识（`settings.db_release`）。仅旧程序和旧库均未引入版本协议时接受无版本记录。完成后运行 `bugpilot doctor` 并复核项目、成员、附件与接入设置。仅做隔离测试时可在临时用户目录和数据根使用 `--no-services`，跳过服务管理、端口与服务健康检查，仍会校验 Caddy 配置和安装依赖。该选项不能直接覆盖现有服务安装。
5. **失败和中断**。准备失败时旧版保持不变。切换失败时，只有当前库与升级前快照一致才恢复旧程序、配置和原服务。迁移事务已提交或初装已创建数据库时，保留匹配的新程序。若数据根有 `.upgrade.json`，使用相同数据根、发行目录和服务选项重新执行原命令，本次仅处理上次升级，按输出核对生效版本。安装器不会用旧备份自动覆盖当前库。无版本记录的旧程序无法识别维护标记，安装器核对并恢复原程序与数据后才解除维护、重启原服务。若启动或健康检查失败，安装器会尝试停止这些服务并恢复标记。重试时如发现新写入，转人工处理。
6. **需要人工处理时**。若发现新写入、备份损坏、版本或文件不匹配，保持维护状态，不删除标记、不手动改 `current`、不运行旧程序。保留服务日志、`versions/`、`.upgrade.json` 和 `backups/`，先用 SQLite `.backup` 将当前库另存至私有目录，再对副本做 `PRAGMA integrity_check`、`PRAGMA foreign_key_check`，按 `manifest.json` 核对摘要、程序和库版本。请管理员在隔离目录验证可用的程序与数据组合，核对新增记录并恢复相应时点的附件、配置及密钥。排除故障后重跑原命令，仍无法证明一致时保留两份数据交人工恢复。

| 命令 | 行为 |
| --- | --- |
| `bugpilot start` | 加载尚未启动的本机服务 |
| `bugpilot restart` | 重启两端后端和 Caddy，保留已加载的定时任务 |
| `bugpilot stop` | 停止本次登录会话的四个核心服务及活跃网页/静态预览，保留登录启动定义 |
| `python3.13 scripts/install.py uninstall-services` | 停止并移除四个服务（同步停止活跃网页/静态预览），保留 CLI 和数据。再次安装可恢复 |

在 macOS 上，`start` 和 `restart` 都会检查局域网绑定、必要时重绑并重启后端和 Caddy，最后验证服务；如有活跃局域网网页/静态预览，`restart`、换址重绑及陈旧绑定检测会同步触发其重绑。两者都不打开浏览器或强制修复。外网隧道需[单独停用](#5-开放一个项目并验证)。

## 从源码打包

先在 `develop` 同步代码、[接入指南](../get-started.md)与随包文档，用同一份候选源码在两端分别打包和验证。正式发布前核对 `master` 的指南、安装器与候选版本一致。线上指南读取最新 Release，需同时提供两端安装包及各自校验文件，再用公开入口复核。

发布时分别使用标准名 `bugpilot-X.Y.Z-macos.tar.gz`、`bugpilot-X.Y.Z-linux.tar.gz` 和同名 `.sha256`，核对标签、包内版本和启动指南一致。自定义路径可供临时验证，保留以前的发行物。摘要用于完整性校验，仍须核实来源。Python 约束固定版本，不包含每种平台安装包的独立哈希。

**复现构建环境**。在独立的源码副本中使用 `.python-version` 的 Python 3.13.13 与 `.node-version` 的 Node 24.20.0。本次核验使用 pip 26.0.1、npm 11.19.0、Ruff 0.15.13，浏览器验收另用 Playwright 1.61.1 和配套 Chromium。Ruff 和 Playwright 仅用于开发检查。另核对了 fd 10.4.2 与本机 Pi 包 1.12.0 的版本，真实模型兼容性见 [Agents](#agents)。前端依赖由 `web/package-lock.json` 锁定，微信出码工具单独使用 `src/bugpilot/previews/miniprogram-ci/package-lock.json`。开发环境用 `.venv/bin/python -m pip install -r requirements.txt -c requirements.lock` 安装与发行版相同的 Python 依赖，执行[源码维护检查](../README.md#从源码维护)。

**构建和核对**。按[源码构建步骤](#选择安装来源)生成全新的 `web/dist`。在源码根执行以下命令，示例文件名中的版本应与 `src/bugpilot/__init__.py` 的 `__version__` 一致。

```sh
python3.13 scripts/package.py
case "$(uname -s)" in
  Darwin) pkg=bugpilot-0.2.0-macos.tar.gz; (cd dist && shasum -a 256 -c "$pkg.sha256") ;;
  Linux) pkg=bugpilot-0.2.0-linux.tar.gz; (cd dist && sha256sum -c "$pkg.sha256") ;;
  *) exit 1 ;;
esac || exit 1
tar -tzf "dist/$pkg"
.venv/bin/python tests/release.py "dist/$pkg"
```

- 打包器按宿主系统自动生成 `dist/bugpilot-版本-平台.tar.gz` 和同名追加 `.sha256` 的校验文件。任一文件已存在都会停止，请用 `--output` 指定新的 `.tar.gz` 路径并相应修改核对命令。校验文件只记录包名和 SHA-256，须与包成对保留，下载方还要核实来源。
- 对照 `scripts/install.py` 的 `REQUIRED` 和 `web/dist/manifest.json` 检查文件清单。只收录程序源码、插件资源、锁定清单、安装与打包脚本、指定文档、预构建 SPA 和许可。构建资源从 `index.html` 入口沿清单引用收录。源码和前端产物中出现未列出的文件或符号链接会中止打包，普通 Python 缓存与 `.DS_Store` 不入包。请排查目录来源并重新构建。不要将 venv、`node_modules`、用户配置、证书或数据库加入清单。
- 必须包含根目录 `LICENSE`、Vite 按实际打包模块生成的 `web/dist/licenses/THIRD-PARTY.md` 及字体许可 `web/dist/licenses/LICENSE-NotoSansSC.txt`。第三方声明与项目本身的许可分开核对。
- `tests/release.py` 先核对摘要，再在临时 HOME 和数据根执行无服务安装和两次升级。它检查 `pip check` 和全部运行依赖版本、CLI 接入、项目与附件、数据库备份和升级后读取。另在隔离目录用原程序、快照和单独保存的附件演练恢复，第二次升级后核对仅保留最新备份并预演回滚。需准备 Caddy 和 Python 包来源。此测试不启动本机用户服务，也不验证真实局域网或外网入口。
