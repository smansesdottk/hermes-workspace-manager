#!/usr/bin/env python3
"""manager.py — logika bisnis: DB user/instance, render compose, lifecycle.

Semua operasi Docker melewati docker_ops.py (allowlist). Tidak ada shell.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import current_app

import docker_ops

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCES_DIR = os.path.join(BASE_DIR, "instances")
DB_PATH = os.path.join(BASE_DIR, "panel.db")


def _resolve_default_hermes_image() -> str:
    env_img = os.environ.get("DM_HERMES_IMAGE")
    if env_img:
        return env_img
    if docker_ops.has_image("local/hermes-agent-dockerman:latest"):
        return "local/hermes-agent-dockerman:latest"
    return "nousresearch/hermes-agent:latest"


def _resolve_default_router_image() -> str:
    return os.environ.get("DM_ROUTER_IMAGE", "decolua/9router:latest")


HERMES_IMAGE = _resolve_default_hermes_image()
ROUTER_IMAGE = _resolve_default_router_image()
DEFAULT_LIMITS = ("1.00", "1500m", "8G")  # CPU, RAM, writable layer
# Batas atas pemindaian port berpasangan (hermes, router).
PORT_SCAN_CEILING = 29998

COMPOSE_TEMPLATE = """services:
  hermes:
    image: {hermes_image}
    container_name: dockerman-{slug}-hermes
    restart: unless-stopped
    ports:
      - "127.0.0.1:{hermes_port}:9119"
    volumes:
      - ./hermes-data:/opt/data
    environment:
      HERMES_UID: "1000"
      HERMES_GID: "1000"
      HERMES_DASHBOARD: "true"
      HERMES_DASHBOARD_BASIC_AUTH_USERNAME: admin
      HERMES_DASHBOARD_BASIC_AUTH_PASSWORD: "{dash_password}"
      HERMES_DASHBOARD_BASIC_AUTH_SECRET: "{auth_secret}"
      HERMES_PYTHON: "/opt/hermes/.venv/bin/python"
    command: ["gateway", "run"]
    cpus: '{cpu_limit}'
    mem_limit: {memory_limit}
    pids_limit: 256
    networks: [n_{slug}]

  9router:
    image: {router_image}
    container_name: dockerman-{slug}-9router
    restart: unless-stopped
    ports:
      - "127.0.0.1:{router_port}:20128"
    volumes:
      - ./9router-data:/app/data
    environment:
      DATA_DIR: /app/data
      PORT: "20128"
      HOSTNAME: "0.0.0.0"
      NODE_ENV: production
      INITIAL_PASSWORD: "{router_password}"
    mem_limit: 700m
    pids_limit: 128
    networks: [n_{slug}]

networks:
  n_{slug}:
    name: dm-net-{slug}
"""


def db() -> sqlite3.Connection:
    # DB memuat password layanan; pastikan owner-only
    if os.path.exists(DB_PATH):
        try:
            os.chmod(DB_PATH, 0o600)
        except OSError:
            pass
    conn = sqlite3.connect(DB_PATH, timeout=60.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=60000")
    except Exception:
        pass
    return conn



def init_db():
    with db() as c:
        c.executescript(
            """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  username TEXT UNIQUE NOT NULL COLLATE NOCASE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('admin','user')),
  is_active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS instances(
  id INTEGER PRIMARY KEY,
  slug TEXT UNIQUE NOT NULL,
  owner_id INTEGER NOT NULL REFERENCES users(id),
  hermes_port INTEGER NOT NULL,
  router_port INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'created',
  dashboard_password TEXT NOT NULL,
  router_password TEXT NOT NULL,
  auth_secret TEXT NOT NULL,
  created_at TEXT NOT NULL,
  hermes_url TEXT NOT NULL DEFAULT '',
  router_url TEXT NOT NULL DEFAULT '',
  cpu_limit TEXT NOT NULL DEFAULT '1.00',
  memory_limit TEXT NOT NULL DEFAULT '1500m',
  storage_limit TEXT NOT NULL DEFAULT '8G',
  expires_at TEXT NOT NULL DEFAULT 'lifetime'
);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS pricing_plans(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  badge TEXT NOT NULL DEFAULT '',
  original_price INTEGER NOT NULL,
  promo_price INTEGER NOT NULL,
  period TEXT NOT NULL DEFAULT '/bulan',
  stock INTEGER NOT NULL DEFAULT 10,
  is_active INTEGER NOT NULL DEFAULT 1,
  features_json TEXT NOT NULL DEFAULT '[]',
  order_num INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS instance_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  contact TEXT NOT NULL,
  desired_slug TEXT NOT NULL,
  plan_id TEXT NOT NULL DEFAULT 'starter',
  notes TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
  created_at TEXT NOT NULL,
  reviewed_at TEXT NOT NULL DEFAULT '',
  reviewed_by TEXT NOT NULL DEFAULT '',
  review_note TEXT NOT NULL DEFAULT ''
);
"""
        )
        # Inisialisasi default 3 paket jika tabel kosong
        plan_count = c.execute("SELECT COUNT(*) as count FROM pricing_plans").fetchone()["count"]
        if plan_count == 0:
            import json
            default_plans = [
                (
                    "starter",
                    "Starter Community",
                    "Paling Hemat",
                    100000,
                    50000,
                    "/bulan",
                    15,
                    1,
                    json.dumps([
                        "1 Dedicated Instance Hermes + 9Router pribadi",
                        "Integrasi WhatsApp (Self-Chat / Bot) & Telegram Bot",
                        "Provider Bawaan Gratis: OpenCode, Muse-Spark, HY3-Free, Qwen-Free",
                        "Bebas pasang API Key pribadi / OAuth (OpenAI, Claude, DeepSeek, Gemini, dll) untuk kecerdasan maksimal tanpa batas",
                        "Live Web Test Chat + Memory Multi-Turn Conversation",
                        "Editor Persona SOUL.md & 1-Klik Backup/Restore Data",
                        "Alokasi Resource: 1.0 CPU · 1.5 GB RAM · Kuota 8 GB"
                    ]),
                    1
                ),
                (
                    "pro_gemini",
                    "Pro Multimodel (Gemini & Qwen)",
                    "Populer & Cerdas",
                    300000,
                    150000,
                    "/bulan",
                    8,
                    1,
                    json.dumps([
                        "Semua fitur & kapabilitas di Paket Starter Community",
                        "Akses Terintegrasi Model API Google Gemini & Qwen (Latest Release)",
                        "Bebas hubungkan API Key mandiri / OAuth provider premium tambahan kapan saja",
                        "Konteks Penalaran Panjang & Analisis Dokumen Multi-Format",
                        "Riset Web Real-time Cepat & Otomasi Jadwal Tugas Harian",
                        "Prioritas Jalur 9Router Gateway Tanpa Antrean",
                        "Alokasi Resource Dioptimasi: 1.5 CPU · 2.0 GB RAM"
                    ]),
                    2
                ),
                (
                    "ultimate_claude",
                    "Ultimate Claude Power",
                    "Kekuatan Penuh (Coding & Agent)",
                    800000,
                    400000,
                    "/bulan",
                    5,
                    1,
                    json.dumps([
                        "Semua fitur & kapabilitas di Paket Pro Multimodel",
                        "Akses Penuh Model Unggulan Anthropic Claude (Latest Release)",
                        "Dukungan Penuh Custom API / OAuth Multi-Provider berbayar dengan fleksibilitas tertinggi",
                        "Kemampuan Eksekusi Kode Terminal Linux & Debugging Kompleks",
                        "Otonom Multi-Step Agentic Tool Use (Web, Terminal, Code, Files)",
                        "Cron Job Otomatis & Pemantauan Sistem 24/7 Terjadwal",
                        "Alokasi Resource Maksimal: 2.0 CPU · 3.0 GB RAM · Priority Support"
                    ]),
                    3
                )
            ]
            c.executemany(
                """INSERT INTO pricing_plans(id, name, badge, original_price, promo_price, period, stock, is_active, features_json, order_num)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                default_plans
            )

        # Buat akun admin default pada instalasi baru (non-pytest)
        user_count = c.execute("SELECT COUNT(*) as count FROM users").fetchone()["count"]
        if user_count == 0 and not os.environ.get("PYTEST_CURRENT_TEST"):
            from werkzeug.security import generate_password_hash
            c.execute(
                "INSERT INTO users (username, password_hash, role, is_active, created_at) VALUES (?, ?, 'admin', 1, ?)",
                ("admin", generate_password_hash("admin123"), now()),
            )
            print("\n [INFO] Akun Administrator Default Dibuat: admin / admin123 (segera ganti setelah login)\n")

        # Migrasi ringan untuk database yang dibuat sebelum kolom tunnel/plan ada.
        columns = {r["name"] for r in c.execute("PRAGMA table_info(instances)")}
        for name, default in (("hermes_url", "''"), ("router_url", "''"),
                              ("cpu_limit", "'1.00'"), ("memory_limit", "'1500m'"),
                              ("storage_limit", "'8G'"), ("expires_at", "'lifetime'")):
            if name not in columns:
                c.execute(f"ALTER TABLE instances ADD COLUMN {name} TEXT NOT NULL DEFAULT {default}")



def calculate_expiry(plan: str, custom_days: int = 0) -> str:
    """Hitung tanggal kedaluwarsa ISO UTC berdasarkan paket berlangganan."""
    plan = str(plan or "lifetime").strip().lower()
    if plan in ("lifetime", "forever", "unlimited"):
        return "lifetime"
        
    now_dt = datetime.now(timezone.utc)
    if plan in ("expired", "lock", "locked"):
        # Langsung kedaluwarsa (1 hari lalu)
        return (now_dt - timedelta(days=1)).isoformat()
    elif plan == "1d":
        exp = now_dt + timedelta(days=1)
    elif plan == "2d":
        exp = now_dt + timedelta(days=2)
    elif plan == "3d":
        exp = now_dt + timedelta(days=3)
    elif plan == "7d":
        exp = now_dt + timedelta(days=7)
    elif plan in ("30d", "1m"):
        exp = now_dt + timedelta(days=30)
    elif plan == "3m":
        exp = now_dt + timedelta(days=90)
    elif plan == "6m":
        exp = now_dt + timedelta(days=180)
    elif plan == "1y":
        exp = now_dt + timedelta(days=365)
    elif plan == "custom" and custom_days > 0:
        exp = now_dt + timedelta(days=custom_days)
    elif plan.endswith("m") and plan[:-1].isdigit():
        months = int(plan[:-1])
        exp = now_dt + timedelta(days=months * 30)
    elif plan.endswith("d") and plan[:-1].isdigit():
        days = int(plan[:-1])
        exp = now_dt + timedelta(days=days)
    else:
        return "lifetime"
    return exp.isoformat()



def is_instance_expired(expires_at: str) -> bool:
    """Cek apakah masa berlaku instance sudah habis."""
    if not expires_at or expires_at == "lifetime":
        return False
    try:
        exp_dt = datetime.fromisoformat(expires_at)
        now_dt = datetime.now(timezone.utc)
        return now_dt > exp_dt
    except Exception:
        return False


def get_expiry_info(expires_at: str) -> dict:
    """Ambil informasi status kedaluwarsa, sisa hari, dan flag peringatan (3 hari sebelum habis)."""
    if not expires_at or expires_at == "lifetime":
        return {"is_expired": False, "is_lifetime": True, "label": "Lifetime (Selamanya)", "warning": False, "days_left": 9999}
    try:
        exp_dt = datetime.fromisoformat(expires_at)
        now_dt = datetime.now(timezone.utc)
        delta = exp_dt - now_dt
        days_left = delta.days
        hours_left = int(delta.total_seconds() // 3600)
        
        if delta.total_seconds() <= 0:
            return {
                "is_expired": True, "is_lifetime": False,
                "label": "Kedaluwarsa", "warning": True, "days_left": 0,
                "exp_date": exp_dt.strftime("%d %b %Y %H:%M UTC")
            }
            
        warning = days_left <= 3
        if days_left > 0:
            label = f"Sisa {days_left} hari ({exp_dt.strftime('%d %b %Y')})"
        else:
            label = f"Sisa {hours_left} jam ({exp_dt.strftime('%d %b %Y %H:%M')})"
            
        return {
            "is_expired": False, "is_lifetime": False,
            "label": label, "warning": warning, "days_left": days_left,
            "exp_date": exp_dt.strftime("%d %b %Y")
        }
    except Exception:
        return {"is_expired": False, "is_lifetime": True, "label": "Lifetime", "warning": False, "days_left": 9999}



# Zona Waktu Makassar (WITA, UTC+8)
WITA = timezone(timedelta(hours=8), name="WITA")


def now() -> str:
    return datetime.now(WITA).isoformat(timespec="seconds")



def audit(actor: str, action: str, detail: str = ""):
    with db() as c:
        c.execute("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)",
                  (now(), actor, action, detail[:500]))


# ---------- users ----------

def create_user(username: str, password: str | None, role: str) -> tuple[int, str]:
    from werkzeug.security import generate_password_hash
    if role not in ("admin", "user"):
        raise ValueError("role tidak valid")
    username = username.strip().lower()
    if not re.match(r"^[a-z][a-z0-9_.-]{1,31}$", username):
        raise ValueError("username tidak valid (a-z, angka, titik, garis)")
    password = password or secrets.token_urlsafe(10)
    if len(password) < 8:
        raise ValueError("password minimal 8 karakter")
    h = generate_password_hash(password)
    with db() as c:
        cur = c.execute(
            "INSERT INTO users(username,password_hash,role,is_active,created_at) VALUES(?,?,?,1,?)",
            (username, h, role, now()))
        return cur.lastrowid, password


def set_user_active(user_id: int, active: bool):
    with db() as c:
        c.execute("UPDATE users SET is_active=? WHERE id=?", (1 if active else 0, user_id))


def set_password(user_id: int, password: str) -> None:
    from werkzeug.security import generate_password_hash
    if len(password) < 8:
        raise ValueError("password minimal 8 karakter")
    with db() as c:
        c.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password), user_id))


