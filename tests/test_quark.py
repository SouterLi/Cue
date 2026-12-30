from __future__ import annotations

import json

import httpx

from cinebridge import quark
from cinebridge.quark import QuarkDirect, parse_share_url, with_passcode


def _ok(data):
    return {"status": 200, "code": 0, "success": True, "data": data}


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


def test_complete_cookie_merges_domains_and_member_cookie(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/account/info" and "st" in request.url.params:
            return httpx.Response(200, json={"success": True}, headers={"Set-Cookie": "__pus=abc; Path=/"})
        if path == "/list":
            return httpx.Response(200, text="ok")
        if path == "/1/clouddrive/file/sort":
            return httpx.Response(200, json=_ok({"list": []}))
        if path == "/1/clouddrive/member":
            return httpx.Response(
                200, json=_ok({}), headers={"Set-Cookie": "__puus=xyz; Path=/"}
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
    cookie, account, uid = quark._complete_cookie("ticket-1")
    assert "__puus=xyz" in cookie
    assert account == "测试用户"
    assert uid == "888"


def test_quark_qr_poll_statuses(monkeypatch):
    state = {"status": 50004001}

    class FakeHttp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                json={"status": state["status"], "message": "Query result is empty"},
            )

    monkeypatch.setattr(quark, "_http_client", lambda *args, **kwargs: FakeHttp())
    waiting = quark.qr_poll("qrtoken12345678")
    assert waiting["state"] == "waiting"
    state["status"] = 50004002
    expired = quark.qr_poll("qrtoken12345678")
    assert expired["state"] == "expired"


def test_quark_qr_start_and_poll(monkeypatch):
    class FakeHttp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            request = httpx.Request("GET", url)
            if "getTokenForQrcodeLogin" in url:
                return httpx.Response(
                    200,
                    request=request,
                    json={"status": 2000000, "data": {"members": {"token": "qrcode-token-123"}}},
                )
            return httpx.Response(
                200,
                request=request,
                json={"status": 2000000, "data": {"members": {"service_ticket": "ticket-1"}}},
            )

    monkeypatch.setattr(quark, "_http_client", lambda *args, **kwargs: FakeHttp())
    monkeypatch.setattr(quark, "_complete_cookie", lambda ticket: ("__puus=abc", "测试用户", "888"))

    started = quark.qr_start()
    assert started["token"] == "qrcode-token-123"
    assert started["login_url"].startswith("https://su.quark.cn/")
    polled = quark.qr_poll("qrcode-token-123")
    assert polled["state"] == "confirmed"
    assert polled["account"] == "测试用户"
    assert polled["cookie"] == "__puus=abc"
