"""Quark Cloud Drive adapter: QR login, folder browsing, share save, and task polling.

Quark's web API is undocumented and may change. This adapter only implements the
subset Cue needs: login, list/create folders, transfer a Quark share into the
user's drive, poll the transfer task, and verify media files.
"""

from __future__ import annotations

import json
import logging
import posixpath
import random
import re
import ssl
import threading
import time
import uuid
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

import httpx

from .connectors import _classify_resolved_ip, _discover_system_http_proxy
from .core import normalize_cloud_path


class QuarkAuthError(ValueError):
    """Raised when the saved Quark cookie is missing, expired, or redirected to login."""


class QuarkCapacityError(ValueError):
    """Raised when Quark rejects a request because cloud storage capacity is exhausted."""


BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
    "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)
BASE_PC = "https://drive-pc.quark.cn"
BASE_H = "https://drive-h.quark.cn"
BASE_DRIVE = "https://drive.quark.cn"
QR_CLIENT_ID = "532"
QR_BIZ = "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0"
MEDIA_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".iso", ".wmv", ".flv", ".webm", ".rmvb"
}
# 转存结果除了视频文件，也接受 zip 压缩包（夸克分享常把整季打包成 zip）
ARCHIVE_EXTS = {".zip"}
ACCEPTED_EXTS = MEDIA_EXTS | ARCHIVE_EXTS
# 旧版本目录名带 " [8位hash]" 后缀，用于复用已有目录避免重复创建
_LEGACY_FOLDER_RE = re.compile(r"^(?P<base>.+?) \[[0-9a-f]{8}\]$")
_AUTH_CODES = {401, 31001, 11001, 10001}
logger = logging.getLogger("uvicorn.error")
_last_qr_wait_log = 0.0
# Quark binds the QR scan to the _UP_* session cookies returned by
# getTokenForQrcodeLogin. Polling without them returns 50004002 after the
# phone confirms. Keep cookies + request_id per token until login finishes.
_QR_SESSIONS: dict[str, dict] = {}
_QR_SESSIONS_LOCK = threading.Lock()
_QR_SESSION_TTL = 300.0
_MAX_QR_SESSIONS = 8
# The connector-wide TLS context pins ECDH to X25519 to avoid a Cloudflare/OpenSSL
# 3.5 ClientHello issue. pan.quark.cn rejects that handshake with
# TLSV1_ALERT_INTERNAL_ERROR, so Quark's client must use a default context.
_QUARK_TLS_CTX = ssl.create_default_context()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _dt_value() -> str:
    return str(int(random.uniform(1, 5) * 60 * 1000))


def _http_client(cookie: str = "", host_hint: str = "uop.quark.cn") -> httpx.Client:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://pan.quark.cn",
        "Referer": "https://pan.quark.cn/",
    }
    if cookie:
        headers["Cookie"] = cookie
    proxy_url = ""
    if _classify_resolved_ip(host_hint) == "fake_ip":
        proxy_url = _discover_system_http_proxy(allow_port_probe=True)
    return httpx.Client(
        verify=_QUARK_TLS_CTX,
        timeout=httpx.Timeout(30.0, connect=8.0),
        follow_redirects=True,
        trust_env=False,
        proxy=proxy_url or None,
        headers=headers,
    )


def _json_or_error(resp: httpx.Response, action: str) -> dict:
    ctype = (resp.headers.get("content-type") or "").lower()
    if resp.status_code in (401, 403) or "text/html" in ctype:
        raise QuarkAuthError("夸克登录已失效，请重新扫码绑定")
    try:
        obj = resp.json()
    except (ValueError, json.JSONDecodeError):
        raise QuarkAuthError(f"{action}失败：夸克登录可能已失效，请重新扫码绑定") from None
    if not isinstance(obj, dict):
        raise ValueError(f"{action}返回格式异常")
    return obj


def _api_error(obj: dict) -> str:
    for key in ("message", "msg", "error", "error_info", "agent_msg"):
        value = obj.get(key)
        if value:
            return str(value)
    return ""


def _is_success(obj: dict) -> bool:
    if obj.get("success") is True:
        return True
    if obj.get("success") is False:
        return False
    code = obj.get("code")
    if str(code or "").upper() == "OK":
        return True
    status = obj.get("status")
    return code in (0, "0", None) and status in (200, "200", None)