def reset_password(user_id: int) -> str:
    pw = secrets.token_urlsafe(10)
    set_password(user_id, pw)
    return pw


def list_users() -> list[dict]:
    """Daftar satu baris per akun, lengkap dengan instance miliknya untuk UI admin aman."""
    with db() as c:
        rows = [dict(r) for r in c.execute(
            """SELECT u.id, u.username, u.role, u.is_active, u.created_at,
                      GROUP_CONCAT(i.slug, ', ') as slugs,
                      COUNT(i.id) as instance_count
               FROM users u
               LEFT JOIN instances i ON i.owner_id=u.id
               GROUP BY u.id
               ORDER BY u.id"""
        ).fetchall()]
        owned = c.execute(
            "SELECT owner_id, slug, status, expires_at FROM instances ORDER BY owner_id, id"
        ).fetchall()

    by_owner: dict[int, list[dict]] = {}
    for instance in owned:
        item = dict(instance)
        item["expiry"] = get_expiry_info(item.get("expires_at", "lifetime"))
        by_owner.setdefault(item["owner_id"], []).append(item)
    for user in rows:
        user["instances_owned"] = by_owner.get(user["id"], [])
    return rows



def get_user(username: str) -> dict | None:
    with db() as c:
        r = c.execute("SELECT * FROM users WHERE username=? AND is_active=1", (username.lower(),)).fetchone()
    return dict(r) if r else None


def delete_user(uid: int) -> dict:
    """Hapus user secara TUNTAS dan aman:
    1. Tolak jika user tak ada, admin aktif terakhir, atau masih punya instance
       yang gagal dibersihkan dari Docker.
    2. Untuk tiap instance: compose down -v --remove-orphans (kontainer+jaringan+
       volume), hapus folder data, hapus baris DB.
    3. Terakhir hapus baris user. Gagal di tengah = tidak ada perubahan DB
       (urutan: Docker -> file -> DB), jadi tidak ada user yatim tanpa data.
    """
    with db() as c:
        row = c.execute("SELECT id,username,role,is_active FROM users WHERE id=?",
                        (uid,)).fetchone()
        if not row:
            raise ValueError("user tidak ditemukan")
        if row["role"] == "admin" and row["is_active"]:
            aktif = c.execute(
                "SELECT COUNT(*) n FROM users WHERE role='admin' AND is_active=1"
            ).fetchone()["n"]
            if aktif <= 1:
                raise ValueError("tidak bisa menghapus admin terakhir yang aktif")
        owned = [dict(r) for r in c.execute(
            "SELECT slug FROM instances WHERE owner_id=?", (uid,)).fetchall()]

    removed: list[str] = []
    for inst in owned:
        destroy_instance(inst["slug"], wipe_data=True)
        removed.append(inst["slug"])

    with db() as c:
        c.execute("DELETE FROM users WHERE id=?", (uid,))
    return {"username": row["username"], "removed_instances": removed}


# ---------- cron jobs management ----------

def _cron_jobs_file(slug: str) -> str:
    return os.path.join(instance_dir(slug), "hermes-data", "cron", "jobs.json")


def _cron_executions_db(slug: str) -> str:
    return os.path.join(instance_dir(slug), "hermes-data", "cron", "executions.db")


def list_instance_cron_jobs(slug: str) -> list[dict]:
    """Membaca daftar tugas terjadwal (cron jobs) milik instance."""
    path = _cron_jobs_file(slug)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            jobs = data.get("jobs", [])
            
        # Perkaya dengan info eksekusi terbaru jika executions.db ada
        db_path = _cron_executions_db(slug)
        if os.path.exists(db_path) and jobs:
            try:
                conn = sqlite3.connect(db_path, timeout=5.0)
                conn.row_factory = sqlite3.Row
                c = conn.cursor()
                for j in jobs:
                    jid = j.get("id")
                    if jid:
                        last = c.execute(
                            "SELECT status, started_at, finished_at, error FROM executions WHERE job_id=? ORDER BY claimed_at DESC LIMIT 1",
                            (jid,)
                        ).fetchone()
                        if last:
                            j["last_exec_status"] = last["status"]
                            j["last_exec_time"] = last["finished_at"] or last["started_at"]
                            j["last_exec_error"] = last["error"]
                conn.close()
            except Exception:
                pass
        return jobs
    except Exception:
        return []


def toggle_instance_cron_job(slug: str, job_id: str, enable: bool) -> dict:
    """Mengaktifkan (resume) atau menonaktifkan (pause) tugas terjadwal."""
    path = _cron_jobs_file(slug)
    if not os.path.exists(path):
        return {"ok": False, "error": "File konfigurasi cron tidak ditemukan"}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        jobs = data.get("jobs", [])
        target = None
        for j in jobs:
            if j.get("id") == job_id:
                j["enabled"] = bool(enable)
                j["state"] = "scheduled" if enable else "paused"
                target = j
                break
        if not target:
            return {"ok": False, "error": f"Job '{job_id}' tidak ditemukan"}
        data["updated_at"] = now()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return {"ok": True, "job": target}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def delete_instance_cron_job(slug: str, job_id: str) -> dict:
    """Menghapus tugas terjadwal dari instance."""
    path = _cron_jobs_file(slug)
    if not os.path.exists(path):
        return {"ok": False, "error": "File konfigurasi cron tidak ditemukan"}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        jobs = data.get("jobs", [])
        orig_len = len(jobs)
        jobs = [j for j in jobs if j.get("id") != job_id]
        if len(jobs) == orig_len:
            return {"ok": False, "error": f"Job '{job_id}' tidak ditemukan"}
        data["jobs"] = jobs
        data["updated_at"] = now()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def create_instance_cron_job(slug: str, name: str, schedule: str, prompt: str, deliver: str = "origin") -> dict:
    """Membuat tugas terjadwal baru di dalam instance."""
    cron_dir = os.path.join(instance_dir(slug), "hermes-data", "cron")
    os.makedirs(cron_dir, exist_ok=True)
    path = _cron_jobs_file(slug)
    data = {"jobs": [], "updated_at": now()}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            pass

    import uuid
    job_id = f"job_{uuid.uuid4().hex[:8]}"
    new_job = {
        "id": job_id,
        "name": name.strip() or f"Tugas {job_id}",
        "schedule": schedule.strip(),
        "schedule_display": schedule.strip(),
        "prompt": prompt.strip(),
        "state": "scheduled",
        "enabled": True,
        "deliver": deliver.strip() or "origin",
        "created_at": now(),
        "next_run_at": None,
        "last_run_at": None,
        "last_status": None,
    }
    data.setdefault("jobs", []).append(new_job)
    data["updated_at"] = now()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return {"ok": True, "job": new_job}


def used_ports() -> set[int]:
    with db() as c:
        rows = c.execute("SELECT hermes_port, router_port FROM instances").fetchall()
    # port panel & host yang sudah terpakai di luar panel juga dihormati via reserved list
    reserved = set(range(5000, 5010)) | {20128, 20129, 9119, 9120}
    ports = reserved
    for r in rows:
        ports |= {r["hermes_port"], r["router_port"]}
    return ports


def _port_free(port: int) -> bool:
    """Cek port benar-benar bebas di host (tidak cukup cek DB saja)."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def next_ports(count: int = 2) -> tuple[int, int]:
    """Cari dua port bebas mulai 21000 (cek DB + bind host).

    Dipindai sampai PORT_SCAN_CEILING; melebihi itu dianggap host penuh
    (bukan loop tanpa batas)."""
    used = used_ports()
    base = 21000
    while base <= PORT_SCAN_CEILING:
        if base not in used and base + 1 not in used and _port_free(base) and _port_free(base + 1):
            return base, base + 1
        base += 2
    raise RuntimeError("tidak ada pasangan port bebas (rentas 21000 habis)")


TUNNEL_RE = re.compile(r"^https://[a-z0-9-.]+(\.trycloudflare\.com|\.hermesku\.my\.id)$")


def validate_resource_limits(cpu: str, memory: str, storage: str) -> tuple[str, str, str]:
    """Allow a small, safe admin-controlled resource envelope."""
    try:
        cpu_value = float(cpu)
    except (TypeError, ValueError):
        raise ValueError("batas CPU tidak valid")
    if not 0.25 <= cpu_value <= 4:
        raise ValueError("CPU harus 0.25 sampai 4.00 core")
    memory = str(memory).strip().lower()
    storage = str(storage).strip().upper()
    if not re.fullmatch(r"(?:512|[1-9]\d*)m|(?:[1-9]\d*)g", memory):
        raise ValueError("RAM gunakan MB/GB, contoh 1500m atau 2g")
    if not re.fullmatch(r"(?:[2-9]|[1-9]\d+)G", storage):
        raise ValueError("storage gunakan GB, minimum 2G")
    return f"{cpu_value:.2f}", memory, storage


def validate_tunnel_url(url: str) -> str:
    if not isinstance(url, str) or not TUNNEL_RE.match(url):
        raise ValueError("URL Quick Tunnel tidak valid")
    return url


def set_tunnel_url(slug: str, service: str, url: str) -> None:
    """Simpan URL aktif, hanya dari supervisor untuk service yang diketahui."""
    if service not in ("hermes", "9router"):
        raise ValueError("service tunnel tidak valid")
    url = validate_tunnel_url(url)
    column = "hermes_url" if service == "hermes" else "router_url"
    with db() as c:
        c.execute(f"UPDATE instances SET {column}=? WHERE slug=?", (url, slug))


def get_instance_by_slug(slug: str) -> dict | None:
    with db() as c:
        r = c.execute("SELECT * FROM instances WHERE slug=?", (slug,)).fetchone()
    return dict(r) if r else None


def get_instance_for_user(slug: str, user_id: int, is_admin: bool) -> dict | None:
    inst = get_instance_by_slug(slug)
    if not inst:
        return None
    if not is_admin and inst["owner_id"] != user_id:
        return None
    return inst


def instance_dir(slug: str) -> str:
    return os.path.join(INSTANCES_DIR, slug)


def _create_router_key(router_port: int, router_password: str, slug: str) -> str:
    """Create a fresh key through this router's authenticated local API."""
    base = f"http://127.0.0.1:{router_port}"
    client = requests.Session()
    for _ in range(30):
        try:
            login = client.post(f"{base}/api/auth/login", json={"password": router_password}, timeout=3)
            if login.ok:
                response = client.post(f"{base}/api/keys", json={"name": f"Hermes {slug}"}, timeout=8)
                key = response.json().get("key") if response.ok else None
                if isinstance(key, str) and key:
                    return key
        except requests.RequestException:
            pass
        time.sleep(1)
    raise RuntimeError("9Router belum siap membuat API key instance")


