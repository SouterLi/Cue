# Cue · 夸克网盘版

**想看电影？Cue 一下就好。**  
在豆瓣点一下「想看」，Cue 自动搜索夸克分享链接，把 4K 片源转存到你的夸克网盘；极空间挂载夸克后，极影视直接出海报墙。

> 本仓库是基于 [Mukicheung/Cue](https://github.com/Mukicheung/Cue) 的本地改造版。
> 本分支已移除 **115 / CD2** 网盘链路，只保留 **夸克自动转存** 与 **纯复制磁力** 两种模式。
> 本 fork 已通过 GitHub Actions 构建公开镜像 `ghcr.io/souterli/cue-quark:latest`，可直接用 [`docker-compose.ghcr.yml`](./docker-compose.ghcr.yml) 部署，不需要拷贝源码。

---

## 它做什么

- **PanSou 搜索夸克分享**：只取 `cloud_types: ["quark"]` 的资源，自动解析分享链接与提取码。
- **夸克 App 扫码绑定**：Cookie 加密保存在本地 SQLite。
- **自动转存**：选中的分享链接提交到 `/Cue影音`，轮询转存任务并校验目标目录中的媒体文件。
- **豆瓣「想看」自动追更**：绑定豆瓣后，新标记的想看影片会自动搜索并转存到夸克。从豆瓣片单移除的影片，连续两次同步确认后也会从 Cue 片单移除；不会删除已经转存到夸克的文件。
- **保留 3D 海报舞台**：Cue 的弧形海报流、搜索抽屉、任务队列、iPhone 侧键识屏接口都保留。
- **纯复制磁力模式**：没有夸克也能搜片，复制磁力交给本地下载器。

> 夸克分享转存依赖夸克账号的空间与会员权益；接口为社区逆向的网页 API，可能随官方调整而变化。

---

## 工作链路

```text
豆瓣「想看」 / 搜索
        │
        ▼
PanSou（自建容器）── 搜夸克分享链接
        │
        ▼
Cue ── 夸克 App 扫码登录，提交分享转存
        │
        ▼
你的夸克网盘 /Cue影音
        │
        ▼
极空间「夸克网盘挂载」→ 极影视海报墙 / 直接播放
```

---

## 部署到极空间

### 方案 0：直接使用已发布镜像（推荐）

本 fork 的公开镜像：

```text
ghcr.io/souterli/cue-quark:latest
```

在极空间「Docker → Compose → 新增项目」粘贴 [`docker-compose.ghcr.yml`](./docker-compose.ghcr.yml) 即可。它不挂载源码，后续更新只需要 push 到 `quark-edition`、等 GitHub Actions 构建完成，再在极空间 Compose 项目里拉取镜像/重新部署。

### 方案 A：不构建镜像（上游镜像 + 挂载源码，适合改代码调试）

1. 把本仓库上传到极空间（例如放到「个人空间 → Cue」）。
2. 找到 `Cue/cinebridge` 目录在宿主机上的真实路径：在极空间「Docker → Compose → 新增项目」的路径/存储区域点「浏览目录」，选中 `Cue/cinebridge` 后点「查询路径」复制。若 Compose 页面没有该按钮，可先到「Docker → 容器 → 新增」的存储路径区域点「浏览目录」→ 选中目录 →「查询路径」复制，然后取消创建。不同 ZOS 版本路径不同，常见格式是 `/share/...` 或 `/你的存储池名称/...`。
3. 在极空间「Docker → Compose → 新增项目」，粘贴下面配置，并把 `/极空间/Cue/cinebridge` 替换成上一步的真实路径：

```yaml
services:
  cue:
    image: cue.mukicheung.com/mukicheung/cue:latest
    container_name: cue-quark
    restart: unless-stopped
    command: ["python", "-m", "cinebridge", "serve", "--host", "0.0.0.0", "--port", "8766"]
    ports:
      - "8766:8766"
    environment:
      - TZ=Asia/Shanghai
      - PYTHONPATH=/app
      - CUE_PANSOU_URL=http://pansou:8888
    volumes:
      - "/极空间/Cue/cinebridge:/app/cinebridge:ro"
      - cue-data:/data
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    read_only: true
    tmpfs:
      - /tmp:size=32m,mode=1777

  pansou:
    image: ghcr.io/fish2018/pansou:latest
    container_name: pansou
    restart: unless-stopped
    environment:
      - TZ=Asia/Shanghai
    ports:
      - "8888:8888"

volumes:
  cue-data:
```

仓库里对应文件是 [`docker-compose.zspace.yml`](./docker-compose.zspace.yml)。

> 关键点：`image` 用的是上游 Cue 镜像，只负责提供 Python 环境和依赖；真正的代码来自挂载进去的本仓库 `cinebridge` 目录。  
> 如果挂载路径写错，容器会退回运行上游的 115 版本，所以务必确认 `PYTHONPATH=/app` 和 `/app/cinebridge` 指向本仓库。

4. 如果极空间之前跑过旧版 Cue，先停止/删除旧容器，避免 8766 端口冲突。
5. 启动后访问 `http://极空间IP:8766`。
6. `CUE_PANSOU_URL=http://pansou:8888` 会自动添加「PanSou 夸克片源」；不需要手动填地址。也可以在设置里手动新增 `PanSou 夸克搜索`。

### 方案 B：自己构建镜像

在安装了 Docker 的电脑上：

```bash
docker build -t cue-quark:latest .
docker save cue-quark:latest -o cue-quark.tar
```

把 `cue-quark.tar` 上传到极空间，在 Docker → 镜像里导入，然后使用 [`docker-compose.prebuilt.yml`](./docker-compose.prebuilt.yml)。  
也可以在有 Docker 的机器上直接运行 [`compose.yaml`](./compose.yaml) 本地构建；PanSou 容器需要能被 Cue 访问（默认通过 `http://pansou:8888`）。

### 方案 C：GitHub Actions 自动构建镜像（长期更新推荐）

仓库内的 [`.github/workflows/docker-publish.yml`](./.github/workflows/docker-publish.yml) 会在 push 到 `main` 或 `quark-edition` 时自动构建并推送镜像：

```text
ghcr.io/<你的 GitHub 用户名>/cue-quark:latest
```

使用方式：

1. 把本仓库推送到你自己的 GitHub 仓库（fork 或新建都可以），并允许 Actions 运行。
   - Fork 仓库第一次要在 Actions 页面点一次 **I understand my workflows, go ahead and enable them**；之后在 `publish-image` 里点 **Run workflow** 选择 `quark-edition`。
2. 等 Actions 构建完成；极空间 Compose 里把 `image` 改成上面的 GHCR 地址。
3. 之后更新只需 push 代码 → 等构建完成 → 在极空间 Compose 项目里拉取镜像/重新部署。
4. 首次构建的 GHCR package 默认可能是私有，需要在 GitHub Packages 设置里改成 public，或在极空间 Docker 中登录 GHCR。
5. 国内直接拉 GHCR 可能较慢；更稳的方式是阿里云容器镜像服务 ACR（需要另行配置仓库与凭据）。

## 后续更新

- **方案 0（现成镜像）**：push 到 `quark-edition` → GitHub Actions 构建 → 极空间 Compose 项目拉取镜像并重新部署；不需要拷贝源码。
- **方案 A（源码挂载）**：修改本地代码后，必须把新的 `cinebridge` 目录覆盖到极空间对应目录，然后重启 `cue-quark` 容器；Python 进程不会自动热加载已改代码。
- **方案 B（本地镜像）**：重新构建并导入镜像，或直接使用方案 C 的自动构建。
- **方案 C（自动镜像）**：push 代码，等 GitHub Actions 完成，极空间拉取新镜像并重启即可，不需要再拷贝源码。

### 极影视播放

极空间 ZOS 已支持「夸克网盘挂载」：

1. 极空间系统设置 → 网盘挂载 → 挂载你的夸克网盘；
2. 打开「极影视」→ 添加媒体库 → 选择 `/Cue影音`；
3. 开启定时扫描/自动刮削。

Cue 只往 `/Cue影音` 这个专用目录转存，播放端也只需要挂这一个目录，不要把整个夸克网盘根目录都加进媒体库扫描。

---

## 首次使用

1. 打开 `http://极空间IP:8766`。
2. 设置 → 影片去向 → 「夸克网盘全自动」→ 扫码绑定夸克 App。
   - 请用夸克 App 内的「扫一扫」，不要用手机系统相机。
   - 如果一直显示“等待手机扫码确认”，可展开「手动粘贴夸克 Cookie」：浏览器登录 pan.quark.cn → F12 → Network → 任选一个请求，复制请求头里的 Cookie 整串粘贴进去。
3. 默认保存目录填 `/Cue影音`（可浏览并修改）。
4. 可选：绑定豆瓣个人主页；首次绑定只建立历史基线，之后新点「想看」的影片才会自动入库。
5. 在设置里确认已经有自建 PanSou 片源（由 `CUE_PANSOU_URL` 自动注入，或手动添加 `http://pansou:8888`）。
6. 搜索片名，点「存夸克」，或等待豆瓣想看自动入库。

---

## 环境变量

| 变量 | 说明 |
|---|---|
| `CUE_PANSOU_URL` | 自建 PanSou 地址，例如 `http://pansou:8888`；启动时自动添加一个 PanSou 夸克片源 |
| `CUE_PANSOU_TOKEN` | PanSou 可选访问令牌 |
| `CUE_NO_DEFAULT_SOURCE=1` | 关闭公开磁力网关（只使用夸克/PanSou 与自定义片源） |
| `CUE_DEFAULT_GATEWAY` | 磁力模式的替代网关地址 |
| `TZ` | 时区，建议 `Asia/Shanghai` |

---

## CLI

CLI 和 Web 使用同一套 API：

```bash
cinebridge search "沙丘2"
cinebridge import --title "沙丘2" --magnet "https://pan.quark.cn/s/xxxx?pwd=1234"
cinebridge tasks
```

`--magnet` 参数兼容两种输入：普通磁力链接，或夸克分享链接。

---

## 安全与风险

- 夸克 Cookie、私有片源凭据本地加密保存；API 会隐藏 Cookie/Token。
- 默认面向可信局域网；不要直接把 8766 暴露到公网。
- 夸克 API 非官方公开接口，可能变更、限流或触发账号风控；请控制搜索/转存频率。
- 夸克分享来源（Telegram 频道、插件）不由本项目提供；PanSou 的可用性取决于你自建的频道/插件。
- 转存会占用你的夸克网盘空间，4K 原盘可能需要会员容量；请在夸克侧确认空间。

---

## 开发

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"   # Windows
.venv/bin/python -m pip install -e ".[dev]"       # macOS / Linux
python -m pytest -q
```

实现说明见 [`docs/QUARK-MIGRATION-PLAN.md`](./docs/QUARK-MIGRATION-PLAN.md)、[`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md)。

## 许可与参考

基于 [Cue](https://github.com/Mukicheung/Cue) 修改，沿用 [Apache License 2.0](./LICENSE)。  
夸克接口行为参考了公开社区项目（[quark-auto-save](https://github.com/Cp0204/quark-auto-save)、[quark-flow](https://github.com/lnshyo/quark-flow)、[quark-api](https://github.com/wlor0623/quark-api)）；本分支独立实现，不直接拷贝其源码。  
二维码生成使用 MIT 许可的 [qrcode-generator](https://github.com/kazuhikoarase/qrcode-generator)。  
搜索服务使用 [PanSou](https://github.com/fish2018/pansou)。
