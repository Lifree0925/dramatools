# DramaTools 项目开发指南

## 定位

AI 漫剧工作台（Windows 桌面版）：一个壳承载多个独立工作流，共享模型配置、任务队列与本地数据。

- **爆剧拆解**（已上线）：输入一部 TikTok 爆剧视频，输出结构化中文拆解报告（数据卡、逐集节拍表、钩子统计、情绪债账本、追更钩子分析、借鉴清单），并沉淀进本机可检索的爆款库。
- **剧本翻译**（移植中）：输入 5–8 万字中文剧本，稳定翻译为自然、忠实、连续一致的英文剧本；两段式翻译（Draft→Polish）+ carry-over 连续性 + 术语治理。从 mangatrans 项目移植（Rust 源码在 `/home/lihaojie/project/mangatrans` 留作行为参照，不拷入本仓库），最小闭环：导入 → 术语 → 翻译 → 导出。
- 后续可能继续新增工作流。

本地优先，模型由用户自行配置（OpenAI 兼容接口，默认推荐 GLM-5.3-Flash）。翻译工作流复用本项目的文本模型配置，不单独起一套。

## 架构速览

- `src-tauri/`：Tauri 2 桌面壳（窗口、生命周期、sidecar 启停、NSIS 安装包）。后端启动时通过 `backend.lock` 暴露端口/令牌，桌面壳崩溃后优先复用存活后端。启动时自动迁移旧 identifier（`com.dramatear.desktop`）的应用数据目录与 Windows 指针目录。
- `frontend/`：React + TypeScript + Vite + Tailwind v4 + React Router + TanStack Query。ChatGPT 风格浅色中文界面，界面用按钮、占位符、状态与交互表达语义，不堆说明文字。两个工作流共用导航壳与设置页，页面按工作流分目录。
- `backend/`：Python 3.12 + FastAPI sidecar + SQLite + SQLAlchemy + Alembic。默认 `127.0.0.1:8870`。`tasks` 单表加 `task_type` 区分工作流，单 Worker 按类型分派到对应管线。
- 安全基线：后端只监听回环地址；每次启动生成随机会话令牌，非公开请求校验 `x-auth-token`；模型 API Key 只写不读（系统凭据库，无守护进程环境降级本地加密文件），GET 不返回明文。

## 常用命令

| 场景 | 命令 |
| --- | --- |
| 浏览器模式一键启动 | `./scripts/dev_up.sh`（后端 8870 + 前端 5173） |
| 后端开发启动 | `cd backend && ./run_dev.sh`（自动迁移 + 热重载；`DT_AUTH_TOKEN` / `DT_DATA_DIR` / `DT_PORT` 可覆盖） |
| 前端开发启动 | `cd frontend && pnpm dev` |
| 前端构建检查 | `cd frontend && pnpm build` |
| 后端迁移 | `cd backend && .venv/bin/alembic upgrade head` |
| 生成迁移 | `cd backend && .venv/bin/alembic revision --autogenerate -m '<说明>'` |
| 后端测试 | `cd backend && .venv/bin/pytest` |
| 桌面壳联调 | `cd src-tauri && cargo tauri dev`（另开前端与后端终端） |
| Windows 发布构建 | `./scripts/build_windows.ps1` |

## 工程原则

1. **本地优先**：除用户配置的模型服务与视频下载中转外，不依赖外部服务；数据、任务、报告都存本机 SQLite 与数据目录。
2. **多工作流隔离**：工作流之间只共享壳、模型配置、任务队列与数据目录；业务逻辑各自隔离在 `pipeline/`（拆解）与翻译模块中。新增工作流不动已有管线。
3. **分层拆解**：爆剧拆解 L1 场景卡 → L2 集卡 → L3 弧卡 → L4 全剧卡，逐层摘要、结论可回溯；翻译走 Draft→Polish 两段式 + carry-over。所有 LLM 输出必须经 Pydantic/JSON Schema 校验，LLM 不直接写库或控制流程。
4. **任务可恢复**：长任务落 SQLite 状态机（`tasks` 单表 + `task_type` 分派），单 Worker 串行执行，支持暂停/恢复/重试；进程重启后从最后落库阶段续跑。
5. **模型配置**：默认模型单槽覆盖全部工作流；拆解可按层覆盖（L1 视觉、L2–L4 文本），翻译复用文本槽。API Key 写入后界面不回显，读接口只返回 `has_api_key`。
6. **安全**：后端禁止监听 `0.0.0.0`；Tauri 保持严格 CSP 与最小权限 capabilities；密钥不进日志、报告与导出。
7. **接口分层**：路由只做参数校验与编排，业务逻辑放 `services/`、`pipeline/`；表结构变更必须配 Alembic 迁移，`app/models/__init__.py` 显式导入模型。
8. **技术边界**：V1 不引入向量数据库、RAG、Redis、Celery、多 Agent 框架；Docker 不作为用户运行前置。
9. **前端规则**：不堆叠解释性段落；用按钮文案、占位符、禁用/加载/选中态、语义化图标与留白表达信息层级。
10. **文档纪律**：除本文件与 README 外不新增 `.md`；产品与架构文档统一维护在 `docs/`。
11. **发版纪律**：只有用户明确要求发版时才 commit / push / 打 tag / 触发 CI；日常只改代码并做增量验证。

## 开发内循环

- 前端 `pnpm dev`（Vite HMR）；后端 `./run_dev.sh`（uvicorn `--reload`）；日常验证走浏览器模式（5173 + 8870），不反复构建安装包。
- 只有验证 sidecar 生命周期、安装包或签名时才跑完整 Tauri 构建；只重建受影响产物，复用构建缓存。
- 开发模式与发布模式必须分离，禁止把源码挂载或热更新带入生产包。
- 翻译工作流移植期：主会话按模块把 mangatrans 的 Rust 行为规格（含 85 个测试）转成 Python 移植规格，交给子 Agent 编码，主会话跑 pytest + 复核验收。
- 当前进度：爆剧拆解工作流完整上线；项目已更名 dramatools；翻译工作流最小闭环完成并已提交（导入→解析→术语→Draft/Polish→导出，`/api/v1`，680 测试全过，真实端口冒烟通过）。延后功能（QA 门禁、知识抽取、风格基线、剧情卡、express、pause/resume 等）在代码中有注释标注。
