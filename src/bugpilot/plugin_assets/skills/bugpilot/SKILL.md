---
name: bugpilot
description: 与 BugPilot 多项目问题管理及后台隔离 Agent 自动修复服务协同：查询项目与问题状态、提报问题（含本地截图脱敏提醒与上传）、按权限请求后台 Pi 修复、拉取修复根因分析与提交哈希辅助审查、获取网页/微信/Android/iOS 预览与 30 分钟手机直装链接，以及执行复测打回（reopen）或确认关闭（close，支持自动合入主分支）。
---

# BugPilot 协同与前后台自动修复联动指南

通过 `bugpilot_*` MCP 工具连接常驻宿主机上的 BugPilot 服务，在任意电脑（macOS / Linux / Windows）上完成「提报 → 后台隔离 Agent 自动修复 → 多端预览复测 → 确认关闭与选择合入」闭环。

## 1. 前台助手与后台修复引擎的分工

- **当前对话 Agent（前台交互助手）**：负责整理报错上下文、上传问题与截图、唤醒后台运行、拉取修复报告辅助审查，以及根据用户复测意见执行打回或关闭。
- **BugPilot 后台 Pi（常驻宿主机隔离修复引擎）**：在独立的 Git 工作树（`bugpilot/bug-<项目编号>-<轮次>`）与沙箱中自动定位代码、修改验证、做本地提交并触发多端隔离预览构建，修复阶段不改基线工作区。关闭后只有满足合入规则才更新已确认的本地分支。
- 当用户在开发功能 A 时顺带发现模块 B 的独立缺陷，优先询问或按指令提报给 BugPilot 后台异步修复，不要直接在当前未提交草稿里混改无关问题。

## 2. 标准工作流与安全护栏

### 第一步：定位项目
先调用 `bugpilot_list_projects` 核对可见的项目编号（如 `P0001`）、自动修复状态（`enabled`）、自动合入开关（`auto_merge`）及阻塞项（`blockers`）。再用 `bugpilot_list_bugs` 查询可见问题。不要猜测项目编号。需要完整列表时，保持项目和状态筛选不变，将 `next_cursor` 作为下一次的 `cursor`，直到没有下一页。若返回的累计条数少于 `total` 且无法继续翻页，说明结果不完整。

### 第二步：提报问题与上传截图（必查脱敏）
1. **脱敏检查**：提报正文、报错日志和本地截图会发送给该项目配置的模型服务商。调用工具前先核对文本与截图**不含真实密码、API Key、私钥、会话令牌或未脱敏隐私数据**；若发现疑似密钥，先提醒用户脱敏。
2. **顺手附带定位线索（提速关键）**：若当前对话上下文或本地代码库已知该问题对应的**页面路由/URL、界面按钮或报错原文、关联组件路径、图标/静态资源文件名**，提报时务必在 `description` 或 `module` 中顺手写上一句（例如 `页面 /settings 顶栏 logo.svg 偏移`），可为后台隔离 Pi 省去 10+ 轮目录摸索。
3. **无截图提报**：调用 `bugpilot_submit_bug(project_id=..., description=..., ...)`。若当前身份为管理员且用户希望马上修复（不等定时扫描），可同时传 `run_now=true`。
4. **带本地截图提报**：
   - 先调 `bugpilot_submit_bug(..., has_attachments=true)`（此时问题暂处 `more`，不会提前被后台认领）；
   - 再逐张调用 `bugpilot_upload_attachment(project_id=..., number=..., file_path="<本机图片路径>", finalize=<最后一张传 true>, run_now=<仅最后一张且管理员请求修复时传 true>)`（单条问题最多 8 张静态 PNG/JPEG/WebP，每张 ≤ 10 MiB）。

   - 只在上传成功后继续下一张。全部上传后若重新排队失败，先查问题详情和已收附件，仍在 `more` 且无缺图时用 `retry`，不要重复建单或上传。运行请求入队后可能等待，只有状态变为 `fixing` 才说明开始修复。

