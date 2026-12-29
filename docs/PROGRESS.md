# 当前状态

## 版本与安装

- `develop` 版本 `0.1.1`，包含外部 AI 助手插件体系（双 `SKILL.md` + HTTP `/api/mcp` 与本机 `bugpilot mcp` stdio，支持 `status="open"` 未关闭过滤）、外网网关 `/api/mcp` 对齐、主分支项目预览、多管理器识别补齐、局域网证书五端引导/自有域名通配符真证书（按路由器网关 MAC 精准区分同网段别名、融入 `bugpilot restart` 绑定、零缓存递增代号与真实 DNS 体检）与跨端连通性排查指南、`bugpilot clean`、管理员显式合入与合入锁解耦、问题列表「未关闭」与成员筛选、全链路修复与预览提速（APFS 写时复制、快照复用、`--thinking` 映射与收尾预算、多图连粘与 `4:4:4` 视觉压缩）、局域网网页/静态预览停服清理与换址/定时自动重绑、Pi 自动重试解析与异常/非法报告绝不提交闸门，以及前端截图桌面拖放与空 MIME 兜底。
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
