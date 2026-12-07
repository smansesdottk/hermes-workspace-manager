import manager


def test_recreate_instance_containers(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(manager, "INSTANCES_DIR", str(tmp_path / "instances"))
    monkeypatch.setattr(manager, "DB_PATH", str(tmp_path / "panel.db"))
    manager.init_db()

    uid, _ = manager.create_user("budi", "password123", "user")
    slug = "inst-update"
    inst_dir = tmp_path / "instances" / slug
    inst_dir.mkdir(parents=True, exist_ok=True)
    compose_file = inst_dir / "compose.yaml"
    compose_file.write_text("services:\n  hermes:\n    image: test\n")

    with manager.db() as conn:
        conn.execute(
            """INSERT INTO instances(slug, owner_id, hermes_port, router_port, status,
                 dashboard_password, router_password, auth_secret, created_at, expires_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (slug, uid, 21200, 21201, "running", "p1", "p2", "sec", manager.now(), "lifetime")
        )

    calls = []
    def fake_compose(d, *args, **kw):
        calls.append(args)
        return {"ok": True, "out": "", "err": ""}

    monkeypatch.setattr(manager.docker_ops, "compose", fake_compose)
    monkeypatch.setattr(manager.docker_ops, "ps_one", lambda *_: True)

    res = manager.update_instance_containers(slug)
    assert res["ok"] is True
    # Harus menjalankan down lalu up -d untuk menerapkan image baru
    assert any("up" in c for c in calls)


def test_update_all_instances(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(manager, "INSTANCES_DIR", str(tmp_path / "instances"))
    monkeypatch.setattr(manager, "DB_PATH", str(tmp_path / "panel.db"))
    manager.init_db()

    uid, _ = manager.create_user("budi", "password123", "user")
    for s in ("inst1", "inst2"):
        d = tmp_path / "instances" / s
        d.mkdir(parents=True, exist_ok=True)
        (d / "compose.yaml").write_text("services:\n")
        with manager.db() as conn:
            conn.execute(
                """INSERT INTO instances(slug, owner_id, hermes_port, router_port, status,
                     dashboard_password, router_password, auth_secret, created_at, expires_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (s, uid, 21200, 21201, "running", "p1", "p2", "sec", manager.now(), "lifetime")
            )

    monkeypatch.setattr(manager.docker_ops, "compose", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(manager.docker_ops, "ps_one", lambda *_: True)

    res = manager.update_all_instances_containers()
    assert res["total"] == 2
    assert len(res["success"]) == 2


def test_selective_recreate_and_router_version_check(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(manager, "INSTANCES_DIR", str(tmp_path / "instances"))
    monkeypatch.setattr(manager, "DB_PATH", str(tmp_path / "panel.db"))
    manager.init_db()

    uid, _ = manager.create_user("budi2", "password123", "user")
    slug = "inst-sel"
    d = tmp_path / "instances" / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "compose.yaml").write_text("services:\n  hermes:\n    image: test\n")
    with manager.db() as conn:
        conn.execute(
            """INSERT INTO instances(slug, owner_id, hermes_port, router_port, status,
                 dashboard_password, router_password, auth_secret, created_at, expires_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (slug, uid, 21202, 21203, "running", "p1", "p2", "sec", manager.now(), "lifetime")
        )

    calls = []
    monkeypatch.setattr(manager.docker_ops, "compose", lambda _d, *args, **kw: calls.append(args) or {"ok": True})
    monkeypatch.setattr(manager.docker_ops, "ps_one", lambda *_: True)
    monkeypatch.setattr(manager, "get_instance_version_info", lambda _s: {"has_update": True, "hermes_update": False, "router_update": True})

    res = manager.update_instance_containers(slug)
    assert res["ok"] is True
    assert res["updated_services"] == ["9router"]
    assert ("up", "-d", "--no-deps", "--force-recreate", "9router") in calls
    assert not any("down" in c for c in calls)

    # Cek status async 9router & bulk update
    assert "running" in manager.get_router_seed_status()
    assert "running" in manager.get_bulk_update_status()
    assert "running" in manager.get_instance_update_status(slug)


def test_user_and_admin_update_endpoints_are_nonblocking_async(tmp_path, monkeypatch):
    import app as panel
    monkeypatch.setattr(manager, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(manager, "INSTANCES_DIR", str(tmp_path / "instances"))
    monkeypatch.setattr(manager, "DB_PATH", str(tmp_path / "panel.db"))
    manager.init_db()

    adm_id, _ = manager.create_user("adminx", "password123", "admin")
    uid, _ = manager.create_user("budix", "password123", "user")
    slug = "inst-async"
    d = tmp_path / "instances" / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "compose.yaml").write_text("services:\n  hermes:\n    image: test\n")
    with manager.db() as conn:
        conn.execute(
            """INSERT INTO instances(slug, owner_id, hermes_port, router_port, status,
                 dashboard_password, router_password, auth_secret, created_at, expires_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (slug, uid, 21204, 21205, "running", "p1", "p2", "sec", manager.now(), "lifetime")
        )

    monkeypatch.setattr(manager, "update_instance_containers", lambda s, progress_cb=None: {"ok": True, "updated_services": ["hermes"]})
    panel.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    with panel.app.test_client() as client:
        with client.session_transaction() as sess:
            sess["uid"] = uid
        r = client.post(f"/i/{slug}/action", data={"do": "update"}, headers={"X-Requested-With": "fetch"})
        assert r.status_code == 202
        assert r.json["ok"] is True
        assert r.json["running"] is True

        st = client.get(f"/i/{slug}/update-status")
        assert st.status_code == 200
        assert "running" in st.json

        with client.session_transaction() as sess:
            sess["uid"] = adm_id
        adm_r = client.post(f"/admin/instances/{slug}/update")
        assert adm_r.status_code == 302
