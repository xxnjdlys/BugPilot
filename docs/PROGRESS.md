# 当前状态

## 版本与验证

`0.2.0` 使用 `SCHEMA_VERSION = 2`，`SCHEMA_MIN_VERSION = "0.2.0"`。正式安装包与校验文件见 [Releases](https://github.com/xxnjdlys/BugPilot/releases)。已完成 Alpha 全面评审与 P0–P2 整改（安全边界、沙箱默认只读 Git、跨平台证书与 MCP、SQLite 索引/批量查询/留存清理、前端跨设备与移动体验优化、沙箱与预览抽象收口、CLI 子模块拆分及开源基建）。安装、升级和恢复仅在临时环境演练，未替换常驻服务。

## 当前能力

- 安全与可靠：沙箱默认只读 Git 与 `GIT_OPTIONAL_LOCKS=0`，补全 `_PROTECTED` 与 L1 必跑 `test_guardrails`；修复 Linux PEM 根证书校验、Windows MCP UTF-8、`bot-qr` 6 MiB 限额与图片清洗、登录先读后写及限流、定时崩溃回收、普通合入崩溃恢复与 `merge --ff-only` 复核；新邀请码带 `bp_a_`/`bp_u_` 前缀防泄露。
- 性能与架构：补齐 5 个 SQLite 高频索引与显式 v2 迁移；项目列表批量预取消除 N+1；通知与旧运行日志 30 天留存清理；全仓 Seatbelt 策略收口至 `isolation.py`，主机原语收口至 `host.py`，预览模块私有跨调清零；`__main__.py` 拆分 `cli/domain_cert.py` 与 `cli/preview_wizards.py` 减半瘦身。
- 跨设备与开源：修复弹窗按钮错置、`AsyncState` prop、iOS 16–17.3 `AbortSignal.any()`、HTTP 剪贴板降级、非 iOS OTA 主按钮、移动抽屉焦点与滚锁；图标压缩 95% 并补 PWA manifest 与 CI/模板/第三方许可清单。

## 已知限制与待办

- 切换自举基线前暂停自身修复，确认已安装守卫覆盖新路径后再恢复。历史日志和备份需保护。
- Linux 已在 Ubuntu ARM64 虚拟机验证 systemd 用户服务、安装升级、回滚、npm 和 Python 受控预取及 Bubblewrap 断网执行。需管理员允许 bwrap 创建用户命名空间。实体机和真实模型待验，预览构建仍需 macOS。正式修复仍全局串行。
- Yarn 1.22.22 可断网导出零依赖样例，pnpm 12.18.0 存储锁受阻。静态 Node 仅支持 npm，未引入动态预览或 Webhook。
- 真实服务恢复、新 Mac 与 Intel、跨平台外部助手、真实模型、外发、签名出码和真机 OTA/覆盖安装仍待实机验收。
