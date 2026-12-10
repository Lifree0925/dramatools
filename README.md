# DramaTools — AI 漫剧工作台

一个壳承载多个 AI 工作流的 Windows 桌面应用（Tauri 2 + FastAPI sidecar + React），共享模型配置、任务队列与本机数据。

- **爆剧拆解**：导入 TikTok 爆剧视频，自动完成预处理、L1–L4 分层拆解与报告渲染，并沉淀进本机爆款库。
- **剧本翻译**：导入中文剧本（TXT/MD/DOCX），两段式翻译（Draft→Polish）+ carry-over 连续性 + 术语治理，产出英文剧本并导出 MD/TXT/DOCX。

本地优先：模型由用户自行配置（OpenAI 兼容接口），数据、任务、报告均存本机 SQLite 与数据目录。

## 技术栈

- `frontend/`：React + TypeScript + Vite + Tailwind v4（中文浅色工作台，拆解与翻译两个工作区）
- `backend/`：Python 3.12 + FastAPI + SQLite + SQLAlchemy + Alembic（本地 sidecar，仅监听 `127.0.0.1:8870`；拆解接口 `/api/*`，翻译接口 `/api/v1/*`）
- `src-tauri/`：Tauri 2 桌面壳，管理 sidecar 生命周期并产出 NSIS 安装包

## 开发命令

### 方式 A · Docker Compose（推荐浏览器模式）

```bash
docker compose up --build -d   # 首次构建约 3–5 分钟
docker compose down            # 停止（保留数据卷）
```

前端 `http://localhost:5173`，后端 `http://127.0.0.1:8870`；镜像内置 ffmpeg，SQLite 落在 `dramatools_backend_data` 卷，不写宿主机数据目录。

### 方式 B · 本机直跑

```bash
# 浏览器模式一键启动（后端 8870 + 前端 5173；随机生成会话令牌并注入前后端）
./scripts/dev_up.sh

# 后端：建环境、迁移、启动（热重载；每次启动随机生成会话令牌）
cd backend
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/alembic upgrade head
./run_dev.sh

# 前端（Vite HMR）：浏览器模式必须与后端共享会话令牌，单独启动会全部 401；
# 请用 dev_up.sh 一键启动，或把 run_dev.sh 打印的令牌写入 VITE_AUTH_TOKEN 再启动
cd frontend && pnpm install && pnpm dev

# 桌面壳联调（需 Rust 工具链；另开终端跑前端与后端）
cd src-tauri && cargo tauri dev

# 生成迁移
cd backend && .venv/bin/alembic revision --autogenerate -m '<说明>' && .venv/bin/alembic upgrade head

# Windows 发布构建：sidecar -> 前端 -> Tauri NSIS
./scripts/build_windows.ps1
```

浏览器开发地址 `http://localhost:5173`，后端 `http://127.0.0.1:8870`，健康检查 `GET /api/health`。接口除公开路径外均需 `x-auth-token` 请求头。

## Windows 打包与发布

推 `v*` tag 触发 GitHub Actions（`release-windows`，Windows runner），依次完成：

1. 下载 Windows static ffmpeg 到 `backend/binaries/win/`（随 sidecar 打入安装包，用户无需预装）
2. PyInstaller 构建 one-file sidecar → 冒烟测试（健康检查 + 单实例锁）
3. 构建前端 → Tauri 打包 NSIS（简中/英文，currentUser 安装，内嵌 WebView2 bootstrapper）
4. 安装包门禁（静默安装/启动/CORS/退出回收/静默卸载）→ 生成便携版 zip → SHA-256 → updater manifest → Release

本地可执行 `scripts/build_windows.ps1` 复现同一链路。Release 资产包括 `dramatools_x.y.z_x64-setup.exe`、`dramatools_x.y.z_portable_x64.zip` 与 `checksums.txt`；便携版解压即运行，可用 `DT_DATA_DIR` 隔离测试数据。

代码签名可选：配置仓库 Secrets `WINDOWS_SIGN_PFX_BASE64` / `WINDOWS_SIGN_PASSWORD` 后，构建会通过 `src-tauri/tauri.signing.conf.json` 对主程序、sidecar、卸载器和安装器签名；未配置则产出未签名包。内置 updater（设置页手动检查 GitHub Releases），其 endpoint 指向 `github.com/Lifree0925/dramatools`，GitHub 仓库改名后生效。

开发与架构细节见 [docs/开发文档.md](docs/开发文档.md) 与 [AGENTS.md](AGENTS.md)。
