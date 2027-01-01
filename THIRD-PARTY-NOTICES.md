# Third-Party Notices

BugPilot 自有代码采用 [MIT License](LICENSE)。以下汇总发行包与运行环境涉及的第三方组件许可归属。

## 后端 Python 运行时依赖（`requirements.txt` 与 `requirements.lock`）

| 包名 | 锁定版本 | 许可证 |
| --- | --- | --- |
| fastapi | 0.128.8 | MIT |
| uvicorn | 0.40.0 | BSD-3-Clause |
| pydantic | 2.13.4 | MIT |
| pydantic-core | 2.46.4 | MIT |
| starlette | 0.52.1 | BSD-3-Clause |
| anyio | 4.16.0 | MIT |
| httpx | 0.28.1 | BSD-3-Clause |
| httpcore | 1.0.9 | BSD-3-Clause |
| h11 | 0.16.0 | MIT |
| idna | 3.22 | BSD-3-Clause |
| certifi | 2026.11.20 | MPL-2.0 |
| python-multipart | 0.0.21 | Apache-2.0 |
| pillow | 12.2.0 | MIT-CMU |
| PyJWT | 2.12.1 | MIT |
| cryptography | 51.0.1 | Apache-2.0 OR BSD-3-Clause |
| cffi | 2.1.1 | MIT |
| pycparser | 3.12 | BSD-3-Clause |
| qrcode | 8.2 | BSD-3-Clause |
| click | 8.5.1 | BSD-3-Clause |
| annotated-doc | 0.0.7 | MIT |
| annotated-types | 0.8.0 | MIT |
| typing-extensions | 4.16.0 | PSF-2.0 |
| typing-inspection | 0.4.5 | MIT |

## 前端打包模块与字体

- 前端按实际打包模块自动生成的完整第三方许可清单随构建产物位于 `web/dist/licenses/THIRD-PARTY.md`（由 `web/vite.config.ts` 在构建时生成）。
- 随包中文字体子集许可位于 `web/public/licenses/LICENSE-NotoSansSC.txt`（SIL Open Font License 1.1）。

## 可选与按需隔离工具（不进入核心服务运行时）

- `src/bugpilot/previews/miniprogram-ci/package-lock.json`：仅在管理员显式执行 `bugpilot wechat setup` 时安装到受管工具目录，用于隔离运行微信小程序出码，不进入核心 Python 服务或前端 Web 构建。
- 宿主机按需外部工具（由用户自行准备）：Caddy（Apache-2.0）、Pi Coding Agent（`@earendil-works/pi-coding-agent`）、`fd`（Apache-2.0 / MIT）、`cloudflared`（Apache-2.0）、`wecom-cli`（仅启用企业微信通知时）。
