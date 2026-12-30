import importlib.util


def setup(tmp_path, remote):
    assert importlib.util.find_spec("cinebridge.engine"), "durable job engine missing"
    from cinebridge.core import Store
    from cinebridge.engine import Engine

    s = Store(tmp_path)
    c = s.save_connection(
        {
            "name": "夸克",
            "kind": "quark",
            "config": {"cookie": "__puus=test", "root": "/Movies"},
        }
    )
    t = s.enqueue_quark("Test", "https://pan.quark.cn/s/abcd", c["id"], "/Movies")
    return s, Engine(s, downloader_factory=lambda c: remote), t


class Remote:
    def __init__(self):
        self.submissions = 0
        self.state = "downloading"
        self.files = []

    def prepare(self, folder):
        pass

    def submit(self, magnet, folder):
        self.submissions += 1

    def status(self, info_hash, folder):
        return {"status": self.state, "progress": 50}

    def media_files(self, folder):
        return self.files


def test_submit_then_verify_files_before_completion(tmp_path):
    remote = Remote()
    s, e, t = setup(tmp_path, remote)
    e.tick()
    assert s.task(t["id"])["status"] in ("submitted", "downloading")
    remote.state = "finished"
    e.tick()
    assert s.task(t["id"])["status"] == "downloaded"
    remote.files = [{"name": "Test.mkv", "path": "/Movies/Test/Test.mkv", "size": 100}]
    e.tick()
    assert s.task(t["id"])["status"] == "completed"
    assert remote.submissions == 1


def test_capacity_error_while_polling_marks_task_failed_for_manual_retry(tmp_path):
    from cinebridge.quark import QuarkCapacityError

    remote = Remote()
    s, e, t = setup(tmp_path, remote)
    e.tick()
    assert s.task(t["id"])["status"] in ("submitted", "downloading")

    def quota(*args):
        raise QuarkCapacityError("查询夸克转存进度失败：夸克网盘空间不足，请清理空间或扩容")

    remote.status_task = quota
    e.tick()
    failed = s.task(t["id"])
    assert failed["status"] == "failed"
    assert "夸克网盘空间不足" in failed["message"]
    assert remote.submissions == 1

    # 清理空间后手动重试：重新排队并再次提交
    s.update_task(t["id"], status="queued", progress=0, message="已安排重新提交")
    del remote.status_task
    e.tick()
    assert remote.submissions == 2
    assert s.task(t["id"])["status"] in ("submitted", "downloading")


def test_ambiguous_submission_never_automatically_resubmits(tmp_path):
    remote = Remote()

    def uncertain(*args):
        remote.submissions += 1
        raise TimeoutError("potential credential-bearing upstream error")

    remote.submit = uncertain
    remote.state = "unknown"
    s, e, t = setup(tmp_path, remote)
    e.tick()
    assert s.task(t["id"])["status"] == "needs_review"
    e.tick()
    assert remote.submissions == 1
    assert "credential-bearing" not in str(s.task(t["id"]))
    remote.state = "finished"
    remote.files = [{"name": "Test.mp4", "size": 100, "path": "/Movies/Test/Test.mp4"}]
    e.tick()
    assert s.task(t["id"])["status"] == "completed"


def test_subscription_baseline_and_new_item_dedup(tmp_path):
    remote = Remote()
    s, e, t = setup(tmp_path, remote)
    sub = s.save_subscription(
        {
            "name": "Mine",
            "user_id": "example",
            "statuses": ["wish"],
            "downloader_id": t["downloader_id"],
            "auto_download": False,
        }
    )
    e.ingest(sub["id"], [{"subject_id": "1", "title": "Old", "year": 2000}])
    assert s.watchlist()[0]["status"] == "baseline"
    e.ingest(
        sub["id"],
        [
            {"subject_id": "1", "title": "Old", "year": 2000},
            {"subject_id": "2", "title": "New", "year": 2020},
        ],
    )
    assert len(s.watchlist()) == 2
    assert next(x for x in s.watchlist() if x["subject_id"] == "2")["status"] == "waiting"
    assert len(s.tasks()) == 1


def test_watchlist_removes_item_after_two_missing_syncs(tmp_path):
    s, e, _ = setup(tmp_path, Remote())
    sub = s.save_subscription(
        {"name": "Mine", "user_id": "example", "statuses": ["wish"], "auto_download": False}
    )
    e.ingest(
        sub["id"],
        [{"subject_id": "1", "title": "One"}, {"subject_id": "2", "title": "Two"}],
    )
    assert {item["subject_id"] for item in s.watchlist()} == {"1", "2"}

    e.ingest(sub["id"], [{"subject_id": "1", "title": "One"}])
    assert {item["subject_id"] for item in s.watchlist()} == {"1", "2"}
    assert "下次同步确认后移除" in s.subscription(sub["id"])["message"]

    e.ingest(sub["id"], [{"subject_id": "1", "title": "One"}])
    assert {item["subject_id"] for item in s.watchlist()} == {"1"}
    assert "已移除 1 部" in s.subscription(sub["id"])["message"]


