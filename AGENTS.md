# AGENTS.md · Cue AI 二次开发契约

把本仓库拖进你的 AI 编程工具（Antigravity / Cursor / Codex）时，AI 可通过本文件快速定位核心模块并安全扩展功能。

## 一、设计约束

1. **零前端构建链**：Web 界面位于 `cinebridge/static/`（原生 `index.html` + `style.css` + `app.js`），修改后刷新浏览器即刻生效，不引入 Node/Webpack/Vite 打包步骤。
2. **全本地加密存储**：所有连接配置、Cookie 与任务队列均由 `cinebridge/core.py` 中的 `Store` 存入本地 SQLite，敏感字段自动经本地密钥加密；新增任何第三方连接器时严禁明文打印或外传用户凭据，并同步在脱敏诊断接口屏蔽新凭据键名。
3. **测试先行**：修改检索优选、去重或下载器逻辑后，运行 `python -m pytest -q` 确保全套单元测试通过（Linux 可用 `.venv/bin/python`，Windows 用 `.venv\Scripts\python.exe`）。

## 二、核心目录与扩展切入点

- `cinebridge/engine.py`：核心调度引擎（检索缓存、豆瓣基线与增量同步、自动优选 4K 候选源、后台定时轮询线程）。
  - 想改「豆瓣多用户 Follow」或「历史高分电影自动归档」：从 `Engine` 的同步循环与 `DoubanSource` 切入。
- `cinebridge/connectors.py`：片单源与检索源协议层（`DoubanSource`、`GatewaySource`、`AlistSource`、`JsonSource` 以及画质打分优选函数 `choose_candidate`）。
  - 想自定义画质优先级（例如优先 `1080P` 小体积、或强制要求带 `中文字幕` / `杜比视界`）：直接调整 `choose_candidate`。
- `cinebridge/pansou.py`：PanSou 夸克分享搜索源（`cloud_types: ["quark"]`），产出 `provider=quark` 的资源。
- `cinebridge/quark.py`：夸克网盘适配层（扫码登录、目录、分享转存、任务轮询、媒体文件校验）。
  - 实现 `prepare / submit / status_task / media_files` 接口，并在 `engine.py` 的 `DRIVE_KINDS` 与 `_default_downloader` 中注册。
  - 本分支已移除 115 / CD2 下载链路；新增存储后端时请沿用 `provider` + `resource_url` 的任务模型。
- `cinebridge/app.py`：FastAPI 本地 HTTP 接口与鉴权中间件（含 `/api/shortcut/*` 手机侧键识屏接口与脱敏诊断导出）。
- `cinebridge/static/`：120Hz 弹簧物理 3D Cover Flow 海报舞台、搜索抽屉与设置弹窗前端实现。
- `scripts/`：macOS / Linux (`install.sh`, `Cue-Mac.command`) 与 Windows (`install.ps1`, `Cue-Windows.bat`) 免环境一键启动脚本。
