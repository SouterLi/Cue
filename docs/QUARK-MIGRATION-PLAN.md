# Cue → 夸克网盘 改造方案与可行性分析

> 分析日期：2026-12-29  
> 本地代码：`F:\workspace\Cue`（官方 main 分支快照，已初始化本地 git）  
> 目标：保留 Cue 主体框架，把「115 自动入库」改为「夸克网盘自动入库」  
> **实施状态：方案 B 已落地；按用户要求 115 / CD2 已移除。下文关于「保留 115」的比较仅作为方案阶段的历史记录。**

### 实施结果（2026-12-29）

- 新增 `cinebridge/quark.py`（扫码登录、目录、分享转存、任务轮询、媒体校验）和 `cinebridge/pansou.py`（PanSou 夸克搜索源）。
- 删除 `cinebridge/p115.py`、`cinebridge/cd2.py`；`DRIVE_KINDS` 只保留 `quark`，模式只保留 `quark` / `magnet`。
- 任务表新增 `provider`、`resource_url`、`remote_id`；夸克分享任务使用合成 `info_hash` 去重。
- 启动时会自动清理旧数据库中的 `p115` / `cd2` 连接及任务，并将 `mode=115` 重置为 `magnet`。
- 前端新增夸克扫码面板、PanSou 配置、「存夸克」按钮与任务状态；二维码改由浏览器端 `qrcode-generator` 生成，不再需要 Python 的 `segno`。
- 新增 `docker-compose.zspace.yml`（上游镜像 + 源码挂载）与 `docker-compose.prebuilt.yml`（自建镜像）。
- 全套测试：`105 passed, 1 skipped`。

---

## 0. 结论摘要

**「只把下载器从 115 换成夸克」这个最小的改法，在极空间上走不通。**

原因不是 Cue 的下载器接口难改，而是：

1. Cue 当前全网搜索得到的是 **磁力链接**；
2. 夸克 PC 客户端确实支持「BT / 磁力链下载并保存到网盘」；
3. 但社区实现夸克磁力离线时，提交请求体需要夸克 PC 客户端本地的 `wg` 加密模块（`wsg_impl.dll`），需要 Windows + 夸克 PC 客户端环境；
4. Cue 跑在极空间的 Linux Docker 容器里，拿不到这个 Windows 加密模块，所以不能像 115 那样「塞一个磁力链接就离线下载」。

**可行且更稳的方案是：把「115 磁力离线」整条链路换成「夸克分享链接 → 转存到自己的夸克网盘」。**

- 片源：用 PanSou 搜索，只取 `cloud_types: ["quark"]` 的分享链接；
- 保存：调用夸克分享转存接口，存进你的 `/Cue影音`；
- 认证：夸克 App 扫码登录，Cookie 加密存在 Cue 本地；
- 播放：极空间从 2025 年 7 月起已支持挂载夸克网盘并加入极影视，正好接上。

这是**中等改造**，不是简单替换一个下载器：需要新增夸克网盘连接器、PanSou 片源、改造任务标识和部分 UI。主体框架（FastAPI + SQLite + Engine + 原生前端）可以保留。

---

## 1. 当前 Cue 的关键约束

从代码里确认到的现状：

| 位置 | 现状 |
|---|---|
| `cinebridge/connectors.py` | `AlistSource` / `JsonSource` / `GatewaySource` 的 `resolve()` 都返回 magnet；协议层假设资源最终是磁力 |
| `cinebridge/engine.py` | `DRIVE_KINDS = ("p115", "cd2")`，下载器只有 115 原生和 CloudDrive2→115 |
| `cinebridge/p115.py` | `P115Direct` 实现 `prepare / submit / status / media_files`，`submit()` 接收磁力并提交 115 离线 |
| `cinebridge/core.py` | `tasks` 表以 `(info_hash, downloader_id)` 唯一，磁力是任务主键；`connections.kind` 只接受 `alist/json/cd2/gateway/p115` |
| `cinebridge/app.py` | `/api/115/qr/*`、`/api/115/folders` 等接口与 `CueModeBody.mode = "115" | "magnet"` 都是 115 专用 |
| `cinebridge/static/app.js` | 大量 `mode === "115"`、「存 115」「已入库 115」文案，绑定页也是 115 扫码 |
| `AGENTS.md` | 明确把「夸克/阿里云盘」列为下载器扩展方向，接口是 `add_magnet(magnet, save_path)` |

---

## 2. 夸克能力核查

### 2.1 夸克能做「目的地」吗？

能，但分两种能力：

