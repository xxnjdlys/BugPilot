# 更新日志

## 0.2.0 (Alpha)

### 安装与接入
- macOS 和 Linux 共用 [Get Started](get-started.md)，按平台选择发行包和校验文件。Linux 需要 systemd 用户会话和通过隔离实测的 Bubblewrap，默认仅本机访问。
- Linux 支持在 `init` 或 `guide verify --fetch-deps` 中逐次授权[预取 npm 和 Python 依赖](docs/INSTALL.md#linux-依赖预取)。项目命令仍只能访问沙箱内部回环网络。
- 修复升级回滚时安装器无法确认运行版本目录、误报恢复失败的问题。

### 安全与可靠性
- 修复沙箱默认启用只读 Git（`readonly_git=True`）并设置 `GIT_OPTIONAL_LOCKS=0`，禁止写入源仓库 `.git/objects` 与其他 `bugpilot/*` 分支。
- 补全 `_PROTECTED` 自举禁区（`tunnel.py`、`site.example.toml`、`scripts/openapi.py`、`tests/test_guardrails.py`、`tests/test_tunnel.py` 等），并将 `test_guardrails` 纳入所有后端改动的默认 L1 检查。
- 修复 Linux 根证书一键信任命令校验 PEM 对 DER SHA-256 必败的问题。
- 修复 Windows 下便携 MCP 桥接器与本地 stdio 入口未强制 UTF-8 导致中文握手崩溃或乱码的问题，并优化 HTTP/SSL/Access 错误诊断。
- 修复 `/api/notify/bot-qr` 被网关误限 200 KB 及未拦截图片解压炸弹的问题；登录改为先只读查码再写会话，并为 `/api/login` 与 `/api/mcp` 增加失败限流。
- 修复定时任务崩溃回收滞后至下个扫描周期的问题，支持普通合入写盘后崩溃恢复、心跳瞬态锁竞争退避与租约失效中止子进程，加固 `git merge --ff-only` 前后复核。
- 新签发管理员与成员邀请码增加 `bp_a_` / `bp_u_` 前缀并纳入日志与代码脱敏规则。

### 性能与架构
- 数据库 `SCHEMA_VERSION` 升级至 2，补齐 `runs`、`attachments`、`sessions`、`bugs` 五个高频索引；非只读连接启用 `synchronous=NORMAL` 与 `temp_store=MEMORY`。
- 消除项目列表 N+1 查询，新增 30 天已终结通知/过期绑定与旧运行日志低频留存清理。
- 将全仓 Seatbelt 策略生成统一收口至 `isolation.py`（`SandboxSpec`），抽离跨平台 `host.copy_tree_cow` 与 `host.copy_to_clipboard`，清除预览模块跨调 `wechat._*` 私有函数。
- 拆分 `src/bugpilot/cli/domain_cert.py` 与 `src/bugpilot/cli/preview_wizards.py`，`__main__.py` 体积缩减超过一半；统一 MCP 与操作层运行请求校验。

### 跨设备体验与开源基建
- 修复构建日志弹窗「复制日志」按钮错置、证书页加载状态 prop 拼写错误、iOS 16–17.3 Safari `AbortSignal.any()` 崩溃、纯 HTTP 局域网剪贴板降级、非 iOS 设备 OTA 主按钮误显、移动抽屉焦点与滚锁、以及 3 处未定义 `--paper` 样式变量。
- 应用图标从 711 KiB 优化至 37 KiB，补齐 PWA `manifest.webmanifest`，合并 `lucide-vue-next` 碎片 chunk，监听 `online` 事件自动恢复刷新。
- 新增 `.github/` CI 与 Issue/PR 模板、`THIRD-PARTY-NOTICES.md`、`pyproject.toml` 及 Alpha 验收状态说明；安装器区分 Apple Silicon/Intel 路径并启用 `--prefer-binary`。

## 0.1.1

- 初始公开原型版本：支持 macOS 常驻多项目 Bug 提报、Pi 隔离修复、局域网与 Cloudflare 外网访问、多端预览与受控本地合入。
