"""Isolated network acceptance: PanSou HTTP catalog -> API -> Quark transfer -> library."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from cinebridge.app import create_app


def test_catalog_to_library_survives_restart_without_duplicate(tmp_path):
    share_url = "https://pan.quark.cn/s/testshare"
    passcode = "1234"

    class Pansou(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/api/search":
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(
                {
                    "merged_by_type": {
                        "quark": [
                            {
                                "url": share_url,
                                "password": passcode,
                                "note": "Independent Test Film 2026 2160p",
                                "source": "test",
                            }
                        ]
                    }
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Pansou)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    state = {"submitted": 0, "done": False, "folder": ""}

    class FakeQuark:
        def prepare(self, folder):
            state["folder"] = folder

        def submit(self, target, folder):
            state["submitted"] += 1
            state["folder"] = folder
            return "remote-1"

        def status_task(self, task):
            if not state["done"]:
                return {"status": "downloading", "progress": 50}
            return {"status": "finished", "progress": 100}

        def media_files(self, folder):
            return ["film.mkv"] if state["done"] else []

        def close(self):
            pass

    try:
        app = create_app(tmp_path, worker=False, use_default_source=False)
        store = app.state.store
        store.save_connection(
            {"name": "PanSou", "kind": "pansou", "config": {"url": f"http://127.0.0.1:{server.server_port}"}}
        )
        quark = store.save_connection(
            {
                "name": "夸克",
                "kind": "quark",
                "config": {"cookie": "__puus=test", "root": "/Cue影音"},
            }
        )
        store.set_setting("mode", "quark")
        sub = store.save_subscription(
            {
                "name": "Fixture watchlist",
                "user_id": "example",
                "auto_download": True,
                "downloader_id": quark["id"],
            }
        )
        engine = app.state.engine
        engine.downloader_factory = lambda c: FakeQuark()
        engine.ingest(sub["id"], [{"subject_id": "old", "title": "Historical"}])
        engine.search_waiting()
        assert store.tasks() == []
        added = [{"subject_id": "new", "title": "Independent Test Film", "year": 2026}]
        engine.ingest(sub["id"], added)
        engine.search_waiting()
        engine.ingest(sub["id"], added)
        engine.search_waiting()
        jobs = store.tasks()
        assert len(jobs) == 1
        job = jobs[0]
        engine.tick()
        assert store.task(job["id"])["status"] in ("submitted", "downloading")

        state["done"] = True
        restarted = create_app(tmp_path, worker=False, use_default_source=False)
        restarted.state.engine.downloader_factory = lambda c: FakeQuark()
        restarted.state.store.recover()
        restarted.state.engine.tick()
        client = TestClient(restarted)
        library = client.get("/api/library").json()
        assert len(library) == 1
        assert library[0]["files"] == ["film.mkv"]
        assert library[0]["id"] == job["id"]
        assert state["submitted"] == 1
    finally:
        server.shutdown()
        server.server_close()