def _is_auth_error(obj: dict) -> bool:
    code = obj.get("code")
    status = obj.get("status")
    try:
        if int(code) in _AUTH_CODES or int(status) in (401, 403):
            return True
    except (TypeError, ValueError):
        pass
    text = f"{_api_error(obj)} {obj.get('error_info') or ''}".lower()
    return any(word in text for word in ("登录", "未登录", "登录态", "token invalid", "invalid token", "过期"))


def _cookie_header(client: httpx.Client) -> str:
    latest: dict[str, str] = {}
    for cookie in client.cookies.jar:
        domain = (cookie.domain or "").lstrip(".").lower()
        if domain == "quark.cn" or domain.endswith(".quark.cn"):
            latest[cookie.name] = cookie.value
    return "; ".join(f"{key}={value}" for key, value in latest.items())


def _cookie_map(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in str(header or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def _cookie_header_from_map(cookies: dict[str, str]) -> str:
    return "; ".join(f"{key}={value}" for key, value in cookies.items())


def _merge_client_cookies(cookies: dict[str, str], client: httpx.Client) -> None:
    for cookie in client.cookies.jar:
        domain = (cookie.domain or "").lstrip(".").lower()
        if domain == "quark.cn" or domain.endswith(".quark.cn"):
            cookies[cookie.name] = cookie.value


def _build_login_url(token: str) -> str:
    query = urlencode(
        {
            "token": token,
            "client_id": QR_CLIENT_ID,
            "ssb": "weblogin",
            "uc_param_str": "",
            "uc_biz_str": QR_BIZ,
        }
    )
    return f"https://su.quark.cn/4_eMHBJ?{query}"


def _store_qr_session(token: str, request_id: str, cookies: dict[str, str]) -> None:
    now = time.time()
    with _QR_SESSIONS_LOCK:
        for key, session in list(_QR_SESSIONS.items()):
            if now - float(session.get("created", 0)) > _QR_SESSION_TTL:
                _QR_SESSIONS.pop(key, None)
        while len(_QR_SESSIONS) >= _MAX_QR_SESSIONS:
            oldest = min(
                _QR_SESSIONS,
                key=lambda key: float(_QR_SESSIONS[key].get("created", 0)),
            )
            _QR_SESSIONS.pop(oldest, None)
        _QR_SESSIONS[token] = {
            "cookies": dict(cookies),
            "request_id": request_id,
            "service_ticket": "",
            "created": now,
            "scanned_logged": False,
        }


def _get_qr_session(token: str) -> dict | None:
    now = time.time()
    with _QR_SESSIONS_LOCK:
        session = _QR_SESSIONS.get(token)
        if not session:
            return None
        if now - float(session.get("created", 0)) > _QR_SESSION_TTL:
            _QR_SESSIONS.pop(token, None)
            return None
        return {
            "cookies": dict(session.get("cookies") or {}),
            "request_id": str(session.get("request_id") or ""),
            "service_ticket": str(session.get("service_ticket") or ""),
            "created": float(session.get("created", 0)),
            "scanned_logged": bool(session.get("scanned_logged", False)),
        }


def _update_qr_session(token: str, cookies: dict[str, str], **flags: object) -> None:
    with _QR_SESSIONS_LOCK:
        session = _QR_SESSIONS.get(token)
        if not session:
            return
        session.setdefault("cookies", {}).update(cookies)
        session.update(flags)


def _drop_qr_session(token: str) -> None:
    with _QR_SESSIONS_LOCK:
        _QR_SESSIONS.pop(token, None)


def qr_start() -> dict:
    request_id = str(uuid.uuid4())
    url = (
        "https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin"
        f"?client_id={QR_CLIENT_ID}&v=1.2&request_id={quote(request_id)}"
    )
    cookies: dict[str, str] = {}
    try:
        with _http_client(host_hint="uop.quark.cn") as http:
            resp = http.get(url)
            resp.raise_for_status()
            obj = _json_or_error(resp, "获取夸克登录二维码")
            _merge_client_cookies(cookies, http)
    except httpx.HTTPError:
        raise ValueError("无法连接夸克登录服务，请检查网络后重试") from None
    members = (obj.get("data") or {}).get("members") or {}
    token = str(members.get("token") or (obj.get("data") or {}).get("token") or "")
    if not token:
        raise ValueError("无法获取夸克登录二维码，请稍后重试")
    _store_qr_session(token, request_id, cookies)
    logger.warning(
        "Quark QR session started; cookie keys=%s",
        sorted(cookies.keys()),
    )
    login_url = _build_login_url(token)
    return {
        "token": token,
        "login_url": login_url,
        "expires_at": int(time.time()) + int(_QR_SESSION_TTL),
        "expires_in": int(_QR_SESSION_TTL),
    }


def _parse_account_info(obj: dict, context: str = "读取夸克账号状态") -> dict:
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    code = str(obj.get("code") or "").upper()
    success = bool(obj.get("success")) or code in ("OK", "0", "")
    nickname = str(data.get("nickname") or data.get("username") or "").strip()
    if not success or not nickname:
        logger.warning(
            "Quark account info rejected (%s): success=%s code=%s nickname_present=%s message=%s",
            context,
            success,
            code,
            bool(nickname),
            _api_error(obj),
        )
        raise QuarkAuthError("夸克登录已失效，请重新扫码绑定或粘贴新的 Cookie")
    return {
        "account": nickname,
        "uid": str(data.get("user_id") or data.get("uid") or ""),
    }


def _complete_cookie(
    service_ticket: str, initial_cookies: dict[str, str] | None = None
) -> tuple[str, str, str]:
    cookies: dict[str, str] = dict(initial_cookies or {})
    logger.warning(
        "Quark login exchange starting; cookie keys=%s dns_pan=%s dns_drive=%s",
        sorted(cookies.keys()),
        _classify_resolved_ip("pan.quark.cn"),
        _classify_resolved_ip("drive-pc.quark.cn"),
    )
    try:
        def fetch(step: str, url: str, params: dict | None = None) -> httpx.Response:
            try:
                with _http_client(host_hint="pan.quark.cn") as http:
                    if cookies:
                        http.headers["Cookie"] = _cookie_header_from_map(cookies)
                    response = http.get(url, params=params)
                    _merge_client_cookies(cookies, http)
                    return response
            except httpx.HTTPError as exc:
                host = ""
                try:
                    host = exc.request.url.host
                except Exception:
                    pass
                logger.warning(
                    "Quark login exchange HTTP failure: step=%s type=%s host=%s",
                    step,
                    type(exc).__name__,
                    host,
                )
                raise

        account_info = None
        ticket_response = fetch(
            "account_info_st",
            "https://pan.quark.cn/account/info",
            {"st": service_ticket, "lw": "scan"},
        )
        try:
            account_info = _parse_account_info(
                _json_or_error(ticket_response, "换取夸克登录态"),
                "换取夸克登录态",
            )
        except (QuarkAuthError, ValueError) as exc:
            logger.warning("Quark login exchange account parse failed: %s", exc)

        fetch(
            "file_sort",
            f"{BASE_PC}/1/clouddrive/file/sort",
            {
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "pdir_fid": "0",
                "_page": "1",
                "_size": "1",
                "_fetch_total": "1",
                "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc",
            },
        )
        if not cookies:
            raise QuarkAuthError("夸克登录确认未返回 Cookie，请重试")
        cookie = _cookie_header_from_map(cookies)
        if "__puus" not in cookies:
            logger.warning(
                "Quark QR login completed but __puus is missing; cookie keys=%s",
                sorted(cookies.keys()),
            )
        if account_info is None:
            try:
                with _http_client(cookie, host_hint="pan.quark.cn") as verify_http:
                    account_info = _account_info_with_client(verify_http)
            except QuarkAuthError:
                logger.warning(
                    "Quark QR cookie verification failed; cookie keys=%s",
                    sorted(cookies.keys()),
                )
                raise
            except httpx.HTTPError as exc:
                host = ""
                try:
                    host = exc.request.url.host
                except Exception:
                    pass
                logger.warning(
                    "Quark login exchange HTTP failure: step=verify_account_info type=%s host=%s",
                    type(exc).__name__,
                    host,
                )
                raise
        logger.warning("Quark login exchange succeeded; cookie keys=%s", sorted(cookies.keys()))
        return cookie, account_info["account"], account_info["uid"]
    except QuarkAuthError:
        raise
    except httpx.HTTPError:
        raise ValueError("夸克登录确认超时，请刷新二维码重试") from None


def _account_info_with_client(http: httpx.Client) -> dict:
    resp = http.get("https://pan.quark.cn/account/info", params={"fr": "pc", "platform": "pc"})
    obj = _json_or_error(resp, "读取夸克账号状态")
    return _parse_account_info(obj, "读取夸克账号状态")


def qr_poll(token: str) -> dict:
    global _last_qr_wait_log
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", token or ""):
        raise ValueError("无效的二维码标识")
    session = _get_qr_session(token)
    if session is None:
        return {"state": "expired", "message": "二维码会话已过期，请点击刷新"}
    cookies = session["cookies"]
    request_id = session["request_id"]
    service_ticket = session["service_ticket"]
    if not service_ticket:
        url = (
            "https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken"
            f"?client_id={QR_CLIENT_ID}&v=1.2&token={quote(token)}&request_id={quote(request_id)}"
        )
        try:
            with _http_client(_cookie_header_from_map(cookies), host_hint="uop.quark.cn") as http:
                resp = http.get(url)
                resp.raise_for_status()
                obj = _json_or_error(resp, "轮询夸克登录状态")
                _merge_client_cookies(cookies, http)
        except httpx.HTTPError:
            _update_qr_session(token, cookies)
            return {"state": "waiting", "message": "等待手机扫码确认"}
        _update_qr_session(token, cookies)
        members = (obj.get("data") or {}).get("members") or {}
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        service_ticket = str(
            members.get("service_ticket")
            or data.get("service_ticket")
            or obj.get("service_ticket")
            or ""
        )
        if not service_ticket:
            try:
                status = int(obj.get("status") or obj.get("code") or 0)
            except (TypeError, ValueError):
                status = 0
            if status == 50004001:
                now = time.time()
                if now - _last_qr_wait_log > 30:
                    _last_qr_wait_log = now
                    logger.warning(
                        "Quark QR poll still waiting for phone confirmation (status=50004001)"
                    )
                return {"state": "waiting", "message": "等待手机扫码确认"}
            if status == 50004003:
                if not session["scanned_logged"]:
                    _update_qr_session(token, cookies, scanned_logged=True)
                    logger.warning(
                        "Quark QR scanned; waiting for phone confirmation (status=50004003)"
                    )
                return {"state": "waiting", "message": "已扫码，请在手机上点击确认登录"}
            if status == 50004002:
                _drop_qr_session(token)
                logger.warning(
                    "Quark QR login failed/expired: status=%s message=%s", status, _api_error(obj)
                )
                return {"state": "expired", "message": "二维码已过期，请点击刷新"}
            if status == 50004004:
                _drop_qr_session(token)
                logger.warning(
                    "Quark QR login canceled on phone: status=%s message=%s", status, _api_error(obj)
                )
                return {"state": "expired", "message": "手机端已取消登录，请刷新二维码"}
            if status == 50001:
                _drop_qr_session(token)
                logger.warning(
                    "Quark QR login failed/expired: status=%s message=%s", status, _api_error(obj)
                )
                return {"state": "expired", "message": "二维码已失效，请刷新二维码"}
            message = _api_error(obj)
            if "过期" in message or "expire" in message.lower() or "not found" in message.lower():
                _drop_qr_session(token)
                return {"state": "expired", "message": "二维码已过期，请刷新重试"}
            _drop_qr_session(token)
            logger.warning("Quark QR poll failed: status=%s message=%s", status, message)
            return {"state": "expired", "message": f"扫码失败：{message or status}"}
        _update_qr_session(token, cookies, service_ticket=service_ticket)
    try:
        cookie, account, uid = _complete_cookie(service_ticket, cookies)
    except QuarkAuthError as exc:
        _drop_qr_session(token)
        return {"state": "expired", "message": str(exc)}
    except ValueError as exc:
        _update_qr_session(token, cookies, service_ticket=service_ticket)
        logger.warning("Quark QR ticket exchange failed temporarily: %s", exc)
        return {"state": "waiting", "message": "登录已确认，正在完成网盘绑定，请稍候"}
    _drop_qr_session(token)
    return {
        "state": "confirmed",
        "cookie": cookie,
        "account": account,
        "user_id": uid,
    }


def parse_share_url(share_url: str) -> tuple[str, str, str]:
    """Return (pwd_id, passcode, pdir_fid) for a Quark share link."""
    value = str(share_url or "").strip()
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if host != "quark.cn" and not host.endswith(".quark.cn"):
        raise ValueError("不是有效的夸克分享链接")
    match = re.search(r"/s/([A-Za-z0-9]+)", parsed.path)
    if not match:
        raise ValueError("夸克分享链接缺少分享标识")
    pwd_id = match.group(1)
    passcode = (parse_qs(parsed.query).get("pwd") or [""])[0]
    pdir_fid = "0"
    if "#/list/share/" in value:
        tail = value.split("#/list/share/", 1)[1].strip("/")
        if tail:
            last = tail.split("/")[-1]
            candidate = last.split("-", 1)[0]
            if candidate and candidate not in {"share", pwd_id}:
                pdir_fid = candidate
    return pwd_id, passcode, pdir_fid


def with_passcode(share_url: str, passcode: str = "") -> str:
    value = str(share_url or "").strip()
    parsed = urlsplit(value)
    query = parse_qs(parsed.query)
    password = (passcode or (query.get("pwd") or [""])[0]).strip()
    query.pop("pwd", None)
    pairs: list[tuple[str, str]] = []
    for key, values in query.items():
        for item in values:
            pairs.append((key, item))
    if password:
        pairs.append(("pwd", password))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(pairs), parsed.fragment))


