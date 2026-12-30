import importlib.util

from fastapi.testclient import TestClient


def app(tmp_path):
    assert importlib.util.find_spec("cinebridge.app"), "authenticated API missing"
    from cinebridge.app import create_app

    application = create_app(tmp_path, worker=False)
    return TestClient(application), application.state.store.token


def test_local_api_opens_without_password_and_denies_cross_origin(tmp_path):
    c, token = app(tmp_path)
    assert c.get("/healthz").status_code == 200
    assert c.get("/api/overview").status_code == 200
    h = {"Authorization": "Bearer " + token}
    assert c.get("/api/overview", headers=h).status_code == 200
    assert c.post("/api/import", headers=dict(h, Origin="https://evil.example"), json={}).status_code == 403
    assert c.get("/").status_code == 200


def test_import_search_download_and_secret_redaction(tmp_path):
    c, token = app(tmp_path)
    c.headers["Authorization"] = "Bearer " + token
    conn = c.post(
        "/api/connections",
        json={
            "name": "夸克",
            "kind": "quark",
            "config": {"cookie": "__puus=never-return-this", "root": "/Cue影音"},
        },
    )
    assert conn.status_code == 200
    assert "never-return-this" not in c.get("/api/connections").text
    r = c.post("/api/import", json={"title": "Example Film", "magnet": "https://pan.quark.cn/s/abcdef?pwd=1234"})
    assert r.status_code == 200
    results = c.get("/api/search", params={"q": "Example"}).json()["items"]
    assert len(results) == 1
    body = {"resource_id": results[0]["id"], "downloader_id": conn.json()["id"]}
    task = c.post("/api/tasks", json=body).json()
    assert task["status"] == "queued"
    assert c.post("/api/tasks", json=body).json()["id"] == task["id"]
    assert c.post("/api/tasks/" + task["id"] + "/cancel").json()["status"] == "cancelled"
    assert c.get("/api/library").json() == []


def test_subscription_does_not_allow_client_to_set_baseline(tmp_path):
    c, token = app(tmp_path)
    c.headers["Authorization"] = "Bearer " + token
    r = c.post(
        "/api/subscriptions",
        json={"name": "Mine", "user_id": "example", "statuses": ["wish"], "initialized": True},
    )
    assert r.status_code == 422
    assert (
        c.post(
            "/api/subscriptions", json={"name": "Mine", "user_id": "../bad", "statuses": ["wish"]}
        ).status_code
        == 422
    )


def test_browser_page_contains_real_application_shell(tmp_path):
    c, _ = app(tmp_path)
    html = c.get("/").text
    assert "<title>Cue" in html
    assert "想看电影？Cue 一下就好" in html
    assert "/static/app.js" in html
    assert "/static/qrcode.min.js" in html
    assert 'id="app-version"' in html
    app_js = c.get("/static/app.js")
    assert app_js.status_code == 200
    assert "versionChip" in app_js.text
    assert c.get("/static/qrcode.min.js").status_code == 200
    poster = c.get("/static/posters/dune2.jpg")
    assert poster.status_code == 200
    assert poster.headers["cache-control"] == "public, max-age=604800"


def test_validation_does_not_echo_credentials(tmp_path):
    c, token = app(tmp_path)
    c.headers["Authorization"] = "Bearer " + token
    r = c.post(
        "/api/connections",
        json={
            "name": "夸克",
            "kind": "quark",
            "config": {"cookie": {"password": "credential-never-echo"}, "root": "/Cue影音"},
        },
    )
    assert r.status_code == 422
    assert "credential-never-echo" not in r.text


def test_uncertain_task_requires_explicit_confirmation_to_retry(tmp_path):
    c, token = app(tmp_path)
    c.headers["Authorization"] = "Bearer " + token
    s = c.app.state.store
    task = s.enqueue("Uncertain", "magnet:?xt=urn:btih:" + "ef" * 20, "test", "/Movies")
    s.update_task(task["id"], status="needs_review")
    route = "/api/tasks/" + task["id"] + "/retry"
    assert c.post(route, json={}).status_code == 400
    assert s.task(task["id"])["status"] == "needs_review"
    assert c.post(route, json={"confirm_not_submitted": True}).json()["status"] == "queued"


def test_library_browses_existing_files_within_configured_root(tmp_path, monkeypatch):
    c, _ = app(tmp_path)
    root = "/Movies"
    conn = c.post(
        "/api/connections",
        json={"name": "My 夸克", "kind": "quark", "config": {"cookie": "__puus=test", "root": root}},
    ).json()
    calls = []

    class Drive:
        def __init__(self, config):
            pass

        def ls(self, path):
            calls.append(path)
            return [{"name": "Example.mkv", "path": path + "/Example.mkv", "size": 123, "is_dir": False}]

        def close(self):
            pass

    monkeypatch.setattr("cinebridge.app.QuarkDirect", Drive)
    url = "/api/library/browse"
    response = c.get(url, params={"connection_id": conn["id"]})
    assert response.status_code == 200
    assert response.json()["items"][0]["name"] == "Example.mkv"
    assert calls == [root]
    assert (
        c.get(url, params={"connection_id": conn["id"], "path": "/Movies/../Secrets"}).status_code == 400
    )
    assert c.get(url, params={"connection_id": conn["id"], "path": "/Movies-other"}).status_code == 400
    assert calls == [root]


