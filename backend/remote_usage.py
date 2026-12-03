"""Kiro sessions on other machines (a server, a second Mac), mirrored for Stats.

Kiro bills the account, not the machine, so credits spent by kiro-cli on a
server never show in this Mac's session files. Each remote machine is an SSH
host alias from ``~/.ssh/config``. A sync:

1. runs a small Python script on the host over SSH. It lists the session files
   changed in the last ``usage.WINDOW_DAYS`` days (V1 ``cli/<id>.json``, V3
   ``<hash>/sess_*/messages.jsonl`` and ``session.json``) and reports the
   host's health: kiro-cli version, whether DNS resolves (a server that lost
   its route to the internet still answers over Tailscale), and the time of
   the newest session file;
2. copies those files with ``rsync --files-from`` into
   ``STATE_DIR/remote/<host>/sessions/``. rsync keeps modification times, so
   ``usage.per_day`` reads and caches the mirror like local sessions. Nothing
   is deleted from the mirror: credits spent stay counted after the remote
   session is removed. Files older than the window are pruned.

The status of the last sync is written to ``STATE_DIR/remote/<host>/status.json``.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import usage as usage_mod

SETTINGS_KEY = "remote-kiro-hosts"
SYNC_EVERY = 600  # seconds between background syncs
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10"]
# An ssh_config alias or user@host. No leading dash, so it cannot become an option.
HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@-]{0,99}$")

ROOT: Path | None = None  # set by the app: STATE_DIR / "remote"

_lock = threading.Lock()  # one sync at a time
_thread: threading.Thread | None = None

# Runs on the remote host with its own python3. Prints one JSON object.
REMOTE_SCRIPT = r"""
import json, os, socket, subprocess, time
base = os.path.expanduser("~/.kiro/sessions")
cutoff = time.time() - %(days)d * 86400
files, newest = [], 0.0
if os.path.isdir(base):
    for root, dirs, names in os.walk(base):
        rel_root = os.path.relpath(root, base)
        depth = 0 if rel_root == "." else rel_root.count(os.sep) + 1
        if depth >= 2:
            dirs[:] = []
        if depth == 1 and rel_root == "cli":
            wanted = [n for n in names if n.endswith(".json")]
        elif depth == 2 and "messages.jsonl" in names:
            wanted = ["messages.jsonl"]
        else:
            continue
        for n in wanted:
            p = os.path.join(root, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            newest = max(newest, st.st_mtime)
            if st.st_mtime >= cutoff and st.st_size > 0:
                files.append(os.path.relpath(p, base))
                if n == "messages.jsonl" and "session.json" in names:
                    files.append(os.path.relpath(os.path.join(root, "session.json"), base))
version = ""
for exe in (os.path.expanduser("~/.local/bin/kiro-cli"), "kiro-cli"):
    try:
        version = subprocess.run([exe, "--version"], capture_output=True, text=True,
                                 timeout=10).stdout.strip()
        break
    except Exception:
        continue
socket.setdefaulttimeout(5)
try:
    socket.getaddrinfo("prod.us-east-1.auth.desktop.kiro.dev", 443)
    internet = True
except Exception:
    internet = False
print(json.dumps({"files": files, "newest": newest, "kiro_version": version,
                  "internet": internet, "now": time.time()}))
"""


def valid_host(host: str) -> bool:
    return isinstance(host, str) and bool(HOST_RE.match(host))


def hosts_from(settings: dict) -> list[dict]:
    """Configured hosts: ``[{"host": "openclaw", "label": "Lightsail"}]``."""
    out = []
    for h in settings.get(SETTINGS_KEY) or []:
        if isinstance(h, dict) and valid_host(h.get("host", "")):
            out.append({"host": h["host"], "label": (h.get("label") or "").strip()[:60]})
    return out


def host_dir(host: str) -> Path:
    assert ROOT is not None
    return ROOT / host


def sessions_dir(host: str) -> Path:
    return host_dir(host) / "sessions"


def read_status(host: str) -> dict:
    try:
        return json.loads((host_dir(host) / "status.json").read_text())
    except (OSError, ValueError):
        return {}


def _write_status(host: str, status: dict) -> None:
    d = host_dir(host)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "status.tmp"
    tmp.write_text(json.dumps(status))
    tmp.replace(d / "status.json")


def _prune(host: str) -> None:
    """Drop mirrored files older than the usage window, and empty folders."""
    root = sessions_dir(host)
    if not root.exists():
        return
    cutoff = time.time() - (usage_mod.WINDOW_DAYS + 5) * 86400
    for p in root.rglob("*"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass
    for p in sorted(root.rglob("*"), key=lambda x: len(x.parts), reverse=True):
        if p.is_dir():
            try:
                p.rmdir()  # only succeeds when empty
            except OSError:
                pass


def sync_host(host: str) -> dict:
    """List, check and copy one host. Returns and stores its status."""
    if not valid_host(host):
        return {"ok": False, "error": "invalid host name"}
    started = time.time()
    prev = read_status(host)
    status = {"host": host, "synced_at": started, "ok": False,
              "last_ok_at": prev.get("last_ok_at")}
    try:
        res = subprocess.run(
            ["ssh", *SSH_OPTS, host, "python3", "-"],
            input=REMOTE_SCRIPT % {"days": usage_mod.WINDOW_DAYS},
            capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        status["error"] = "SSH timed out"
        _write_status(host, status)
        return status
    except OSError as e:
        status["error"] = f"ssh could not start: {e}"
        _write_status(host, status)
        return status
    if res.returncode != 0:
        err = (res.stderr or "").strip().splitlines()
        status["error"] = (err[-1] if err else f"ssh exited with {res.returncode}")[:300]
        _write_status(host, status)
        return status
    try:
        info = json.loads(res.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        status["error"] = "unexpected reply from the host"
        _write_status(host, status)
        return status
    files = [f for f in info.get("files") or [] if isinstance(f, str) and ".." not in f]
    status.update(kiro_version=info.get("kiro_version") or "",
                  internet=bool(info.get("internet")),
                  newest_session_at=info.get("newest") or None,
                  files=len(files))
    dest = sessions_dir(host)
    dest.mkdir(parents=True, exist_ok=True)
    if files:
        try:
            rs = subprocess.run(
                ["rsync", "-a", "--files-from=-", "-e", "ssh " + " ".join(SSH_OPTS),
                 f"{host}:.kiro/sessions/", str(dest) + "/"],
                input="\n".join(files) + "\n", capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            status["error"] = "copying session files timed out"
            _write_status(host, status)
            return status
        if rs.returncode != 0:
            err = (rs.stderr or "").strip().splitlines()
            status["error"] = ("rsync: " + (err[-1] if err else str(rs.returncode)))[:300]
            _write_status(host, status)
            return status
    _prune(host)
    status.update(ok=True, last_ok_at=time.time(), seconds=round(time.time() - started, 1))
    _write_status(host, status)
    return status


def sync_all(hosts: list[dict]) -> list[dict]:
    with _lock:
        return [sync_host(h["host"]) for h in hosts]


def remove_mirror(host: str) -> None:
    if valid_host(host) and ROOT is not None and host_dir(host).exists():
        shutil.rmtree(host_dir(host), ignore_errors=True)


def mirrored(hosts: list[dict]) -> list[tuple[str, Path, list[Path]]]:
    """(host, V1 sessions dir, V3 session dirs) for every configured host."""
    out = []
    for h in hosts:
        root = sessions_dir(h["host"])
        v3 = [p.parent for p in root.glob("*/sess_*/messages.jsonl")] if root.exists() else []
        out.append((h["host"], root / "cli", v3))
    return out


def host_of(key: str) -> str | None:
    """Host whose mirror holds the cached file *key*, None for this Mac."""
    if ROOT is None:
        return None
    prefix = str(ROOT) + "/"
    if not key.startswith(prefix):
        return None
    return key[len(prefix):].split("/", 1)[0] or None


def cwd_of(path: Path, fmt: str) -> str:
    """Folder a mirrored session ran in, as ``host:/path``."""
    host = host_of(str(path)) or "remote"
    try:
        if fmt == "v1":
            cwd = json.loads(path.read_text()).get("cwd") or ""
        else:
            cwd = json.loads((path.parent / "session.json").read_text()).get("cwd") or ""
    except (OSError, ValueError, AttributeError):
        cwd = ""
    return f"{host}:{cwd}" if isinstance(cwd, str) else f"{host}:"


def start(get_hosts, on_synced=None) -> None:
    """Background loop: sync every SYNC_EVERY seconds while hosts are configured."""
    global _thread
    if _thread and _thread.is_alive():
        return

    def loop():
        time.sleep(20)  # let the app finish starting
        while True:
            try:
                hosts = get_hosts()
                if hosts:
                    sync_all(hosts)
                    if on_synced:
                        on_synced()
            except Exception:
                pass
            time.sleep(SYNC_EVERY)

    _thread = threading.Thread(target=loop, name="remote-usage-sync", daemon=True)
    _thread.start()
