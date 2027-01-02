# 在外部 AI 助手中接入与使用 BugPilot

BugPilot 内置跨平台 **Plugin（`SKILL.md` 工作流规范 + `MCP` 工具服务）**。接入后，你可以在自己日常使用的 AI 编程助手里直接**用自然语言对话**完成：查项目与工单、附带本机截图提报 Bug、请求宿主机上的 Pi 在后台修复、拉取修复根因与 Commit 做二次代码审查、获取 30 分钟手机免登直装链接，以及执行复测打回或确认关闭（支持自动合入本地主分支）。

后台修复使用独立的 Git `worktree`。Pi 进程在沙箱外运行，它调用的 `bash` 命令由 macOS Seatbelt 或 Linux Bubblewrap 隔离。

## 支持的 AI 助手

安装向导会自动扫描当前电脑已安装的客户端，原生支持以下 **13 类主流 AI 助手**：

| 类别 | 已适配助手（命令行 `--agent` 标识） | 安装形态 |
| --- | --- | --- |
| 原生插件包 | **Antigravity**（`antigravity`）、**MiniMax Code**（`minimax-code`，兼容 `mcode`） | 完整插件目录（清单 + 双 `SKILL.md` + `MCP`） |
| Skill + MCP 双注入 | **Z Code**（`zcode`）、**Kimi Code**（`kimi-code`）、**Claude Code**（`claude-code`）、**Cursor**（`cursor`）、**Qwen Code**（`qwen-code`）、**Windsurf**（`windsurf`） | 自动写入用户级 `skills/` 并无损合并对应客户端的 MCP 配置文件 |
| 桌面客户端 MCP | **Claude Desktop**（`claude-desktop`） | 自动无损合并 `claude_desktop_config.json` |
| Skill 工作流规范 | **Codex**（`codex`）、**Trae / Trae 国内版**（`trae`）、**OpenCode**（`opencode`）、**GitHub Copilot**（`github-copilot`） | 自动写入用户级 `skills/`（可配合客户端内 MCP 设置使用） |

此外，你也可以通过 `--path <目录>` 将 `SKILL.md` 同步到任意自定义 Agent 技能目录，或在支持自定义 HTTP 请求头的 MCP 客户端中零文件直连 `/api/mcp`。

安装与卸载均需明确选择目标。终端没有勾选时不会执行操作。在脚本、管道、`--no-input` 或本机 `--json` 模式下，请指定 `--agent <标识>`（可重复）、`--all` 或 `--path <目录>`。

更新或移除前，安装器会核对受管清单与文件指纹。共享 JSON 只核对和修改 BugPilot 的 MCP 条目，指纹保存在配置文件旁。遇到同名自建内容、缺少归属记录的旧版配置、手工改动或符号链接时，先核对并备份冲突项，再手动移开需要替换的文件或配置项。卸载保留额外文件。

安装器逐个文件写入。若安装中断，请先用原目标重试。若提示 MCP 条目缺少归属记录，请备份客户端配置，核对报错路径下的条目来源，再处理确认属于本次安装的残留项。便携版会先记录共享凭据的使用者，再写客户端配置。如果只完成了登记，请先按原目标补全安装，再按需卸载。归属未核清前请保留共享凭据和桥接器。

---

## 第一部分：手把手安装插件

请根据**你当前正在操作的电脑**选择对应方式：

### 情况 A：就在运行 BugPilot 服务的宿主机上（macOS / Linux）

在这台常驻宿主机上，插件直接调用本机受管命令 `bugpilot mcp`，**不需要复制或保存任何明文邀请码**。只有本机默认 API 回环地址及实际 API 端口能自动使用管理员身份。指定其他服务时需另行提供该服务的个人凭据。

1. **启动交互安装向导**：打开终端运行：
   ```sh
   "$HOME/.local/bin/bugpilot" connect
   ```
   > 若已将 `~/.local/bin` 加入 `PATH`，直接运行 `bugpilot connect` 即可。