- **分享转存**：接收 `pan.quark.cn/s/...` 分享链接 + 提取码，把分享里的文件转存到自己的网盘。这是官方网页/App 本身就有的能力，社区实现成熟。
- **磁力离线**：夸克 PC 客户端「传输 → BT/磁力链下载」支持磁力/BT 文件保存到网盘，官方帮助有说明。

但磁力离线的开放程度低：

- 夸克没有公开的、稳定的官方个人网盘 API；
- 参考项目 `lnshyo/quark-flow` 明确说明：磁力离线提交需要配置兼容 `quantum.wsg` 的本地加密器，需要 `wsg_impl.dll`，且它来自本机夸克 PC 客户端；
- 这类接口还会随客户端版本变化，需要持续跟进，失败时通常只能提示用户回夸克客户端手工建任务。

结论：**磁力离线不是「改一个 downloader 类」的工作量，也不适合部署在 Linux NAS 的 Docker 里。**

### 2.2 分享转存的可行性

社区里已有多个项目验证了夸克分享转存的 Web API（仅作接口行为参考，不拷贝其源码）：

- `Cp0204/quark-auto-save`（AGPL）：自动转存、命名整理、媒体库刷新；
- `lnshyo/quark-flow`（社区项目）：分享解析、转存、扫码登录；
- `ptbsare/netdisk-mcp-server`：Quark / 115 的 list、view、transfer 能力；
- `zhangjian3032/quark-cli`：搜索 + 转存 + 媒体库。

主要接口行为：

- 分享 token：`POST https://drive-h.quark.cn/1/clouddrive/share/sharepage/token`
- 分享详情：`GET https://drive-h.quark.cn/1/clouddrive/share/sharepage/detail`
- 转存：`POST https://drive.quark.cn/1/clouddrive/share/sharepage/save`
- 任务查询：`GET https://drive-pc.quark.cn/1/clouddrive/task`
- 目录列举 / 新建：`GET https://drive-pc.quark.cn/1/clouddrive/file/sort`、`POST .../file`
- 登录态：`https://pan.quark.cn/account/info`，Cookie 中需要 `__puus` 等字段
- 扫码登录：`uop.quark.cn` 的 token / service_ticket 流程，社区已有完整实现

这些接口都是**非官方逆向接口**，有变更和风控风险，但在 NAS 里纯 HTTP 调用是可行的。

**2026-12-29 本地验证记录**：

- 夸克扫码入口 `getTokenForQrcodeLogin`（`client_id=532`）实测能返回 token，说明扫码登录链路当前可用；
- 公共 PanSou 实例 `so.252035.xyz` 从当前网络请求返回 502，因此更建议在极空间上自建 PanSou 容器，不依赖公共实例。

### 2.3 片源从哪里来？

Cue 现在内置的公开网关只返回 `ref` 和磁力，不会返回夸克分享链接。要拿到夸克分享链接，最合适的做法是接入 **PanSou**：

- PanSou 是开源网盘搜索 API，支持 `cloud_types: ["quark"]`；
- Docker 一键部署，可跑在极空间上；
- 返回 `{url, password, note, datetime, source}`，正好是夸克分享转存需要的字段。

Cue 新增一个 `PansouSource` 即可，不需要改公开网关。

### 2.4 播放端

极空间在 2025 年 7 月的系统升级中已支持**夸克网盘挂载**，并支持把夸克网盘里的目录添加到极影视直接播放（包括海报墙、4K/HDR/杜比视界、字幕匹配等）。这正好补齐「Cue 存夸克 → 极影视播放」的链路。

---

## 3. 方案对比

| 方案 | 做法 | 改动量 | 极空间可行性 | 结论 |
|---|---|---|---|---|
| A. 磁力 → 夸克离线 | 只把 `P115Direct` 换成 `QuarkDirect`，继续用磁力片源 | 小 | **低**：需要 Windows 夸克客户端加密模块 | 不建议 |
| B. 夸克分享 → 转存（推荐） | PanSou 搜夸克分享 + 夸克转存 + 夸克认证 | 中 | **高**：纯 HTTP，Linux 容器可跑 | 推荐 |
| C. 保持现状 | 磁力搜索 + 纯复制磁力 + 极空间本地下载 | 0 | 高，但半自动 | 可作为不付费/不改代码的备选 |

---

## 4. 推荐方案 B 的详细改造

### 4.1 新增模块

**`cinebridge/quark.py`（新增）**

- `QuarkAuthError`：登录态失效
- 夸克扫码登录：
  - 获取二维码 token，返回登录 URL / 二维码图片；
  - 轮询 service_ticket；
  - 换取完整 Cookie，保存账号昵称；
  - 账号校验；
