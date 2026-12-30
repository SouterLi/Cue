import hashlib
import importlib.util
import json

import pytest


def core():
    assert importlib.util.find_spec("cinebridge.core") is not None, "persistent core is not implemented"
    from cinebridge.core import Store, magnet_hash, torrent_magnet

    return Store, magnet_hash, torrent_magnet


def test_magnet_canonicalization_deduplicates_trackers_and_case(tmp_path):
    Store, magnet_hash, _ = core()
    h = "ab" * 20
    assert magnet_hash(f"magnet:?xt=urn:btih:{h.upper()}&dn=test") == h
    s = Store(tmp_path)
    first = s.enqueue("Test", f"magnet:?xt=urn:btih:{h}", "local", "/Movies")
    second = s.enqueue("Different label", f"magnet:?xt=urn:btih:{h.upper()}&tr=x", "local", "/Movies")
    assert first["id"] == second["id"]
    assert len(Store(tmp_path).tasks()) == 1


def test_torrent_hash_uses_original_info_bytes_and_rejects_malformed():
    _, _, torrent_magnet = core()
    info = b"d4:name4:Test6:lengthi12e12:piece lengthi16e6:pieces20:abcdefghijklmnopqrste"
    data = b"d4:info" + info + b"e"
    assert hashlib.sha1(info).hexdigest() in torrent_magnet(data)
    for invalid in [b"", b"d4:info3:abce", data + b"garbage", b"d4:info" + info + b"4:info" + info + b"e"]:
        with pytest.raises(ValueError):
            torrent_magnet(invalid)


def test_secrets_encrypted_and_redacted(tmp_path):
    Store, _, _ = core()
    s = Store(tmp_path)
    c = s.save_connection(
        {
            "name": "Mine",
            "kind": "alist",
            "config": {"url": "https://example.org", "token": "my-super-secret"},
        }
    )
    assert "my-super-secret" not in json.dumps(s.connections())
    assert b"my-super-secret" not in (tmp_path / "cinebridge.db").read_bytes()
    assert s.connection(c["id"], private=True)["config"]["token"] == "my-super-secret"
    s.save_connection(
        {"id": c["id"], "name": "Renamed", "kind": "alist", "config": {"url": "https://example.org"}}
    )
    assert s.connection(c["id"], private=True)["config"]["token"] == "my-super-secret"


def test_restart_marks_inflight_submission_uncertain_not_queued(tmp_path):
    Store, _, _ = core()
    s = Store(tmp_path)
    t = s.enqueue("Test", "magnet:?xt=urn:btih:" + "cd" * 20, "local", "/Movies")
    s.update_task(t["id"], status="submitting")
    s.recover()
    assert s.task(t["id"])["status"] == "needs_review"


def test_task_claim_is_atomic(tmp_path):
    Store, _, _ = core()
    s = Store(tmp_path)
    s.enqueue("Test", "magnet:?xt=urn:btih:" + "ef" * 20, "local", "/Movies")
    assert s.claim() is not None
    assert Store(tmp_path).claim() is None


def test_quark_task_links_to_watchlist_by_id(tmp_path):
    Store, _, _ = core()
    s = Store(tmp_path)
    c = s.save_connection(
        {"name": "夸克", "kind": "quark", "config": {"cookie": "__puus=test", "root": "/Movies"}}
    )
    sub = s.save_subscription({"name": "Mine", "user_id": "example", "statuses": ["wish"], "auto_download": False})
    with s.write_db() as db:
        db.execute(
            "INSERT INTO watchlist(id,subscription_id,subject_id,title,year,status,last_search) "
            "VALUES ('wl-1',?, 'subject-1', '某部剧', 2024, 'waiting', 0)",
            (sub["id"],),
        )
    task = s.enqueue_quark(
        "某部剧 全集 4K", "https://pan.quark.cn/s/abcd", c["id"], "/Movies", watchlist_id="wl-1"
    )
    assert task["watchlist_id"] == "wl-1"
    wl = s.watchlist_item("wl-1")
    assert wl["status"] == "queued"
    assert wl["task_id"] == task["id"]

    # 同一分享重试/重新入队时仍保持关联
    again = s.enqueue_quark(
        "某部剧 全集 4K", "https://pan.quark.cn/s/abcd", c["id"], "/Movies", watchlist_id="wl-1"
    )
    assert again["id"] == task["id"]
    assert again["watchlist_id"] == "wl-1"
    assert s.watchlist_item("wl-1")["task_id"] == task["id"]

    with pytest.raises(ValueError, match="想看条目不存在"):
        s.enqueue_quark("别的", "https://pan.quark.cn/s/zzzz", c["id"], "/Movies", watchlist_id="wl-missing")


def test_quark_folder_reuses_title_without_share_hash(tmp_path):
    Store, _, _ = core()
    s = Store(tmp_path)
    c = s.save_connection(
        {"name": "夸克", "kind": "quark", "config": {"cookie": "__puus=test", "root": "/Movies"}}
    )
    first = s.enqueue_quark("某部剧 全集 4K", "https://pan.quark.cn/s/aaaa", c["id"], "/Movies")
    second = s.enqueue_quark("某部剧 全集 4K", "https://pan.quark.cn/s/bbbb", c["id"], "/Movies")
    assert first["folder"].startswith("/Movies/某部剧")
    assert " [" not in first["folder"]
    assert second["folder"] == first["folder"]
    assert first["id"] != second["id"]


def test_record_watch_search_closes_after_three_misses(tmp_path):
    Store, _, _ = core()
    s = Store(tmp_path)
    sub = s.save_subscription({"name": "Mine", "user_id": "example", "statuses": ["wish"], "auto_download": False})
    with s.write_db() as db:
        db.execute(
            "INSERT INTO watchlist(id,subscription_id,subject_id,title,year,status,last_search) "
            "VALUES ('wl-1',?, 'subject-1', '某部剧', 2024, 'waiting', 0)",
            (sub["id"],),
        )
    assert s.record_watch_search("wl-1", False)["status"] == "waiting"
    assert s.record_watch_search("wl-1", False)["miss_count"] == 2
    closed = s.record_watch_search("wl-1", False)
    assert closed["status"] == "not_found"
    assert closed["miss_count"] == 3

    # 再次找到片源后恢复 waiting 并清零计数
    reopened = s.record_watch_search("wl-1", True)
    assert reopened["status"] == "waiting"
    assert reopened["miss_count"] == 0

    # 手动搜索未命中立即闭环
    assert s.record_watch_search("wl-1", False, immediate_miss=True)["status"] == "not_found"
    assert s.watch_item("wl-1")["status"] == "waiting"
    assert s.watchlist_item("wl-1")["miss_count"] == 0