2. **用空格键勾选目标助手**：终端会列出本机已检测到的 AI 助手（类似于 `npx skills` 的多选交互）：
   - 按 **`↑` / `↓` 方向键** 上下移动光标；
   - 按 **`空格键`（Space）** 勾选或取消当前项（`[ ]` 变为 `[✓]`；默认全不勾选，想装哪几个就勾哪几个，不会改动未勾选的软件）；
   - 按 **`a` 键** 可一键全选所有已检测到的助手；
   - 选好后按 **`回车键`（Enter）** 立即执行同步。

3. **重启 AI 助手生效**：将刚才勾选的 AI 助手（例如 Z Code、MiniMax Code、Cursor 等）**完全退出并重新打开**，使新写入的插件与 MCP 服务加载生效。

### 情况 B：在其他电脑上（Windows / Linux / macOS）

团队成员或你自己的另一台开发机**不需要安装 BugPilot 服务端**，只需满足：
- 能访问那台常驻宿主机的 BugPilot 地址（**推荐同一局域网 Wi-Fi 地址**；外网入口受 Cloudflare Access 邮箱登录拦截保护，命令行桥接器跨公网直连需客户端具备有效的 Cloudflare WARP / Access 会话）；
- 电脑上装有 **Python 3.9 或更高版本**（无需安装任何第三方 `pip` 包）；
- 拥有管理员分配给你的 **BugPilot 个人邀请码**。