- `QuarkDirect`：
  - `prepare(folder)`：解析/创建目标目录，返回目录 fid；
  - `submit(share_url, folder)`：解析 `pwd_id` + 提取码 → 获取 stoken → 获取分享文件 fid/token → 转存到目标目录 → 返回夸克任务 ID；
  - `status_task(task)`：用保存的任务 ID 轮询转存状态；
  - `media_files(folder)`：递归列出目标目录中的媒体文件，作为完成校验；
  - `ls / ls_dirs`：目录浏览；
  - `user_info()`：账号/容量信息；
  - `close()`；
  - 401/登录失效统一抛 `QuarkAuthError`。
- 登录态刷新：夸克 Cookie 的 `__puus` 会过期，请求前/失败时按公开流程刷新一次并重新保存。

**`cinebridge/pansou.py`（新增）**

- `PansouSource`：
  - `search(query)`：请求 `POST {url}/api/search`，body 带 `{"kw": query, "cloud_types": ["quark"], "res": "merge"}`；
  - 把 `merged_by_type.quark` 转为 Cue 的资源结构：
    - `title` / `name` / `year` / `resolution` / `size`（从 `note` 解析）
    - `provider: "quark"`
    - `share_url`
    - `passcode`
    - `format: "quark"`
  - 去重、长度上限、超时/错误信息脱敏；
  - `resolve_target(resource)`：返回 `{provider: "quark", url, passcode}`，不再返回磁力。

### 4.2 数据模型（`core.py`）

连接类型新增：

- `kind = "quark"`：`config` 存 `cookie`、`account`、`root`（默认 `/Cue影音`）；
- `kind = "pansou"`：`config` 存 `url`、可选 `token`。

任务表新增列（用现有迁移方式 `ALTER TABLE ... ADD COLUMN`）：

- `provider TEXT NOT NULL DEFAULT 'magnet'`（`magnet` / `quark_share`）
- `remote_id TEXT NOT NULL DEFAULT ''`（夸克转存任务 ID）

任务主键继续使用 `info_hash` + `downloader_id`：

- 磁力：`info_hash` = 正常 BT info hash；
- 夸克分享：`info_hash` = `sha1(normalized_share_url + passcode)` 的合成值，用于去重，不参与任何 BT 逻辑；
- `magnet` 字段对夸克任务存“带提取码的分享 URL”（为了最小化接口改动），并通过 `provider` 区分。

新增/调整：

- `enqueue_quark(title, share_url, downloader_id, root)`；
- `enqueue` 保留给磁力，兼容现有 115/CD2；
- `unbind_p115` 保留；新增通用的 `unbind_drive(kind)` 或 `unbind_quark`；
- 诊断导出继续屏蔽 `cookie` 等敏感字段。

### 4.3 引擎（`engine.py`）

- `DRIVE_KINDS` 增加 `"quark"`；
- `_default_downloader()` 增加 `quark -> QuarkDirect`；
- `source()` 增加 `PansouSource`；
- `enqueue_resource()` 按资源 provider + 当前下载器 kind 分派：
  - 磁力资源 → 115/CD2；
  - 夸克分享资源 → 夸克；
  - 不匹配时给出明确错误；
- 下载提交流程：
  - `prepare(folder)`；
  - `submit(target, folder)`，若返回远程 task_id 就写入 `remote_id`；
  - `status_task(task)` 优先查询远程任务，再校验目标目录里的媒体文件；
- `search_waiting()`（豆瓣自动追更）：
  - 当前下载器是夸克时，只取 `provider=quark` 的候选；
  - 当前下载器是 115/CD2 时，只取磁力候选；
  - 夸克模式下准备结果写为「夸克分享 URL」，而不是磁力；
- 文案从写死「115」改成按连接 kind 显示（115/夸克/网盘）；
- 保留原有 115/CD2 路径和测试，避免破坏老用户。

### 4.4 接口（`app.py`）

新增：

- `POST /api/quark/qr/start`、`POST /api/quark/qr/poll`、`GET /api/quark/qr/image`
- `GET /api/quark/folders?path=...`
- `POST /api/quark/folder`（保存/新建根目录）
- `DELETE /api/quark`（解绑）

调整：

- `Connection.kind` 增加 `quark` / `pansou`；
- `CueModeBody.mode` 增加 `"quark"`（保留 `"115"`、`"magnet"`）；
- `/api/cue/state` 返回：`mode`、`drive`、`drive_kind`，并保留 `has_115` 兼容字段；
- 新增 `active_drive_id` 设置，避免同时存在 115 和夸克时选错下载器；
- 连接保存校验：
  - `quark` 必须有 Cookie，root 归一化；
  - `pansou` URL 必须 HTTP(S)，token 加密；