def test_subscription_update_and_sync_preserve_baseline(tmp_path, monkeypatch):
    c, _ = app(tmp_path)
    s = c.post("/api/subscriptions", json={"name": "My watchlist", "user_id": "example"}).json()
    updated = c.post("/api/subscriptions", json={"id": s["id"], "name": "Renamed", "user_id": "example"})
    assert updated.status_code == 200
    monkeypatch.setattr(
        "cinebridge.engine.DoubanSource.fetch",
        lambda self, *args: [{"subject_id": "1", "title": "Example", "year": 2020}],
    )
    result = c.post("/api/subscriptions/" + s["id"] + "/sync")
    assert result.status_code == 200
    assert result.json()["initialized"] is True
    assert c.get("/api/watchlist").json()[0]["status"] == "baseline"
    assert c.get("/api/tasks").json() == []


def test_download_automatically_uses_enabled_quark_connection(tmp_path):
    c, _ = app(tmp_path)
    conn = c.post(
        "/api/connections",
        json={
            "name": "My 夸克",
            "kind": "quark",
            "config": {"cookie": "__puus=test", "root": "/Movies"},
        },
    ).json()
    item = c.post(
        "/api/import", json={"title": "Example", "magnet": "https://pan.quark.cn/s/abcdef"}
    ).json()
    r = c.post("/api/tasks", json={"resource_id": item["id"]})
    assert r.status_code == 200
    assert r.json()["downloader_id"] == conn["id"]


def test_saved_source_login_is_private_and_preserved_on_edit(tmp_path):
    c, _ = app(tmp_path)
    body = {
        "name": "Source",
        "kind": "alist",
        "config": {
            "url": "https://source.example",
            "token": "sensitive-token",
            "username": "private-user",
            "password": "private-password",
        },
    }
    row = c.post("/api/connections", json=body).json()
    payload = c.get("/api/connections").text
    assert (
        "private-user" not in payload
        and "private-password" not in payload
        and "sensitive-token" not in payload
    )
    update = {
        "id": row["id"],
        "name": "Renamed",
        "kind": "alist",
        "config": {"url": "https://source.example", "root": "/"},
    }
    assert c.post("/api/connections", json=update).status_code == 200
    saved = c.app.state.store.connection(row["id"], private=True)["config"]
    assert saved["password"] == "private-password"


def test_health_reports_current_package_version(tmp_path):
    import tomllib
    from pathlib import Path

    c, _ = app(tmp_path)
    version = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["version"]
    assert c.get("/healthz").json()["version"] == version


def test_task_create_links_watchlist_by_id(tmp_path):
    c, token = app(tmp_path)
    c.headers["Authorization"] = "Bearer " + token
    conn = c.post(
        "/api/connections",
        json={"name": "夸克", "kind": "quark", "config": {"cookie": "__puus=test", "root": "/Cue影音"}},
    ).json()
    r = c.post("/api/import", json={"title": "某部剧 全集 4K", "magnet": "https://pan.quark.cn/s/abcdef?pwd=1234"})
    assert r.status_code == 200
    items = c.get("/api/search", params={"q": "某部剧"}).json()["items"]
    s = c.app.state.store
    sub = s.save_subscription({"name": "Mine", "user_id": "example", "statuses": ["wish"], "auto_download": False})
    with s.write_db() as db:
        db.execute(
            "INSERT INTO watchlist(id,subscription_id,subject_id,title,year,status,last_search) "
            "VALUES ('wl-9',?, 'subject-9', '某部剧', 2024, 'waiting', 0)",
            (sub["id"],),
        )
    task = c.post(
        "/api/tasks", json={"resource_id": items[0]["id"], "downloader_id": conn["id"], "watchlist_id": "wl-9"}
    ).json()
    assert task["watchlist_id"] == "wl-9"
    wl = s.watchlist_item("wl-9")
    assert wl["status"] == "queued"
    assert wl["task_id"] == task["id"]
    bad = c.post(
        "/api/tasks", json={"resource_id": items[0]["id"], "downloader_id": conn["id"], "watchlist_id": "wl-none"}
    )
    assert bad.status_code == 400


def test_manual_search_miss_closes_watchlist_item(tmp_path):
    c, token = app(tmp_path)
    c.headers["Authorization"] = "Bearer " + token
    c.app.state.engine.search = lambda q, provider=None: {"items": [], "errors": []}
    s = c.app.state.store
    sub = s.save_subscription({"name": "Mine", "user_id": "example", "statuses": ["wish"], "auto_download": False})
    with s.write_db() as db:
        db.execute(
            "INSERT INTO watchlist(id,subscription_id,subject_id,title,year,status,last_search) "
            "VALUES ('wl-1',?, 'subject-1', '不存在的片', 2024, 'waiting', 0)",
            (sub["id"],),
        )
    res = c.get("/api/search", params={"q": "不存在的片", "watchlist_id": "wl-1"})
    assert res.status_code == 200
    assert s.watchlist_item("wl-1")["status"] == "not_found"
    w = c.post("/api/watchlist/wl-1/watch").json()
    assert w["status"] == "waiting"
    assert w["miss_count"] == 0