def test_watchlist_pending_removal_clears_when_item_returns(tmp_path):
    s, e, _ = setup(tmp_path, Remote())
    sub = s.save_subscription(
        {"name": "Mine", "user_id": "example", "statuses": ["wish"], "auto_download": False}
    )
    two_items = [{"subject_id": "1", "title": "One"}, {"subject_id": "2", "title": "Two"}]
    e.ingest(sub["id"], two_items)
    e.ingest(sub["id"], [{"subject_id": "1", "title": "One"}])
    e.ingest(sub["id"], two_items)
    assert {item["subject_id"] for item in s.watchlist()} == {"1", "2"}
    assert s.subscription(sub["id"]).get("pending_removals") in (None, {})


def test_watchlist_keeps_items_when_sync_is_truncated(tmp_path):
    s, e, _ = setup(tmp_path, Remote())
    sub = s.save_subscription(
        {"name": "Mine", "user_id": "example", "statuses": ["wish"], "auto_download": False}
    )
    e.ingest(
        sub["id"],
        [{"subject_id": "1", "title": "One"}, {"subject_id": "2", "title": "Two"}],
    )
    truncated = {"visible": 1, "declared": 2, "visibility_gap": True, "truncated": True}
    e.ingest(sub["id"], [{"subject_id": "1", "title": "One"}], snapshot=truncated)
    e.ingest(sub["id"], [{"subject_id": "1", "title": "One"}], snapshot=truncated)
    assert {item["subject_id"] for item in s.watchlist()} == {"1", "2"}


def test_visible_baseline_never_auto_downloads_old_items_that_reappear(tmp_path):
    s, e, t = setup(tmp_path, Remote())
    sub = s.save_subscription({"name": "Mine", "auto_download": True})
    e.ingest(
        sub["id"],
        [{"subject_id": "1", "title": "Old"}],
        snapshot={"visible": 1, "declared": 3, "visibility_gap": True},
    )
    baseline_date = s.subscription(sub["id"])["baseline_date"]
    e.ingest(
        sub["id"],
        [
            {"subject_id": "2", "title": "Restored", "marked_date": "2000-01-01"},
            {"subject_id": "3", "title": "Unknown"},
            {"subject_id": "4", "title": "Today", "marked_date": baseline_date},
            {"subject_id": "5", "title": "Future", "marked_date": "2099-01-01"},
        ],
    )
    states = {i["subject_id"]: i["status"] for i in s.watchlist()}
    assert states == {
        "1": "baseline",
        "2": "baseline",
        "3": "needs_review",
        "4": "needs_review",
        "5": "waiting",
    }
    assert "公开可见" in s.subscription(sub["id"])["message"]


def test_zip_archive_counts_as_completed(tmp_path):
    remote = Remote()
    remote.scan_files = lambda folder: {"media": ["/Movies/Test/Test.zip"], "other": ["/Movies/Test/cover.jpg"]}
    s, e, t = setup(tmp_path, remote)
    e.tick()
    remote.state = "finished"
    e.tick()
    e.tick()
    assert s.task(t["id"])["status"] == "completed"


def test_folder_with_only_non_media_files_fails_for_manual_search(tmp_path):
    remote = Remote()
    remote.scan_files = lambda folder: {"media": [], "other": ["/Movies/Test/cover.jpg", "/Movies/Test/a.jpg"]}
    s, e, t = setup(tmp_path, remote)
    e.tick()
    remote.state = "finished"
    e.tick()
    assert s.task(t["id"])["status"] == "downloaded"
    e.tick()
    e.tick()
    failed = s.task(t["id"])
    assert failed["status"] == "failed"
    assert ".jpg" in failed["message"]
    assert "手动搜索" in failed["message"]


def test_watch_search_misses_close_as_not_found(tmp_path):
    remote = Remote()
    s, e, t = setup(tmp_path, remote)
    sub = s.save_subscription(
        {
            "name": "Mine",
            "user_id": "example",
            "statuses": ["wish"],
            "downloader_id": t["downloader_id"],
            "auto_download": True,
        }
    )
    e.ingest(sub["id"], [{"subject_id": "0", "title": "旧片"}])
    e.ingest(sub["id"], [{"subject_id": "0", "title": "旧片"}, {"subject_id": "1", "title": "找不到的片", "year": 2024}])
    wl = next(w for w in s.watchlist() if w["subject_id"] == "1")
    assert wl["status"] == "waiting"
    e.search = lambda q, provider=None: {"items": [], "errors": []}
    for i in range(3):
        with s.write_db() as db:
            db.execute("UPDATE watchlist SET last_search=0 WHERE id=?", (wl["id"],))
        e._search_waiting_inner()
        cur = s.watchlist_item(wl["id"])
        assert cur["miss_count"] == i + 1
        assert cur["status"] == ("not_found" if i == 2 else "waiting")
