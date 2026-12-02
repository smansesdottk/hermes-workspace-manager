import io
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as panel
import docker_ops
import manager


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(manager, "INSTANCES_DIR", str(tmp_path / "instances"))
    monkeypatch.setattr(manager, "DB_PATH", str(tmp_path / "panel.db"))
    os.makedirs(tmp_path / "instances", exist_ok=True)
    manager.init_db()
    docker_ops.invalidate_instance_cache()
    manager._MODELS_CATALOG_CACHE.clear()
    panel._chat_rate_limits.clear()
    panel._request_rate_limits.clear()
    panel.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    yield tmp_path


def test_channels_returns_slim_payload_and_full_option(isolated_env, monkeypatch):
    inst = {"slug": "demo", "hermes_port": 21000, "dashboard_password": "secret"}
    monkeypatch.setattr(panel, "_owned_instance", lambda slug: ({"id": 1, "username": "owner"}, inst))
    huge_extra = "x" * 50000
    monkeypatch.setattr(
        panel,
        "_hermes_json",
        lambda *args: {
            "env_path": "/opt/data/.env",
            "platforms": [
                {"id": "telegram", "name": "Telegram", "enabled": True, "configured": True, "state": "connected", "schema": huge_extra},
                {"id": "whatsapp", "name": "WhatsApp", "enabled": False, "configured": False, "state": "disconnected", "schema": huge_extra},
            ],
        },
    )
    with panel.app.test_client() as client:
        slim_res = client.get("/i/demo/channels")
        assert slim_res.status_code == 200
        assert len(slim_res.get_data()) < 1000
        assert slim_res.json["platforms"][0]["state"] == "connected"
        assert "schema" not in slim_res.json["platforms"][0]

        full_res = client.get("/i/demo/channels?full=1")
        assert full_res.status_code == 200
        assert len(full_res.get_data()) > 50000


