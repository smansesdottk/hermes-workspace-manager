#!/usr/bin/env python3
"""docker_ops.py — satu-satunya jalur eksekusi Docker untuk panel.

Aturan keamanan:
- Tidak ada shell string: setiap perintah berupa list argv.
- Allowlist operasi eksplisit; tidak ada endpoint generik "jalankan command".
- Nama instance selalu divalidasi slug ketat (a-z0-9-) sebelum dipakai.
- docker exec hanya diizinkan pada container milik instance yang diverifikasi.
"""
from __future__ import annotations

import json
import os
import pty
import re
import shutil
import struct
import subprocess
import threading
import time
import uuid
import fcntl
import termios

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
DOCKER_BIN = "/usr/bin/docker"


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise ValueError("slug tidak valid")
    return slug


def _run(argv: list[str], timeout: int = 60) -> dict:
    """Jalankan subprocess tanpa shell. Return dict hasil."""
    try:
        p = subprocess.run(
            argv, capture_output=True, text=True,
            timeout=timeout, env={"PATH": "/usr/bin:/bin:/usr/local/bin"},
        )
        return {"ok": p.returncode == 0, "out": p.stdout[-20000:], "err": p.stderr[-8000:], "code": p.returncode}
    except subprocess.TimeoutExpired:
        return {"ok": False, "out": "", "err": f"timeout after {timeout}s", "code": -1}
    except FileNotFoundError as e:
        return {"ok": False, "out": "", "err": str(e), "code": -1}


def compose(project_dir: str, *args: str, timeout: int = 300) -> dict:
    """docker compose di dalam folder project instance."""
    return _run([DOCKER_BIN, "compose", "-f", f"{project_dir}/compose.yaml", "--project-directory", project_dir,
                 *args], timeout=timeout)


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
    r = _run([DOCKER_BIN, "logs", "--tail", str(tail), container_name(instance, service)], timeout=45)
    text = r["out"] or r["err"]
    # strip ANSI agar log aman ditampilkan mentah di browser
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


def stats_line(container: str) -> dict | None:
    r = _run([DOCKER_BIN, "stats", "--no-stream", "--format",
              "{{.MemUsage}}\\t{{.CPUPerc}}", container], timeout=45)
    if not r["ok"]:
        return None
    parts = r["out"].strip().split("\t")
    if len(parts) != 2:
        return None
    return {"mem": parts[0].strip(), "cpu": parts[1].strip()}


def disk_usage(path: str) -> int:
    """du -sb pada folder data instance."""
    r = _run(["/usr/bin/du", "-sb", path], timeout=60)
    if not r["ok"]:
        return 0
    try:
        return int(r["out"].split()[0])
    except (ValueError, IndexError):
        return 0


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
    """Memastikan environment terminal interaktif di container Hermes lengkap:
    - /etc/profile.d/hermes.sh agar login shell (bash -l) mewarisi PATH dan variabel Hermes
    - Symlink /usr/local/bin/hermes -> /opt/hermes/bin/hermes
    - Symlink /usr/local/bin/python -> /opt/hermes/.venv/bin/python
    - Symlink /usr/local/bin/pip -> /opt/hermes/.venv/bin/pip
    - sudo wrapper (exec "$@") jika sudo belum ada
    - /root/.bashrc memuat PATH lengkap dan prompt root yang informatif
    """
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
    with _setup_lock:
        _cleanup_setup_runs()
        for run_id, run in _setup_runs.items():
            if run["instance"] == instance and run["process"].poll() is None:
                return run_id
        
        # Pastikan environment terminal di dalam container siap
        ensure_container_terminal_env(instance)

        fd, child_fd = pty.openpty()
        
        # Set default window size (80 cols x 24 rows)
        try:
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
        if not run:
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
    return os_access() and shutil.which(DOCKER_BIN) is not None


def os_access() -> bool:
    import os
    return os.access(DOCKER_BIN, os.X_OK)