### 第三步：跟进后台修复与二次代码审查
1. 调用 `bugpilot_get_bug(project_id, number)` 查看问题状态与 `runs` 运行记录：
   - `pending` / `fixing`：排队或后台修复中（管理员未开 `run_now` 时可补调 `bugpilot_trigger_run`）。
   - `modified` / `retest`：后台已完成本地提交。向用户简明汇报最新修复运行的**根因分析（`analysis`）**、**修改摘要（`summary`）**、**实际执行的检查命令（`tests`）**、**修复分支（`branch`）与提交哈希（`commits`）**。
   - **本机仓库联动审查**：若当前工作目录恰好是该项目所在的常驻机本机 Git 仓库，可只读运行 `git show <commit>` 帮用户做二次 Code Review，但**禁止**擅自切换分支、合并或 `git push`。
2. **处理后台停手状态**：
   - `more`（后台请求补充信息）：引导用户补充复现条件，调用 `bugpilot_add_comment` 后执行 `bugpilot_transition_bug(action="retry")` 重新入队。
   - `manual`（后台识别到数据库迁移、权限鉴权、跨仓协议或安全禁区改动，主动停手转人工）：直接读取 `runs` 中后台已查明的 `analysis` 根因向用户汇报，经用户确认后由当前前台 Agent 在本地代码库接力完成人工修改。

### 第四步：多端预览与手机真机直装
- 查看问题详情返回的 `preview`（或主分支预览 `bugpilot_project_preview`）：
  - **网页静态 / BugPilot 预览**：给出 `preview.url`。预览专用邀请码只在用户确认的私密渠道提供，不转发至公共对话或日志。
  - **Android APK / iOS IPA**：当对应端 `status="ready"` 且有 `run_id` 时，可调用 `bugpilot_create_install_link(project_id, run_id)` 获取 **30 分钟局域网免登手机直装链接**（iPhone 无线安装需通过局域网 HTTPS 在 Safari 打开）。只私下交给可信测试人员，签发者失去该项目权限后链接及 OTA 令牌失效。
  - **构建排障**：预览构建失败时，管理员可调用 `bugpilot_get_run_log(project_id, run_id)` 查看脱敏日志尾部。
  - **手工发布复测**：未启用自动预览的项目，管理员用 `bugpilot_get_bug` 核对修复分支、提交、合入目标并确认测试版本对应此提交后，可调 `bugpilot_transition_bug(action="release", version="<测试版本号>", expected_revision=preview.revision)` 推进到 `retest`。

### 第五步：复测打回或确认关闭（乐观锁必传）
执行 `close` 或 `reopen` 前，先用 `bugpilot_get_bug` 核对修复提交和目标主分支，原样传回 `preview.revision` 为 `expected_revision`、`preview.acceptance_run_id` 为 `expected_run_id`（包括 `null`）。发布、关闭或打回遇到 409 时重新读取详情，说明变化并等用户再次确认，禁止自动重试。

- **复测未通过（`action="reopen"`）**：在 `text` 中准确写明复测未通过的具体现象、设备与残余问题（管理员可紧接调 `bugpilot_trigger_run`），后台下一轮 Pi 会结合历史修复记录与打回反馈继续迭代。
- **复测通过（`action="close"`）**：
  - 普通成员仅可关闭自己提报的待复测问题。若 `preview.merge_on_close=true`，事先向用户说明将排队合入本地 `target_branch`。成员不传 `merge`。
  - 管理员默认只关闭。仅当 `preview.can_merge_on_close=true` 且用户明确同意将所见提交合入该主分支时才传 `merge=true`。所有合入都仅在本机执行，不推送、不部署。
  - 未经用户明确表达“确认修复 / 可以关闭”，**禁止**擅自调用 `action="close"`。

- **停止等待**：管理员明确确认后，可用 `action="cancel_merge"` 和等待中合入记录的 `id` 作为 `expected_run_id`，仅取消该次等待，不传版本字段。问题保持关闭，修复分支保留。

## 3. 连接排障
- 若工具提示未配置邀请码或连接失败：在另一台电脑（Windows / Linux / Mac）请运行插件包内的 `install_plugin.py` 重新配置服务地址与个人邀请码（若为自签局域网 HTTPS 且使用直连 HTTP MCP，需先访问服务 `/cert` 引导页信任根证书）；在常驻宿主机本机请运行 `bugpilot doctor` 检查服务与管理员码状态。