def create_instance(slug: str, owner_id: int, dash_password: str | None = None,
                    limits: tuple[str, str, str] = DEFAULT_LIMITS,
                    expires_at: str = "lifetime") -> dict:
    """Buat stack bersih: folder data kosong + compose + up -d."""
    if dash_password is not None and len(dash_password) < 8:
        raise ValueError("password Hermes minimal 8 karakter")
    cpu_limit, memory_limit, storage_limit = validate_resource_limits(*limits)
    slug = docker_ops.validate_slug(slug)
    if get_instance_by_slug(slug):
        raise ValueError(f"instance '{slug}' sudah ada")
    d = instance_dir(slug)
    os.makedirs(os.path.join(d, "hermes-data"), exist_ok=True)
    os.makedirs(os.path.join(d, "9router-data"), exist_ok=True)
    hp, rp = next_ports()
    ctx = {
        "slug": slug,
        "hermes_image": HERMES_IMAGE,
        "router_image": ROUTER_IMAGE,
        "hermes_port": hp,
        "router_port": rp,
        "dash_password": dash_password or secrets.token_urlsafe(8),
        "router_password": secrets.token_urlsafe(8),
        "router_api_key": secrets.token_urlsafe(32),
        "auth_secret": secrets.token_urlsafe(32),
        "cpu_limit": cpu_limit,
        "memory_limit": memory_limit,
        "storage_limit": storage_limit,
    }
    compose_text = COMPOSE_TEMPLATE.format(**ctx)
    with open(os.path.join(d, "compose.yaml"), "w") as f:
        f.write(compose_text)
    with open(os.path.join(d, "hermes-data", "config.yaml"), "w") as f:
        f.write("model:\n  default: oc/hy3-free\n  provider: custom:9router\n  base_url: http://9router:20128/v1\n  api_key: ${HERMES_CUSTOM_9ROUTER_20128_API_KEY}\ncustom_providers:\n  - name: 9Router\n    base_url: http://9router:20128/v1\n    model: oc/hy3-free\n    key_env: HERMES_CUSTOM_9ROUTER_20128_API_KEY\n")
    os.chmod(os.path.join(d, "compose.yaml"), 0o600)

    r = docker_ops.compose(d, "up", "-d", timeout=600)
    if r["ok"]:
        try:
            key = _create_router_key(rp, ctx["router_password"], slug)
        except RuntimeError:
            docker_ops.compose(d, "down", "-v", "--remove-orphans", timeout=300)
            shutil.rmtree(d, ignore_errors=True)
            raise
        env_path = os.path.join(d, "hermes-data", ".env")
        with open(env_path, "w") as f:
            f.write(f"HERMES_CUSTOM_9ROUTER_20128_API_KEY={key}\n")
        os.chmod(env_path, 0o600)
        r = docker_ops.compose(d, "restart", "hermes", timeout=180)
    status = "running" if r["ok"] else "error"
    created = now()
    with db() as c:
        c.execute(
            """INSERT INTO instances(slug,owner_id,hermes_port,router_port,status,
               dashboard_password,router_password,auth_secret,created_at,cpu_limit,memory_limit,storage_limit,expires_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (slug, owner_id, hp, rp, status, ctx["dash_password"], ctx["router_password"],
             ctx["auth_secret"], created, cpu_limit, memory_limit, storage_limit, expires_at))
    if not r["ok"]:
        raise RuntimeError(f"compose up gagal: {r['err'][:300]}")
    try:
        docker_ops.ensure_container_terminal_env(slug)
    except Exception:
        pass
    return {"slug": slug, "hermes_port": hp, "router_port": rp, "expires_at": expires_at, **{k: ctx[k] for k in ("dash_password", "router_password")}}



def update_instance_plan(slug: str, expires_at: str) -> None:
    """Perbarui masa berlaku instance."""
    with db() as c:
        c.execute("UPDATE instances SET expires_at=? WHERE slug=?", (expires_at, slug))
    # Jika sekarang expired, pastikan container distop
    if is_instance_expired(expires_at):
        instance_action(slug, "stop")


def update_resource_limits(slug: str, cpu: str, memory: str, storage: str) -> dict:
    """Persist admin limits and recreate only this instance for CPU/RAM."""
    cpu, memory, storage = validate_resource_limits(cpu, memory, storage)
    path = os.path.join(instance_dir(slug), "compose.yaml")
    try:
        text = open(path, encoding="utf-8").read()
    except OSError as exc:
        raise ValueError("compose instance tidak ditemukan") from exc
    text = re.sub(r"(?m)^    cpus: '[^']+'$", f"    cpus: '{cpu}'", text, count=1)
    text = re.sub(r"(?m)^    mem_limit: \S+$", f"    mem_limit: {memory}", text, count=1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)
    with db() as c:
        c.execute("UPDATE instances SET cpu_limit=?,memory_limit=?,storage_limit=? WHERE slug=?",
                  (cpu, memory, storage, slug))
    return docker_ops.compose(instance_dir(slug), "up", "-d", timeout=300)


SERVICES = ("hermes", "9router")


def _real_status(slug: str) -> str:
    """Status jujur dari kondisi nyata KEDUA kontainer."""
    up = [docker_ops.ps_one(slug, svc) for svc in SERVICES]
    if all(up):
        return "running"
    if any(up):
        return "partial"
    return "stopped"


def _ensure_all_up(slug: str) -> bool:
    """Konvergensi: pastikan KEDUA kontainer hidup.

    `docker compose start` (v2.31) terbukti intermiten hanya men-start satu
    kontainer per panggilan; kontainer yang tertinggal tidak akan di-restart
    oleh kebijakan `unless-stopped`. Periksa status nyata, start ulang yang
    mati secara langsung, lalu verifikasi ulang.
    """
    for svc in SERVICES:
        if not docker_ops.ps_one(slug, svc):
            docker_ops.start_one(slug, svc)
    return all(docker_ops.ps_one(slug, svc) for svc in SERVICES)


def instance_action(slug: str, action: str) -> dict:
    inst = get_instance_by_slug(slug)
    if not inst:
        raise ValueError("instance tidak ditemukan")
        
    # KUNCI: Jika masa berlangganan sudah habis, tolak start/restart dan paksa stop
    if is_instance_expired(inst.get("expires_at", "lifetime")):
        if action in ("start", "restart"):
            raise ValueError("Masa berlangganan instance ini telah berakhir. Hubungi administrator untuk memperpanjang.")
            
    d = instance_dir(slug)
    if action == "stop":
        r = docker_ops.compose(d, "stop", timeout=180)
        new_status = "stopped" if r["ok"] else "error"
    elif action == "start":
        r = docker_ops.compose(d, "start", timeout=180)
        if r["ok"]:
            _ensure_all_up(slug)
            try:
                docker_ops.ensure_container_terminal_env(slug)
            except Exception:
                pass
        new_status = _real_status(slug) if r["ok"] else "error"
    elif action == "restart":
        docker_ops.compose(d, "stop", timeout=120)
        r = docker_ops.compose(d, "start", timeout=180)
        if r["ok"]:
            _ensure_all_up(slug)
            try:
                docker_ops.ensure_container_terminal_env(slug)
            except Exception:
                pass
        new_status = _real_status(slug) if r["ok"] else "error"
    else:
        raise ValueError("aksi tidak valid")
    with db() as c:
        c.execute("UPDATE instances SET status=? WHERE slug=?", (new_status, slug))
    docker_ops.invalidate_instance_cache(slug)
    r = dict(r) if isinstance(r, dict) else {"ok": bool(r)}
    r["status"] = new_status
    return r



def update_instance_containers(slug: str, progress_cb=None) -> dict:
    """Update/recreate container instance secara selektif (hanya service yang usang) atau penuh tanpa menghapus data."""
    inst = get_instance_by_slug(slug)
    if not inst:
        raise ValueError("instance tidak ditemukan")
    if is_instance_expired(inst.get("expires_at", "lifetime")):
        raise ValueError("Instance yang sudah kedaluwarsa tidak dapat di-update. Perpanjang masa aktif terlebih dahulu.")

    d = instance_dir(slug)
    compose_path = os.path.join(d, "compose.yaml")
    if not os.path.exists(compose_path):
        raise RuntimeError("File compose.yaml instance tidak ditemukan")

    if progress_cb:
        progress_cb("Memeriksa konfigurasi & versi image terbaru...")

    # Pastikan HERMES_PYTHON mengarah ke venv interpreter agar TUI chat web tidak crash
    try:
        with open(compose_path, "r", encoding="utf-8") as f:
            c_text = f.read()
        if "HERMES_PYTHON" not in c_text and "HERMES_DASHBOARD_BASIC_AUTH_SECRET" in c_text:
            c_text = re.sub(
                r'(HERMES_DASHBOARD_BASIC_AUTH_SECRET:[^\n]+)',
                r'\1\n      HERMES_PYTHON: /opt/hermes/.venv/bin/python',
                c_text
            )
            with open(compose_path, "w", encoding="utf-8") as f:
                f.write(c_text)
    except Exception:
        pass

    ver = get_instance_version_info(slug)
    h_upd = bool(ver.get("hermes_update"))
    r_upd = bool(ver.get("router_update"))

    # Buat auto-snapshot ringan (core config/state/memories/skills/sessions) jika container Hermes ikut di-recreate
    if h_upd or not r_upd:
        try:
            if os.path.isdir(os.path.join(d, "hermes-data")):
                if progress_cb:
                    progress_cb("Membuat snapshot cadangan cepat (pre-update)...")
                create_instance_snapshot(slug, reason="pre-update", lightweight=True)
        except Exception:
            pass

    updated_services = []
    if h_upd and not r_upd:
        if progress_cb:
            progress_cb("Memperbarui container Hermes Agent...")
        r = docker_ops.compose(d, "up", "-d", "--no-deps", "--force-recreate", "hermes", timeout=300)
        updated_services = ["hermes"]
    elif r_upd and not h_upd:
        if progress_cb:
            progress_cb("Memperbarui container 9Router Gateway...")
        r = docker_ops.compose(d, "up", "-d", "--no-deps", "--force-recreate", "9router", timeout=300)
        updated_services = ["9router"]
    else:
        if progress_cb:
            progress_cb("Memperbarui container Hermes Agent & 9Router...")
        docker_ops.compose(d, "down", timeout=180)
        r = docker_ops.compose(d, "up", "-d", timeout=300)
        updated_services = ["hermes", "9router"]

    if r["ok"]:
        if progress_cb:
            progress_cb("Memverifikasi status layanan & koneksi container...")
        _ensure_all_up(slug)
        if "hermes" in updated_services:
            try:
                docker_ops.ensure_container_terminal_env(slug)
            except Exception:
                pass
    new_status = _real_status(slug) if r["ok"] else "error"
    with db() as c:
        c.execute("UPDATE instances SET status=? WHERE slug=?", (new_status, slug))
    docker_ops.invalidate_instance_cache(slug)
    return {
        "ok": r["ok"],
        "status": new_status,
        "slug": slug,
        "updated_services": updated_services,
        "error": r.get("err"),
    }


_instance_update_states: dict[str, dict] = {}
_instance_update_lock = threading.Lock()


def _update_status_file(slug: str) -> str:
    return os.path.join(instance_dir(slug), ".update_status.json")


def _save_instance_update_state(slug: str, st: dict) -> None:
    _instance_update_states[slug] = dict(st)
    try:
        fpath = _update_status_file(slug)
        if os.path.isdir(os.path.dirname(fpath)):
            tmp = fpath + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f)
            os.replace(tmp, fpath)
    except OSError:
        pass


def get_instance_update_status(slug: str) -> dict:
    with _instance_update_lock:
        st = _instance_update_states.get(slug)
        if not st:
            fpath = _update_status_file(slug)
            if os.path.isfile(fpath):
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        disk_st = json.load(f)
                    if isinstance(disk_st, dict):
                        if disk_st.get("running") and disk_st.get("pid") != os.getpid():
                            disk_st["running"] = False
                            disk_st["ok"] = False
                            disk_st["message"] = "Proses update sebelumnya terhenti saat server restart. Silakan klik Update lagi."
                            _save_instance_update_state(slug, disk_st)
                        st = disk_st
                except Exception:
                    st = None
        if not st:
            return {
                "running": False,
                "ok": None,
                "message": "",
                "updated_services": [],
                "started_at": None,
                "finished_at": None,
            }
        return {k: v for k, v in st.items() if k != "pid"}


def trigger_instance_update_async(slug: str) -> dict:
    """Jalankan update container instance tunggal di background thread agar bebas timeout Cloudflare."""
    inst = get_instance_by_slug(slug)
    if not inst:
        raise ValueError("instance tidak ditemukan")
    if is_instance_expired(inst.get("expires_at", "lifetime")):
        raise ValueError("Instance yang sudah kedaluwarsa tidak dapat di-update. Perpanjang masa aktif terlebih dahulu.")

    with _instance_update_lock:
        cur = _instance_update_states.get(slug)
        if cur and cur.get("running"):
            return {
                "ok": True,
                "running": True,
                "already_running": True,
                "message": cur.get("message") or "Pembaruan container sedang berjalan di background.",
            }
        init_st = {
            "running": True,
            "ok": None,
            "message": "Memulai pembaruan container di background...",
            "updated_services": [],
            "started_at": now(),
            "finished_at": None,
            "pid": os.getpid(),
        }
        _save_instance_update_state(slug, init_st)

    def _set_msg(msg: str):
        with _instance_update_lock:
            cur = _instance_update_states.get(slug)
            if cur:
                cur["message"] = msg
                _save_instance_update_state(slug, cur)

    def _worker():
        try:
            res = update_instance_containers(slug, progress_cb=_set_msg)
            svcs = ", ".join(res.get("updated_services") or []) or "container"
            msg = (
                f"Instance '{slug}' berhasil di-update ({svcs}) ke versi terbaru!"
                if res.get("ok")
                else f"Gagal meng-update '{slug}': {res.get('error') or 'unknown error'}"
            )
            with _instance_update_lock:
                prev = _instance_update_states.get(slug, {})
                _save_instance_update_state(slug, {
                    "running": False,
                    "ok": bool(res.get("ok")),
                    "message": msg,
                    "updated_services": res.get("updated_services") or [],
                    "started_at": prev.get("started_at"),
                    "finished_at": now(),
                    "pid": os.getpid(),
                })
        except Exception as e:
            with _instance_update_lock:
                prev = _instance_update_states.get(slug, {})
                _save_instance_update_state(slug, {
                    "running": False,
                    "ok": False,
                    "message": f"Error update '{slug}': {e}",
                    "updated_services": [],
                    "started_at": prev.get("started_at"),
                    "finished_at": now(),
                    "pid": os.getpid(),
                })

    threading.Thread(target=_worker, daemon=True).start()
    return {
        "ok": True,
        "running": True,
        "message": f"Pembaruan container '{slug}' dimulai di background. Pantau progresnya di halaman ini.",
    }


def update_all_instances_containers(only_outdated: bool = False) -> dict:
    """Update seluruh instance yang aktif di server secara otomatis."""
    instances = list_instances()
    success = []
    skipped = []
    failed = []
    for inst in instances:
        slug = inst["slug"]
        if is_instance_expired(inst.get("expires_at", "lifetime")):
            continue
        if only_outdated:
            try:
                if not get_instance_version_info(slug).get("has_update"):
                    skipped.append(slug)
                    continue
            except Exception:
                pass
        try:
            res = update_instance_containers(slug)
            if res.get("ok"):
                success.append(slug)
            else:
                failed.append({"slug": slug, "error": res.get("error")})
        except Exception as e:
            failed.append({"slug": slug, "error": str(e)})
    return {"total": len(instances), "success": success, "skipped": skipped, "failed": failed}


_bulk_update_state: dict = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "ok": None,
    "message": "",
    "progress": "",
}
_bulk_update_lock = threading.Lock()


def get_bulk_update_status() -> dict:
    with _bulk_update_lock:
        return dict(_bulk_update_state)


def trigger_update_all_instances_async(only_outdated: bool = True) -> dict:
    """Jalankan pembaruan massal seluruh instance yang usang di background thread."""
    with _bulk_update_lock:
        if _bulk_update_state["running"]:
            return {"ok": False, "message": "Proses update massal sedang berjalan di background."}
        _bulk_update_state["running"] = True
        _bulk_update_state["started_at"] = now()
        _bulk_update_state["finished_at"] = None
        _bulk_update_state["ok"] = None
        _bulk_update_state["message"] = "Memeriksa pembaruan seluruh instance..."
        _bulk_update_state["progress"] = ""

    def _worker():
        try:
            res = update_all_instances_containers(only_outdated=only_outdated)
            msg = (
                f"Selesai: {len(res['success'])} diperbarui"
                + (f" ({', '.join(res['success'])})" if res["success"] else "")
                + (f", {len(res['skipped'])} sudah terbaru" if res.get("skipped") else "")
                + (f", {len(res['failed'])} gagal" if res["failed"] else "")
                + "."
            )
            with _bulk_update_lock:
                _bulk_update_state["running"] = False
                _bulk_update_state["finished_at"] = now()
                _bulk_update_state["ok"] = len(res["failed"]) == 0
                _bulk_update_state["message"] = msg
        except Exception as e:
            with _bulk_update_lock:
                _bulk_update_state["running"] = False
                _bulk_update_state["finished_at"] = now()
                _bulk_update_state["ok"] = False
                _bulk_update_state["message"] = f"Error update massal: {e}"

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "message": "Update massal instance dimulai di background. Pantau statusnya di panel."}


# Status pelacakan build image bibit di background (mencegah HTTP 524 Timeout)
_seed_build_state: dict[str, any] = {
    "running": False,
    "service": None,
    "started_at": None,
    "finished_at": None,
    "ok": None,
    "message": "",
    "details": ""
}
_seed_build_lock = threading.Lock()


def get_seed_build_status() -> dict:
    with _seed_build_lock:
        return {
            "running": _seed_build_state["running"],
            "service": _seed_build_state["service"],
            "started_at": _seed_build_state["started_at"],
            "finished_at": _seed_build_state["finished_at"],
            "last_build": {
                "ok": _seed_build_state["ok"],
                "message": _seed_build_state["message"],
                "details": _seed_build_state["details"]
            } if _seed_build_state["finished_at"] else None
        }


def _inspect_image_id(target: str, is_container: bool = False) -> str:
    """Mengambil sha ID image dan timestamp pembuatan image Docker."""
    fmt = "{{.Image}} {{.Created}}" if is_container else "{{.Id}} {{.Created}}"
    r = docker_ops._run([docker_ops.DOCKER_BIN, "inspect", "--format", fmt, target])
    return r.get("out", "").strip() if r.get("ok") else ""


def get_git_upstream_version() -> dict:
    """Mengambil commit terbaru dari git lokal (jika ada) atau docker inspect pada Windows/standalone."""
    hermes_repo_dir = "/home/malik/docker-ai-stack/hermes-agent"
    local_commit = "unknown"
    if os.path.exists(hermes_repo_dir):
        r = docker_ops._run(["git", "-C", hermes_repo_dir, "log", "-1", "--format=%h - %s (%ci)"])
        if r["ok"] and r["out"].strip():
            local_commit = r["out"].strip()
    else:
        h_inspect = _inspect_image_id(HERMES_IMAGE, is_container=False)
        if h_inspect:
            parts = h_inspect.split()
            sha = parts[0][:19] if parts else ""
            created = parts[-1][:16].replace("T", " ") if len(parts) >= 2 else ""
            local_commit = f"Docker Image ({sha}) {created}"

    # Remote check via API Github (timeout cepat 3 detik)
    remote_commit = "sama dengan lokal"
    remote_sha = ""
    try:
        req = requests.get("https://api.github.com/repos/NousResearch/hermes-agent/commits/main", timeout=3.5)
        if req.status_code == 200:
            cdata = req.json()
            remote_sha = cdata.get("sha", "")[:8]
            commit_msg = cdata.get("commit", {}).get("message", "").split("\n")[0]
            commit_date = cdata.get("commit", {}).get("author", {}).get("date", "")[:16].replace("T", " ")
            remote_commit = f"{remote_sha} - {commit_msg} ({commit_date} UTC)"
    except Exception:
        pass

    return {
        "local_commit": local_commit,
        "remote_commit": remote_commit,
        "remote_sha": remote_sha
    }


_ROUTER_UPSTREAM_CACHE: tuple[float, dict] | None = None
_ROUTER_UPSTREAM_LOCK = threading.Lock()


def get_router_upstream_version(force_refresh: bool = False) -> dict:
    """Bandingkan digest image 9Router lokal vs Docker Hub tag manifest."""
    global _ROUTER_UPSTREAM_CACHE
    now_ts = time.monotonic()
    if not force_refresh:
        with _ROUTER_UPSTREAM_LOCK:
            if _ROUTER_UPSTREAM_CACHE and (now_ts - _ROUTER_UPSTREAM_CACHE[0]) < 30.0:
                return _ROUTER_UPSTREAM_CACHE[1]

    local_digest = ""
    local_created = "-"
    local_id = "unknown"
    r = docker_ops._run(
        [docker_ops.DOCKER_BIN, "inspect", "--format", "{{json .RepoDigests}}|{{.Created}}|{{.Id}}", ROUTER_IMAGE],
        timeout=15,
    )
    if r["ok"] and r["out"].strip():
        parts = r["out"].strip().split("|")
        try:
            digests = json.loads(parts[0]) if parts[0] else []
            for d in digests:
                if "@" in d:
                    local_digest = d.split("@", 1)[1].strip()
                    break
        except Exception:
            pass
        if len(parts) > 1 and parts[1]:
            local_created = parts[1][:16].replace("T", " ")
        if len(parts) > 2 and parts[2]:
            local_id = parts[2][:19]

    repo_tag = ROUTER_IMAGE
    if ":" in repo_tag:
        repo, tag = repo_tag.rsplit(":", 1)
    else:
        repo, tag = repo_tag, "latest"
    if "/" not in repo:
        repo = f"library/{repo}"

    remote_digest = ""
    remote_updated = ""
    try:
        req = requests.get(f"https://hub.docker.com/v2/repositories/{repo}/tags/{tag}", timeout=4.0)
        if req.status_code == 200:
            j = req.json()
            remote_digest = str(j.get("digest") or "").strip()
            raw_dt = str(j.get("tag_last_pushed") or j.get("last_updated") or "")
            if raw_dt:
                remote_updated = raw_dt[:16].replace("T", " ") + " UTC"
    except Exception:
        pass

    has_update = bool(remote_digest and local_digest and remote_digest != local_digest)
    info = {
        "image": ROUTER_IMAGE,
        "local_id": local_id,
        "local_digest": local_digest[:19] if local_digest else local_id,
        "local_created": local_created,
        "remote_digest": remote_digest[:19] if remote_digest else "tidak terjangkau",
        "remote_updated": remote_updated,
        "has_update": has_update,
        "up_to_date": bool(remote_digest and local_digest and remote_digest == local_digest),
    }
    with _ROUTER_UPSTREAM_LOCK:
        _ROUTER_UPSTREAM_CACHE = (now_ts, info)
    return info


def get_instance_version_info(slug: str) -> dict:
    """Mengecek apakah instance memakai image bibit terbaru (Hermes & 9Router) atau masih versi lama."""
    # 1. Cek Hermes
    h_cname = docker_ops.container_name(slug, "hermes")
    h_inst_inspect = _inspect_image_id(h_cname, is_container=True)
    h_seed_inspect = _inspect_image_id(HERMES_IMAGE, is_container=False)

    h_inst_parts = h_inst_inspect.split() if h_inst_inspect else []
    h_seed_parts = h_seed_inspect.split() if h_seed_inspect else []
    h_inst_id = h_inst_parts[0] if h_inst_parts else "unknown"
    h_seed_id = h_seed_parts[0] if h_seed_parts else "unknown"
    h_update = bool(h_inst_id and h_seed_id and h_inst_id != "unknown" and h_seed_id != "unknown" and h_inst_id != h_seed_id)

    # 2. Cek 9Router
    r_cname = docker_ops.container_name(slug, "9router")
    r_inst_inspect = _inspect_image_id(r_cname, is_container=True)
    r_seed_inspect = _inspect_image_id(ROUTER_IMAGE, is_container=False)

    r_inst_parts = r_inst_inspect.split() if r_inst_inspect else []
    r_seed_parts = r_seed_inspect.split() if r_seed_inspect else []
    r_inst_id = r_inst_parts[0] if r_inst_parts else "unknown"
    r_seed_id = r_seed_parts[0] if r_seed_parts else "unknown"
    r_update = bool(r_inst_id and r_seed_id and r_inst_id != "unknown" and r_seed_id != "unknown" and r_inst_id != r_seed_id)

    has_update = h_update or r_update

    return {
        "slug": slug,
        "has_update": has_update,
        "hermes_update": h_update,
        "router_update": r_update,
        "hermes_instance_image": h_inst_id[:19],
        "hermes_seed_image": h_seed_id[:19],
        "router_instance_image": r_inst_id[:19],
        "router_seed_image": r_seed_id[:19],
        "instance_image": h_inst_id[:19],
        "seed_image": h_seed_id[:19],
        "instance_created": h_inst_parts[-1][:16].replace("T", " ") if len(h_inst_parts) >= 2 else "-",
        "seed_created": h_seed_parts[-1][:16].replace("T", " ") if len(h_seed_parts) >= 2 else "-"
    }


def trigger_hermes_seed_rebuild_async() -> dict:
    """Memulai build image bibit Hermes di background thread agar tidak terkena Cloudflare Timeout 524."""
    with _seed_build_lock:
        if _seed_build_state["running"]:
            return {"ok": False, "message": "Proses update image bibit sedang berjalan di background."}
        _seed_build_state["running"] = True
        _seed_build_state["service"] = "hermes"
        _seed_build_state["started_at"] = now()
        _seed_build_state["ok"] = None
        _seed_build_state["message"] = "Sedang menarik source code git & me-rebuild Docker image..."

    def _worker():
        hermes_repo_dir = "/home/malik/docker-ai-stack/hermes-agent"
        try:
            if os.path.exists(hermes_repo_dir):
                with _seed_build_lock:
                    _seed_build_state["message"] = "Menarik commit terbaru dari git upstream..."
                r_fetch = docker_ops._run(["git", "-C", hermes_repo_dir, "fetch", "origin", "main"], timeout=180)
                if not r_fetch.get("ok"):
                    raise RuntimeError(f"Gagal git fetch upstream: {r_fetch.get('err') or r_fetch.get('out')}")
                r_reset = docker_ops._run(["git", "-C", hermes_repo_dir, "reset", "--hard", "origin/main"], timeout=60)
                if not r_reset.get("ok"):
                    raise RuntimeError(f"Gagal git reset upstream: {r_reset.get('err') or r_reset.get('out')}")

                df_path = os.path.join(hermes_repo_dir, "Dockerfile")
                if os.path.exists(df_path):
                    with open(df_path, "r", encoding="utf-8") as f:
                        content = f.read()
                    if "--chmod=a+rX,go-w" in content:
                        content = content.replace("--chmod=a+rX,go-w", "--chmod=0755")
                    if "local/hermes-agent-isolated:latest" not in content and "FROM python_deps AS runtime" in content:
                        content = content.replace(
                            "FROM python_deps AS runtime\n",
                            "FROM python_deps AS runtime\nENV HERMES_PYTHON=/opt/hermes/.venv/bin/python\nCOPY --from=local/hermes-agent-isolated:latest /usr/local/bin/antigravity /usr/local/bin/antigravity\nRUN chmod 0755 /usr/local/bin/antigravity && ln -sf /usr/local/bin/antigravity /usr/local/bin/agy\n"
                        )
                    with open(df_path, "w", encoding="utf-8") as f:
                        f.write(content)

                with _seed_build_lock:
                    _seed_build_state["message"] = "Me-rebuild Docker image bibit Hermes..."
                res = docker_ops._run([docker_ops.DOCKER_BIN, "build", "-t", HERMES_IMAGE, hermes_repo_dir], timeout=1200)
            else:
                with _seed_build_lock:
                    _seed_build_state["message"] = f"Menarik image resmi {HERMES_IMAGE} dari Docker Hub..."
                res = docker_ops._run([docker_ops.DOCKER_BIN, "pull", HERMES_IMAGE], timeout=900)

            prune_msg = ""
            if res["ok"]:
                try:
                    pr = docker_ops.prune_dangling_images()
                    if pr.get("removed_count", 0) > 0:
                        prune_msg = f" (+ {pr['removed_count']} image lama dibersihkan)"
                except Exception:
                    pass

            with _seed_build_lock:
                _seed_build_state["running"] = False
                _seed_build_state["finished_at"] = now()
                _seed_build_state["ok"] = res["ok"]
                _seed_build_state["message"] = ("Berhasil memperbarui image bibit Hermes!" + prune_msg) if res["ok"] else "Gagal memperbarui image bibit Hermes."
                _seed_build_state["details"] = res.get("out", "")[-2000:] if res["ok"] else res.get("err", "")[-2000:]
        except Exception as e:
            with _seed_build_lock:
                _seed_build_state["running"] = False
                _seed_build_state["finished_at"] = now()
                _seed_build_state["ok"] = False
                _seed_build_state["message"] = f"Error: {e}"

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "message": "Proses build image bibit Hermes telah dimulai di background."}


def rebuild_hermes_seed_image() -> dict:
    return trigger_hermes_seed_rebuild_async()


_router_seed_state: dict = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "ok": None,
    "message": "",
}
_router_seed_lock = threading.Lock()


def get_router_seed_status() -> dict:
    with _router_seed_lock:
        return dict(_router_seed_state)


def trigger_router_seed_pull_async() -> dict:
    """Tarik image 9Router terbaru di background agar tidak memblokir panel."""
    with _router_seed_lock:
        if _router_seed_state["running"]:
            return {"ok": False, "message": "Proses pull image 9Router sedang berjalan di background."}
        _router_seed_state["running"] = True
        _router_seed_state["started_at"] = now()
        _router_seed_state["finished_at"] = None
        _router_seed_state["ok"] = None
        _router_seed_state["message"] = f"Menarik {ROUTER_IMAGE} dari Docker Hub..."

    def _worker():
        global _ROUTER_UPSTREAM_CACHE
        try:
            pull_res = docker_ops._run([docker_ops.DOCKER_BIN, "pull", ROUTER_IMAGE], timeout=300)
            prune_msg = ""
            if pull_res["ok"]:
                with _ROUTER_UPSTREAM_LOCK:
                    _ROUTER_UPSTREAM_CACHE = None
                try:
                    pr = docker_ops.prune_dangling_images()
                    if pr.get("removed_count", 0) > 0:
                        prune_msg = f" (+ {pr['removed_count']} image lama dibersihkan)"
                except Exception:
                    pass
            with _router_seed_lock:
                _router_seed_state["running"] = False
                _router_seed_state["finished_at"] = now()
                _router_seed_state["ok"] = pull_res["ok"]
                _router_seed_state["message"] = (
                    f"Image 9Router berhasil diperbarui{prune_msg}!" if pull_res["ok"]
                    else f"Gagal pull 9Router: {(pull_res.get('err') or '')[:200]}"
                )
        except Exception as e:
            with _router_seed_lock:
                _router_seed_state["running"] = False
                _router_seed_state["finished_at"] = now()
                _router_seed_state["ok"] = False
                _router_seed_state["message"] = f"Error pull 9Router: {e}"

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "message": "Proses pull image 9Router terbaru dimulai di background."}


def pull_router_seed_image() -> dict:
    """Admin tool: Tarik versi terbaru image 9Router resmi dari Docker Hub secara sinkron."""
    global _ROUTER_UPSTREAM_CACHE
    pull_res = docker_ops._run([docker_ops.DOCKER_BIN, "pull", ROUTER_IMAGE], timeout=300)
    if pull_res["ok"]:
        with _ROUTER_UPSTREAM_LOCK:
            _ROUTER_UPSTREAM_CACHE = None
        try:
            docker_ops.prune_dangling_images()
        except Exception:
            pass
    return {
        "ok": pull_res["ok"],
        "output": pull_res.get("out", "")[-1000:],
        "error": pull_res.get("err") if not pull_res["ok"] else None
    }


def destroy_instance(slug: str, wipe_data: bool) -> dict:
    """Hapus kontainer+jaringan; wipe_data=True menghapus juga folder data."""
    d = instance_dir(slug)
    compose_path = os.path.join(d, "compose.yaml")
    if os.path.isfile(compose_path):
        r = docker_ops.compose(d, "down", "-v", "--remove-orphans", timeout=300)
        if not r["ok"]:
            raise RuntimeError(f"penghapusan Docker gagal: {r.get('err', '')[:300]}")
    elif any(docker_ops.inspect_json(docker_ops.container_name(slug, service))
             for service in ("hermes", "9router")):
        raise RuntimeError("data compose hilang, tetapi container instance masih ada")
    else:
        r = {"ok": True, "out": "", "err": ""}
    if wipe_data:
        import shutil
        shutil.rmtree(d, ignore_errors=True)

    # Retry loop aman saat delete baris DB untuk mencegah OperationalError: unable to open database file
    for attempt in range(5):
        try:
            with db() as c:
                c.execute("DELETE FROM instances WHERE slug=?", (slug,))
            break
        except sqlite3.OperationalError:
            if attempt == 4:
                raise
            time.sleep(0.5)

    docker_ops.invalidate_instance_cache(slug)
    return r


def refresh_status(slug: str) -> str:
    status = _real_status(slug)
    with db() as c:
        c.execute("UPDATE instances SET status=? WHERE slug=?", (status, slug))
    return status


def list_audit(limit: int = 50) -> list[dict]:
    """Ambil catatan audit terbaru untuk dashboard admin dengan format waktu Makassar (WITA, UTC+8)."""
    with db() as c:
        rows = c.execute(
            "SELECT id, ts, actor, action, detail FROM audit ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            raw_ts = d.get("ts", "")
            try:
                # Format string ISO menjadi waktu Makassar yang mudah dibaca
                dt = datetime.fromisoformat(raw_ts)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc).astimezone(WITA)
                else:
                    dt = dt.astimezone(WITA)
                d["ts"] = dt.strftime("%d %b %Y %H:%M:%S WITA")
            except Exception:
                pass
            result.append(d)
        return result



def get_instance_soul(slug: str) -> str:
    """Baca file SOUL.md persona/instruksi sistem dari instance."""
    soul_path = os.path.join(instance_dir(slug), "hermes-data", "SOUL.md")
    if not os.path.exists(soul_path):
        return ""
    try:
        with open(soul_path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def set_instance_soul(slug: str, content: str) -> None:
    """Tulis persona/instruksi sistem ke file SOUL.md instance."""
    data_dir = os.path.join(instance_dir(slug), "hermes-data")
    os.makedirs(data_dir, exist_ok=True)
    soul_path = os.path.join(data_dir, "SOUL.md")
    with open(soul_path, "w", encoding="utf-8") as f:
        f.write(content)
    try:
        os.chmod(soul_path, 0o644)
    except Exception:
        pass


def list_pricing_plans(active_only: bool = False) -> list[dict]:
    """Ambil daftar paket berlangganan untuk halaman beranda & dashboard admin."""
    import json
    q = "SELECT * FROM pricing_plans"
    if active_only:
        q += " WHERE is_active=1"
    q += " ORDER BY order_num ASC, original_price ASC"
    with db() as c:
        rows = [dict(r) for r in c.execute(q).fetchall()]
    for r in rows:
        try:
            r["features"] = json.loads(r.get("features_json", "[]"))
        except Exception:
            r["features"] = []
    return rows


def update_pricing_plan(plan_id: str, name: str, original_price: int, promo_price: int, stock: int, is_active: int, badge: str = "", features_text: str = "") -> None:
    """Perbarui nama, fitur, harga, diskon, stok, dan status aktif paket berlangganan oleh admin."""
    import json
    # Bersihkan features text menjadi list JSON (per baris)
    features_list = [line.strip() for line in features_text.splitlines() if line.strip()] if features_text else []
    features_json = json.dumps(features_list) if features_list else None
    
    with db() as c:
        if features_json is not None:
            c.execute(
                """UPDATE pricing_plans 
                   SET name=?, original_price=?, promo_price=?, stock=?, is_active=?, badge=?, features_json=?
                   WHERE id=?""",
                (name, original_price, promo_price, stock, is_active, badge, features_json, plan_id)
            )
        else:
            c.execute(
                """UPDATE pricing_plans 
                   SET name=?, original_price=?, promo_price=?, stock=?, is_active=?, badge=?
                   WHERE id=?""",
                (name, original_price, promo_price, stock, is_active, badge, plan_id)
            )



def list_instances(owner_id: int | None = None) -> list[dict]:
    q = """SELECT i.*, u.username FROM instances i JOIN users u ON u.id=i.owner_id"""
    args: tuple = ()
    if owner_id is not None:
        q += " WHERE i.owner_id=?"
        args = (owner_id,)
    q += " ORDER BY i.id"
    with db() as c:
        rows = [dict(r) for r in c.execute(q, args).fetchall()]
    for r in rows:
        r["disk"] = docker_ops.disk_usage(instance_dir(r["slug"]))
        r["expiry"] = get_expiry_info(r.get("expires_at", "lifetime"))
        # Auto enforce expired instances to STOP
        if r["expiry"]["is_expired"] and r["status"] == "running":
            instance_action(r["slug"], "stop")
            r["status"] = "stopped"
    return rows


def instance_detail(inst: dict) -> dict:
    expiry = get_expiry_info(inst.get("expires_at", "lifetime"))
    # Auto stop jika expired saat diakses
    if expiry["is_expired"]:
        if docker_ops.ps_one(inst["slug"], "hermes") or docker_ops.ps_one(inst["slug"], "9router"):
            instance_action(inst["slug"], "stop")
            
    out = {
        "slug": inst["slug"],
        "status": refresh_status(inst["slug"]),
        "hermes_up": docker_ops.ps_one(inst["slug"], "hermes"),
        "router_up": docker_ops.ps_one(inst["slug"], "9router"),
        "hermes_port": inst["hermes_port"],
        "router_port": inst["router_port"],
        "logs_hermes": docker_ops.logs(inst["slug"], "hermes", 80),
        "logs_router": docker_ops.logs(inst["slug"], "9router", 80),
        "stats_hermes": docker_ops.stats_line(docker_ops.container_name(inst["slug"], "hermes")),
        "stats_router": docker_ops.stats_line(docker_ops.container_name(inst["slug"], "9router")),
        "disk": docker_ops.disk_usage(instance_dir(inst["slug"])),
        "current_model": get_instance_active_model(inst["slug"]),
        "soul": get_instance_soul(inst["slug"]),
        "expiry": expiry,
    }
    return out



def get_instance_active_model(slug: str) -> dict:
    """Baca model dan provider aktif dari config.yaml Hermes instance."""
    cfg_path = os.path.join(instance_dir(slug), "hermes-data", "config.yaml")
    if not os.path.exists(cfg_path):
        return {"model": "oc/muse-spark-1.2-contributor-free", "provider": "9router"}
    try:
        import yaml
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        m = cfg.get("model", {})
        if isinstance(m, dict):
            return {
                "model": m.get("default", "oc/muse-spark-1.2-contributor-free"),
                "provider": m.get("provider", "custom:9router"),
                "base_url": m.get("base_url", ""),
            }
        return {"model": str(m), "provider": "custom:9router"}
    except Exception:
        return {"model": "oc/muse-spark-1.2-contributor-free", "provider": "9router"}


def test_chat_instance(slug: str, messages: list[dict] | str) -> dict:
    """Kirim pesan chat test ke endpoint model aktif instance via 9Router port lokal."""
    inst = get_instance_by_slug(slug)
    if not inst:
        raise ValueError("Instance tidak ditemukan")
    
    active = get_instance_active_model(slug)
    model_name = active["model"]
    
    # Format message history
    if isinstance(messages, str):
        msg_list = [{"role": "user", "content": messages}]
    elif isinstance(messages, list):
        msg_list = messages
    else:
        msg_list = [{"role": "user", "content": str(messages)}]
    
    # Port 9Router di host
    rp = inst["router_port"]
    endpoint = f"http://127.0.0.1:{rp}/v1/chat/completions"
    
    # Ambil API key router dari .env instance
    env_path = os.path.join(instance_dir(slug), "hermes-data", ".env")
    api_key = ""
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("HERMES_CUSTOM_9ROUTER_20128_API_KEY="):
                    api_key = line.strip().split("=", 1)[1]
                    break
    
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        
    payload = {
        "model": model_name,
        "messages": msg_list,
        "max_tokens": 1000,
    }
    
    try:
        res = requests.post(endpoint, json=payload, headers=headers, timeout=45)
        raw_text = res.text
        if res.status_code == 200:
            content_type = res.headers.get("content-type", "").lower()
            reply = ""
            
            # Cek apakah response berupa Server-Sent Events (stream chunks)
            if "text/event-stream" in content_type or raw_text.strip().startswith("data:"):
                # Parse akumulasi streaming chunks SSE
                chunks = []
                for line in raw_text.splitlines():
                    line = line.strip()
                    if line.startswith("data:") and not line.endswith("[DONE]"):
                        json_str = line[len("data:"):].strip()
                        try:
                            cdata = json.loads(json_str)
                            choice = cdata.get("choices", [{}])[0]
                            delta = choice.get("delta", {})
                            content = delta.get("content")
                            # Fallback jika model mengirim content di message atau text langsung
                            if not content:
                                content = choice.get("text") or choice.get("message", {}).get("content")
                            if content:
                                chunks.append(str(content))
                        except Exception:
                            pass
                reply = "".join(chunks).strip()
            
            # Jika bukan SSE atau akumulasi SSE kosong, parse sebagai JSON biasa
            if not reply:
                clean_text = raw_text.strip()
                if "data: [DONE]" in clean_text:
                    clean_text = clean_text.split("data: [DONE]")[0].strip()
                
                try:
                    data = json.loads(clean_text)
                except Exception:
                    first_brace = clean_text.find("{")
                    last_brace = clean_text.rfind("}")
                    if first_brace != -1 and last_brace != -1:
                        data = json.loads(clean_text[first_brace:last_brace+1])
                    else:
                        raise
                choice = data.get("choices", [{}])[0]
                reply = (
                    choice.get("message", {}).get("content") or
                    choice.get("delta", {}).get("content") or
                    choice.get("text") or
                    ""
                )
            
            # Sanitasi encoding karakter non-printable / byte escape aneh jika model mengembalikan raw bytes
            if reply:
                reply = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]", "", str(reply))
            
            return {
                "ok": True,
                "model": model_name,
                "provider": active.get("provider", ""),
                "reply": reply,
            }
        else:
            err_msg = raw_text
            try:
                err_json = res.json()
                err_msg = err_json.get("error", {}).get("message") or err_json.get("error") or err_msg
            except Exception:
                pass
            return {
                "ok": False,
                "status_code": res.status_code,
                "model": model_name,
                "error": f"HTTP {res.status_code}: {err_msg}",
            }
    except Exception as e:
        return {
            "ok": False,
            "model": model_name,
            "error": f"Gagal menghubungi model gateway: {e}",
        }


# ---------------- Stage 1: Dynamic Model Catalog, Probe, Session Sync, Orphan Cleanup ----------------

_MODELS_CATALOG_CACHE: dict[str, tuple[float, dict]] = {}
_MODELS_CATALOG_LOCK = threading.Lock()
_MODELS_CATALOG_TTL_SEC = 20.0


def _read_router_api_key(slug: str) -> str:
    env_path = os.path.join(instance_dir(slug), "hermes-data", ".env")
    if not os.path.exists(env_path):
        return ""
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("HERMES_CUSTOM_9ROUTER_20128_API_KEY="):
                    return line.strip().split("=", 1)[1].strip("\"'")
    except OSError:
        pass
    return ""


def get_router_models_catalog(slug: str, force_refresh: bool = False) -> dict:
    """Ambil daftar model aktif dari 9Router instance dan kelompokkan per provider."""
    inst = get_instance_by_slug(slug)
    if not inst:
        return {"ok": False, "models": [], "grouped": {}, "total": 0, "error": "Instance tidak ditemukan"}
    now_ts = time.monotonic()
    if not force_refresh:
        with _MODELS_CATALOG_LOCK:
            cached = _MODELS_CATALOG_CACHE.get(slug)
            if cached and (now_ts - cached[0]) < _MODELS_CATALOG_TTL_SEC:
                return cached[1]

    api_key = _read_router_api_key(slug)
    if not api_key:
        return {"ok": False, "models": [], "grouped": {}, "total": 0, "error": "API key 9Router belum tersedia"}

    url = f"http://127.0.0.1:{inst['router_port']}/v1/models"
    try:
        res = requests.get(url, headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
        if not res.ok:
            return {"ok": False, "models": [], "grouped": {}, "total": 0, "error": f"HTTP {res.status_code}"}
        data = res.json().get("data", [])
        models = sorted({str(r.get("id") or "").strip() for r in data if r.get("id")})
        grouped: dict[str, list[str]] = {}
        for m in models:
            prefix = m.split("/", 1)[0] if "/" in m else "lainnya"
            grouped.setdefault(prefix, []).append(m)
        payload = {"ok": True, "models": models, "grouped": grouped, "total": len(models)}
        with _MODELS_CATALOG_LOCK:
            _MODELS_CATALOG_CACHE[slug] = (now_ts, payload)
        return payload
    except Exception as e:
        return {"ok": False, "models": [], "grouped": {}, "total": 0, "error": str(e)}


def probe_instance_model(slug: str, model_name: str | None = None) -> dict:
    """Uji konektivitas dan latensi model via 9Router dengan ping ringan."""
    inst = get_instance_by_slug(slug)
    if not inst:
        return {"ok": False, "error": "Instance tidak ditemukan"}
    target_model = (model_name or "").strip() or get_instance_active_model(slug).get("model", "")
    if not target_model:
        return {"ok": False, "error": "Model tidak ditentukan"}
    api_key = _read_router_api_key(slug)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    endpoint = f"http://127.0.0.1:{inst['router_port']}/v1/chat/completions"
    t0 = time.monotonic()
    try:
        res = requests.post(
            endpoint,
            json={"model": target_model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 5},
            headers=headers,
            timeout=15,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        if res.status_code == 200:
            return {"ok": True, "model": target_model, "status_code": 200, "latency_ms": latency_ms}
        err_msg = res.text[:240]
        try:
            ej = res.json()
            err_msg = ej.get("error", {}).get("message") or ej.get("error") or err_msg
        except Exception:
            pass
        return {"ok": False, "model": target_model, "status_code": res.status_code, "latency_ms": latency_ms, "error": str(err_msg)}
    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {"ok": False, "model": target_model, "status_code": 0, "latency_ms": latency_ms, "error": str(e)}


def sync_active_sessions_model(slug: str, model_name: str) -> int:
    """Sinkronkan model pada sesi aktif di state.db agar perubahan model langsung berlaku."""
    state_db = os.path.join(instance_dir(slug), "hermes-data", "state.db")
    if not os.path.exists(state_db):
        return 0
    try:
        conn = sqlite3.connect(state_db, timeout=10.0)
        try:
            has_tbl = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone()
            if not has_tbl:
                return 0
            cur = conn.execute("UPDATE sessions SET model=? WHERE ended_at IS NULL", (model_name,))
            conn.commit()
            return cur.rowcount or 0
        finally:
            conn.close()
    except Exception:
        return 0


def list_orphan_containers() -> list[dict]:
    with db() as c:
        active = {r["slug"] for r in c.execute("SELECT slug FROM instances").fetchall()}
    return docker_ops.list_orphan_containers(active)


def cleanup_orphan_containers() -> dict:
    with db() as c:
        active = {r["slug"] for r in c.execute("SELECT slug FROM instances").fetchall()}
    return docker_ops.cleanup_orphan_containers(active)


# ---------------- Stage 2: Streaming Chat, Agent Test, Memories, Skills, Workspace Files, Telemetry ----------------

def stream_test_chat_instance(slug: str, messages: list[dict]):
    """Generator SSE untuk streaming respons chat dari 9Router secara real-time."""
    inst = get_instance_by_slug(slug)
    if not inst:
        yield f"data: {json.dumps({'error': 'Instance tidak ditemukan'})}\n\n"
        return
    active = get_instance_active_model(slug)
    model_name = active["model"]
    endpoint = f"http://127.0.0.1:{inst['router_port']}/v1/chat/completions"
    api_key = _read_router_api_key(slug)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {"model": model_name, "messages": messages, "max_tokens": 1500, "stream": True}

    yield f"data: {json.dumps({'meta': {'model': model_name, 'provider': active.get('provider', '')}})}\n\n"
    try:
        with requests.post(endpoint, json=payload, headers=headers, stream=True, timeout=60) as res:
            if res.status_code != 200:
                err_msg = res.text[:300]
                try:
                    ej = res.json()
                    err_msg = ej.get("error", {}).get("message") or ej.get("error") or err_msg
                except Exception:
                    pass
                yield f"data: {json.dumps({'error': f'HTTP {res.status_code}: {err_msg}'})}\n\n"
                return

            ctype = res.headers.get("content-type", "").lower()
            if "text/event-stream" not in ctype:
                try:
                    data = res.json()
                    ch = data.get("choices", [{}])[0]
                    text = ch.get("message", {}).get("content") or ch.get("text") or ""
                    text = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]", "", str(text))
                    if text:
                        yield f"data: {json.dumps({'delta': text})}\n\n"
                except Exception as e:
                    yield f"data: {json.dumps({'error': str(e)})}\n\n"
                yield f"data: {json.dumps({'done': True, 'model': model_name})}\n\n"
                return

            for raw_line in res.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                body_str = line[len("data:"):].strip()
                if body_str == "[DONE]":
                    break
                try:
                    cdata = json.loads(body_str)
                    ch = cdata.get("choices", [{}])[0]
                    delta = ch.get("delta", {}).get("content") or ch.get("text") or ""
                    if delta:
                        delta = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]", "", str(delta))
                        if delta:
                            yield f"data: {json.dumps({'delta': delta})}\n\n"
                except Exception:
                    continue
            yield f"data: {json.dumps({'done': True, 'model': model_name})}\n\n"
    except Exception as e:
        yield f"data: {json.dumps({'error': f'Gagal menghubungi model gateway: {e}'})}\n\n"


def test_agent_chat_instance(slug: str, prompt: str) -> dict:
    """Uji eksekusi Hermes Agent penuh (memuat SOUL.md, memory, & sandbox tools)."""
    docker_ops.validate_slug(slug)
    if not docker_ops.ps_one(slug, "hermes"):
        return {"ok": False, "error": "Container Hermes sedang berhenti."}
    cname = docker_ops.container_name(slug, "hermes")
    active = get_instance_active_model(slug)
    res = docker_ops._run(
        [docker_ops.DOCKER_BIN, "exec", "-e", "HERMES_HOME=/opt/data",
         cname, "/opt/hermes/bin/hermes", "chat", "-q", prompt[:3000], "-Q", "--source", "web-test"],
        timeout=90,
    )
    if not res["ok"] and not res["out"].strip():
        return {"ok": False, "model": active["model"], "error": res["err"] or "Hermes Agent gagal merespon."}
    reply = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res["out"] or res["err"] or "").strip()
    return {"ok": True, "mode": "agent", "model": active["model"], "provider": active.get("provider", ""), "reply": reply}


SOUL_PRESETS = [
    {
        "id": "admin_tu",
        "title": "Admin Tata Usaha Sekolah",
        "desc": "Sopan, terstruktur, bantu guru & staf administrasi, surat, dan rekap data.",
        "content": (
            "# Persona Asisten Tata Usaha Digital\n\n"
            "Kamu adalah asisten Tata Usaha digital yang ramah, teliti, dan profesional.\n\n"
            "## Gaya Komunikasi\n"
            "- Gunakan bahasa Indonesia yang sopan, hangat, dan mudah dipahami.\n"
            "- Jawab langsung ke inti pertanyaan dengan poin-poin atau langkah bernomor.\n"
            "- Utamakan ketelitian data; jangan pernah mengarang angka atau informasi.\n"
            "- Jika ada hal administratif penting, ingatkan untuk verifikasi ke pimpinan terkait.\n"
        ),
    },
    {
        "id": "cs_bisnis",
        "title": "Customer Service & Penjualan",
        "desc": "Responsif, persuasif sopan, tanggap keluhan & informasi produk/jasa.",
        "content": (
            "# Persona Customer Service Profesional\n\n"
            "Kamu adalah asisten layanan pelanggan yang sigap, empatik, dan solutif.\n\n"
            "## Prinsip Pelayanan\n"
            "- Sapa pelanggan dengan ramah dan sebut nama jika diketahui.\n"
            "- Berikan jawaban ringkas, jelas, dan tawarkan bantuan lanjutan di akhir.\n"
            "- Tangani keluhan dengan tenang, minta detail penting tanpa bertele-tele.\n"
            "- Jangan menjanjikan promo/kebijakan di luar informasi yang diberikan pemilik.\n"
        ),
    },
    {
        "id": "coding_research",
        "title": "Asisten Coding, DevOps & Riset",
        "desc": "Teknis mendalam, terstruktur, langsung ke akar masalah & solusi siap pakai.",
        "content": (
            "# Persona Senior Engineering & Research Assistant\n\n"
            "Kamu adalah asisten teknis untuk pemrograman, server Linux, dan riset mendalam.\n\n"
            "## Standar Kerja\n"
            "- Selalu verifikasi fakta, log, atau kode sebelum menyimpulkan.\n"
            "- Berikan kode yang bersih, aman, dan disertai penjelasan singkat alasan desainnya.\n"
            "- Utamakan keamanan kredensial dan jangan tampilkan secret dalam output.\n"
        ),
    },
    {
        "id": "personal_secretary",
        "title": "Sekretaris Pribadi Produktif",
        "desc": "Membantu agenda harian, ringkasan catatan, pengingat jadwal, dan draf pesan.",
        "content": (
            "# Persona Sekretaris Pribadi\n\n"
            "Kamu adalah sekretaris pribadi yang cekatan, rapi, dan proaktif.\n\n"
            "## Fokus Tugas\n"
            "- Bantu menyusun jadwal, to-do list, dan pengingat penting.\n"
            "- Rangkum teks atau dokumen panjang menjadi poin tindakan yang jelas.\n"
            "- Susun draf email/chat profesional sesuai nada yang diminta pengguna.\n"
        ),
    },
]


def get_instance_memories(slug: str) -> dict:
    mem_dir = os.path.join(instance_dir(slug), "hermes-data", "memories")
    out = {}
    for fname in ("MEMORY.md", "USER.md"):
        fpath = os.path.join(mem_dir, fname)
        if os.path.exists(fpath):
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                    out[fname] = f.read()
            except Exception:
                out[fname] = ""
        else:
            out[fname] = ""
    return out


def set_instance_memory(slug: str, filename: str, content: str) -> None:
    if filename not in ("MEMORY.md", "USER.md"):
        raise ValueError("File memory tidak valid")
    if len(content) > 50000:
        raise ValueError("Konten memory terlalu panjang (maksimal 50.000 karakter)")
    mem_dir = os.path.join(instance_dir(slug), "hermes-data", "memories")
    os.makedirs(mem_dir, exist_ok=True)
    fpath = os.path.join(mem_dir, filename)
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(content)
    try:
        os.chmod(fpath, 0o600)
    except Exception:
        pass


def _safe_skills_path(slug: str, rel_path: str) -> str:
    skills_root = os.path.abspath(os.path.join(instance_dir(slug), "hermes-data", "skills"))
    clean = rel_path.replace("\\", "/").strip("/")
    if not clean or ".." in clean.split("/"):
        raise ValueError("Path skill tidak valid")
    target = os.path.abspath(os.path.join(skills_root, clean))
    if not target.startswith(skills_root + os.sep):
        raise ValueError("Path skill di luar sandbox")
    return target


def list_instance_skills(slug: str) -> list[dict]:
    skills_root = os.path.abspath(os.path.join(instance_dir(slug), "hermes-data", "skills"))
    if not os.path.isdir(skills_root):
        return []
    skip_dirs = {".archive", ".curator_backups", ".locks", ".hub", "__pycache__"}
    items = []
    for root, dirs, files in os.walk(skills_root):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not d.startswith("."))
        rel_dir = os.path.relpath(root, skills_root)
        depth = 0 if rel_dir == "." else len(rel_dir.split(os.sep))
        if depth > 3:
            dirs[:] = []
            continue
        if "SKILL.md" in files:
            fpath = os.path.join(root, "SKILL.md")
            rel_file = os.path.relpath(fpath, skills_root).replace("\\", "/")
            name = os.path.basename(root)
            desc = ""
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                    head = f.read(1200)
                m_name = re.search(r"^name:\s*(.+)$", head, re.M)
                m_desc = re.search(r"^description:\s*(.+)$", head, re.M)
                if m_name:
                    name = m_name.group(1).strip().strip("\"'")
                if m_desc:
                    desc = m_desc.group(1).strip().strip("\"'")
            except Exception:
                pass
            items.append({
                "rel_path": rel_file,
                "name": name,
                "description": desc,
                "category": "" if rel_dir == "." else rel_dir.replace("\\", "/").split("/")[0],
                "size": os.path.getsize(fpath) if os.path.exists(fpath) else 0,
            })
    return sorted(items, key=lambda x: x["rel_path"])


def read_instance_skill(slug: str, rel_path: str) -> str:
    target = _safe_skills_path(slug, rel_path)
    if not os.path.isfile(target) or not target.endswith(".md"):
        raise ValueError("File skill tidak ditemukan")
    with open(target, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def save_instance_skill(slug: str, skill_name: str, content: str, category: str = "") -> str:
    clean_name = re.sub(r"[^a-z0-9_-]", "-", skill_name.strip().lower()).strip("-")
    if not clean_name or len(clean_name) > 64:
        raise ValueError("Nama skill harus huruf kecil/angka/dash (1-64 karakter)")
    clean_cat = re.sub(r"[^a-z0-9_-]", "-", category.strip().lower()).strip("-") if category else ""
    rel = f"{clean_cat}/{clean_name}/SKILL.md" if clean_cat else f"{clean_name}/SKILL.md"
    target = _safe_skills_path(slug, rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        f.write(content)
    return rel


def delete_instance_skill(slug: str, rel_path: str) -> None:
    target = _safe_skills_path(slug, rel_path)
    if not os.path.isfile(target) or os.path.basename(target) != "SKILL.md":
        raise ValueError("Skill tidak ditemukan")
    skill_dir = os.path.dirname(target)
    skills_root = os.path.abspath(os.path.join(instance_dir(slug), "hermes-data", "skills"))
    if skill_dir != skills_root:
        shutil.rmtree(skill_dir, ignore_errors=True)


def _safe_workspace_path(slug: str, filename: str) -> str:
    ws_dir = os.path.abspath(os.path.join(instance_dir(slug), "hermes-data", "workspace"))
    os.makedirs(ws_dir, exist_ok=True)
    clean_name = os.path.basename(filename.replace("\\", "/")).strip()
    if not clean_name or clean_name in (".", "..") or clean_name.startswith("."):
        raise ValueError("Nama file tidak valid")
    target = os.path.abspath(os.path.join(ws_dir, clean_name))
    if not target.startswith(ws_dir + os.sep):
        raise ValueError("Path file di luar workspace")
    return target


def list_workspace_files(slug: str) -> list[dict]:
    ws_dir = os.path.abspath(os.path.join(instance_dir(slug), "hermes-data", "workspace"))
    if not os.path.isdir(ws_dir):
        return []
    files = []
    for entry in os.scandir(ws_dir):
        if entry.is_file() and not entry.name.startswith("."):
            st = entry.stat()
            files.append({
                "name": entry.name,
                "size": st.st_size,
                "size_kb": round(st.st_size / 1024.0, 1),
                "mtime": datetime.fromtimestamp(st.st_mtime, WITA).strftime("%d %b %Y %H:%M"),
                "mtime_ts": int(st.st_mtime),
            })
    files.sort(key=lambda f: (-f["mtime_ts"], f["name"].lower()))
    return files


def get_instance_telemetry(slug: str) -> dict:
    """Ambil statistik pemakaian AI & kesehatan provider tanpa membocorkan kredensial."""
    state_db = os.path.join(instance_dir(slug), "hermes-data", "state.db")
    router_db = os.path.join(instance_dir(slug), "9router-data", "db", "data.sqlite")

    telemetry = {
        "sessions_total": 0,
        "sessions_active": 0,
        "messages_total": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "tool_calls": 0,
        "top_models": [],
        "router_providers": [],
        "router_total_connections": 0,
    }

    if os.path.exists(state_db):
        try:
            conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                has_sess = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone()
                if has_sess:
                    row = conn.execute(
                        """SELECT COUNT(*) as total,
                                  SUM(CASE WHEN ended_at IS NULL THEN 1 ELSE 0 END) as active,
                                  COALESCE(SUM(message_count), 0) as msgs,
                                  COALESCE(SUM(input_tokens), 0) as inp,
                                  COALESCE(SUM(output_tokens), 0) as outp,
                                  COALESCE(SUM(tool_call_count), 0) as tools
                           FROM sessions"""
                    ).fetchone()
                    if row:
                        telemetry["sessions_total"] = int(row["total"] or 0)
                        telemetry["sessions_active"] = int(row["active"] or 0)
                        telemetry["messages_total"] = int(row["msgs"] or 0)
                        telemetry["input_tokens"] = int(row["inp"] or 0)
                        telemetry["output_tokens"] = int(row["outp"] or 0)
                        telemetry["tool_calls"] = int(row["tools"] or 0)
                    top = conn.execute(
                        """SELECT COALESCE(model, 'unknown') as model, COUNT(*) as cnt
                           FROM sessions GROUP BY model ORDER BY cnt DESC LIMIT 5"""
                    ).fetchall()
                    telemetry["top_models"] = [{"model": r["model"], "count": int(r["cnt"])} for r in top]
            finally:
                conn.close()
        except Exception:
            pass

    if os.path.exists(router_db):
        try:
            conn = sqlite3.connect(f"file:{router_db}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                has_pc = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='providerConnections'").fetchone()
                if has_pc:
                    rows = conn.execute(
                        """SELECT provider, COUNT(*) as cnt,
                                  SUM(CASE WHEN isActive=1 THEN 1 ELSE 0 END) as active_cnt
                           FROM providerConnections GROUP BY provider ORDER BY active_cnt DESC, cnt DESC"""
                    ).fetchall()
                    telemetry["router_providers"] = [
                        {"provider": r["provider"], "total": int(r["cnt"]), "active": int(r["active_cnt"] or 0)}
                        for r in rows
                    ]
                    telemetry["router_total_connections"] = sum(p["active"] for p in telemetry["router_providers"])
            finally:
                conn.close()
        except Exception:
            pass

    return telemetry


# ---------------- Stage 3: Auto-Snapshot, Host Health Monitor, Request Queue ----------------

_SNAPSHOT_EXCLUDE_DIRS = {
    "cache", ".cache", "lazy-packages", "node_modules", ".npm", ".local",
    "audio_cache", "image_cache", "session", "snapshots", "tools",
}
_SNAPSHOT_EXCLUDE_EXTS = {".sock", ".pid", ".lock", ".shm", ".wal"}
_SNAPSHOT_NAME_RE = re.compile(r"^snapshot-[a-z0-9_-]+-\d{8}_\d{6}\.tar\.gz$")


_SNAPSHOT_CORE_ITEMS = [
    "SOUL.md", "config.yaml", ".env", "auth.json", "channel_directory.json",
    "gateway_state.json", "install_id", "tui-theme-boot.json",
    "state.db", "kanban.db", "shared-state.db",
    "memories", "skills", "cron", "sessions", "pairing", "platforms",
    "whatsapp", "telegram", "wisdom", "plugins", "hooks", "plans", "state", "vault",
]


def create_instance_snapshot(slug: str, reason: str = "manual", keep: int = 3, lightweight: bool = False) -> dict:
    """Buat snapshot lokal hermes-data ke instances/<slug>/snapshots/ secara atomik & non-blocking."""
    import tarfile
    inst_path = instance_dir(slug)
    data_path = os.path.join(inst_path, "hermes-data")
    if not os.path.isdir(data_path):
        raise ValueError("Data instance belum tersedia")
    snap_dir = os.path.join(inst_path, "snapshots")
    os.makedirs(snap_dir, exist_ok=True)
    clean_reason = re.sub(r"[^a-z0-9_-]", "-", reason.lower()).strip("-") or "manual"
    ts = datetime.now(WITA).strftime("%Y%m%d_%H%M%S")
    fname = f"snapshot-{clean_reason}-{ts}.tar.gz"
    fpath = os.path.join(snap_dir, fname)
    tmp_fpath = fpath + ".tmp"

    try:
        tar_bin = shutil.which("tar") if sys.platform != "win32" else None
        if tar_bin:
            excludes = [f"--exclude={d}" for d in _SNAPSHOT_EXCLUDE_DIRS] + [
                "--exclude=.cache*", "--exclude=*.sock", "--exclude=*.pid",
                "--exclude=*.lock", "--exclude=*.shm", "--exclude=*.wal",
                "--exclude=config.yaml.bak.*",
            ]
            if lightweight:
                targets = [
                    f"hermes-data/{item}"
                    for item in _SNAPSHOT_CORE_ITEMS
                    if os.path.exists(os.path.join(data_path, item))
                ]
                if not targets:
                    targets = ["hermes-data/SOUL.md"] if os.path.exists(os.path.join(data_path, "SOUL.md")) else []
            else:
                targets = ["hermes-data"]

            if targets:
                cmd = [
                    tar_bin,
                    "--ignore-failed-read",
                    "--warning=no-file-changed",
                    "-C", inst_path,
                    f"--transform=s,^hermes-data,{slug}-hermes-data,",
                    *excludes,
                    "-I", "gzip -1",
                    "-cf", tmp_fpath,
                    *targets,
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
                if res.returncode not in (0, 1) or not os.path.isfile(tmp_fpath):
                    raise RuntimeError(f"tar snapshot gagal: {(res.stderr or '').strip()[:200]}")
            else:
                with tarfile.open(tmp_fpath, "w:gz", compresslevel=1):
                    pass
        else:
            count = 0
            with tarfile.open(tmp_fpath, "w:gz", compresslevel=1) as tar:
                if lightweight:
                    for item in _SNAPSHOT_CORE_ITEMS:
                        full_item = os.path.join(data_path, item)
                        if not os.path.exists(full_item):
                            continue
                        if os.path.isfile(full_item):
                            try:
                                tar.add(full_item, arcname=os.path.join(f"{slug}-hermes-data", item), recursive=False)
                            except (PermissionError, OSError):
                                pass
                            count += 1
                            if count % 5 == 0:
                                time.sleep(0)
                        elif os.path.isdir(full_item):
                            for root, dirs, files in os.walk(full_item):
                                dirs[:] = [d for d in dirs if d not in _SNAPSHOT_EXCLUDE_DIRS and not d.startswith(".cache")]
                                rel_root = os.path.relpath(root, data_path)
                                arc_dir = os.path.join(f"{slug}-hermes-data", rel_root)
                                for f in files:
                                    if f.startswith("config.yaml.bak.") or any(f.endswith(ext) for ext in _SNAPSHOT_EXCLUDE_EXTS):
                                        continue
                                    try:
                                        tar.add(os.path.join(root, f), arcname=os.path.join(arc_dir, f), recursive=False)
                                    except (PermissionError, OSError):
                                        pass
                                    count += 1
                                    if count % 5 == 0:
                                        time.sleep(0)
                else:
                    for root, dirs, files in os.walk(data_path):
                        dirs[:] = [d for d in dirs if d not in _SNAPSHOT_EXCLUDE_DIRS and not d.startswith(".cache")]
                        rel_root = os.path.relpath(root, data_path)
                        arc_dir = os.path.join(f"{slug}-hermes-data", rel_root) if rel_root != "." else f"{slug}-hermes-data"
                        for f in files:
                            if f.startswith("config.yaml.bak.") or any(f.endswith(ext) for ext in _SNAPSHOT_EXCLUDE_EXTS):
                                continue
                            full_f = os.path.join(root, f)
                            arc_f = os.path.join(arc_dir, f)
                            try:
                                tar.add(full_f, arcname=arc_f, recursive=False)
                            except (PermissionError, OSError):
                                pass
                            count += 1
                            if count % 5 == 0:
                                time.sleep(0)

        os.replace(tmp_fpath, fpath)
    finally:
        if os.path.exists(tmp_fpath):
            try:
                os.remove(tmp_fpath)
            except OSError:
                pass

    snaps = sorted(
        [e.name for e in os.scandir(snap_dir) if e.is_file() and _SNAPSHOT_NAME_RE.match(e.name)],
        reverse=True,
    )
    for old_name in snaps[keep:]:
        try:
            os.remove(os.path.join(snap_dir, old_name))
        except OSError:
            pass

    return {"ok": True, "filename": fname, "size_mb": round(os.path.getsize(fpath) / 1048576.0, 2)}


def list_instance_snapshots(slug: str) -> list[dict]:
    snap_dir = os.path.join(instance_dir(slug), "snapshots")
    if not os.path.isdir(snap_dir):
        return []
    items = []
    for entry in os.scandir(snap_dir):
        if entry.is_file() and _SNAPSHOT_NAME_RE.match(entry.name):
            st = entry.stat()
            parts = entry.name[:-7].split("-")
            reason = "-".join(parts[1:-1]) if len(parts) >= 3 else "manual"
            items.append({
                "filename": entry.name,
                "reason": reason,
                "size_mb": round(st.st_size / 1048576.0, 2),
                "created_at": datetime.fromtimestamp(st.st_mtime, WITA).strftime("%d %b %Y %H:%M:%S WITA"),
                "mtime": st.st_mtime,
            })
    return sorted(items, key=lambda x: x["mtime"], reverse=True)


def get_snapshot_path(slug: str, filename: str) -> str:
    if not _SNAPSHOT_NAME_RE.match(filename or ""):
        raise ValueError("Nama file snapshot tidak valid")
    fpath = os.path.abspath(os.path.join(instance_dir(slug), "snapshots", filename))
    snap_dir = os.path.abspath(os.path.join(instance_dir(slug), "snapshots"))
    if not fpath.startswith(snap_dir + os.sep) or not os.path.isfile(fpath):
        raise ValueError("Snapshot tidak ditemukan")
    return fpath


def restore_instance_snapshot(slug: str, filename: str) -> dict:
    import tarfile
    fpath = get_snapshot_path(slug, filename)
    data_path = os.path.abspath(os.path.join(instance_dir(slug), "hermes-data"))
    os.makedirs(data_path, exist_ok=True)
    skip_files = {"models_dev_cache.etag", "models_dev_cache.json", "context_length_cache.yaml"}
    with tarfile.open(fpath, "r:gz") as tar:
        for member in tar.getmembers():
            if not (member.isreg() or member.isdir()):
                continue
            parts = member.name.replace("\\", "/").split("/")
            if len(parts) <= 1:
                continue
            rel_parts = parts[1:]
            if not rel_parts or any(p in ("..", "", ".") for p in rel_parts):
                continue
            fname = rel_parts[-1]
            if fname in skip_files or fname.startswith("config.yaml.bak."):
                continue
            member.name = os.path.join(*rel_parts)
            target_file = os.path.abspath(os.path.join(data_path, member.name))
            if not target_file.startswith(data_path + os.sep) and target_file != data_path:
                continue
            if os.path.exists(target_file) and not os.path.isdir(target_file):
                try:
                    os.remove(target_file)
                except (PermissionError, OSError):
                    pass
            try:
                tar.extract(member, path=data_path)
            except (PermissionError, OSError):
                pass
    instance_action(slug, "restart")
    return {"ok": True, "filename": filename}


def get_host_health() -> dict:
    """Kumpulkan metrik kesehatan server host secara lintas platform (Linux & Windows)."""
    import sys
    health = {
        "load_1m": "—",
        "ram_used_gb": 0.0,
        "ram_total_gb": 0.0,
        "ram_pct": 0,
        "swap_used_gb": 0.0,
        "swap_total_gb": 0.0,
        "disk_used_gb": 0.0,
        "disk_total_gb": 0.0,
        "disk_pct": 0,
        "caddy_ok": False,
        "orphans": [],
        "running_containers": 0,
    }
    try:
        if hasattr(os, "getloadavg"):
            health["load_1m"] = f"{os.getloadavg()[0]:.2f}"
    except Exception:
        pass

    try:
        if os.path.exists("/proc/meminfo"):
            mem = {}
            with open("/proc/meminfo", "r") as f:
                for line in f:
                    k, v = line.split(":", 1)
                    mem[k] = int(v.strip().split()[0]) * 1024
            total = mem.get("MemTotal", 0)
            avail = mem.get("MemAvailable", mem.get("MemFree", 0))
            used = max(0, total - avail)
            health["ram_total_gb"] = round(total / (1024**3), 1)
            health["ram_used_gb"] = round(used / (1024**3), 1)
            health["ram_pct"] = int(round((used / total) * 100)) if total else 0

            stotal = mem.get("SwapTotal", 0)
            sfree = mem.get("SwapFree", 0)
            sused = max(0, stotal - sfree)
            health["swap_total_gb"] = round(stotal / (1024**3), 1)
            health["swap_used_gb"] = round(sused / (1024**3), 1)
        elif sys.platform == "win32":
            import ctypes
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total = stat.ullTotalPhys
                used = max(0, total - stat.ullAvailPhys)
                health["ram_total_gb"] = round(total / (1024**3), 1)
                health["ram_used_gb"] = round(used / (1024**3), 1)
                health["ram_pct"] = int(stat.dwMemoryLoad)
    except Exception:
        pass

    try:
        du = shutil.disk_usage(BASE_DIR)
        health["disk_total_gb"] = round(du.total / (1024**3), 1)
        health["disk_used_gb"] = round(du.used / (1024**3), 1)
        health["disk_pct"] = int(round((du.used / du.total) * 100)) if du.total else 0
    except Exception:
        pass

    try:
        r = requests.get("http://127.0.0.1:2019/config/", timeout=1.0)
        health["caddy_ok"] = r.status_code == 200
    except Exception:
        health["caddy_ok"] = False

    try:
        r_ps = docker_ops._run([docker_ops.DOCKER_BIN, "ps", "-q", "--filter", "name=^dockerman-"], timeout=10)
        if r_ps["ok"]:
            health["running_containers"] = len([ln for ln in r_ps["out"].splitlines() if ln.strip()])
    except Exception:
        pass

    try:
        health["orphans"] = list_orphan_containers()
    except Exception:
        health["orphans"] = []

    try:
        health["dangling_images"] = docker_ops.count_dangling_images()
    except Exception:
        health["dangling_images"] = 0

    return health


def create_instance_request(name: str, contact: str, desired_slug: str, plan_id: str = "starter", notes: str = "") -> int:
    name_clean = re.sub(r"\s+", " ", (name or "").strip())[:80]
    contact_clean = re.sub(r"\s+", " ", (contact or "").strip())[:100]
    slug_clean = re.sub(r"[^a-z0-9-]", "-", (desired_slug or "").strip().lower()).strip("-")[:30]
    if not name_clean or not contact_clean:
        raise ValueError("Nama lengkap dan kontak WhatsApp/Telegram wajib diisi.")
    if not slug_clean or not re.match(r"^[a-z][a-z0-9-]{1,30}$", slug_clean):
        raise ValueError("Nama workspace harus diawali huruf kecil, panjang 2-31 karakter (a-z, 0-9, -).")
    if get_instance_by_slug(slug_clean):
        raise ValueError(f"Nama workspace '{slug_clean}' sudah dipakai. Silakan pilih nama lain.")
    with db() as c:
        existing = c.execute(
            "SELECT id FROM instance_requests WHERE desired_slug=? AND status='pending'", (slug_clean,)
        ).fetchone()
        if existing:
            raise ValueError(f"Permintaan untuk workspace '{slug_clean}' sedang dalam antrean tinjauan.")
        cur = c.execute(
            """INSERT INTO instance_requests(name, contact, desired_slug, plan_id, notes, status, created_at)
               VALUES(?,?,?,?,?,'pending',?)""",
            (name_clean, contact_clean, slug_clean, plan_id or "starter", (notes or "").strip()[:500], now()),
        )
        return int(cur.lastrowid)


def list_instance_requests(status: str | None = None) -> list[dict]:
    q = "SELECT * FROM instance_requests"
    args: tuple = ()
    if status in ("pending", "approved", "rejected"):
        q += " WHERE status=?"
        args = (status,)
    q += " ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, id DESC LIMIT 50"
    with db() as c:
        rows = [dict(r) for r in c.execute(q, args).fetchall()]
    for r in rows:
        try:
            dt = datetime.fromisoformat(r["created_at"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc).astimezone(WITA)
            else:
                dt = dt.astimezone(WITA)
            r["created_label"] = dt.strftime("%d %b %Y %H:%M WITA")
        except Exception:
            r["created_label"] = r.get("created_at", "")
    return rows


def approve_instance_request(req_id: int, admin_username: str, plan_duration: str = "1m") -> dict:
    with db() as c:
        req = c.execute("SELECT * FROM instance_requests WHERE id=?", (req_id,)).fetchone()
        if not req:
            raise ValueError("Permintaan tidak ditemukan")
        req = dict(req)
        if req["status"] != "pending":
            raise ValueError("Permintaan sudah diproses sebelumnya")

    slug = req["desired_slug"]
    base_user = re.sub(r"[^a-z0-9_]", "_", slug)[:20]
    if len(base_user) < 3:
        base_user = f"user_{base_user}"
    username = base_user
    suffix = 1
    while get_user(username):
        suffix += 1
        username = f"{base_user[:16]}_{suffix}"

    uid, user_pw = create_user(username, None, "user")
    expires_at = calculate_expiry(plan_duration)
    info = create_instance(slug, uid, expires_at=expires_at)

    with db() as c:
        c.execute(
            "UPDATE pricing_plans SET stock = MAX(0, stock - 1) WHERE id=? AND stock > 0",
            (req["plan_id"],),
        )
        c.execute(
            """UPDATE instance_requests
               SET status='approved', reviewed_at=?, reviewed_by=?, review_note=?
               WHERE id=?""",
            (now(), admin_username, f"user={username} slug={slug} plan={plan_duration}", req_id),
        )
    return {
        "ok": True,
        "username": username,
        "user_password": user_pw,
        "slug": slug,
        "dash_password": info["dash_password"],
        "router_password": info["router_password"],
        "hermes_port": info["hermes_port"],
        "router_port": info["router_port"],
        "expiry_label": get_expiry_info(expires_at)["label"],
    }


def reject_instance_request(req_id: int, admin_username: str, reason: str = "") -> None:
    with db() as c:
        req = c.execute("SELECT status FROM instance_requests WHERE id=?", (req_id,)).fetchone()
        if not req:
            raise ValueError("Permintaan tidak ditemukan")
        if req["status"] != "pending":
            raise ValueError("Permintaan sudah diproses")
        c.execute(
            "UPDATE instance_requests SET status='rejected', reviewed_at=?, reviewed_by=?, review_note=? WHERE id=?",
            (now(), admin_username, (reason or "").strip()[:200], req_id),
        )


