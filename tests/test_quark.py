from __future__ import annotations

import json

import httpx
import pytest

from cinebridge import quark
from cinebridge.quark import QuarkDirect, parse_share_url, with_passcode


def _ok(data):
    return {"status": 200, "code": 0, "success": True, "data": data}


@pytest.fixture(autouse=True)
def _clear_qr_sessions():
    quark._QR_SESSIONS.clear()
    yield
    quark._QR_SESSIONS.clear()


def test_parse_and_normalize_share_url():
    assert parse_share_url("https://pan.quark.cn/s/abcdef?pwd=1234") == ("abcdef", "1234", "0")
    assert parse_share_url("https://pan.quark.cn/s/abcdef") == ("abcdef", "", "0")
    assert with_passcode("https://pan.quark.cn/s/abcdef", "1234") == "https://pan.quark.cn/s/abcdef?pwd=1234"


def test_quark_direct_user_info():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/account/info"
        return httpx.Response(
            200,
            json={"success": True, "code": "OK", "data": {"nickname": "测试用户", "user_id": "888"}},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    info = direct.user_info()
    assert info["account"] == "测试用户"
    assert info["uid"] == "888"


def test_quark_direct_prepare_list_and_media_files():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "file/info/path_list" in url:
            return httpx.Response(200, json=_ok([{"fid": "555"}]))
        if "file/sort" in url:
            fid = request.url.params.get("pdir_fid")
            if fid in ("0", "555"):
                return httpx.Response(
                    200,
                    json=_ok(
                        {
                            "list": [
                                {"file_name": "Dune.2160p.mkv", "fid": "f1", "dir": False, "size": 999},
                                {"file_name": "Subs", "fid": "d1", "dir": True, "size": 0},
                            ]
                        }
                    ),
                )
            if fid == "d1":
                return httpx.Response(
                    200,
                    json=_ok({"list": [{"file_name": "sub.srt", "fid": "f2", "dir": False, "size": 10}]}),
                )
        raise AssertionError(url)

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    assert direct.prepare("/Cue影音") == "555"
    assert [d["name"] for d in direct.ls_dirs("/")] == ["Subs"]
    assert direct.media_files("/Cue影音") == ["/Cue影音/Dune.2160p.mkv"]


def test_quark_direct_submit_share_and_poll_status():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        url = str(request.url)
        if "file/info/path_list" in url:
            return httpx.Response(200, json=_ok([{"fid": "555"}]))
        if "share/sharepage/token" in url:
            return httpx.Response(200, json=_ok({"stoken": "stoken1"}))
        if "share/sharepage/detail" in url:
            return httpx.Response(
                200,
                json=_ok(
                    {
                        "list": [
                            {
                                "fid": "sf1",
                                "share_fid_token": "token1",
                                "file_name": "Dune.2160p.mkv",
                                "dir": False,
                            }
                        ]
                    }
                ),
            )  # noqa: E501
        if "share/sharepage/save" in url:
            return httpx.Response(200, json=_ok({"task_id": "task123"}))
        if "/clouddrive/task" in url:
            return httpx.Response(200, json=_ok({"status": 2}))
        raise AssertionError(url)

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    assert direct.submit("https://pan.quark.cn/s/abcdef?pwd=1234", "/Cue影音") == "task123"
    assert direct.status_task({"remote_id": "task123", "folder": "/Cue影音"})["status"] == "finished"
    save_request = next(r for r in seen if "share/sharepage/save" in str(r.url))
    body = json.loads(save_request.content)
    assert body["fid_list"] == ["sf1"]
    assert body["fid_token_list"] == ["token1"]
    assert body["to_pdir_fid"] == "555"
    assert body["pwd_id"] == "abcdef"
    assert body["stoken"] == "stoken1"


def test_quark_capacity_error_raises_dedicated_exception():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": 200, "code": 32003, "success": False, "message": "capacity limit"})

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    with pytest.raises(quark.QuarkCapacityError) as exc_info:
        direct._request_json("GET", "https://drive-pc.quark.cn/1/clouddrive/task", action="查询夸克转存进度")
    assert isinstance(exc_info.value, ValueError)
    assert "夸克网盘空间不足，请清理空间或扩容" in str(exc_info.value)


def test_complete_cookie_uses_initial_cookies_and_file_sort(monkeypatch):
    seen_initial = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/account/info" and "st" in request.url.params:
            seen_initial.append(request.headers.get("cookie", ""))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "OK",
                    "data": {"nickname": "测试用户", "user_id": "888"},
                },
                headers={"Set-Cookie": "__pus=abc; Path=/"},
            )
        if path == "/1/clouddrive/file/sort":
            return httpx.Response(
                200,
                json=_ok({"list": []}),
                headers={"Set-Cookie": "__puus=xyz; Path=/"},
            )
        if path == "/account/info":
            if "__puus=xyz" in request.headers.get("cookie", ""):
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "code": "OK",
                        "data": {"nickname": "测试用户", "user_id": "888"},
                    },
                )
            return httpx.Response(200, json={"success": False, "code": "401", "message": "未登录"})
        raise AssertionError(path)

    def fake_client(cookie="", host_hint=""):
        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        if cookie:
            client.headers["Cookie"] = cookie
        return client

    monkeypatch.setattr(quark, "_http_client", fake_client)
    cookie, account, uid = quark._complete_cookie("ticket-1", {"_UP_SESSION": "first"})
    assert seen_initial and "_UP_SESSION=first" in seen_initial[0]
    assert "__puus=xyz" in cookie
    assert account == "测试用户"
    assert uid == "888"