- 快捷指令自动入库路径按 provider 分派（阶段二）；
- 诊断接口屏蔽新凭据字段。

### 4.5 前端（`static/app.js` + `style.css`）

- 绑定页：新增**夸克扫码**面板（复用现有 115 扫码的交互结构）；
- 模式文案：由写死的「115 网盘全自动」改为动态的「夸克网盘全自动 / 115 网盘全自动」；
- 设置 → 连接服务：新增「PanSou 夸克片源」（URL + 可选 token）；
- 搜索结果：夸克分享资源显示「存夸克」，磁力资源显示「复制磁力 / 存 115」；
- 任务页：新增「夸克入库」标签，任务状态文案动态；
- 首次引导：有夸克连接时直接完成；
- 保留现有 3D 海报舞台、布局、CSS 结构，不做视觉重做。

### 4.6 部署

极空间上需要两个容器：

```yaml
services:
  cue:
    image: cue.mukicheung.com/mukicheung/cue:latest   # 改造后的镜像
    container_name: cue
    restart: unless-stopped
    ports:
      - "8766:8766"
    environment:
      - TZ=Asia/Shanghai
    volumes:
      - cue-data:/data

  pansou:
    image: ghcr.io/fish2018/pansou:latest
    container_name: pansou
    restart: unless-stopped
    ports:
      - "8888:8888"

volumes:
  cue-data:
```

然后在 Cue 里填 PanSou 地址（`http://极空间IP:8888` 或 `http://host.docker.internal:8888`），扫码绑定夸克，根目录填 `/Cue影音`。最后在极空间「夸克网盘挂载」里挂上同一个夸克账号，极影视添加 `/Cue影音`。

---

## 5. 里程碑

### Phase 1（建议先做）

- `quark.py` + `pansou.py`
- 夸克扫码绑定
- PanSou 搜夸克分享
- 搜索页点「存夸克」→ 自动转存
- 任务状态/完成校验
- 夸克目录浏览
- 保留 115 代码
- 单元测试（httpx MockTransport）覆盖：二维码轮询、分享解析、转存、任务轮询、目录校验、错误脱敏

**验收**：Cue 里搜一部电影，能看到夸克分享结果，点「存夸克」，夸克网盘 `/Cue影音` 里出现该目录，极影视挂载后能看到海报。

### Phase 2

- 豆瓣「想看」自动追更到夸克
- 自动选择候选、自动转存、状态回写
- 切换 115/夸克模式时的数据迁移与清理
- 快捷指令自动入库到夸克

---

## 6. 风险与待确认

1. **接口稳定性**：夸克 Web API 非官方，可能随官方更新变化；需要把错误做成可读提示，并限制请求频率。
2. **风控**：扫码、搜索、转存频次要控制；PanSou 自建比公共实例更可控。
3. **会员/空间**：夸克免费空间和离线次数有限，4K 原盘需要确认容量和会员权益。
4. **测试账号**：转存/扫码的端到端验证需要你的夸克账号；我只能用公开分享链接测「分享解析」，无法替你完成登录和转存。
5. **授权/许可**：参考项目 `quark-auto-save` 是 AGPL-3.0。改造将参考公开接口行为独立实现，不直接拷贝其源码；Cue 继续使用仓库 LICENSE 的 Apache-2.0。
6. **是否保留 115**：代码上建议保留 115/CD2 以兼容老配置，只把 UI 主流程换成夸克；是否彻底删除 115 相关入口需要你确认。

---

## 7. 参考

- Cue 仓库：https://github.com/Mukicheung/Cue
- Quark 官方帮助「极速下载」（PC 端 BT/磁力链保存到网盘）：https://www.quark.cn/documents/help/fast-download
- quark-flow（磁力离线需要本机 `wsg` 加密模块）：https://github.com/lnshyo/quark-flow
- quark-auto-save（分享转存参考）：https://github.com/Cp0204/quark-auto-save
- netdisk-mcp-server（Quark list/view/transfer）：https://github.com/ptbsare/netdisk-mcp-server
- PanSou（网盘搜索 API）：https://github.com/fish2018/pansou
- 极空间 2025 年 7 月升级（夸克网盘挂载/极影视）：https://www.ithome.com/0/871/637.htm
- 夸克开放平台接口整理（非官方）：https://github.com/wlor0623/quark-api
