# v2.1.8 — 修复 PanSou 返回包解析

- 当前 PanSou 服务返回的是 `{"code":0,"message":"success","data":{"total":...,"merged_by_type":{"quark":[...]}}}` 包络，`merged_by_type` 在 `data` 里。
- 之前 Cue 只在顶层找 `merged_by_type`，导致 PanSou 明明返回了几百条夸克结果，Cue 却显示 0 条且没有报错。现在兼容顶层和 `data` 包络两种格式。
- PanSou 返回非 0 的 `code` 时会显示明确错误，不再静默显示 0 条。

# v2.1.7 — 修复 Quark TLS 握手失败

- 夸克客户端之前复用了通用 `_TLS_CTX`（ECDH 固定为 X25519，用于规避 Cloudflare 问题）。`pan.quark.cn` 会以 `TLSV1_ALERT_INTERNAL_ERROR` 拒绝该握手，表现为 `account_info_st` 的 `ConnectError`。
- Quark 客户端改用默认 TLS context；`uop.quark.cn`、`pan.quark.cn` 和 `drive-pc.quark.cn` 均已验证可连接。
- 扫码确认后的 Cookie 换取流程现在可以正常到达账号接口。

# v2.1.6 — 修复换取登录态超时

- `pan.quark.cn/list` 会 302 到 `h5.sm.cn`，在容器里会导致换取登录态超时。已移除该请求，按当前夸克流程只使用 `account/info?st=...&lw=scan` + `drive-pc.quark.cn/1/clouddrive/file/sort`。
- Cookie 绑定的登录态刷新也改为只走 `file/sort`。
- 账号信息直接从 service ticket 响应解析，减少一次请求；解析失败时才回退校验。
- 日志会显示换取登录态每一步的失败类型、主机和 DNS 分类（不会记录 Cookie/ticket 值）。

# v2.1.5 — 修复扫码确认后仍返回 Token Not Found

- 保存 `getTokenForQrcodeLogin` 返回的 `_UP_*` 会话 Cookie，轮询时带回；之前每次轮询都新建会话，导致手机确认后夸克返回 `50004002 Token Not Found`。
- 轮询复用发起二维码时的 `request_id`。
- 轮询响应轮换的 Cookie 继续用于换取登录态。
- 正确识别 `50004003`（已扫码、等待手机确认），不再误判为二维码过期。
- 扫码会话有效期延长到 300 秒；日志会打印 Cookie 字段名和“已扫码”状态，便于排查。

# v2.1.4 — 放大夸克登录二维码

- 夸克登录链接较长，二维码有 53 个模块；原页面只显示 132px，手机很难识别。现放大到 264px，并改用 L 级纠错以降低模块密度。

# v2.1.3 — 顶栏版本号

- 顶栏新增当前运行版本号（例如 `v2.1.3`），便于确认极空间拉取的镜像是否已更新。

# v2.1.2 — 夸克登录态回填修复

- 扫码确认后按夸克网页登录流程补齐 `__puus`，并增加 `drive.quark.cn` member 步骤。
- 跨域 Cookie 合并后再校验账号，避免因 Cookie 域不匹配导致登录态校验失败。
- Cookie 刷新改为合并新旧 Cookie，不再覆盖原有登录态。
- 容器日志会记录扫码等待/过期、账号校验失败和 Cookie 字段名（不记录 Cookie 值），便于排查。
- Cookie 绑定失败时会先刷新一次登录态再重试。

# v2.1.1 — 夸克绑定稳定性修复

- 正确识别夸克扫码状态码 `50004001`（等待确认）与 `50004002/3/4`（过期/确认失败），不再无限等待。
- 前端增加二维码 120 秒本地过期提醒；二维码面板提示使用夸克 App 内「扫一扫」。
- 新增「手动粘贴夸克 Cookie」绑定入口，扫码异常时可绕过二维码完成绑定。
- 绑定接口会先校验 Cookie，再保存；仍使用本地加密存储。

# v2.1.0 — 夸克网盘版

- **115 自动入库整体替换为夸克分享转存**：保留 Cue 3D 海报舞台、豆瓣监测、磁力复制模式与任务队列，网盘目的地改为夸克。
- **自建 PanSou 夸克搜索源**：只取 `cloud_types: ["quark"]` 的分享链接；可通过 `CUE_PANSOU_URL` 自动注入。
- **夸克 App 扫码登录**：Cookie 加密保存在本地 SQLite；目录浏览、分享转存、任务轮询与媒体文件校验均已接入。
- **极空间部署**：可用上游 Cue 镜像 + 源码挂载的方式运行，也可自行构建镜像；同时提供自建 PanSou 容器的 Compose 配置。
- **移除 115 / CD2**：不再包含 `p115`、`cd2` 下载器及其接口；纯复制磁力模式仍然保留。

# v2.0.0 — Cue 2.0 正式发布

（历史版本：以下 115 / CD2 描述仅对应 v2.0.0，本分支已移除）

产品正式升级为 **Cue 2.0**（「想看电影？Cue 一下就好」）：

- **3D 弧形海报 Cover Flow 舞台**：120Hz 连续弹簧物理引擎与动态环境光场，开箱第 0 秒直达 4K 精选与私人片单舞台。
- **115 原生扫码免装 CloudDrive2**：手机 115 App 扫一扫即可完成绑定、目录浏览与离线自动入库；同时完整保留无网盘「纯复制磁力」极简模式与旧版 CD2 兼容。
- **三端零门槛一键部署**：支持 Mac / Linux / Windows 免预装 Python 与 Docker 自动绿色引导启动，以及飞牛 NAS（fnOS）免下载源码直接粘贴 Compose 国内直连镜像秒启动。
- **iPhone 侧键（Action Button）识屏入库**：内置全平台通用 `/api/cue/shortcut` 接口与 Apple 公证签名快捷指令 `Cue识屏入库.shortcut`。
- **公开在线沙盒体验站**：新增 `CUE_DEMO_MODE=1` 只读安全沙盒模式（官方体验站 `https://cue.mukicheung.com`），零凭据串号风险。
- **跨平台与重度影迷加固**：跨平台文件锁完整兼容 Windows / macOS / Linux，豆瓣超 1500 部想看片单自动优雅截断保留最新基线。

# v0.3.1 — 云端检索公开

- 首次启动自动添加「云端检索」连接，无需授权即可搜索与解析磁力。
- 已有的独立授权继续可用。