class QuarkDirect:
    """Quark adapter implementing prepare / submit / status_task / media_files / ls."""

    def __init__(self, config: dict, http: httpx.Client | None = None):
        self.config = dict(config or {})
        self.cookie = str(self.config.get("cookie") or "").strip()
        if not self.cookie:
            raise ValueError("尚未扫码登录夸克网盘")
        self.http = http or _http_client(self.cookie, host_hint="drive-pc.quark.cn")
        self._own_http = http is None
        self._fid_cache: dict[str, str] = {"/": "0"}
        self._retry_index: dict[str, int] = {}

    def close(self):
        if self._own_http:
            self.http.close()

    # ---------- low-level API ----------

    def _request_json(self, method: str, url: str, *, params: dict | None = None, json_body: dict | None = None,
                      action: str = "访问夸克网盘", retry: bool = True) -> dict:
        try:
            resp = self.http.request(method, url, params=params, json=json_body)
        except httpx.HTTPError:
            raise ValueError("夸克网盘连接失败，请检查网络后重试") from None
        try:
            obj = _json_or_error(resp, action)
        except QuarkAuthError:
            if retry:
                self._refresh_cookie()
                return self._request_json(
                    method, url, params=params, json_body=json_body, action=action, retry=False
                )
            raise
        if not _is_success(obj):
            if _is_auth_error(obj):
                if retry:
                    self._refresh_cookie()
                    return self._request_json(
                        method, url, params=params, json_body=json_body, action=action, retry=False
                    )
                raise QuarkAuthError("夸克登录已失效，请重新扫码绑定")
            message = _api_error(obj)
            code = obj.get("code")
            if code in (32003, 32004):
                raise QuarkCapacityError(f"{action}失败：夸克网盘空间不足，请清理空间或扩容")
            if code == 41007:
                message = "夸克分享链接已失效"
            elif code == 41008:
                message = "夸克分享令牌已失效，请重新搜索"
            raise ValueError(f"{action}失败：{message or '请稍后重试'}")
        return obj

    def _refresh_cookie(self) -> None:
        """Follow Quark's normal web bootstrap once to obtain/refresh __puus."""
        try:
            self.http.get(
                f"{BASE_PC}/1/clouddrive/file/sort",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "pdir_fid": "0",
                    "_page": "1",
                    "_size": "1",
                    "_fetch_total": "1",
                    "_fetch_sub_dirs": "0",
                    "_sort": "file_type:asc,updated_at:desc",
                },
            )
        except httpx.HTTPError:
            raise QuarkAuthError("夸克登录已失效，请重新扫码绑定") from None
        merged = _cookie_map(self.cookie)
        _merge_client_cookies(merged, self.http)
        fresh = _cookie_header_from_map(merged)
        if fresh:
            self.cookie = fresh
            self.http.headers["Cookie"] = fresh

    def user_info(self) -> dict:
        obj: dict | None = None
        for attempt in range(2):
            try:
                resp = self.http.get(
                    "https://pan.quark.cn/account/info", params={"fr": "pc", "platform": "pc"}
                )
                obj = _json_or_error(resp, "读取夸克账号状态")
            except httpx.HTTPError:
                raise ValueError("夸克网盘连接失败，请检查网络后重试") from None
            except QuarkAuthError as exc:
                if attempt == 0:
                    self._refresh_cookie()
                    continue
                logger.warning("Quark account info request failed: %s", exc)
                raise
            if not _is_success(obj):
                if attempt == 0 and _is_auth_error(obj):
                    self._refresh_cookie()
                    continue
                logger.warning(
                    "Quark account info failed: code=%s message=%s",
                    obj.get("code"),
                    _api_error(obj),
                )
                if _is_auth_error(obj):
                    raise QuarkAuthError("夸克登录已失效，请重新扫码绑定")
                raise ValueError("读取夸克账号失败：Cookie 可能无效或已过期")
            break
        obj = obj or {}
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        account = str(data.get("nickname") or self.config.get("account") or "我的夸克")
        uid = str(data.get("user_id") or data.get("uid") or "")
        if not data.get("nickname") and not uid:
            logger.warning(
                "Quark account info returned no identity; data keys=%s", sorted(data.keys())
            )
            raise QuarkAuthError("夸克 Cookie 无效或已过期，请重新登录")
        return {
            "ok": True,
            "account": account,
            "uid": uid,
            "space_remain": "",
        }

    def _list_dir(self, fid: str, page_size: int = 100, max_pages: int = 50) -> list[dict]:
        rows: list[dict] = []
        total: int | None = None
        for page in range(1, max_pages + 1):
            obj = self._request_json(
                "GET",
                f"{BASE_PC}/1/clouddrive/file/sort",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "pdir_fid": str(fid),
                    "_page": str(page),
                    "_size": str(page_size),
                    "_fetch_total": "1",
                    "_fetch_sub_dirs": "0",
                    "_sort": "file_type:asc,updated_at:desc",
                    "fetch_all_file": "1",
                    "fetch_risk_file_name": "1",
                },
                action="读取夸克目录",
            )
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            items = data.get("list") if isinstance(data, dict) else None
            if not isinstance(items, list):
                break
            rows.extend(item for item in items if isinstance(item, dict))
            metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
            if total is None and isinstance(metadata.get("_total"), int):
                total = int(metadata["_total"])
            if not items:
                break
            if total is not None and len(rows) >= total:
                break
            if len(items) < page_size:
                break
        return rows

    def _path_list(self, paths: list[str]) -> list[dict]:
        out: list[dict] = []
        for offset in range(0, len(paths), 50):
            chunk = paths[offset : offset + 50]
            obj = self._request_json(
                "POST",
                f"{BASE_PC}/1/clouddrive/file/info/path_list",
                params={"pr": "ucpro", "fr": "pc"},
                json_body={"file_path": chunk, "namespace": "0"},
                action="读取夸克目录",
            )
            data = obj.get("data")
            if isinstance(data, list):
                out.extend(item for item in data if isinstance(item, dict))
        return out

    def _mkdir(self, path: str) -> str:
        clean = "/" + path.strip("/")
        obj = self._request_json(
            "POST",
            f"{BASE_PC}/1/clouddrive/file",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            json_body={"pdir_fid": "0", "file_name": "", "dir_path": clean, "dir_init_lock": False},
            action="创建夸克目录",
        )
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        fid = str(data.get("fid") or "")
        if not fid:
            rows = self._path_list([clean])
            if rows:
                fid = str(rows[0].get("fid") or "")
        if not fid:
            raise ValueError(f"无法在夸克创建目录 {clean}")
        return fid

    def _resolve_fid(self, path: str, create: bool = False) -> str:
        norm = normalize_cloud_path(path or "/", default="/")
        if norm in self._fid_cache:
            return self._fid_cache[norm]
        if norm == "/":
            self._fid_cache[norm] = "0"
            return "0"
        rows = self._path_list([norm])
        for row in rows:
            fid = str(row.get("fid") or "")
            if fid:
                self._fid_cache[norm] = fid
                return fid
        if not create:
            raise ValueError(f"夸克网盘中找不到目录 {norm}")
        legacy_fid = self._find_legacy_dir(norm)
        if legacy_fid:
            self._fid_cache[norm] = legacy_fid
            return legacy_fid
        fid = self._mkdir(norm)
        self._fid_cache[norm] = fid
        return fid

    def _find_legacy_dir(self, norm: str) -> str:
        """查找旧版本创建的 "<片名> [hash]" 同名目录并复用，避免重复建目录。"""
        parent = posixpath.dirname(norm) or "/"
        base = posixpath.basename(norm)
        if not base:
            return ""
        try:
            parent_fid = self._resolve_fid(parent, create=False)
        except ValueError:
            return ""
        for item in self._list_dir(parent_fid):
            mapped = self._map_item(item)
            if not mapped["is_dir"] or not mapped["fid"]:
                continue
            name = mapped["name"]
            if name == base:
                return mapped["fid"]
            legacy = _LEGACY_FOLDER_RE.match(name)
            if legacy and legacy.group("base") == base:
                return mapped["fid"]
        return ""

    def prepare(self, folder: str) -> str:
        return self._resolve_fid(normalize_cloud_path(folder, default="/"), create=True)

    def _map_item(self, item: dict) -> dict:
        name = str(item.get("file_name") or item.get("name") or "")
        is_dir = bool(item.get("dir"))
        path = ("" if is_dir else "")  # supplied by ls/media_files
        return {
            "name": name,
            "is_dir": is_dir,
            "size": int(item.get("size") or 0),
            "fid": str(item.get("fid") or ""),
            "path": path,
        }

    def ls(self, path: str = "/", only_dirs: bool = False) -> list[dict]:
        norm = normalize_cloud_path(path or "/", default="/")
        fid = self._resolve_fid(norm, create=False)
        out: list[dict] = []
        for item in self._list_dir(fid):
            mapped = self._map_item(item)
            if not mapped["name"] or (only_dirs and not mapped["is_dir"]):
                continue
            mapped["path"] = (norm.rstrip("/") + "/" + mapped["name"]) if norm != "/" else ("/" + mapped["name"])
            if not mapped["is_dir"]:
                mapped["fid"] = ""
            out.append(mapped)
        return out

    def ls_dirs(self, path: str = "/") -> list[dict]:
        return [item for item in self.ls(path, only_dirs=True) if item["is_dir"]]

    def _walk_files(self, fid: str, rel_prefix: str, depth: int, out: list[tuple[str, int]]) -> None:
        if depth > 5:
            return
        for item in self._list_dir(fid):
            mapped = self._map_item(item)
            if not mapped["name"]:
                continue
            full = f"{rel_prefix}/{mapped['name']}" if rel_prefix else mapped["name"]
            if mapped["is_dir"]:
                self._walk_files(mapped["fid"], full, depth + 1, out)
            else:
                out.append((full, mapped["size"]))

    def _scan_folder(self, folder: str) -> tuple[list[str], list[str]]:
        norm = normalize_cloud_path(folder, default="/")
        fid = self._resolve_fid(norm, create=False)
        all_files: list[tuple[str, int]] = []
        self._walk_files(fid, norm.rstrip("/"), 0, all_files)
        accepted: list[str] = []
        rejected: list[str] = []
        for full, size in all_files:
            if size <= 0:
                continue
            ext = posixpath.splitext(full)[1].lower()
            (accepted if ext in ACCEPTED_EXTS else rejected).append(full)
        return accepted, rejected

    def scan_files(self, folder: str) -> dict:
        """返回目录里的可接受文件（视频/zip）和其他文件（如 jpg、字幕）。"""
        accepted, rejected = self._scan_folder(folder)
        return {"media": accepted, "other": rejected}

    def media_files(self, folder: str) -> list[str]:
        return self._scan_folder(folder)[0]

    # ---------- share transfer ----------

    @staticmethod
    def _share_parts(share_url: str) -> tuple[str, str, str]:
        return parse_share_url(with_passcode(share_url))

    def _share_token(self, pwd_id: str, passcode: str) -> str:
        obj = self._request_json(
            "POST",
            f"{BASE_H}/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc"},
            json_body={
                "pwd_id": pwd_id,
                "passcode": passcode,
                "support_visit_limit_private_share": True,
            },
            action="解析夸克分享链接",
        )
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        stoken = str(data.get("stoken") or "")
        if not stoken:
            raise ValueError("夸克分享链接无效或已失效")
        return stoken

    def _share_items(self, pwd_id: str, stoken: str, pdir_fid: str = "0") -> list[dict]:
        rows: list[dict] = []
        total: int | None = None
        for page in range(1, 51):
            obj = self._request_json(
                "GET",
                f"{BASE_H}/1/clouddrive/share/sharepage/detail",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "_page": str(page),
                    "_size": "100",
                    "pdir_fid": pdir_fid,
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "ver": "2",
                    "_sort": "file_type:desc,updated_at:desc",
                },
                action="读取夸克分享内容",
            )
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            items = data.get("list") if isinstance(data, dict) else None
            if not isinstance(items, list) or not items:
                break
            rows.extend(item for item in items if isinstance(item, dict))
            if total is None and isinstance(obj.get("metadata"), dict) and isinstance(obj["metadata"].get("_total"), int):
                total = int(obj["metadata"]["_total"])
            if total is not None and len(rows) >= total:
                break
            if len(items) < 100:
                break
        return rows

    def _save_share(self, pwd_id: str, stoken: str, items: list[dict], to_pdir_fid: str) -> list[str]:
        task_ids: list[str] = []
        for offset in range(0, len(items), 100):
            chunk = items[offset : offset + 100]
            obj = self._request_json(
                "POST",
                f"{BASE_DRIVE}/1/clouddrive/share/sharepage/save",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "app": "clouddrive",
                    "__dt": _dt_value(),
                    "__t": str(_now_ms()),
                },
                json_body={
                    "fid_list": [str(item.get("fid") or "") for item in chunk],
                    "fid_token_list": [str(item.get("share_fid_token") or "") for item in chunk],
                    "to_pdir_fid": to_pdir_fid,
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "pdir_fid": "0",
                    "scene": "link",
                },
                action="转存夸克分享",
            )
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            task_id = str(data.get("task_id") or "")
            if task_id:
                task_ids.append(task_id)
        if not task_ids:
            raise ValueError("夸克转存任务创建失败，请稍后重试")
        return task_ids

    def submit(self, share_url: str, folder: str) -> str:
        pwd_id, passcode, pdir_fid = self._share_parts(share_url)
        stoken = self._share_token(pwd_id, passcode)
        items = self._share_items(pwd_id, stoken, pdir_fid)
        if not items:
            raise ValueError("夸克分享中没有可转存的文件")
        target_fid = self._resolve_fid(normalize_cloud_path(folder, default="/"), create=True)
        task_ids = self._save_share(pwd_id, stoken, items, target_fid)
        return ",".join(task_ids)

    def _query_task(self, task_id: str) -> dict:
        retry = self._retry_index.get(task_id, 0)
        self._retry_index[task_id] = retry + 1
        obj = self._request_json(
            "GET",
            f"{BASE_PC}/1/clouddrive/task",
            params={
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "task_id": task_id,
                "retry_index": str(retry),
                "__dt": _dt_value(),
                "__t": str(_now_ms()),
            },
            action="查询夸克转存进度",
        )
        return obj.get("data") if isinstance(obj.get("data"), dict) else {}

    def status_task(self, task: dict) -> dict:
        ids = [part.strip() for part in str(task.get("remote_id") or "").split(",") if part.strip()]
        if not ids:
            if task.get("folder") and self.media_files(task["folder"]):
                return {"status": "finished", "progress": 100.0}
            return {"status": "unknown", "progress": 0.0}
        states = [int(self._query_task(tid).get("status") or 0) for tid in ids]
        if any(state == 3 for state in states):
            return {"status": "error", "progress": 0.0}
        if all(state == 2 for state in states):
            return {"status": "finished", "progress": 100.0}
        return {"status": "downloading", "progress": 50.0}

    def status(self, info_hash: str, folder: str = "", remote_id: str = "") -> dict:
        return self.status_task({"remote_id": remote_id, "folder": folder})