def test_quark_qr_poll_unknown_session():
    assert quark.qr_poll("qrtoken12345678")["state"] == "expired"


def test_quark_qr_start_keeps_session_cookie_and_request_id(monkeypatch):
    start_request_id = {}
    poll_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/cas/ajax/getTokenForQrcodeLogin":
            start_request_id["value"] = request.url.params["request_id"]
            return httpx.Response(
                200,
                json={"status": 2000000, "data": {"members": {"token": "qrcode-token-123"}}},
                headers={"Set-Cookie": "_UP_SESSION=first; Path=/"},
            )
        if path == "/cas/ajax/getServiceTicketByQrcodeToken":
            poll_requests.append(
                {
                    "request_id": request.url.params["request_id"],
                    "cookie": request.headers.get("cookie", ""),
                }
            )
            if len(poll_requests) == 1:
                return httpx.Response(
                    200,
                    json={"status": 50004003, "message": "waiting for confirmation"},
                    headers={"Set-Cookie": "_UP_SESSION=second; Path=/"},
                )
            return httpx.Response(
                200,
                json={"status": 2000000, "data": {"members": {"service_ticket": "ticket-1"}}},
            )
        raise AssertionError(path)

    def fake_client(cookie="", host_hint=""):
        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        if cookie:
            client.headers["Cookie"] = cookie
        return client

    monkeypatch.setattr(quark, "_http_client", fake_client)
    captured = {}

    def fake_complete(ticket, initial_cookies=None):
        captured["ticket"] = ticket
        captured["cookies"] = dict(initial_cookies or {})
        return "__puus=abc", "测试用户", "888"

    monkeypatch.setattr(quark, "_complete_cookie", fake_complete)

    started = quark.qr_start()
    assert started["token"] == "qrcode-token-123"
    assert started["expires_in"] == 300
    assert started["login_url"].startswith("https://su.quark.cn/")

    scanned = quark.qr_poll("qrcode-token-123")
    assert scanned["state"] == "waiting"
    assert "确认" in scanned["message"]

    confirmed = quark.qr_poll("qrcode-token-123")
    assert confirmed["state"] == "confirmed"
    assert confirmed["cookie"] == "__puus=abc"
    assert len(poll_requests) == 2
    assert poll_requests[0]["request_id"] == start_request_id["value"]
    assert poll_requests[1]["request_id"] == start_request_id["value"]
    assert "_UP_SESSION=first" in poll_requests[0]["cookie"]
    assert "_UP_SESSION=second" in poll_requests[1]["cookie"]
    assert captured["ticket"] == "ticket-1"
    assert captured["cookies"].get("_UP_SESSION") == "second"


def test_quark_scan_files_accepts_zip_and_reports_other_files():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "file/info/path_list" in url:
            return httpx.Response(200, json=_ok([{"fid": "555"}]))
        if "file/sort" in url:
            if request.url.params.get("pdir_fid") == "555":
                return httpx.Response(
                    200,
                    json=_ok(
                        {
                            "list": [
                                {"file_name": "Show.zip", "fid": "f1", "dir": False, "size": 999},
                                {"file_name": "cover.jpg", "fid": "f2", "dir": False, "size": 20},
                            ]
                        }
                    ),
                )
        raise AssertionError(url)

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    scan = direct.scan_files("/Cue影音")
    assert scan == {"media": ["/Cue影音/Show.zip"], "other": ["/Cue影音/cover.jpg"]}
    assert direct.media_files("/Cue影音") == ["/Cue影音/Show.zip"]


def test_quark_prepare_reuses_legacy_hash_suffixed_folder():
    created: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "file/info/path_list" in url:
            body = json.loads(request.content)
            if body.get("file_path") == ["/Cue影音/沙丘2"]:
                return httpx.Response(200, json=_ok([]))
            return httpx.Response(200, json=_ok([{"fid": "1"}]))
        if "file/sort" in url and request.url.params.get("pdir_fid") == "1":
            return httpx.Response(
                200,
                json=_ok(
                    {
                        "list": [
                            {"file_name": "沙丘2 [1a2b3c4d]", "fid": "old-fid", "dir": True, "size": 0},
                        ]
                    }
                ),
            )
        if url.endswith("/1/clouddrive/file"):
            created.append(str(request.content))
            return httpx.Response(200, json=_ok({"fid": "new-fid"}))
        raise AssertionError(url)

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    assert direct.prepare("/Cue影音/沙丘2") == "old-fid"
    assert created == []