def test_models_catalog_probe_and_session_sync(isolated_env, monkeypatch):
    inst_dir = isolated_env / "instances" / "demo" / "hermes-data"
    inst_dir.mkdir(parents=True)
    (inst_dir / ".env").write_text("HERMES_CUSTOM_9ROUTER_20128_API_KEY=k-test\n")
    (inst_dir / "config.yaml").write_text("model:\n  default: oc/hy3-free\n")

    # Create sample state.db with an active session and an ended session
    conn = sqlite3.connect(str(inst_dir / "state.db"))
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, ended_at REAL, message_count INT, input_tokens INT, output_tokens INT, tool_call_count INT)")
    conn.execute("INSERT INTO sessions VALUES ('s1', 'oc/hy3-free', NULL, 4, 100, 50, 1)")
    conn.execute("INSERT INTO sessions VALUES ('s2', 'oc/hy3-free', 12345.0, 2, 20, 10, 0)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(manager, "get_instance_by_slug", lambda s: {"slug": "demo", "router_port": 21001})
    monkeypatch.setattr(panel, "_owned_instance", lambda s: ({"id": 1, "username": "owner"}, {"slug": "demo", "router_port": 21001}))

    class FakeResp:
        ok = True
        status_code = 200
        text = "{}"
        def json(self):
            return {"data": [{"id": "qd/qmodel_38max"}, {"id": "oc/hy3-free"}, {"id": "alicode-intl/qwen3.5-plus"}]}

    monkeypatch.setattr(manager.requests, "get", lambda *a, **kw: FakeResp())
    monkeypatch.setattr(manager.requests, "post", lambda *a, **kw: FakeResp())

    with panel.app.test_client() as client:
        cat = client.get("/i/demo/models/catalog")
        assert cat.status_code == 200
        assert cat.json["total"] == 3
        assert "qd" in cat.json["grouped"]

        probe = client.post("/i/demo/models/probe", json={"model": "qd/qmodel_38max"})
        assert probe.status_code == 200
        assert probe.json["ok"] is True

        qset = client.post("/i/demo/models/quick-set", json={"model": "qd/qmodel_38max"})
        assert qset.status_code == 200
        assert qset.json["sessions_synced"] == 1

    # Check state.db: only active session updated, ended session preserved
    conn = sqlite3.connect(str(inst_dir / "state.db"))
    rows = dict(conn.execute("SELECT id, model FROM sessions").fetchall())
    conn.close()
    assert rows["s1"] == "qd/qmodel_38max"
    assert rows["s2"] == "oc/hy3-free"


def test_stream_chat_and_telemetry(isolated_env, monkeypatch):
    inst_dir = isolated_env / "instances" / "demo" / "hermes-data"
    inst_dir.mkdir(parents=True)
    (inst_dir / ".env").write_text("HERMES_CUSTOM_9ROUTER_20128_API_KEY=k-test\n")
    (inst_dir / "config.yaml").write_text("model:\n  default: qd/qmodel_38max\n")

    conn = sqlite3.connect(str(inst_dir / "state.db"))
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, ended_at REAL, message_count INT, input_tokens INT, output_tokens INT, tool_call_count INT)")
    conn.execute("INSERT INTO sessions VALUES ('s1', 'qd/qmodel_38max', NULL, 5, 250, 120, 2)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(manager, "get_instance_by_slug", lambda s: {"slug": "demo", "router_port": 21001})
    monkeypatch.setattr(panel, "_owned_instance", lambda s: ({"id": 1, "username": "owner"}, {"slug": "demo", "router_port": 21001}))

    class FakeStreamResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def iter_lines(self, decode_unicode=True):
            yield 'data: {"choices":[{"delta":{"content":"Halo "}}]}'
            yield 'data: {"choices":[{"delta":{"content":"Pak!"}}]}'
            yield 'data: [DONE]'

    monkeypatch.setattr(manager.requests, "post", lambda *a, **kw: FakeStreamResp())

    with panel.app.test_client() as client:
        res = client.post("/i/demo/model/chat/stream", json={"message": "Hai"})
        assert res.status_code == 200
        body = res.get_data(as_text=True)
        assert '"delta": "Halo "' in body
        assert '"delta": "Pak!"' in body
        assert '"done": true' in body

        tel = client.get("/i/demo/telemetry")
        assert tel.status_code == 200
        assert tel.json["sessions_total"] == 1
        assert tel.json["input_tokens"] == 250


def test_memories_skills_workspace_and_snapshots(isolated_env, monkeypatch):
    inst_dir = isolated_env / "instances" / "demo" / "hermes-data"
    inst_dir.mkdir(parents=True)
    (inst_dir / "SOUL.md").write_text("Halo")

    monkeypatch.setattr(panel, "_owned_instance", lambda s: ({"id": 1, "username": "owner"}, {"slug": "demo"}))
    monkeypatch.setattr(manager, "instance_action", lambda s, a: {"ok": True})

    with panel.app.test_client() as client:
        # Memory save
        r1 = client.post("/i/demo/memories", data={"filename": "MEMORY.md", "content": "Fakta A"})
        assert r1.status_code == 302
        assert manager.get_instance_memories("demo")["MEMORY.md"] == "Fakta A"

        # Skill save, read, traversal block, delete
        r2 = client.post("/i/demo/skills/save", data={"skill_name": "uji-skill", "category": "sekolah", "content": "---\nname: uji-skill\n---\nIsi"})
        assert r2.status_code == 302
        skills = manager.list_instance_skills("demo")
        assert len(skills) == 1
        assert skills[0]["rel_path"] == "sekolah/uji-skill/SKILL.md"

        bad_read = client.get("/i/demo/skills/read?path=../../.env")
        assert bad_read.status_code == 400

        # Workspace file upload & download
        r3 = client.post("/i/demo/files/upload", data={"workspace_file": (io.BytesIO(b"hello world"), "catatan.txt")}, content_type="multipart/form-data")
        assert r3.status_code == 302
        assert len(manager.list_workspace_files("demo")) == 1
        dl = client.get("/i/demo/files/download/catatan.txt")
        assert dl.status_code == 200
        assert dl.data == b"hello world"

        # Snapshots: create 4 -> keep max 3
        for i in range(4):
            snap = manager.create_instance_snapshot("demo", reason=f"test{i}", keep=3)
            assert snap["ok"] is True
        snaps = manager.list_instance_snapshots("demo")
        assert len(snaps) <= 3

        # Modify file then rollback to newest snapshot
        (inst_dir / "SOUL.md").write_text("Berubah")
        rb = client.post(f"/i/demo/snapshots/restore/{snaps[0]['filename']}")
        assert rb.status_code == 302
        assert (inst_dir / "SOUL.md").read_text() == "Halo"


def test_public_request_and_admin_approval(isolated_env, monkeypatch):
    # Mock docker & router creation so approval runs purely offline
    monkeypatch.setattr(docker_ops, "compose", lambda *a, **kw: {"ok": True, "out": "", "err": "", "code": 0})
    monkeypatch.setattr(docker_ops, "ps_one", lambda *a, **kw: True)
    monkeypatch.setattr(docker_ops, "ensure_container_terminal_env", lambda *a, **kw: None)
    monkeypatch.setattr(manager, "_create_router_key", lambda *a, **kw: "mock-router-key")

    admin_id, _ = manager.create_user("superadmin", "password123", "admin")

    with panel.app.test_client() as client:
        res = client.post("/request-access", data={
            "name": "Ibu Ani",
            "contact": "08123456789",
            "desired_slug": "ani-ai",
            "plan_id": "starter",
            "notes": "Untuk kelas",
        })
        assert res.status_code == 302
        reqs = manager.list_instance_requests("pending")
        assert len(reqs) == 1
        req_id = reqs[0]["id"]

        with client.session_transaction() as sess:
            sess["uid"] = admin_id

        app_res = client.post(f"/admin/requests/{req_id}/approve", data={"plan": "1m"})
        assert app_res.status_code == 302
        assert manager.get_instance_by_slug("ani-ai") is not None
        assert len(manager.list_instance_requests("pending")) == 0
