import base64
import contextlib
import os
import posixpath
import re
import tempfile
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.requests import ClientDisconnect

from . import __version__
from .connectors import (
    _split_bilingual_segment,
    choose_candidate,
    extract_douban_user_id,
    fetch_poster,
    is_valid_douban_uid,
    parse_release,
)
from .core import (
    VIEWER_IP_CTX,
    Store,
    acquire_instance_lock,
    clean_folder_title,
    detect_lan_ip,
    extract_viewer_ip,
    is_safe_user_error,
    is_trusted_proxy_ip,
    magnet_hash,
    normalize_cloud_path,
    normalize_magnet,
    torrent_magnet,
)
from .engine import DEFAULT_PUBLIC_GATEWAY, DRIVE_KINDS, Engine
from .quark import QuarkDirect, parse_share_url, qr_poll, qr_start, with_passcode


class DemoModeBlocked(Exception):
    """Raised when a mutating or private endpoint is invoked on the public demo site."""


_UI_NOISE_RE = re.compile(
    r"^(?:\d{1,2}:\d{2}|\d{1,3}%|4G|5G|LTE|Wi-?Fi|中国移动|中国联通|中国电信|"
    r"想看|看过|在看|豆瓣评分|豆瓣电影|选集|简介|评论|弹幕|关注|已关注|收藏|分享|转发|点赞|"
    r"展开|收起|打开\s*App|立即观看|全屏|倍速|高清|超清|蓝光|搜索|返回|首页|我的|设置|"
    r"IMAX|HDR|HDR10\+?|Dolby\s*Vision|杜比视界|杜比全景声|预告|预告片|演职员|剧照|短评|影评)$",
    re.I,
)
_NUMERIC_TITLE_RE = re.compile(r"^(?:(?:18|19|20)\d{2}|\d{1,3}(?:-\d{1,3}){1,2}|300|24|9)$")


def _looks_like_binary_media(raw_bytes: bytes, content_type: str = "") -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith(("image/", "video/", "audio/")) or ct == "application/octet-stream":
        return True
    head = raw_bytes[:32]
    if not head:
        return False
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")):
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in (
        b"heic",
        b"heix",
        b"mif1",
        b"msf1",
        b"avif",
    ):
        return True
    return b"\x00" in raw_bytes[:512]


def extract_shortcut_candidates(query: str = "", text: str = "") -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _push(val: str, trusted: bool = False) -> None:
        s = re.sub(r"\s+", " ", (val or "")).strip(" \t\r\n·•|/-_—:：\"'“”‘’《》【】[]()")
        if not (1 <= len(s) <= 64):
            return
        if _UI_NOISE_RE.fullmatch(s):
            return
        if re.fullmatch(r"[\d\W_]+", s):
            if not re.search(r"\d", s):
                return
            if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?|\d{1,3}%", s):
                return
            if not (trusted or _NUMERIC_TITLE_RE.fullmatch(s)):
                return
        low = s.lower()
        if low.startswith(("content-type", "content-disposition", "--boundary", "boundary=")):
            return
        if any(
            bad in s
            for bad in ("http://", "https://", "magnet:?", "豆瓣评分", "人评价", "快捷指令", "截屏", "识别")
        ):
            return
        k = s.casefold()
        if k not in seen:
            seen.add(k)
            candidates.append(s)

    if query and query.strip():
        for m in re.finditer(r"《([^《》]{1,64})》", query):
            _push(m.group(1), trusted=True)
        _push(query.strip(), trusted=True)

    raw_text = (text or "").strip()
    if raw_text:
        for m in re.finditer(r"《([^《》]{1,64})》", raw_text):
            _push(m.group(1), trusted=True)
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        for ln in lines:
            clean_ln = re.sub(r"\s*[（(](?:19|20)\d{2}[)）]\s*$", "", ln).strip()
            if re.match(r"^(?:19|20)\d{2}\s*[/|｜]", clean_ln):
                continue
            clean_ln = re.split(r"\s+[|｜/]\s+|\s+豆瓣\s*\d", clean_ln)[0].strip()
            if re.search(r"[。！？；，,]{2,}|@\w+", clean_ln):
                continue
            bilingual_pairs = _split_bilingual_segment(clean_ln)
            if bilingual_pairs:
                zh_p, en_p = bilingual_pairs[0]
                if 1 <= len(zh_p) <= 28:
                    _push(zh_p)
                if 2 <= len(en_p) <= 60:
                    _push(en_p)
            if 2 <= len(clean_ln) <= 36 or (
                len(clean_ln) == 1 and "\u4e00" <= clean_ln <= "\u9fff"
            ):
                _push(clean_ln)
    return candidates[:8]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Connection(Model):
    id: str | None = None
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["alist", "json", "gateway", "pansou", "quark"]
    config: dict[str, str]
    enabled: bool = True


class CueModeBody(Model):
    mode: Literal["quark", "magnet"]
    setup_done: bool = True


class CueDoubanBody(Model):
    input: str = Field(min_length=1, max_length=1000)
    enabled: bool = True


class QrPollBody(Model):
    token: str = Field(min_length=8, max_length=128)
    root: str = "/Cue影音"


class QuarkCookieBody(Model):
    cookie: str = Field(min_length=20, max_length=20000)
    root: str = "/Cue影音"


class DriveFolderBody(Model):
    root: str = Field(min_length=1, max_length=300)
    create: bool = False


class ShortcutBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(default="", max_length=300)
    text: str = Field(default="", max_length=20000)
    auto_enqueue: bool = True


class Import(Model):
    title: str = Field(min_length=1, max_length=200)
    magnet: str = Field(default="", max_length=16384)
    torrent: str = Field(default="", max_length=12 * 1024 * 1024)
    year: int | None = Field(default=None, ge=1880, le=2200)


