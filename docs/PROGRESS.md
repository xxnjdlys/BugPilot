# 当前状态

## 版本与安装

- `develop` 版本 `0.1.1`，包含外部 AI 助手插件体系（双 `SKILL.md` + HTTP `/api/mcp` 与本机 `bugpilot mcp` stdio、便携包 `--path` 与动态工具发现）、外网网关 `site.mjs` `/api/mcp` 对齐与 `bugpilot site --update`、主分支项目预览（含网页静态预览与非 npm 锁文件提示）、多管理器识别与自适应补齐（含 `.tool-versions` / `mise.toml`、`asdf`/`mise`/`pnpm` Pi 探测、`pnpm`/`yarn` 验证命令）、局域网根证书五端（含 Linux）引导与自有域名联动、`bugpilot clean` 历史工作树/分支清理、管理员非待复测直接关闭与显式合入、本地基线合并与 AI 修复锁/运行槽解耦、手机端筛选下拉两列优化及个人别名自助修改（`PATCH /api/me`）。
- 本机已完成数据库一致性备份与受管安装升级，`bugpilot doctor` 与前后端检查通过。

## 在途未提交

- 无。
- 已收紧 `repair.py` 修复提示词中的 UI 验证与 Playwright 止损边界（小程序、原生端与需登录/引导/多步状态页面以仓库静态/单测/构建检查和 BugPilot 预览复测为准，Playwright 仅限直达网页或仓库自带脚本且最多失败重试 2 次即止损），并同步补充单测与 `docs/REPAIR.md`；待后台运行空闲后升级本机安装并由用户确认提交。

## 已知风险

- 多栈体检最多扫描 48 个目录。老项目若自定义了 `notify_events`，需补勾 `preview.ipa_*`。
- 微信跨出口、COS、旧码有效期与私钥轮换待验证。Android 构建可联网并读签名口令。iOS 编译只读访问钥匙串与描述文件。
- 静态预览 Node 模式暂限 `package-lock.json`（`pnpm`/`yarn` 可用 `script` 模式）。外网跨公网命令行直连 `/api/mcp` 需 WARP / Access 会话。

## 待办

- 对已开通的外网受管站点按需执行 `bugpilot site --update` 更新线上 Worker。
- 实测公开 Release 下载、企业邮箱、企业微信跨 24 小时推送、跨电脑（Windows / Linux）插件实机协作与多成员流转。
- 验证真实微信出码、Android 与 iPhone 真机，以及未装 `n`、SDKMAN、FVM 的全新 Mac。
- 视需求推进静态预览原生 `pnpm`/`yarn` 锁文件、通用 Webhook 通知、API 反代与动态/SSR 隔离预览。
