#!/usr/bin/env python3
"""docker_ops.py — satu-satunya jalur eksekusi Docker untuk panel (Linux & Windows).

Aturan keamanan:
- Tidak ada shell string: setiap perintah berupa list argv.
- Allowlist operasi eksplisit; tidak ada endpoint generik "jalankan command".
- Nama instance selalu divalidasi slug ketat (a-z0-9-) sebelum dipakai.
- docker exec hanya diizinkan pada container milik instance yang diverifikasi.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid

# Modul PTY POSIX (hanya ada di Linux/macOS, tidak tersedia secara bawaan di Windows)
try:
    import pty
    import tty
    import termios
    import fcntl
    _HAS_PTY = True
except ImportError:
    pty = None
    tty = None
    termios = None
    fcntl = None
    _HAS_PTY = False


def _find_docker_bin() -> str:
    """Mencari lokasi biner docker secara cerdas lintas platform."""
    which_docker = shutil.which("docker")
    if which_docker:
        return which_docker
    if sys.platform == "win32":
        win_candidates = [
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Docker", "Docker", "resources", "bin", "docker.exe"),
            os.path.join(os.environ.get("ProgramW6432", r"C:\Program Files"), "Docker", "Docker", "resources", "bin", "docker.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", r"C:\Users\Default\AppData\Local"), "Docker", "resources", "bin", "docker.exe"),
        ]
        for c in win_candidates:
            if os.path.isfile(c):
                return c
        return "docker"
    return "/usr/bin/docker" if os.path.isfile("/usr/bin/docker") else "docker"


SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
DOCKER_BIN = _find_docker_bin()

# Ringan TTL cache untuk mengurangi beban subprocess polling (/links & /dashboard)
_STATS_CACHE: dict[str, tuple[float, dict | None]] = {}
_DISK_CACHE: dict[str, tuple[float, int]] = {}
_CACHE_LOCK = threading.Lock()
_STATS_TTL_SEC = 12.0
_DISK_TTL_SEC = 30.0


def invalidate_instance_cache(slug: str | None = None) -> None:
    """Bersihkan cache stats & disk untuk instance tertentu (atau seluruh cache)."""
    with _CACHE_LOCK:
        if slug is None:
            _STATS_CACHE.clear()
            _DISK_CACHE.clear()
            return
        for s in ("hermes", "9router"):
            _STATS_CACHE.pop(container_name(slug, s), None)
        for p in list(_DISK_CACHE.keys()):
            if os.path.basename(p.rstrip("/\\")) == slug:
                _DISK_CACHE.pop(p, None)


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise ValueError("slug tidak valid")
    return slug


def _run(argv: list[str], timeout: int = 60) -> dict:
    """Jalankan subprocess tanpa shell secara lintas platform. Return dict hasil."""
    env = os.environ.copy()
    if sys.platform != "win32":
        env["PATH"] = "/usr/bin:/bin:/usr/local/bin:" + env.get("PATH", "")
    else:
        extra_paths = [
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Docker", "Docker", "resources", "bin"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Docker", "Docker", "resources"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Docker", "Docker"),
            os.path.join(os.environ.get("ProgramW6432", r"C:\Program Files"), "Docker", "Docker", "resources", "bin"),
            os.path.join(os.environ.get("ProgramW6432", r"C:\Program Files"), "Docker", "Docker", "resources"),
            os.path.join(os.environ.get("ProgramW6432", r"C:\Program Files"), "Docker", "Docker"),
            os.path.join(os.environ.get("LOCALAPPDATA", r"C:\Users\Default\AppData\Local"), "Docker", "resources", "bin"),
            os.path.join(os.environ.get("LOCALAPPDATA", r"C:\Users\Default\AppData\Local"), "Programs", "Docker", "Docker", "resources", "bin"),
        ]
        curr_path = env.get("PATH", "")
        for ep in extra_paths:
            if os.path.isdir(ep) and ep not in curr_path:
                curr_path = ep + os.pathsep + curr_path
        env["PATH"] = curr_path

        # Isolasi DOCKER_CONFIG di Windows untuk mencegah crash docker-credential-desktop saat pull
        docker_clean_cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".docker_clean_config")
        try:
            os.makedirs(docker_clean_cfg, exist_ok=True)
            cfg_file = os.path.join(docker_clean_cfg, "config.json")
            if not os.path.isfile(cfg_file):
                with open(cfg_file, "w", encoding="utf-8") as f:
                    f.write("{}\n")
            env["DOCKER_CONFIG"] = docker_clean_cfg
        except Exception:
            pass

    try:
        p = subprocess.run(
            argv, capture_output=True, text=True,
            timeout=timeout, env=env,
        )
        return {"ok": p.returncode == 0, "out": p.stdout[-20000:], "err": p.stderr[-8000:], "code": p.returncode}
    except subprocess.TimeoutExpired:
        return {"ok": False, "out": "", "err": f"timeout after {timeout}s", "code": -1}
    except FileNotFoundError as e:
        return {"ok": False, "out": "", "err": str(e), "code": -1}


def compose(project_dir: str, *args: str, timeout: int = 300) -> dict:
    """docker compose di dalam folder project instance (dukung Compose V2 & V1)."""
    compose_file = os.path.join(project_dir, "compose.yaml")
    if not os.path.isfile(compose_file):
        alt = os.path.join(project_dir, "docker-compose.yml")
        if os.path.isfile(alt):
            compose_file = alt

    cmd = [DOCKER_BIN, "compose", "-f", compose_file, "--project-directory", project_dir, *args]
    r = _run(cmd, timeout=timeout)

    if not r["ok"] and ("is not a docker command" in r["err"] or "unknown shorthand flag" in r["err"] or "unknown flag" in r["err"]):
        dc_bin = shutil.which("docker-compose") or "docker-compose"
        alt_cmd = [dc_bin, "-f", compose_file, "--project-directory", project_dir, *args]
        r_alt = _run(alt_cmd, timeout=timeout)
        if r_alt["ok"] or r_alt["code"] == 0:
            return r_alt

    return r


def container_name(instance: str, service: str) -> str:
    return f"dockerman-{instance}-{service}"


def ps_one(instance: str, service: str) -> bool:
    r = _run([DOCKER_BIN, "inspect", "-f", "{{.State.Running}}", container_name(instance, service)])
    return r["ok"] and r["out"].strip() == "true"


def start_one(instance: str, service: str, timeout: int = 120) -> dict:
    """Start satu kontainer secara langsung (fallback jika compose melewatkan service)."""
    validate_slug(instance)
    return _run([DOCKER_BIN, "start", container_name(instance, service)], timeout=timeout)


def inspect_json(name: str) -> list | None:
    r = _run([DOCKER_BIN, "inspect", name])
    if not r["ok"]:
        return None
    return json.loads(r["out"])


def logs(instance: str, service: str, tail: int = 120) -> str:
    tail = max(10, min(int(tail), 500))
    cname = container_name(instance, service)
    r = _run([DOCKER_BIN, "logs", "--tail", str(tail), cname], timeout=45)
    err_msg = str(r.get("err") or "")
    text = str(r.get("out") or "") + (("\n" + err_msg) if err_msg else "")

    if not text.strip():
        st = inspect_json(cname)
        if st and isinstance(st, list) and len(st) > 0:
            state = st[0].get("State", {})
            status = state.get("Status", "unknown")
            started = state.get("StartedAt", "-")
            text = f"[{cname} status: {status}, started: {started}]\n(Belum ada output log baru dari container ini)"
        else:
            text = f"(Belum ada log dari container {cname})"
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).strip()


def stats_line(container: str, use_cache: bool = True) -> dict | None:
    now = time.monotonic()
    if use_cache:
        with _CACHE_LOCK:
            cached = _STATS_CACHE.get(container)
            if cached and (now - cached[0]) < _STATS_TTL_SEC:
                return cached[1]
    r = _run([DOCKER_BIN, "stats", "--no-stream", "--format",
              "{{.MemUsage}}\\t{{.CPUPerc}}", container], timeout=45)
    result = None
    if r["ok"]:
        parts = r["out"].strip().split("\t")
        if len(parts) == 2:
            result = {"mem": parts[0].strip(), "cpu": parts[1].strip()}
    if use_cache:
        with _CACHE_LOCK:
            _STATS_CACHE[container] = (now, result)
    return result


def disk_usage(path: str, use_cache: bool = True) -> int:
    """Menghitung total ukuran folder data instance lintas platform (dengan TTL cache 30 detik)."""
    if not os.path.exists(path):
        return 0
    now = time.monotonic()
    if use_cache:
        with _CACHE_LOCK:
            cached = _DISK_CACHE.get(path)
            if cached and (now - cached[0]) < _DISK_TTL_SEC:
                return cached[1]

    val = None
    if sys.platform != "win32" and shutil.which("du"):
        r = _run([shutil.which("du") or "/usr/bin/du", "-sb", path], timeout=60)
        if r["ok"]:
            try:
                val = int(r["out"].split()[0])
            except (ValueError, IndexError):
                val = None

    if val is None:
        total = 0
        try:
            for root, _, files in os.walk(path):
                for f in files:
                    fp = os.path.join(root, f)
                    try:
                        if not os.path.islink(fp):
                            total += os.path.getsize(fp)
                    except OSError:
                        pass
        except Exception:
            pass
        val = total

    if use_cache:
        with _CACHE_LOCK:
            _DISK_CACHE[path] = (now, val)
    return val


def list_orphan_containers(active_slugs: set[str]) -> list[dict]:
    """Deteksi container dockerman-* yang tidak terdaftar lagi di database panel."""
    r = _run([DOCKER_BIN, "ps", "-a", "--filter", "name=^dockerman-",
              "--format", "{{.Names}}\t{{.Status}}\t{{.State}}"], timeout=15)
    if not r["ok"]:
        return []
    orphans = []
    for line in r["out"].splitlines():
        parts = line.split("\t")
        if not parts or not parts[0]:
            continue
        cname = parts[0].strip()
        m = re.match(r"^dockerman-(.+)-(hermes|9router)$", cname)
        if not m:
            continue
        slug = m.group(1)
        if slug not in active_slugs:
            orphans.append({
                "name": cname,
                "slug": slug,
                "service": m.group(2),
                "status": parts[1].strip() if len(parts) > 1 else "",
                "state": parts[2].strip() if len(parts) > 2 else "",
            })
    return orphans


def cleanup_orphan_containers(active_slugs: set[str]) -> dict:
    """Hapus container & network dockerman yatim yang tidak ada di database panel."""
    orphans = list_orphan_containers(active_slugs)
    removed = []
    failed = []
    for o in orphans:
        res = _run([DOCKER_BIN, "rm", "-f", o["name"]], timeout=30)
        if res["ok"]:
            removed.append(o["name"])
        else:
            failed.append({"name": o["name"], "error": res.get("err", "")})
    net_res = _run([DOCKER_BIN, "network", "ls", "--filter", "name=^dm-net-", "--format", "{{.Name}}"], timeout=15)
    removed_nets = []
    if net_res["ok"]:
        for net_name in net_res["out"].splitlines():
            net_name = net_name.strip()
            if net_name.startswith("dm-net-"):
                nslug = net_name[len("dm-net-"):]
                if nslug and nslug not in active_slugs:
                    rm_net = _run([DOCKER_BIN, "network", "rm", net_name], timeout=15)
                    if rm_net["ok"]:
                        removed_nets.append(net_name)
    return {"removed": removed, "failed": failed, "removed_networks": removed_nets}


def count_dangling_images() -> int:
    """Hitung jumlah Docker image menggantung (<none>) yang bisa dibersihkan."""
    r = _run([DOCKER_BIN, "images", "-f", "dangling=true", "-q"], timeout=15)
    if not r["ok"]:
        return 0
    return len([ln for ln in r["out"].splitlines() if ln.strip()])


def prune_dangling_images() -> dict:
    """Bersihkan Docker image menggantung (<none>) untuk menghemat ruang disk."""
    before = count_dangling_images()
    r = _run([DOCKER_BIN, "image", "prune", "-f"], timeout=120)
    after = count_dangling_images()
    return {
        "ok": r["ok"],
        "removed_count": max(0, before - after),
        "remaining": after,
        "output": r.get("out", ""),
        "error": r.get("err", ""),
    }


# Terminal PTY session management
_setup_runs: dict[str, dict] = {}
_setup_lock = threading.Lock()
_SETUP_TTL = 30 * 60  # 30 menit per sesi terminal


def _cleanup_setup_runs() -> None:
    now = time.monotonic()
    for run_id, run in list(_setup_runs.items()):
        if now - run["started"] > _SETUP_TTL or run["process"].poll() is not None:
            try:
                os.close(run["fd"])
            except OSError:
                pass
            _setup_runs.pop(run_id, None)


def ensure_container_terminal_env(instance: str) -> None:
    """Memastikan environment terminal interaktif di container Hermes lengkap."""
    try:
        if not ps_one(instance, "hermes"):
            return
        cname = container_name(instance, "hermes")
        setup_script = (
            'if [ ! -f /etc/profile.d/hermes.sh ] || [ ! -e /usr/local/bin/hermes ]; then\n'
            '  cat << "EOF" > /etc/profile.d/hermes.sh\n'
            'export PATH="/opt/hermes/bin:/opt/hermes/.venv/bin:/opt/data/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\n'
            'export HERMES_HOME="/opt/data"\n'
            'export HERMES_PYTHON="/opt/hermes/.venv/bin/python"\n'
            'export HERMES_RUNTIME_DIR="/opt/hermes/tools"\n'
            'export PLAYWRIGHT_BROWSERS_PATH="/opt/hermes/tools"\n'
            'export HERMES_WEB_DIST="/opt/hermes/hermes_cli/web_dist"\n'
            'export HERMES_TUI_DIR="/opt/hermes/ui-tui"\n'
            'export TERM="xterm-256color"\n'
            'export COLORTERM="truecolor"\n'
            'export LANG="C.UTF-8"\n'
            'export LC_ALL="C.UTF-8"\n'
            'EOF\n'
            '  chmod 0644 /etc/profile.d/hermes.sh 2>/dev/null || true\n'
            '  ln -sf /opt/hermes/bin/hermes /usr/local/bin/hermes 2>/dev/null || true\n'
            '  ln -sf /opt/hermes/.venv/bin/python /usr/local/bin/python 2>/dev/null || true\n'
            '  if [ ! -f /opt/hermes/.venv/bin/pip ] && [ -x /opt/hermes/.venv/bin/python3 ]; then\n'
            '    /opt/hermes/.venv/bin/python3 -m ensurepip --default-pip 2>/dev/null || true\n'
            '  fi\n'
            '  if [ -f /opt/hermes/.venv/bin/pip ]; then\n'
            '    ln -sf /opt/hermes/.venv/bin/pip /usr/local/bin/pip 2>/dev/null || true\n'
            '    ln -sf /opt/hermes/.venv/bin/pip3 /usr/local/bin/pip3 2>/dev/null || true\n'
            '  fi\n'
            '  if [ ! -f /usr/bin/sudo ] && [ ! -f /usr/local/bin/sudo ]; then\n'
            '    cat << "EOF" > /usr/local/bin/sudo\n'
            '#!/bin/sh\n'
            'exec "$@"\n'
            'EOF\n'
            '    chmod 0755 /usr/local/bin/sudo 2>/dev/null || true\n'
            '  fi\n'
            '  for rc in /etc/bash.bashrc /root/.bashrc; do\n'
            '    if [ -f "$rc" ] && ! grep -q "/opt/hermes/bin" "$rc"; then\n'
            '      echo \'export PATH="/opt/hermes/bin:/opt/hermes/.venv/bin:/opt/data/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\' >> "$rc"\n'
            '      echo \'export HERMES_HOME="/opt/data"\' >> "$rc"\n'
            '      echo \'export HERMES_PYTHON="/opt/hermes/.venv/bin/python"\' >> "$rc"\n'
            '    fi\n'
            '  done\n'
            '  if [ -f /root/.bashrc ] && ! grep -q "root@" /root/.bashrc; then\n'
            '    echo "PS1=\'\\\\[\\\\033[01;32m\\\\]root@\\\\h\\\\[\\\\033[00m\\\\]:\\\\[\\\\033[01;34m\\\\]\\\\w\\\\[\\\\033[00m\\\\]# \'" >> /root/.bashrc\n'
            '  fi\n'
            'fi\n'
        )
        _run([DOCKER_BIN, "exec", cname, "sh", "-c", setup_script], timeout=10)
    except Exception:
        pass


def start_instance_terminal(instance: str) -> str:
    """Membuka PTY Bash interaktif di dalam container Hermes (terisolasi)."""
    validate_slug(instance)
    if not ps_one(instance, "hermes"):
        raise RuntimeError("Container Hermes tidak sedang berjalan")
    if not _HAS_PTY or pty is None:
        raise RuntimeError("Fitur PTY Terminal interaktif berbasis Linux/Unix belum didukung di native Windows host. Gunakan terminal CLI langsung via 'docker exec'.")
    with _setup_lock:
        _cleanup_setup_runs()
        for run_id, run in _setup_runs.items():
            if run["instance"] == instance and run["process"].poll() is None:
                return run_id

        ensure_container_terminal_env(instance)

        fd, child_fd = pty.openpty()
        try:
            if fcntl and termios:
                winsize = struct.pack("HHHH", 24, 80, 0, 0)
                fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
        except Exception:
            pass

        process = subprocess.Popen(
            [DOCKER_BIN, "exec", "-i", "-t",
             "-e", "TERM=xterm-256color",
             "-e", "COLORTERM=truecolor",
             "-e", "LANG=C.UTF-8",
             "-e", "LC_ALL=C.UTF-8",
             "-e", "PATH=/opt/hermes/bin:/opt/hermes/.venv/bin:/opt/data/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
             "-e", "HERMES_HOME=/opt/data",
             "-e", "HERMES_PYTHON=/opt/hermes/.venv/bin/python",
             "-e", "HERMES_RUNTIME_DIR=/opt/hermes/tools",
             "-e", "PLAYWRIGHT_BROWSERS_PATH=/opt/hermes/tools",
             "-e", "HERMES_WEB_DIST=/opt/hermes/hermes_cli/web_dist",
             "-e", "HERMES_TUI_DIR=/opt/hermes/ui-tui",
             "-w", "/opt/data",
             container_name(instance, "hermes"), "/bin/bash", "-l"],
            stdin=child_fd, stdout=child_fd, stderr=child_fd,
            env={"PATH": "/usr/bin:/bin:/usr/local/bin", "TERM": "xterm-256color"}, close_fds=True,
        )
        os.close(child_fd)
        os.set_blocking(fd, False)
        run_id = uuid.uuid4().hex
        _setup_runs[run_id] = {"instance": instance, "fd": fd, "process": process, "started": time.monotonic()}
        return run_id


def read_instance_terminal(run_id: str) -> dict:
    """Membaca output stream PTY terminal."""
    with _setup_lock:
        _cleanup_setup_runs()
        run = _setup_runs.get(run_id)
        if not run:
            return {"done": True, "output": "\r\n[Sesi terminal telah berakhir]\r\n"}
        output = ""
        while True:
            try:
                chunk = os.read(run["fd"], 16384)
                if not chunk:
                    break
                output += chunk.decode("utf-8", "replace")
            except BlockingIOError:
                break
            except OSError:
                break
        done = run["process"].poll() is not None
        if done:
            _cleanup_setup_runs()
        return {"done": done, "output": output}


def write_instance_terminal(run_id: str, data: str) -> None:
    """Mengirim input teks atau kontrol tombol ke PTY terminal."""
    if not isinstance(data, str) or len(data) > 8192:
        raise ValueError("input terminal tidak valid")
    with _setup_lock:
        _cleanup_setup_runs()
        run = _setup_runs.get(run_id)
        if not run:
            raise RuntimeError("Sesi terminal telah berakhir")
        os.write(run["fd"], data.encode("utf-8"))


def resize_instance_terminal(run_id: str, rows: int, cols: int) -> None:
    """Mengubah ukuran geometri terminal PTY secara dinamis."""
    with _setup_lock:
        run = _setup_runs.get(run_id)
        if not run or not fcntl or not termios:
            return
        try:
            r = max(1, min(int(rows), 200))
            c = max(1, min(int(cols), 500))
            winsize = struct.pack("HHHH", r, c, 0, 0)
            fcntl.ioctl(run["fd"], termios.TIOCSWINSZ, winsize)
        except Exception:
            pass


def stop_instance_terminal(run_id: str) -> None:
    with _setup_lock:
        run = _setup_runs.pop(run_id, None)
        if not run:
            return
        try:
            run["process"].terminate()
            run["process"].wait(timeout=2)
        except Exception:
            try:
                run["process"].kill()
            except Exception:
                pass
        try:
            os.close(run["fd"])
        except OSError:
            pass


def kill_all_setup_runs() -> None:
    """Dipanggil saat panel berhenti: pastikan tidak ada PTY docker exec yatim."""
    with _setup_lock:
        for run in _setup_runs.values():
            process = run.get("process")
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=2)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass
            try:
                os.close(run["fd"])
            except OSError:
                pass
        _setup_runs.clear()


# Backward compatibility aliases
start_model_setup = start_instance_terminal
read_model_setup = read_instance_terminal
write_model_setup = write_instance_terminal
stop_model_setup = stop_instance_terminal


def has_docker() -> bool:
    return shutil.which(DOCKER_BIN) is not None or shutil.which("docker") is not None


def has_image(image_name: str) -> bool:
    """Mengecek apakah image docker tertentu sudah ada di mesin lokal."""
    r = _run([DOCKER_BIN, "image", "inspect", image_name], timeout=15)
    return r["ok"] and r["code"] == 0


def os_access() -> bool:
    return os.access(DOCKER_BIN, os.X_OK)