class Task(Model):
    resource_id: str
    downloader_id: str = ""
    watchlist_id: str = ""


class RetryOptions(Model):
    confirm_not_submitted: bool = False


class Subscription(Model):
    id: str | None = None
    name: str = Field(min_length=1, max_length=100)
    user_id: str = Field(min_length=1, max_length=80)
    statuses: list[Literal["wish", "do", "collect"]] = Field(default=["wish"], min_length=1, max_length=3)
    auto_download: bool = False
    import_history: bool = False
    downloader_id: str = ""
    enabled: bool = True

    @field_validator("user_id")
    @classmethod
    def _check_uid(cls, v: str) -> str:
        if not is_valid_douban_uid(v):
            raise ValueError("豆瓣用户 ID 格式不正确")
        return v


def create_app(
    directory=None,
    worker=True,
    use_default_source: bool | None = None,
    demo_mode: bool | None = None,
):
    is_demo = (
        demo_mode
        if demo_mode is not None
        else os.environ.get("CUE_DEMO_MODE", "").strip().lower() in ("1", "true", "yes")
    )
    if is_demo:
        worker = False
    store = Store(
        directory or os.environ.get("CINEBRIDGE_DATA", Path.home() / ".local/share/cinebridge"),
        demo_mode=is_demo,
    )
    # Optional zero-config bootstrap from environment variables for Docker / fnOS deployments.
    env_src_url = (os.environ.get("CUE_SOURCE_URL") or "").strip()
    if not is_demo and env_src_url and not [c for c in store.connections() if c["kind"] not in DRIVE_KINDS]:
        env_kind = (os.environ.get("CUE_SOURCE_KIND") or "gateway").strip().lower()
        if env_kind in ("gateway", "alist", "json"):
            cfg = {"url": env_src_url}
            if os.environ.get("CUE_SOURCE_TOKEN"):
                cfg["token"] = os.environ["CUE_SOURCE_TOKEN"].strip()
            if env_kind == "alist":
                cfg["root"] = os.environ.get("CUE_SOURCE_ROOT", "/").strip() or "/"
            try:
                store.save_connection({"id": "env-source", "name": "默认片源", "kind": env_kind, "config": cfg, "enabled": True})
            except Exception:
                pass

    env_pansou_url = (os.environ.get("CUE_PANSOU_URL") or "").strip()
    if (
        not is_demo
        and env_pansou_url
        and not [c for c in store.connections() if c["kind"] == "pansou"]
    ):
        cfg = {"url": env_pansou_url}
        env_pansou_token = (os.environ.get("CUE_PANSOU_TOKEN") or "").strip()
        if env_pansou_token:
            cfg["token"] = env_pansou_token
        with contextlib.suppress(Exception):
            store.save_connection(
                {"id": "env-pansou", "name": "PanSou 夸克片源", "kind": "pansou", "config": cfg, "enabled": True}
            )

    no_default = os.environ.get("CUE_NO_DEFAULT_SOURCE", "").strip() == "1"
    if no_default:
        default_gw = ""
    elif (
        use_default_source is True
        or (use_default_source is None and (worker or is_demo))
        or os.environ.get("CUE_DEFAULT_GATEWAY")
    ):
        default_gw = (os.environ.get("CUE_DEFAULT_GATEWAY") or DEFAULT_PUBLIC_GATEWAY).strip()
    else:
        default_gw = ""

    engine = Engine(store, default_gateway=default_gw)

    def _guard_demo():
        if is_demo:
            raise DemoModeBlocked(
                "当前为在线体验站（可直接搜片与复制 4K 磁力）；如需绑定私人夸克网盘与豆瓣自动追更，请一行命令部署到你自己的电脑或飞牛 NAS"
            )

    @asynccontextmanager
    async def lifespan(app):
        thread = None
        lockfile = None
        if worker:
            lockfile = acquire_instance_lock(store.directory / "worker.lock")
            thread = threading.Thread(target=engine.run, daemon=True, name="cinebridge-worker")
            thread.start()
        yield
        engine.stop()
        if thread:
            thread.join(timeout=3)
        if lockfile:
            lockfile.close()

    app = FastAPI(
        title="Cue", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.store, app.state.engine = store, engine
    static = Path(__file__).parent / "static"

    def _is_same_origin(request: Request, origin: str) -> bool:
        sfs = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        o_host = parsed.hostname.lower()
        o_port = parsed.port or (443 if parsed.scheme == "https" else 80)

        def _norm_netloc(raw_host: str, default_scheme: str) -> tuple[str, int]:
            u = urlsplit(f"{default_scheme}://{raw_host.strip()}")
            h = (u.hostname or "").lower()
            p = u.port or (443 if default_scheme == "https" else 80)
            return h, p

        req_host = (request.headers.get("host") or "").strip()
        if req_host:
            rh, rp = _norm_netloc(req_host, parsed.scheme)
            if (o_host, o_port) == (rh, rp):
                return True

        client_ip = (request.client.host if request.client else "") or ""
        if is_trusted_proxy_ip(client_ip):
            xfh = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
            xfp = (request.headers.get("x-forwarded-proto") or parsed.scheme).split(",")[0].strip().lower()
            if xfh:
                fh, fp = _norm_netloc(xfh, xfp if xfp in ("http", "https") else parsed.scheme)
                if o_host == fh and (o_port == fp or ":" not in xfh):
                    return True
        return False

    class _CollapseSlashesMiddleware:
        def __init__(self, asgi_app):
            self.app = asgi_app

        async def __call__(self, scope, receive, send):
            if scope.get("type") == "http":
                raw_path = scope.get("path", "")
                if "//" in raw_path:
                    scope = dict(scope)
                    scope["path"] = re.sub(r"/+", "/", raw_path)
                    if "raw_path" in scope and isinstance(scope["raw_path"], (bytes, bytearray)):
                        rp_bytes = bytes(scope["raw_path"])
                        q_idx = rp_bytes.find(b"?")
                        p_part = rp_bytes[:q_idx] if q_idx >= 0 else rp_bytes
                        q_part = rp_bytes[q_idx:] if q_idx >= 0 else b""
                        scope["raw_path"] = re.sub(rb"/+", b"/", p_part) + q_part
            await self.app(scope, receive, send)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        client_ip = (request.client.host if request.client else "") or ""
        viewer_ip = extract_viewer_ip(client_ip, request.headers.get("x-forwarded-for", ""))
        ctx_tok = VIEWER_IP_CTX.set(viewer_ip)
        try:
            if request.url.path.startswith("/api/"):
                origin = request.headers.get("origin")
                if origin and not _is_same_origin(request, origin):
                    return JSONResponse({"detail": "不允许跨站请求"}, status_code=403)
                if request.method in ("POST", "PUT", "PATCH"):
                    size = 0
                    chunks = []
                    try:
                        async for chunk in request.stream():
                            size += len(chunk)
                            if size > 12 * 1024 * 1024:
                                if (
                                    request.url.path == "/api/cue/shortcut"
                                    and (request.query_params.get("format") or "").strip().lower() == "text"
                                ):
                                    return Response(
                                        "发送内容过大，请在快捷指令中先提取屏幕文字后再试",
                                        media_type="text/plain; charset=utf-8",
                                    )
                                return JSONResponse({"detail": "请求过大"}, status_code=413)
                            chunks.append(chunk)
                    except ClientDisconnect:
                        return Response(status_code=499)
                    request._body = b"".join(chunks)
            response = await call_next(request)
        finally:
            VIEWER_IP_CTX.reset(ctx_tok)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        req_p = request.url.path
        if (req_p.startswith("/api/posters/") or req_p.startswith("/static/posters/")) and response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=604800"
        elif req_p.startswith("/static/") and req_p.endswith((".js", ".css", ".svg")) and response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=86400"
        else:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(DemoModeBlocked)
    async def demo_blocked_error(request, exc):
        return JSONResponse({"detail": str(exc), "demo_mode": True}, status_code=403)

    @app.exception_handler(ValueError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        # Framework defaults echo invalid input, potentially including supplied credentials.
        return JSONResponse({"detail": "参数格式不正确，请检查必填字段和输入类型"}, status_code=422)

    @app.get("/healthz")
    def health():
        return {"ok": True, "status": "ok", "app": "Cue", "version": __version__, "demo_mode": is_demo}

    @app.get("/api/overview")
    def overview():
        if is_demo:
            return {
                "counts": {},
                "connections": [],
                "subscriptions": 0,
                "events": [],
                "worker": {"enabled": False, "last_tick": 0, "message": ""},
                "demo_mode": True,
            }
        return {
            "counts": dict(Counter(t["status"] for t in store.tasks())),
            "connections": store.connections(),
            "subscriptions": len(store.subscriptions()),
            "events": store.events(),
            "worker": {"enabled": worker, "last_tick": engine.last_tick, "message": engine.worker_error},
        }

    @app.get("/api/connections")
    def connections():
        return [] if is_demo else store.connections()

    @app.post("/api/connections")
    def connection_save(body: Connection):
        _guard_demo()
        payload = body.model_dump(exclude_none=True)
        cfg = dict(payload.get("config", {}))
        if body.kind == "quark":
            if set(cfg) - {"cookie", "root", "account", "uid"}:
                raise ValueError("不支持的夸克配置字段")
            cfg["root"] = normalize_cloud_path(cfg.get("root"), default="/Cue影音")
        elif body.kind == "pansou":
            if set(cfg) - {"url", "token"}:
                raise ValueError("PanSou 只需填写服务地址和可选访问令牌")
        else:
            if set(cfg) - {"url", "token", "root", "strip_prefix", "username", "password"}:
                raise ValueError("不支持的连接配置字段")
        payload["config"] = cfg
        with engine.lock:
            return store.save_connection(payload)

    @app.delete("/api/connections/{cid}")
    def connection_delete(cid: str):
        _guard_demo()
        with engine.lock:
            store.delete_connection(cid)
        return {"ok": True}

    @app.post("/api/connections/{cid}/test")
    def connection_test(cid: str):
        _guard_demo()
        c = store.connection(cid, private=True)
        if not c or c.get("broken"):
            raise ValueError("连接不存在或凭据已损坏，请重新保存配置")
        adapter = None
        try:
            if c["kind"] == "quark":
                adapter = QuarkDirect(c["config"])
                info = adapter.user_info()
                return {"ok": True, "message": f"已连上夸克（{info['account']}）"}
            adapter = engine.source(c)
            adapter.search("__cinebridge_connection_test__")
            return {"ok": True, "message": "资源源可访问"}
        except Exception as exc:
            msg = str(exc) if is_safe_user_error(exc) else "连接测试失败，请检查网络与登录状态"
            raise ValueError(msg) from None
        finally:
            if adapter:
                if hasattr(adapter, "close"):
                    adapter.close()
                elif hasattr(adapter, "http"):
                    adapter.http.close()

    @app.get("/api/search")
    def search(q: str = "", watchlist_id: str = ""):
        if not 1 <= len(q.strip()) <= 100:
            raise ValueError("请输入 1 至 100 字的关键词")
        if is_demo:
            return engine.search(q.strip(), provider="magnet")
        drive = _active_drive()
        mode = store.get_setting("mode", "") or ("quark" if drive else "magnet")
        result = engine.search(q.strip(), provider="quark" if mode == "quark" else "magnet")
        if watchlist_id:
            _record_manual_watch_search(watchlist_id, result)
        return result

    def _record_manual_watch_search(wid: str, result: dict):
        """手动搜索回写想看条目：找到候选片源则清零计数，没找到则闭环为未找到资源。"""
        item = store.watchlist_item(wid)
        if not item or item["status"] not in ("waiting", "not_found"):
            return
        items_found = result.get("items") or []
        if not items_found and result.get("errors"):
            # 片源源本身报错，无法判断是真的没有资源
            return
        candidate = choose_candidate(item["title"], item["year"], items_found, allow_single_episode=False)
        updated = store.record_watch_search(wid, bool(candidate), immediate_miss=True)
        if updated and updated["status"] == "waiting":
            engine.trigger_search_async()

    @app.post("/api/import")
    def import_resource(body: Import):
        _guard_demo()
        raw_value = (body.magnet or "").strip()
        if not body.torrent and ("pan.quark.cn/s/" in raw_value or raw_value.startswith("quark://")):
            share_url = with_passcode(raw_value.removeprefix("quark://"))
            parse_share_url(share_url)
            parsed = parse_release(body.title)
            item = {
                "title": str(parsed.get("title") or body.title).strip(),
                "name": body.title.strip(),
                "year": body.year or parsed.get("year"),
                "resolution": int(parsed.get("resolution") or 0),
                "size": 0,
                "format": "quark",
                "provider": "quark",
                "share_url": share_url,
                "passcode": "",
            }
            return store.cache_resource(item, "import")
        if body.torrent:
            try:
                magnet = torrent_magnet(base64.b64decode(body.torrent, validate=True))
            except Exception:
                raise ValueError("种子文件无效或暂不支持") from None
        else:
            magnet, _ = normalize_magnet(body.magnet)
        item = dict(
            parse_release(body.title),
            raw_title=body.title.strip(),
            magnet=magnet,
            size=0,
            format="magnet",
        )
        if body.year:
            item["year"] = body.year
        return store.cache_resource(item, "import")

    @app.post("/api/resources/{rid}/resolve")
    def resolve_resource(rid: str):
        item = store.resource(rid)
        if item and item.get("provider") == "quark":
            return {
                "provider": "quark",
                "share_url": with_passcode(str(item.get("share_url") or ""), str(item.get("passcode") or "")),
                "magnet": "",
            }
        try:
            mag = engine.resolve(rid)
            return {"provider": "magnet", "magnet": mag, "info_hash": magnet_hash(mag)}
        except Exception as exc:
            if is_safe_user_error(exc):
                raise ValueError(str(exc)) from None
            raise ValueError("资源解析失败，请检查资源源和种子格式") from None

    @app.get("/api/tasks")
    def tasks():
        return [] if is_demo else store.tasks()

    @app.post("/api/tasks")
    def task_create(body: Task):
        _guard_demo()
        try:
            task = engine.enqueue_resource(body.resource_id, body.downloader_id, watchlist_id=body.watchlist_id)
            engine.wake()
            return task
        except Exception as exc:
            if is_safe_user_error(exc):
                raise ValueError(str(exc)) from None
            raise ValueError("无法创建任务，请检查资源和下载连接") from None

    @app.delete("/api/tasks/{tid}")
    def task_delete(tid: str):
        _guard_demo()
        with engine.lock:
            store.delete_task(tid)
        return {"ok": True}

    @app.post("/api/tasks/{tid}/{action}")
    def task_action(tid: str, action: Literal["cancel", "retry"], body: RetryOptions | None = None):
        _guard_demo()
        woke = False
        with engine.lock:
            task = store.task(tid)
            if not task:
                raise ValueError("任务不存在")
            if action == "retry" and task["status"] in ("failed", "cancelled"):
                store.update_task(tid, status="queued", progress=0, message="已安排重新提交")
                woke = True
            elif (
                action == "retry" and task["status"] == "needs_review" and body and body.confirm_not_submitted
            ):
                store.update_task(tid, status="queued", progress=0, message="用户已核对远端无此任务，安排重新提交")
                woke = True
            elif action == "cancel" and task["status"] == "queued":
                store.update_task(tid, status="cancelled", message="已取消本地待提交任务")
                store.release_watchlist_task(tid)
            else:
                raise ValueError("当前状态不允许此操作；已提交任务请在夸克网盘中处理")
            updated = store.task(tid)
        if woke:
            engine.wake()
        return updated

    @app.get("/api/library")
    def library():
        return [] if is_demo else [t for t in store.tasks() if t["status"] == "completed"]

    @app.get("/api/library/browse")
    def browse_library(connection_id: str, path: str = ""):
        _guard_demo()
        c = store.connection(connection_id, private=True)
        if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            raise ValueError("请先连接夸克网盘")
        root = posixpath.normpath(c["config"].get("root", "/"))
        requested = posixpath.normpath(path or root)
        if requested != root and not requested.startswith(root.rstrip("/") + "/"):
            raise ValueError("只能浏览已配置的片库目录")
        adapter = QuarkDirect(c["config"])
        try:
            items = adapter.ls(requested)
            items = sorted(items, key=lambda f: (not f["is_dir"], f["name"].casefold()))
            return {
                "path": requested,
                "root": root,
                "parent": posixpath.dirname(requested) if requested != root else "",
                "items": items,
            }
        except Exception:
            raise ValueError("片库暂时无法读取，请检查夸克连接") from None
        finally:
            adapter.close()

    @app.get("/api/subscriptions")
    def subscriptions():
        return [] if is_demo else store.subscriptions()

    @app.post("/api/subscriptions")
    def subscription_save(body: Subscription):
        _guard_demo()
        with engine.lock:
            if body.auto_download:
                c = store.connection(body.downloader_id)
                if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
                    raise ValueError("自动下载需要已启用的夸克连接")
            if body.id:
                old = store.subscription(body.id)
                if not old:
                    raise ValueError("订阅不存在")
                if old["user_id"] != body.user_id or set(old["statuses"]) != set(body.statuses):
                    raise ValueError("变更账号或片单范围请新建订阅，避免混用历史基线")
            return store.save_subscription(body.model_dump(exclude_none=True))

    @app.post("/api/subscriptions/{sid}/sync")
    def subscription_sync(sid: str):
        _guard_demo()
        engine.sync(sid)
        return store.subscription(sid)

    @app.get("/api/watchlist")
    def watchlist():
        if is_demo:
            return []
        out = []
        for row in store.watchlist():
            cover = row.pop("cover", "")
            row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
            out.append(row)
        return out

    @app.post("/api/watchlist/watch-all")
    def watchlist_watch_all():
        _guard_demo()
        with engine.lock:
            updated = store.watch_all_baseline()
        engine.trigger_search_async()
        return {"ok": True, "updated": updated}

    @app.post("/api/watchlist/{wid}/watch")
    def watchlist_watch_one(wid: str):
        _guard_demo()
        with engine.lock:
            row = store.watch_item(wid)
        cover = row.pop("cover", "")
        row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
        engine.trigger_search_async()
        return row

    poster_dir = store.directory / "posters"
    poster_guard = threading.Lock()
    poster_locks: dict[str, threading.Lock] = {}
    poster_failures: dict[str, float] = {}
    poster_sem = threading.BoundedSemaphore(4)
    poster_fail_ttl = 60.0

    def image_type(data):
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return "image/gif"
        return None

    def poster_response(path: Path) -> FileResponse | None:
        try:
            if not path.is_file() or path.stat().st_size <= 16:
                path.unlink(missing_ok=True)
                return None
            with open(path, "rb") as f:
                head = f.read(16)
            mtype = image_type(head)
            if not mtype:
                path.unlink(missing_ok=True)
                return None
            return FileResponse(path, media_type=mtype)
        except OSError:
            return None

    def _poster_lock(subject_id: str) -> threading.Lock:
        with poster_guard:
            lock = poster_locks.get(subject_id)
            if lock is None:
                if len(poster_locks) >= 512:
                    idle = [k for k, lk in poster_locks.items() if not lk.locked()]
                    for k in idle[:256]:
                        poster_locks.pop(k, None)
                lock = threading.Lock()
                poster_locks[subject_id] = lock
            return lock

    @app.get("/api/posters/{subject_id}")
    def poster(subject_id: str):
        if not re.fullmatch(r"[0-9]{1,20}", subject_id):
            return JSONResponse({"detail": "海报不存在"}, status_code=404)
        path = poster_dir / f"{subject_id}.jpg"
        cached_resp = poster_response(path)
        if cached_resp is not None:
            return cached_resp
        now = time.time()
        with poster_guard:
            fail_ts = poster_failures.get(subject_id, 0.0)
            if fail_ts and now - fail_ts < poster_fail_ttl:
                return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)

        with _poster_lock(subject_id):
            cached_resp = poster_response(path)
            if cached_resp is not None:
                return cached_resp
            now = time.time()
            with poster_guard:
                fail_ts = poster_failures.get(subject_id, 0.0)
                if fail_ts and now - fail_ts < poster_fail_ttl:
                    return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)
            cover = store.watchlist_cover(subject_id)
            if not cover:
                return JSONResponse({"detail": "海报不存在"}, status_code=404)
            if not poster_sem.acquire(timeout=2.0):
                return JSONResponse({"detail": "海报请求繁忙，请稍后重试"}, status_code=503)
            try:
                data = fetch_poster(cover)
                if not image_type(data):
                    raise ValueError("海报格式不正确")
            except Exception:
                with poster_guard:
                    if len(poster_failures) >= 512:
                        cutoff = time.time() - poster_fail_ttl
                        stale = [k for k, ts in poster_failures.items() if ts <= cutoff]
                        for k in stale or list(poster_failures.keys())[:128]:
                            poster_failures.pop(k, None)
                    poster_failures[subject_id] = time.time()
                return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)
            finally:
                poster_sem.release()
            poster_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp = tempfile.mkstemp(dir=poster_dir, suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                os.replace(tmp, path)
            except Exception:
                Path(tmp).unlink(missing_ok=True)
                raise
            with poster_guard:
                poster_failures.pop(subject_id, None)
            final_resp = poster_response(path)
            return final_resp or JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)

    def _active_drive(conns_list=None):
        all_conns = conns_list if conns_list is not None else store.connections()
        conns = [c for c in all_conns if c["kind"] in DRIVE_KINDS and c["enabled"]]
        return conns[0] if conns else None

    shortcut_file = Path(__file__).parent / "shortcuts" / "cue.shortcut"
    lan_ip_cache: dict[str, object] = {"ts": 0.0, "ip": ""}

    def _compute_lan_url(request: Request | None) -> str:
        if is_demo:
            return ""
        now = time.time()
        if now - float(lan_ip_cache["ts"]) > 30.0:
            lan_ip_cache["ip"] = detect_lan_ip()
            lan_ip_cache["ts"] = now
        lan_ip = str(lan_ip_cache["ip"] or "")
        if not lan_ip:
            return ""
        port = 8766
        if request is not None:
            raw_host = (request.headers.get("host") or "").strip()
            if raw_host:
                parsed_h = urlsplit(f"http://{raw_host}")
                if parsed_h.port:
                    port = parsed_h.port
                elif (parsed_h.hostname or "").lower() not in ("testserver", ""):
                    srv = request.scope.get("server")
                    port = int(srv[1]) if (srv and srv[1]) else 80
        return f"http://{lan_ip}:{port}"

    @app.get("/api/cue/state")
    def cue_state(request: Request = None):
        has_shortcut = shortcut_file.is_file()
        if is_demo:
            has_source = bool(engine.default_gateway)
            return {
                "version": __version__,
                "demo_mode": True,
                "shortcut_available": has_shortcut,
                "lan_url": "",
                "mode": "magnet",
                "setup_done": True,
                "has_quark": False,
                "has_source": has_source,
                "drive": None,
                "sources": [],
                "connections": [],
                "douban": None,
                "watchlist": [],
                "tasks": [],
                "worker": {"enabled": False, "last_tick": 0, "message": ""},
            }
        conns = store.connections()
        sources = [c for c in conns if c["kind"] not in DRIVE_KINDS and c["enabled"]]
        drive = _active_drive(conns)
        subs = store.subscriptions()
        mode = store.get_setting("mode", "")
        if not mode:
            mode = "quark" if drive else ""
        setup_done = store.get_setting("setup_done", "") == "1" or bool(drive) or mode == "magnet"
        wl = []
        for row in store.watchlist():
            cover = row.pop("cover", "")
            row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
            wl.append(row)
        has_source = bool(sources) or bool(engine.default_gateway)
        return {
            "version": __version__,
            "demo_mode": False,
            "shortcut_available": has_shortcut,
            "lan_url": _compute_lan_url(request),
            "mode": mode or ("quark" if drive else "magnet"),
            "setup_done": setup_done,
            "has_quark": bool(drive),
            "has_source": has_source,
            "drive": drive,
            "sources": sources,
            "connections": conns,
            "douban": subs[0] if subs else None,
            "watchlist": wl,
            "tasks": store.tasks(),
            "worker": {"enabled": worker, "last_tick": engine.last_tick, "message": engine.worker_error},
        }

    @app.post("/api/cue/mode")
    def cue_set_mode(body: CueModeBody, request: Request):
        _guard_demo()
        reset_targets = False
        with engine.lock:
            store.set_setting("mode", body.mode)
            if body.setup_done:
                store.set_setting("setup_done", "1")
            drive = _active_drive()
            for old_sub in store.subscriptions():
                sub = dict(old_sub)
                if body.mode == "quark" and drive:
                    sub["auto_download"] = True
                    sub["downloader_id"] = drive["id"]
                    reset_targets = True
                elif body.mode == "magnet":
                    sub["auto_download"] = False
                store.save_subscription(sub)
        if reset_targets:
            engine.reset_ready_targets()
            engine.trigger_search_async()
        return cue_state(request)

    @app.post("/api/cue/douban")
    def cue_save_douban(body: CueDoubanBody):
        _guard_demo()
        uid = extract_douban_user_id(body.input)
        with engine.lock:
            drive = _active_drive()
            mode = store.get_setting("mode", "") or ("quark" if drive else "magnet")
            auto_dl = bool(drive) and mode == "quark"
            subs = store.subscriptions()
            if subs and subs[0]["user_id"] == uid:
                sub = store.save_subscription(
                    {
                        **subs[0],
                        "enabled": body.enabled,
                        "auto_download": auto_dl,
                        "downloader_id": drive["id"] if auto_dl else "",
                    }
                )
            else:
                for old in subs:
                    store.delete_subscription(old["id"])
                sub = store.save_subscription(
                    {
                        "name": "我的豆瓣想看",
                        "user_id": uid,
                        "statuses": ["wish"],
                        "auto_download": auto_dl,
                        "import_history": False,
                        "downloader_id": drive["id"] if auto_dl else "",
                        "enabled": body.enabled,
                    }
                )
        sync_error = ""
        if body.enabled:
            try:
                if getattr(engine.sync, "__func__", None) is Engine.sync:
                    engine.sync_with_fast_preview(sub["id"])
                else:
                    engine.sync(sub["id"])
            except Exception as exc:
                sync_error = str(exc)
        return {"subscription": store.subscription(sub["id"]), "sync_error": sync_error}

    @app.delete("/api/cue/douban")
    def cue_delete_douban():
        _guard_demo()
        with engine.lock:
            for old in store.subscriptions():
                store.delete_subscription(old["id"])
        return {"ok": True}

    @app.delete("/api/cue/quark")
    def cue_unbind_quark(request: Request):
        _guard_demo()
        with engine.lock:
            store.unbind_quark()
            if not _active_drive():
                store.set_setting("mode", "magnet")
        return cue_state(request)

    @app.post("/api/quark/qr/start")
    def api_quark_qr_start():
        _guard_demo()
        return qr_start()

    @app.post("/api/quark/qr/poll")
    def api_quark_qr_poll(body: QrPollBody):
        _guard_demo()
        res = qr_poll(body.token)
        if res.get("state") != "confirmed":
            return res
        root = normalize_cloud_path(body.root, default="/Cue影音")
        with engine.lock:
            existing = [c for c in store.connections() if c["kind"] == "quark"]
            cid = existing[0]["id"] if existing else "quark-direct"
            conn = store.save_connection(
                {
                    "id": cid,
                    "name": f"夸克 · {res['account']}",
                    "kind": "quark",
                    "config": {
                        "cookie": res["cookie"],
                        "account": res["account"],
                        "uid": res["user_id"],
                        "root": root,
                    },
                    "enabled": True,
                }
            )
            store.set_setting("mode", "quark")
            store.set_setting("setup_done", "1")
            subs = store.subscriptions()
            has_sub = bool(subs)
            for old_sub in subs:
                sub = dict(old_sub)
                sub["auto_download"] = True
                sub["downloader_id"] = cid
                store.save_subscription(sub)
        if has_sub:
            engine.reset_ready_targets()
            engine.trigger_search_async()
        return {"state": "confirmed", "account": res["account"], "connection": conn}

    @app.post("/api/quark/cookie")
    def api_quark_cookie(body: QuarkCookieBody):
        _guard_demo()
        cookie = re.sub(r"(?i)^cookie\s*:\s*", "", (body.cookie or "").strip())
        cookie = re.sub(r"\s+", " ", cookie).strip()
        if not cookie or "=" not in cookie:
            raise ValueError("请粘贴完整的夸克 Cookie（形如 __pus=...; __puus=...）")
        root = normalize_cloud_path(body.root, default="/Cue影音")
        adapter = QuarkDirect({"cookie": cookie, "root": root})
        try:
            info = adapter.user_info()
        except Exception as exc:
            if is_safe_user_error(exc):
                raise ValueError(str(exc)) from None
            raise ValueError("夸克 Cookie 校验失败，请确认复制的是完整的 Cookie") from None
        finally:
            adapter.close()
        with engine.lock:
            existing = [c for c in store.connections() if c["kind"] == "quark"]
            cid = existing[0]["id"] if existing else "quark-direct"
            conn = store.save_connection(
                {
                    "id": cid,
                    "name": f"夸克 · {info['account']}",
                    "kind": "quark",
                    "config": {
                        "cookie": cookie,
                        "account": info["account"],
                        "uid": info.get("uid", ""),
                        "root": root,
                    },
                    "enabled": True,
                }
            )
            store.set_setting("mode", "quark")
            store.set_setting("setup_done", "1")
            subs = store.subscriptions()
            has_sub = bool(subs)
            for old_sub in subs:
                sub = dict(old_sub)
                sub["auto_download"] = True
                sub["downloader_id"] = cid
                store.save_subscription(sub)
        if has_sub:
            engine.reset_ready_targets()
            engine.trigger_search_async()
        return {"state": "confirmed", "account": info["account"], "connection": conn}

    @app.get("/api/quark/folders")
    def api_quark_folders(path: str = "/"):
        _guard_demo()
        drive = _active_drive()
        if not drive:
            raise ValueError("尚未绑定夸克网盘")
        full = store.connection(drive["id"], private=True)
        if not full or full.get("broken"):
            raise ValueError("夸克连接无效，请重新扫码绑定")
        norm_path = normalize_cloud_path(path, default="/")
        adapter = QuarkDirect(full["config"])
        try:
            raw_items = adapter.ls_dirs(norm_path)
            items = [x for x in raw_items if x.get("is_dir")]
            items.sort(key=lambda x: x["name"].casefold())
            return {"path": norm_path, "current_root": full["config"].get("root", "/Cue影音"), "folders": items}
        finally:
            adapter.close()

    @app.post("/api/quark/folder")
    def api_quark_set_folder(body: DriveFolderBody):
        _guard_demo()
        drive = _active_drive()
        if not drive:
            raise ValueError("尚未绑定夸克网盘")
        root = normalize_cloud_path(body.root, default="/Cue影音")
        full = store.connection(drive["id"], private=True)
        if not full or full.get("broken"):
            raise ValueError("夸克连接无效，请重新扫码绑定")
        if body.create:
            adapter = QuarkDirect(full["config"])
            try:
                adapter.prepare(root)
            finally:
                adapter.close()
        with engine.lock:
            latest = store.connection(drive["id"], private=True)
            if not latest or latest.get("broken"):
                raise ValueError("夸克连接已解绑或变更，请重新保存")
            cfg = dict(latest["config"], root=root)
            return store.save_connection(
                {"id": latest["id"], "name": latest["name"], "kind": latest["kind"], "config": cfg, "enabled": True}
            )

    @app.post("/api/cue/shortcut")
    async def api_cue_shortcut(request: Request, format: str = "json"):
        as_text = (format or "").strip().lower() == "text"
        ctype = (request.headers.get("content-type") or "").lower()
        raw_bytes = await request.body()

        def _err_out(msg: str):
            if as_text:
                return Response(msg, media_type="text/plain; charset=utf-8")
            return {"ok": False, "action": "error", "message": msg, "detail": msg}

        if "multipart/form-data" not in ctype and _looks_like_binary_media(raw_bytes, ctype):
            return _err_out("检测到原始截图文件，请在快捷指令中添加“从图像中提取文本”后再发送到 Cue")

        q_val, t_val, auto_enq = "", "", True
        saw_binary_part = False
        try:
            if "application/json" in ctype or raw_bytes.lstrip().startswith(b"{"):
                import json as _json

                payload = _json.loads(raw_bytes.decode("utf-8", errors="replace") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("invalid json payload")
                body = ShortcutBody(**payload)
                q_val, t_val, auto_enq = body.query, body.text, body.auto_enqueue
            elif "multipart/form-data" in ctype:
                from email.parser import BytesParser
                from email.policy import default as _email_default

                mime_raw = f"Content-Type: {request.headers.get('content-type')}\r\n\r\n".encode("latin-1", "ignore") + raw_bytes
                msg_obj = BytesParser(policy=_email_default).parsebytes(mime_raw)
                fields: dict[str, str] = {}
                if msg_obj.is_multipart():
                    for part in msg_obj.iter_parts():
                        if part.get_content_disposition() == "form-data":
                            pname = part.get_param("name", header="content-disposition")
                            pbytes = part.get_payload(decode=True) or b""
                            pct = part.get_content_type() or ""
                            if _looks_like_binary_media(pbytes, pct):
                                saw_binary_part = True
                                continue
                            if pname:
                                fields[str(pname)] = pbytes.decode("utf-8", errors="replace")
                q_val = (fields.get("query") or "")[:300]
                t_val = (fields.get("text") or "")[:20000]
                if "auto_enqueue" in fields:
                    auto_enq = fields["auto_enqueue"].strip().lower() not in ("0", "false", "no")
            else:
                from urllib.parse import parse_qs as _pqs

                parsed_form = _pqs(raw_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
                q_val = (parsed_form.get("query") or [""])[0][:300]
                t_val = (parsed_form.get("text") or [""])[0][:20000]
                if "auto_enqueue" in parsed_form:
                    auto_enq = (parsed_form["auto_enqueue"][0] or "").strip().lower() not in ("0", "false", "no")
                if not q_val and not t_val and raw_bytes:
                    t_val = raw_bytes.decode("utf-8", errors="replace")[:20000]
        except Exception:
            return _err_out("请求格式无法识别，请更新快捷指令后重试")

        if not q_val and not t_val and saw_binary_part:
            return _err_out("检测到原始截图文件，请在快捷指令中添加“从图像中提取文本”后再发送到 Cue")

        cands = extract_shortcut_candidates(q_val, t_val)
        if is_demo:
            cands = cands[:2]
        if not cands:
            return _err_out("未在当前画面识别到电影或剧集名称，请切到有片名的画面重试")

        def _execute_shortcut():
            chosen = None
            matched_query = ""
            last_err = ""
            drive = None if is_demo else _active_drive()
            saved_mode = "" if is_demo else store.get_setting("mode", "")
            mode = "magnet" if is_demo else (saved_mode or ("quark" if drive else "magnet"))
            provider = "quark" if mode == "quark" else "magnet"
            for cand in cands:
                res = engine.search(cand, provider=provider)
                items = res.get("items") or []
                if not items:
                    if res.get("errors"):
                        last_err = res["errors"][0].get("message") or ""
                    continue
                strict = choose_candidate(cand, None, items)
                if strict:
                    chosen = strict
                    matched_query = cand
                    break
            if not chosen:
                return _err_out(last_err or f"暂未找到《{cands[0]}》的高清片源")

            clean_title = clean_folder_title(chosen.get("title") or matched_query)
            res_num = int(chosen.get("resolution") or 0)
            res_label = "4K UHD" if res_num >= 2160 else (f"{res_num}P" if res_num >= 720 else "高清")

            if chosen.get("provider") == "quark":
                share_url = with_passcode(str(chosen.get("share_url") or ""), str(chosen.get("passcode") or ""))
                if not is_demo and auto_enq and drive:
                    try:
                        task = engine.enqueue_resource(chosen["id"], drive["id"])
                        engine.wake()
                    except Exception as exc:
                        return _err_out(str(exc) if is_safe_user_error(exc) else "提交夸克转存任务失败")
                    msg = f"已自动入库夸克：《{clean_title}》（{res_label}）"
                    if as_text:
                        return Response(msg, media_type="text/plain; charset=utf-8")
                    return {
                        "ok": True,
                        # Keep legacy shortcut action/magnet fields so the signed shortcut keeps working.
                        "action": "queued_115",
                        "provider": "quark",
                        "query": matched_query,
                        "title": clean_title,
                        "resource_name": chosen.get("name") or clean_title,
                        "resolution": res_num,
                        "magnet": share_url,
                        "share_url": share_url,
                        "task_id": task["id"],
                        "message": msg,
                    }
                msg = f"已找到《{clean_title}》（{res_label}）夸克分享链接"
                if as_text:
                    return Response(f"{msg}\n{share_url}", media_type="text/plain; charset=utf-8")
                return {
                    "ok": True,
                    "action": "magnet",
                    "provider": "quark",
                    "query": matched_query,
                    "title": clean_title,
                    "resource_name": chosen.get("name") or clean_title,
                    "resolution": res_num,
                    "magnet": share_url,
                    "share_url": share_url,
                    "message": msg,
                }

            try:
                mag = chosen.get("magnet") or engine.resolve(chosen["id"])
            except Exception as exc:
                return _err_out(str(exc) if is_safe_user_error(exc) else "提取高清磁力链失败")
            msg = f"已找到《{clean_title}》（{res_label}）高清磁力链"
            if as_text:
                return Response(f"{msg}\n{mag}", media_type="text/plain; charset=utf-8")
            return {
                "ok": True,
                "action": "magnet",
                "query": matched_query,
                "title": clean_title,
                "resource_name": chosen.get("name") or clean_title,
                "resolution": res_num,
                "magnet": mag,
                "message": msg,
            }

        return await run_in_threadpool(_execute_shortcut)

    @app.get("/api/cue/shortcut.shortcut")
    def api_cue_shortcut_download():
        if not shortcut_file.is_file():
            return JSONResponse({"detail": "快捷指令文件不存在"}, status_code=404)
        return FileResponse(
            shortcut_file,
            media_type="application/octet-stream",
            filename="Cue.shortcut",
        )

    @app.get("/api/diagnostics")
    def diagnostics():
        if is_demo:
            return {
                "app": "Cue",
                "version": __version__,
                "demo_mode": True,
                "mode": "magnet",
                "connections": [],
                "subscriptions": 0,
                "tasks_summary": {},
                "worker_error": "",
                "recent_events": [],
            }
        conns = store.connections()
        return {
            "app": "Cue",
            "version": __version__,
            "mode": store.get_setting("mode", ""),
            "connections": [
                {
                    "kind": c["kind"],
                    "name": "夸克网盘" if c["kind"] == "quark" else c["name"],
                    "enabled": bool(c["enabled"]),
                    "root": c["config"].get("root", ""),
                }
                for c in conns
            ],
            "subscriptions": len(store.subscriptions()),
            "tasks_summary": dict(Counter(t["status"] for t in store.tasks())),
            "worker_error": engine.worker_error,
            "recent_events": [e["message"] for e in store.events()[:12]],
        }

    @app.get("/")
    def index():
        return FileResponse(static / "index.html")

    app.mount("/static", StaticFiles(directory=static), name="static")
    app.add_middleware(_CollapseSlashesMiddleware)
    return app
