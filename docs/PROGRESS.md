# 当前状态

## 版本与安装

- `develop` 版本 `0.1.1`，包含外部 AI 助手插件体系（双 `SKILL.md` + HTTP `/api/mcp` 与本机 `bugpilot mcp` stdio，支持 `status="open"` 未关闭过滤）、外网网关 `/api/mcp` 对齐、主分支项目预览、多管理器识别补齐、局域网证书五端引导与自有域名、`bugpilot clean`、管理员显式合入与合入锁解耦、问题列表「未关闭」与按提报人聚合的成员筛选，以及全链路修复与预览提速（APFS `node_modules` 写时复制与四端预览快照复用、按模型能力联动的 `--thinking` 向下优先映射与防挂死收尾预算、会话多图连粘与 `4:4:4` 自适应视觉压缩、提报定位引导与 UI 验证止损）。
- 本机已完成数据库一致性备份、受管服务升级、Pi 模型目录刷新与本地 AI 助手插件同步，`bugpilot doctor` 通过。

## 在途未提交

- 无。

## 已知风险

- 多栈体检最多扫描 48 个目录；老项目自定义 `notify_events` 需补勾 `preview.ipa_*`。
- 微信跨出口、COS、旧码有效期与私钥轮换待验证；Android 构建可联网并读签名口令；iOS 编译只读钥匙串与描述文件。
- 静态预览 Node 模式暂限 `package-lock.json`（`pnpm`/`yarn` 可用 `script`）；外网命令行直连 `/api/mcp` 需 WARP / Access 会话。

## 待办

- 对已开通外网受管站点按需执行 `bugpilot site --update` 更新线上 Worker。
- 实测公开 Release 下载、企业邮箱、企业微信跨 24 小时推送、跨电脑插件协作与多成员流转。
- 验证真实微信出码、Android 与 iPhone 真机，以及未装 `n`、SDKMAN、FVM 的全新 Mac。
- 视需求推进静态预览原生 `pnpm`/`yarn` 锁文件、通用 Webhook 通知、API 反代与动态/SSR 隔离预览。