Linux 宿主机默认仅本机可访问。其他设备接入前，请管理员按[局域网和证书](INSTALL.md#局域网和证书)指定 `--lan-ip`，在目标设备核对 HTTPS 地址和证书。不要把 `127.0.0.1` 发给团队成员。

按以下 4 步即可完成接入：

1. **下载跨平台插件包**：
   - 在这台电脑上打开浏览器并登录 BugPilot 网页工作台；
   - 点击左下角 **「设置 → 个人账号」**，在页面下方的 **「AI 助手插件」** 卡片中点击 **「下载跨平台插件包 (.zip)」**（管理员也可在宿主机运行 `bugpilot connect export` 导出后发给成员；压缩包已做脱敏处理，不含任何邀请码或私钥，局域网自签模式下会自动附带公开根证书）。

2. **解压并运行安装脚本**：
   解压下载好的 `bugpilot-agent-plugin.zip`，打开终端进入解压出的 `bugpilot` 文件夹，运行：
   - **macOS / Linux**：
     ```sh
     python3 bin/install_plugin.py
     ```
   - **Windows（PowerShell 或 CMD）**：
     ```powershell
     py bin\install_plugin.py
     ```
     > 若 Windows 未配置 `py` 启动器，可改用 `python bin\install_plugin.py`。

3. **空格勾选助手并填写个人邀请码**：
   - 在弹出的列表中用 **`↑↓` 移动 + `空格键` 勾选** 这台电脑上要接入的助手（如 `Z Code`、`MiniMax Code` 等），按 **`回车`** 确认；
   - **核对服务地址**：终端会显示下载插件包时已自动预填好的 BugPilot 地址（例如 `https://192.168.x.x:8443`），先与管理员核对地址和证书，确认后按 **`回车`**；
   - **输入个人邀请码**：粘贴你的个人邀请码并按 **`回车`**。注意：为了防窥屏，终端启用了密码隐藏输入，**粘贴时屏幕上不会显示任何字符或星号**，粘贴完直接按回车即可。
   - 脚本会先在线验证连通性与账号权限，显示验证通过并输出已同步列表即代表安装成功（邀请码仅以当前系统用户私有权限保存在本机个人配置目录中）。

4. **重启 AI 助手生效**：彻底退出并重新打开勾选的 AI 助手客户端。

便携插件只接受 HTTPS 服务地址，HTTP 仅限回环。地址中不要包含账号、密码、查询参数或片段。更换端点后重新输入对应邀请码，桥接器不会将已保存的旧码用于其他端点。个人配置中的 `credentials.json` 含可用凭据，Unix 上仅限本人读写。勿共享配置目录或含邀请码的终端记录。轮换和卸载见[日常管理](#第三部分日常管理与常见问题)。

### 可选方式 C：原生 HTTP MCP 客户端零文件直连

如果你的客户端原生支持连接远程 Streamable HTTP MCP 并附加自定义请求头，且当前设备已信任[局域网根证书](INSTALL.md#局域网和证书)（或已配置[自有域名真证书](INSTALL.md#可选自有局域网域名真证书)），可直接填入：

- **URL**：`https://<服务地址>:8443/api/mcp`
- **Headers**：`Authorization: Bearer <你的个人邀请码>`

### 如何确认已经接通？

- **通用对话自检（最简单）**：打开你的 AI 助手对话框，直接发送：
  ```text
  帮我看看 BugPilot 里现在有哪些项目？
  ```
  能正常列出项目编号和名称，就说明 Skill 与 MCP 工具已经全部就绪。
- **客户端面板自检**：
  - **MiniMax Code**：在对话中输入 `/skills` 或 `/mcp`，或在终端运行 `mcode plugin list -m local`，可看到 `bugpilot@local` 已启用（含 1 个 MCP 服务与双 Skill）。
  - **Z Code / Kimi Code / Claude Code / Cursor**：可在设置页的 MCP 列表中看到绿灯在线的 `bugpilot` 服务。

---

## 第二部分：接好之后怎么用（对话实战手册）

接入完成后，你**不需要记忆任何命令或工具函数名**，全程像和同事说话一样发自然语言指令即可。内置的 `SKILL.md` 会自动约束助手遵循脱敏检查、乐观锁校验与权限边界。

### 1. 查项目与待办工单

```text
帮我看看 BugPilot 的 P0001 项目里有哪些待处理和待复测的 bug？
```

### 2. 边写代码边提报 Bug（支持直接上传本机截图）+ 请求后台修复

当你在手头写新功能、顺眼发现一个不想打断思路去修的存量 Bug 时，直接对助手说：

```text
帮我在 BugPilot 的 P0001 项目提一个 bug：移动端个人资料页点击保存按钮没有禁用态，连续快速点击会发出两条重复请求。顺便把桌面上的 /Users/你的用户名/Desktop/dup-submit.png 作为截图传上去，提完直接唤醒后台自动修复。
```

**背后自动发生的联动：**
1. 助手会先按规范提醒核对描述与截图中**没有混入真实密码、API Key、私钥或客户隐私**；
2. 自动创建工单、读取你当前电脑上的本地截图上传完结，并触发后台运行队列（管理员可请求后台运行，入队后等待执行。普通成员提报后等待定时扫描）；
3. 宿主机创建独立 Git `worktree`，Pi 读取和修改代码，通过沙箱运行测试。Worker 校验通过后将修复提交到独立的 `bugpilot/bug-<编号>-<轮次>` 分支。

### 3. 查看修复根因、双 Agent 交叉 Code Review 与手机扫码直装

过一会儿想看后台修得怎么样，直接问：

```text
帮我看看刚才提的那个 bug 修好没有？把后台给出的根因分析、修改摘要和测试结果发我看看。
```

- **本地二次代码审查（同机开发推荐）**：如果你就在项目仓库里，还可以让当前 AI 助手帮你把关后台 Pi 写的代码：
  ```text
  它的修复分支和 commit 是多少？帮我在本地只读对比一下这个 commit 改得稳不稳，有没有漏掉边界情况。
  ```
- **真机扫码直装 / 打开隔离预览**：如果项目已配置网页静态预览、微信小程序预览或 Android / iOS 安装包构建，可以直接要预览入口：
  ```text
  帮我生成这个 bug 测试安装包的手机直装链接。
  ```
  助手会返回一个 **30 分钟内有效、手机免登录** 的局域网直装页链接（iOS 无线 OTA 安装 / Android APK 下载），或告知当前网页预览地址与小程序二维码状态。

手机免登链接仅供可信测试人员在局域网内使用。默认保留旧链接。明确要求换新时才传 `revoke_previous=true`。成员只能撤销本人为该端该次运行签发的链接，管理员会撤销该端该次运行的所有旧链接。30 分钟链接和 iOS 的 5 分钟 OTA 令牌都绑定签发者及项目。收回该成员的项目权限会使旧链接失效，重新授权后需重新生成。已下载的文件无法收回。

### 4. 复测验收闭环：打回迭代、人工接力或确认关闭

根据你的复测结果，一句话完成流转：

- **没修彻底，打回继续修**：
  ```text
  我刚在手机上试了，提交失败报错后按钮没有恢复可点击状态。帮我把这个 bug 打回重修，把复测现象写进去让后台继续修。
  ```
  后台会在原有修复上下文基础上开启下一轮迭代提交。

- **触及安全边界转人工（`manual`），前后台无缝接力**：
  如果某个 Bug 涉及鉴权、计费、依赖锁文件或核心安全禁区，后台修复 Agent 会按红线主动停在「需人工处理」并写明原因。这时你直接对面前的 AI 助手说：
  ```text
  后台把这个单子转人工了，帮我看看它写的分析报告和卡住的原因，直接在我当前工作区里接手改完让我确认。
  ```

- **验证通过，确认关闭（可选自动合入主分支）**：
  ```text
  我复测通过了，帮我把这个 bug 确认关闭。
  ```
  普通提报人在待复测时确认关闭，项目开关已开启且验收绑定单仓唯一修复提交才会排队合入。管理员默认只关闭，需要合入时须明确确认提交与目标分支。合入仅更新本地基线，不推送、不部署。

**查询多页问题**。调用 `bugpilot_list_bugs` 时可限定 `project_id` 和 `status`，例如 `open` 表示未关闭。默认返回 20 条，`limit` 可设为 1 至 100。需要继续时保持范围和筛选条件不变，将响应的 `next_cursor` 原样作为下一次的 `cursor`。没有下一页时省略 `next_cursor`。每页重新核对可见项目，权限或问题变动后可从头查询。旧服务若返回的条数小于 `total` 且不支持游标，请提示结果不完整。

**旧助手升级**。先用 `bugpilot_get_bug` 读取问题详情，核对修复和目标后，将 `preview.revision` 作为 `expected_revision` 传给 `release`、`close` 或 `reopen`。关闭、打回还应按原值传 `expected_run_id=preview.acceptance_run_id`，包括 `null`。仅管理员明确合入时传 `merge=true`。绑定提交或排队合入缺少确认版本、版本过期均返回 409，请更新插件、重新查看并再次确认。查看、评论和不涉及合入的关闭兼容旧客户端。

管理员还可在问题详情选择「取消等待合入」，或调用 `bugpilot_transition_bug`，传 `action="cancel_merge"` 及等待中合入记录的 `expected_run_id`。此操作保留关闭状态、修复分支和本地草稿。

### 5. 常驻宿主机进阶：一句话接入新 Git 仓库

在运行 BugPilot 服务的宿主机上，额外内置了 `bugpilot-onboard` 宿主机技能。当你新建了一个本地项目想交给 BugPilot 托管时，在项目目录下对 AI 助手说：

```text
帮我体检一下当前这个 Git 仓库的技术栈和 SDK，没问题的话引导我接入 BugPilot，并配置验证好隔离沙箱的自动化测试命令。
```

助手会先执行只读探测，再单独向你确认「允许将源码片段与工单发送给所选模型服务商」的授权，获准后登记。执行测试、写缓存和联网下载需另外确认。Linux 缺依赖时可授权[按清单预取](INSTALL.md#linux-依赖预取)，项目命令只能访问沙箱内部回环网络。

---

## 第三部分：日常管理与常见问题

### 卸载插件

如果不再需要某个 AI 助手里的 BugPilot 插件，可随时按需勾选移除（仅删除 BugPilot 受管文件与受管配置项，绝不破坏你在该助手中配置的其他 MCP 服务或个人 Skill）：

- **常驻宿主机**：
  ```sh
  "$HOME/.local/bin/bugpilot" connect uninstall
  ```
- **其他电脑（解压的插件包目录内）**：
  ```sh
  python3 bin/install_plugin.py --uninstall
  ```
  > Windows 运行 `py bin\install_plugin.py --uninstall`。默认保留各助手共享的邀请码和桥接器。要一并清理，在卸载最后一个助手时加 `--remove-credentials`，或全部卸载后执行 `python3 bin/install_plugin.py --uninstall --all --remove-credentials`。若仍有其他助手使用该配置，操作会停止。

### 重置邀请码后如何更新？

管理员在网页端「设置」重置成员邀请码后，旧邀请码的网页登录态与 MCP 调用权限会**立即同步失效**：
- **常驻宿主机本机模式**：自动从本机受管数据目录按需重读最新管理员凭据，**无需任何手动操作**。
- **其他电脑**：运行 `python3 bin/install_plugin.py --update-credentials`（Windows `py bin\install_plugin.py --update-credentials`），勾选所有已接入的助手并输入新邀请码。单独使用 `--all` 不会更换已保存的邀请码。

### 命令行参数速查（适合脚本或指定单个目标）

| 场景 | 常驻宿主机命令（`bugpilot connect`） | 其他电脑便携包命令（`install_plugin.py`） |
| --- | --- | --- |
| 交互式空格勾选安装（默认） | `bugpilot connect` | `python3 bin/install_plugin.py` |
| 查看本机各助手检测与安装状态 | `bugpilot connect list`（支持 `--json`） | `python3 bin/install_plugin.py --list` |
| 一键同步全部已检测到的助手 | `bugpilot connect --all` | `python3 bin/install_plugin.py --all` |
| 仅安装到指定的一个或多个助手 | `bugpilot connect --agent zcode --agent minimax-code` | `python3 bin/install_plugin.py --agent zcode` |
| 同步 `SKILL.md` 到自定义目录 | `bugpilot connect --path /path/to/skills` | `python3 bin/install_plugin.py --path /path/to/skills` |
| 交互式空格勾选卸载（加 `--all` 全卸） | `bugpilot connect uninstall` | `python3 bin/install_plugin.py --uninstall` |
| 在宿主机导出跨平台脱敏 `.zip` 包 | `bugpilot connect export ./bugpilot-agent-plugin.zip` | — |

### 常见问题排查

1. **安装成功了，但在 AI 助手里对话时它不知道 BugPilot 工具？**
   - 绝大多数客户端只在启动时扫描一次插件与 MCP 配置。请确认是**彻底退出客户端进程**（macOS 注意菜单栏 `⌘Q`，Windows 注意托盘图标）后重新打开，并新开一个对话窗口再试。
   - 若使用 Codex、Trae、OpenCode 等仅自动注入了 `skills/` 的客户端，请按该客户端文档补充添加一次指向 `bugpilot mcp`（本机）或 `bugpilot_mcp_bridge.py`（其他电脑）的 MCP 命令，或改用支持一键双注入的 Z Code、MiniMax Code、Kimi Code、Antigravity、Claude Code、Cursor、Qwen Code、Windsurf。
2. **其他电脑运行 `install_plugin.py` 时提示连接超时或无法访问？**
   - 请确认该电脑与运行 BugPilot 的常驻宿主机处于**同一局域网网段**（未开启隔离访客 Wi-Fi 或拦截局域网网段的全局 VPN 代理；内置桥接器已自动绕过私有网段的系统环境变量代理，并在连通后自动从服务端同步最新 MCP 工具列表）。若填写的是 Cloudflare 外网地址，因外网受 Access 邮箱登录跳转保护，纯命令行桥接器需在具备 Cloudflare WARP / Access 会话的环境下访问，同网段请优先填写局域网地址。
   - 在宿主机运行 `"$HOME/.local/bin/bugpilot" doctor --json`，检查 `lan.loopback_only`、`lan.binding_stale` 和 `services.lan_https.healthy`。确认路由器和防火墙允许实际 HTTPS 端口（默认 `8443`）。
3. **采用「方式 C（原生 HTTP 直连）」时报 SSL 证书错误？**
   - 局域网默认使用 Caddy 本机签发的自签根证书。方式 B（`install_plugin.py`）已自动附带并信任该公开根证书，开箱即用；若使用方式 C 原生 HTTP 直连，请先在当前电脑浏览器打开 `https://<服务IP>:8443/cert` 按页面引导安装并信任根证书，或为局域网配置[自有域名真证书](INSTALL.md#可选自有局域网域名真证书)。
