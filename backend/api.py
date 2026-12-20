"""Quarterdeck — Agent Control Surface API."""
import gzip
import json
import os
import re
import shlex
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response as FastAPIResponse, StreamingResponse
from starlette.datastructures import Headers as StarletteHeaders
from starlette.middleware.gzip import GZipMiddleware, GZipResponder
from starlette.types import Message, Receive, Scope, Send

from . import acp_observer
from . import audit
from . import auth
from . import concierge
from . import side_chat
from . import corrections
from . import delivery
from . import duration
from . import events as _events
from . import kiro_oidc
from . import ownership
from . import pastes as paste_store
from . import screenshots
from . import shell
from . import tmux_manager as tmux
from . import v3 as v3mod
from . import usage as usage_mod
from . import archive_index
from . import remote_usage
from . import scan_worker
from . import experiments
from . import review as review_mod
from . import workspace
from .cache import LastResult, LruCache, cached_json, metadata_json
from .logs import rotate_if_big
from .tool_summary import TOOL_SUMMARY_MAX, tool_summary as _tool_summary
from .config import (
    AGENTS_DIR, BUILTIN_AGENTS, CAPTURE_LINES, DEFAULT_AGENT_KEY, CORRECTIONS_DIR, DELIVERY_DIR, EFFORTS,
    GATES_DIR, HIDDEN_CWD_PREFIXES, is_hidden_session, KIRO_CLI_SETTINGS, MAX_CAPTURE_LINES, OWNERS_DIR, PORT, QUICK_COMMANDS,
    PASTES_DIR, PASTE_MIN_CHARS, PASTE_MIN_LINES, PASTE_RETENTION_DAYS,
    RECENT_SESSIONS_LIMIT, REMOTE_PORT, STATE_DIR, STACKS_DIR,
    SESSIONS_DIR, CREW_SESSIONS_DIR, TAIL_LINES, TERMINALS, VITE_PORT, WORKSPACE_AGENTS_SUBDIR,
    REMOTE_LOG, REMOTE_LOG_MAX_BYTES,
    SETTINGS_FILE, SNAPSHOTS_FILE, FAVOURITES_FILE, SUMMARIES_DIR, SLASH_QUEUES_DIR,
    CHECKPOINTS_DIR,
    TEMPLATES_FILE,
    TEMPLATE_SNAPSHOTS_DIR,
    available_models, ensure_tool_path, migrate_settings,
)


def _install_claim_hook_script() -> None:
    """Copy scripts/verify-claim.sh into ~/.osa-kiro/hooks/ so the stop hook can find it.

    The stop hook runs from the agent's shell and cannot assume the repo is on PATH.
    Rewritten on every startup so the logic stays in sync with this version of the app.
    """
    import shutil
    hooks_dir = STATE_DIR / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    dest = hooks_dir / "verify-claim.sh"
    # Find source: next to this file's repo root (dev mode) or bundled in Resources
    candidates = [
        Path(__file__).parent.parent / "scripts" / "verify-claim.sh",  # dev: repo root / scripts/
        Path(__file__).parent / ".." / "scripts" / "verify-claim.sh",  # bundled: backend/../scripts/
    ]
    for src in candidates:
        if src.exists():
            try:
                body = src.read_text()
                if dest.exists() and dest.read_text() == body:
                    return  # already current
                tmp = dest.with_suffix(".sh.tmp")
                tmp.write_text(body)
                tmp.chmod(0o755)
                tmp.replace(dest)
            except OSError:
                pass
            return


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Re-adopt our own tmux sessions on startup, so a restart is survivable."""
    added = ensure_tool_path()
    if added:
        print(f"[deck] PATH extended for bundled launch: {', '.join(added)}")
    moved = migrate_settings()
    if moved:
        print(f"[deck] moved out of the app directory into ~/.osa-kiro: {', '.join(moved)}")
    # The audit hook's script is rewritten on every start, so the logic cannot
    # drift from this source, and the flag file is pointed at the setting — the
    # shell hook reads the file because it cannot afford to parse JSON per tool
    # call. Both are cheap and idempotent.
    audit.write_hook_script()
    audit.sync_flag()
    audit.sweep()
    ownership.init(OWNERS_DIR)
    # The delivery index, the projects scan and the search refresh run in a
    # low-priority worker process, so their JSON parsing never holds this
    # process's GIL (backend/scan_worker.py). Without it, they run here.
    worker = _start_scan_worker()
    delivery.init(DELIVERY_DIR, AGENTS_DIR, scan=worker is None)
    corrections.init(CORRECTIONS_DIR)
    # Tighten profile credential files to owner-only on every startup.
    # These contain live OAuth refresh tokens; the umask on older saves may
    # have left them world-readable (security defect D2).
    try:
        for _pf in _PROFILES_DIR.glob("*.jsonl"):
            try:
                _pf.chmod(0o600)
            except OSError:
                pass
    except Exception:
        pass
    # Install the verify-claim stop-hook script into ~/.osa-kiro/hooks/ so
    # the stop hook can call it without knowing the repo location.
    _install_claim_hook_script()
    # Mirror Kiro sessions from configured remote machines every 10 minutes.
    remote_usage.start(_remote_hosts, on_synced=_usage_result.clear)
    if rotate_if_big(REMOTE_LOG, REMOTE_LOG_MAX_BYTES):
        print(f"[deck] rotated oversized {REMOTE_LOG}")

    # Every sync endpoint runs in anyio's thread pool, and the poll path blocks
    # in `tmux` subprocesses. The default 40 tokens is the ceiling on how many
    # requests can be in flight at once: once they are all parked, every later
    # request queues behind them — including /api/health — and the UI reports
    # the backend as unreachable when it is only starved. Poll fan-out is per
    # session card, so the ceiling has to sit above a realistic fleet.
    try:
        import anyio.to_thread
        anyio.to_thread.current_default_thread_limiter().total_tokens = 120
    except Exception as exc:  # pragma: no cover - anyio internals
        print(f"[deck] could not raise thread limiter: {exc}", file=sys.stderr)

    if tmux.tmux_available():
        result = tmux.reconcile()
        if any(result.values()):
            print(f"[deck] tmux reconcile: {result}")
        reaped = _reap_if_due(force=True)
        if reaped and reaped.get("killed"):
            print(f"[deck] reaped {len(reaped['killed'])} dead pane(s): "
                  f"{', '.join(reaped['killed'])}")
    else:
        print("[deck] tmux not found — monitoring only, session control disabled")

    # Auto-advance: when a session's stop hook fires and it has auto-advance
    # enabled, pop the next stack item and send it. Runs in a daemon thread so
    # it dies with the process and never blocks startup.
    stop_thread = threading.Thread(target=_auto_advance_loop, daemon=True)
    stop_thread.start()

    # Start screenshot watcher if a folder is configured. In a thread: a folder
    # under ~/Documents can wait on a macOS access prompt, and startup must not.
    if screenshots.configured_path():
        def _start_screenshots():
            r = screenshots.start()
            if r.get("ok"):
                print(f"[deck] screenshots watcher started: {r.get('watching')}")
            elif r.get("error"):
                print(f"[deck] screenshots watcher not started: {r['error']}")
        threading.Thread(target=_start_screenshots, daemon=True, name="screenshots-start").start()

    # Auto-restart remote serving if it was running before (flag set by remote/start).
    # This ensures remote access survives an app restart without needing a LaunchAgent
    # that can't run uvicorn in the bundled environment.
    settings = _load_settings()
    if settings.get("remote-autostart"):
        ts_ip = _tailscale_ip()
        if ts_ip:
            global _remote_thread
            _remote_thread = threading.Thread(
                target=_start_proxy, args=(ts_ip,), daemon=True, name="remote-proxy")
            _remote_thread.start()
            print(f"[deck] remote proxy auto-started on {ts_ip}:{REMOTE_PORT}")

    # Warm the projects cache in background so the first UI hit doesn't block ~37s.
    # Use a named function to avoid a lambda capturing the wrong scope.
    def _warm_projects_cache():
        try:
            get_projects()
        except Exception:
            pass
    # The archive index is saved (backend/archive_index.py): with the file a
    # pass only stats the session files (0.1 s for 5760). Without it, on the
    # first launch, it parses every one (16 to 40 s). Later, so that pass does
    # not compete with the first session polls after launch.
    def _warm_archive_index():
        time.sleep(45)
        try:
            _archive_snapshot()
        except Exception:
            pass
        try:
            get_usage()
        except Exception:
            pass
        # Stats reads the same index plus the 100 newest transcripts.
        try:
            get_stats()
        except Exception:
            pass
    threading.Thread(target=_warm_archive_index, daemon=True, name="archive-warmup").start()
    threading.Thread(target=_warm_projects_cache, daemon=True, name="projects-warmup").start()
    threading.Thread(target=_sessions_bg_refresh, daemon=True, name="sessions-bg-refresh").start()

    # Build/refresh FTS5 search index in background. Non-blocking and non-fatal.
    # In the scan worker when it runs: a full rebuild parses every transcript's
    # first prompts, 48 MB lines included (85 s, worst GIL wait 459 ms here).
    def _refresh_search_index():
        try:
            if worker is not None:
                try:
                    worker.call("search", timeout=3600, sessions_dir=str(SESSIONS_DIR),
                                db=str(search_mod._DB_PATH))
                    return
                except scan_worker.WorkerUnavailable:
                    pass  # given up or never started: refresh here instead
                except (TimeoutError, RuntimeError) as exc:
                    # WorkerLost included: a rebuild here is the stall the
                    # worker exists to avoid; the next start refreshes it.
                    print(f"[deck] search refresh in the scan worker: {exc}", file=sys.stderr)
                    return
            search_mod.refresh_stale(SESSIONS_DIR)
        except Exception:
            pass
    threading.Thread(target=_refresh_search_index, daemon=True, name="search-index-refresh").start()

    yield

    if worker is not None:
        worker.stop()

    # Shutdown: stop all ACP observer subprocesses cleanly.
    acp_observer.detach_all()
    # Stop the persistent summary worker subprocess.
    from . import acp_worker as _acp_worker
    _acp_worker.shutdown()


# Summaries are best-effort background work, so they get a small fixed pool
# rather than a thread each. max_workers=2 because acp_worker serialises the
# actual query on one lock anyway — more workers would only queue deeper.
_summary_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="summary")
_SUMMARY_QUEUE_MAX = 8  # in-flight + queued; past this, skip and retry later


def _auto_advance_loop():
    """Poll turn marks and send the next stack item for auto-advance sessions."""
    # Track the last mtime we saw per session so we only fire on new stop events.
    last_seen: dict[str, float] = {}
    # In-flight guard: don't start a second summary thread while one is running.
    summarising: set[str] = set()
    # Pre-populate last_seen with current turn files so existing sessions don't
    # all trigger summary generation simultaneously on startup.
    turns_dir = tmux.TURNS_DIR
    if turns_dir.is_dir():
        for tf in turns_dir.iterdir():
            if tf.is_file():
                last_seen[tf.stem] = tf.stat().st_mtime
    # The loop must survive a bad iteration, but swallowing silently is how this
    # ran dead for a whole branch: a NameError every tick, nothing on stderr, and
    # a feature that simply never fired. Report each distinct fault once — loud
    # enough to notice, quiet enough not to print every two seconds forever.
    reported: set[str] = set()
    while True:
        try:
            _check_auto_advance(last_seen, summarising)
        except Exception as exc:
            key = f"{type(exc).__name__}: {exc}"
            if key not in reported:
                reported.add(key)
                print(f"[deck] auto-advance failed: {key}", file=sys.stderr)
        time.sleep(2)


def _sq_send_delayed(session_id: str, text: str, delay: float = 3.5) -> None:
    """Send a slash-queue item after a short delay in a background thread.

    kiro-cli needs a moment to redraw the TUI after finishing a turn before it
    can accept a new command. Sending immediately drops the input silently.

    For V3 sessions with an ACP observer, slash commands are routed through
    _kiro.dev/commands/execute (no timing dependency). Falls back to tmux.
    """
    # A queued rewind is not a command we can simply type: /rewind opens a TUI
    # picker that has to be navigated. Hand it to the driver instead, which
    # knows which turn the seq refers to.
    rewind_seq = re.fullmatch(r"/rewind (\d+)", text.strip())
    if rewind_seq:
        seq = int(rewind_seq.group(1))
        cp = next((c for c in cp_list(session_id) if c.get("seq") == seq), None)
        target = (cp or {}).get("text", "")
        if not target:
            entry = next((m for m in read_transcript(
                session_id, after=-1, limit=MESSAGE_LIMIT_MAX).get("messages", [])
                if m.get("seq") == seq), None)
            target = (entry or {}).get("text", "")
        if target:
            _rewind_run_async(session_id, seq, target)
            return

    def _do():
        # Task 5: ACP path for slash commands on observed sessions.
        if text.startswith("/") and acp_observer.is_attached(session_id):
            try:
                if acp_observer.execute_command(session_id, text):
                    return
            except Exception:
                pass  # fall back to tmux below
        time.sleep(delay)
        tmux.send_text(session_id, text)
    threading.Thread(target=_do, daemon=True).start()


def _check_auto_advance(last_seen: dict, summarising: set | None = None):
    turns_dir = tmux.TURNS_DIR
    if not turns_dir.is_dir():
        return
    settings = _load_settings()
    # auto-advance is per-session, stored as "stack-auto:<session_id>" in settings
    # ponytail: When the directory mtime changes (new file written), scan only
    # files NOT already tracked in last_seen. Already-seen files can't change
    # mtime without a write that bumps directory mtime again — so we'll catch
    # them on a future pass if they change. This reduces from ~1700 stat() calls
    # to just the handful of NEW turn files per pass.
    try:
        dir_mtime = turns_dir.stat().st_mtime
    except OSError:
        dir_mtime = 0.0
    if dir_mtime > last_seen.get("__dir_mtime__", 0):
        last_seen["__dir_mtime__"] = dir_mtime
        try:
            entries = list(os.scandir(turns_dir))
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_file():
                continue
            session_id = Path(entry.name).stem
            if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", session_id):
                continue
            # Skip files already tracked — they haven't changed since we last saw them.
            # A turn file only gets written ONCE (stop hook fires, writes it, done).
            if session_id in last_seen:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            mtime = st.st_mtime
            last_seen[session_id] = mtime
            turn_file_size = st.st_size
            if turn_file_size < 4096:
                # Bare stop marks are tiny; skip writing over a real duration record.
                threading.Thread(
                    target=duration.write_record, args=(session_id,), daemon=True
                ).start()
            # Trigger a summary when a NEW stop event fires for a managed session.
            # concierge-enabled defaults to False — it's heavyweight (starts kiro-cli).
            # In-flight guard prevents spawning a second thread before the first finishes.
            # Regenerate if the session has new entries since the last summary.
            # Only summarise sessions that ended in idle (waiting for user) — not errors.
            lock_data_s = read_lock(session_id)
            current_status = detect_status(session_id, lock_data_s) if lock_data_s else "done"
            if (not settings.get("auto_summary_disabled", False)
                    and tmux.is_managed(session_id)
                    and current_status in ("idle", "done")
                    and (summarising is None or session_id not in summarising)):
                existing = _read_summary(session_id)
                # Get current jsonl line count as a cheap proxy for "new content"
                jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
                try:
                    current_seq = sum(1 for _ in open(jsonl_path)) if jsonl_path.exists() else 0
                except Exception:
                    current_seq = 0
                cached_seq = (existing or {}).get("last_seq", -1)
                needs_summary = not existing or (current_seq > cached_seq + 2)
                if needs_summary and (summarising is None
                                      or len(summarising) < _SUMMARY_QUEUE_MAX):
                    # Bounded on purpose. This used to start a thread per
                    # finished turn, and every one of them then queued on
                    # acp_worker's single lock with a 40s timeout — 38 sessions
                    # finishing meant 38 parked threads and a summary backlog
                    # measured in half-hours. Two workers drain it in order;
                    # past the queue cap a summary is skipped and regenerated on
                    # the session's next stop event, which is what the
                    # last_seq check already handles.
                    if summarising is not None:
                        summarising.add(session_id)
                    def _run_summary(sid=session_id, seq=current_seq):
                        try:
                            _generate_summary_async(sid, last_seq=seq)
                        finally:
                            if summarising is not None:
                                summarising.discard(sid)
                    _summary_pool.submit(_run_summary)
            # Only advance if this session has auto-advance on
            if not settings.get(f"stack-auto:{session_id}"):
                # Slash queue drains unconditionally — no opt-in needed.
                # Does NOT require is_managed: the stop hook fires for any session
                # that installed it, not just Quarterdeck-spawned ones.
                # Reuse lock_data_s / current_status already fetched above.
                if (lock_data_s and is_process_alive(lock_data_s.get("pid", 0))
                        and current_status not in ("awaiting-approval", "thinking")
                        and tmux.session_exists(tmux.tmux_name(session_id))):
                    sq_item = sq_pop(session_id)
                    if sq_item:
                        _sq_send_delayed(session_id, sq_item["text"])
                continue
            # Safety: do not send into awaiting-approval
            lock_data = read_lock(session_id)
            if not lock_data or not is_process_alive(lock_data.get("pid", 0)):
                continue
            status = detect_status(session_id, lock_data, tmux.capture(session_id))
            if status in ("awaiting-approval", "thinking"):
                continue
            if not tmux.is_managed(session_id):
                continue
            # Slash queue: drain one item per turn, no opt-in needed.
            # Checked before the task stack so slash commands (e.g. /compact) run
            # first and the agent is ready before the next task fires.
            sq_item = sq_pop(session_id)
            if sq_item:
                _sq_send_delayed(session_id, sq_item["text"])
                continue  # one item per turn; let it complete before sending the next
            item = tmux.stack_pop(session_id)
            if item:
                tmux.send_text(session_id, item["text"])

    # Second pass: drain slash queues for sessions that are already idle but
    # whose queue items were added AFTER the last stop-hook fire.  The turn-file
    # mtime gate above only fires when mtime changes; a command queued during an
    # idle stretch would wait forever.  This pass has its own cooldown dict so
    # it only drains once per 3s per session (avoids busy-sending on every tick).
    if not SLASH_QUEUES_DIR.is_dir():
        return
    for sq_file in SLASH_QUEUES_DIR.iterdir():
        if not sq_file.is_file() or sq_file.suffix != ".json":
            continue
        session_id = sq_file.stem
        if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", session_id):
            continue
        # Quick size check — skip immediately if file is empty or "[]"
        if sq_file.stat().st_size <= 2:
            continue
        # Cooldown: don't re-drain the same session more than once per 3s
        now = time.time()
        if now - last_seen.get(f"sq:{session_id}", 0) < 3:
            continue
        lock_data_i = read_lock(session_id)
        if not lock_data_i or not is_process_alive(lock_data_i.get("pid", 0)):
            continue
        if not tmux.session_exists(tmux.tmux_name(session_id)):
            continue
        status_i = detect_status(session_id, lock_data_i)
        if status_i in ("awaiting-approval", "thinking", "running"):
            continue
        # Session is idle — drain one item
        sq_item = sq_pop(session_id)
        if sq_item:
            last_seen[f"sq:{session_id}"] = now
            _sq_send_delayed(session_id, sq_item["text"])


_scan_worker: "scan_worker.ScanWorker | None" = None


def _start_scan_worker() -> "scan_worker.ScanWorker | None":
    """Start the scan worker process, or None to scan in this process."""
    global _scan_worker
    if not scan_worker.enabled():
        return None
    worker = scan_worker.ScanWorker(
        standing=[{"job": "delivery", "root": str(DELIVERY_DIR)}],
        on_give_up=delivery.start_scanning,
    )
    if not worker.start():
        return None
    _scan_worker = worker
    return worker


app = FastAPI(title="Quarterdeck", lifespan=lifespan)

# Remote clients are served the built frontend from this same origin, so they
# never need CORS. The only cross-origin caller is the Vite dev server, which is
# loopback — so the wildcard buys nothing and is not worth its blast radius.
LOCAL_ORIGINS = [
    f"http://{host}:{port}"
    for host in ("127.0.0.1", "localhost")
    for port in (VITE_PORT, PORT)
]
app.add_middleware(CORSMiddleware, allow_origins=LOCAL_ORIGINS,
                   allow_methods=["*"], allow_headers=["*"])

auth.install(app)
# After auth, so it sits outside it: a request refused for want of a token is
# recorded too. Starlette runs the most recently added middleware first.
audit.install(app)


class _WholeBodyGZipResponder(GZipResponder):
    """Compresses only responses whose length is known before the first byte.

    A streaming response has no Content-Length: the session `/stream` (SSE)
    and the rebuild and update logs (text/plain, read line by line while they
    run). Through gzip, each chunk waits in the compressor until its buffer
    fills, so the reader sees nothing until the stream ends. Starlette skips
    text/event-stream by itself; this skips the logs and any stream added later.

    The size floor is checked here too. The auth and audit middlewares
    (BaseHTTPMiddleware) re-send every body as a stream, and Starlette applies
    minimum_size only to a body sent in one piece, so a 400-byte answer was
    being gzipped.

    A pass-through response is sent here, start message included, and never
    reaches the parent. Do not flip the parent's `content_type_is_excluded`
    after it has seen the start message: Starlette 1.3 sent the held start
    with the first body, Starlette 1.10 sends it only at start time, so the
    flag flipped late lost the start and every small answer broke
    ('Received "http.response.body" without "http.response.start"').
    """

    _pass_through = False

    async def send_with_compression(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            length = StarletteHeaders(raw=message.get("headers", [])).get("content-length")
            self._pass_through = (length is None or not length.isdigit()
                                  or int(length) < self.minimum_size)
        if self._pass_through:
            await self.send(message)  # the body exactly as sent, uncompressed
            return
        await super().send_with_compression(message)


class _WholeBodyGZip(GZipMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # WebSockets (the PTY shell) are not "http" and pass straight through.
        if (scope["type"] != "http"
                or "gzip" not in StarletteHeaders(scope=scope).get("accept-encoding", "")):
            await self.app(scope, receive, send)
            return
        responder = _WholeBodyGZipResponder(self.app, self.minimum_size,
                                            compresslevel=self.compresslevel)
        await responder(scope, receive, send)


# Outermost, so it compresses what auth and audit let through. JSON is cheap to
# compress (/api/sessions, 14 KB: 0.1 ms; 2,000 messages, 61 KB: 0.9 ms) and the
# phone reads it over Tailscale; level 6 is as small as 9 for JSON. The built
# frontend is compressed once per build in serve_frontend, not here: the 837 KB
# bundle takes 15-23 ms, which would run on the event loop on every load.
app.add_middleware(_WholeBodyGZip, minimum_size=1000, compresslevel=6)

_start_time = time.time()


# ---------------------------------------------------------------------------
# Build freshness check
# ---------------------------------------------------------------------------

def _build_source_hash_from(root: Path, patterns: list) -> str:
    """SHA-256 over the content of files matching glob patterns under root, truncated to 16 chars."""
    import hashlib
    h = hashlib.sha256()
    files: list[Path] = []
    for p in patterns:
        files += sorted(root.glob(p))
    for f in files:
        try:
            h.update(f.read_bytes())
        except Exception:
            pass
    return h.hexdigest()[:16]


def _build_stamp_path() -> Path:
    """The stamp that describes the code this process is running.

    build-app.sh writes it to backend/build-stamp.json, and PyInstaller copies
    the backend folder into the .app, so inside the app it sits next to this
    module and says which commit the bundle was built from. In a source
    checkout the same path holds the stamp of the last build-app.sh run in
    that checkout, if there was one.

    ~/.osa-kiro/build-stamp.json is deliberately not read: every checkout that
    runs build-app.sh overwrote it, so it described whichever build ran last
    on the machine, not the build that is running.
    """
    return Path(__file__).parent / "build-stamp.json"


def _load_build_stamp() -> dict:
    try:
        stamp = json.loads(_build_stamp_path().read_text())
    except Exception:
        return {}
    return stamp if isinstance(stamp, dict) else {}


def _git_run(repo: Path, *args, timeout: float = 3):
    """Run git in repo; returns the CompletedProcess, or None if git could not run."""
    try:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                              text=True, timeout=timeout)
    except Exception:
        return None


def _rebuild_blocker(checkout: dict) -> str:
    """One line on why Rebuild would refuse this checkout, or "" when it would build.

    The short form of _rebuild_refusal, for the banner."""
    if "error" in checkout:
        return "Rebuild cannot read the source checkout's git state."
    parts = []
    if checkout["branch"] != "main":
        parts.append("a detached HEAD" if checkout["branch"] == "HEAD"
                     else f"branch {checkout['branch']}")
    n = len(checkout["changes"])
    if n:
        parts.append(f"{n} uncommitted change{'s' if n != 1 else ''}")
    if not parts:
        return ""
    return f"Rebuild needs a clean main checkout; it has {' and '.join(parts)}."


@app.get("/api/health/build")
def health_build(fresh: bool = False):
    """Is the running build behind main?

    Answers from the last check, which is at most BUILD_HEALTH_MAX_AGE old
    when it is asked for again, and runs a new one in the background. The
    check runs git in the source checkout, `git status` included, and took
    12.5 s at a high load on 2026-12-07. `?fresh=1` checks now: use it when the
    answer must cover a commit made a moment ago (scripts/verify-build-fresh.sh).
    """
    result = dict(_build_health.get(fresh=fresh))
    result["uptime_s"] = int(time.time() - _start_time)
    return result


def _compute_build_health() -> dict:
    """Is the running build behind main?

    stale=true when refs/heads/main has commits the running build does not
    contain. The build is described by the stamp bundled with the app (see
    _build_stamp_path). Main, not the checkout's HEAD, is the reference: Rebuild
    builds only a clean main (see _rebuild_refusal), and comparing with HEAD
    raised the banner whenever a session switched the shared checkout to its
    own branch. That is how the bad install of 2026-12-06 started. A build that
    contains main (made from main or from a branch ahead of it) is not stale.

    rebuild_blocker says, in one line, why Rebuild would refuse the checkout
    right now ("" when it would build). Only set in the packaged app; in a
    source checkout Rebuild runs `npm run build` there.

    This endpoint is the single self-check an agent should call before claiming
    a Quarterdeck fix is done.
    """
    stamp = _load_build_stamp()
    bundled = getattr(sys, "frozen", False)
    dev_mode = bool(os.environ.get("DECK_DEV"))

    if not stamp:
        return {
            "stale": False,
            "stale_reason": "no build stamp found — run ./build-app.sh to generate one",
            "stamp_missing": True,
            "uptime_s": int(time.time() - _start_time),
            "dev_mode": dev_mode,
            "bundle_mode": bundled,
        }

    repo = _REPO_ROOT
    built = stamp.get("git_sha") or ""

    def out(*args):
        r = _git_run(repo, *args)
        return r.stdout.strip() if r is not None and r.returncode == 0 else ""

    main_sha = out("rev-parse", "--verify", "--quiet", "refs/heads/main^{commit}")
    head_sha = out("rev-parse", "HEAD")

    changed_files: list[str] = []
    stale_reason = ""
    if built and main_sha and main_sha != built:
        r = _git_run(repo, "merge-base", "--is-ancestor", main_sha, built)
        # 0: the build contains main. 1: it does not. Other: git does not
        # know the built commit, so it cannot contain main either.
        if r is None or r.returncode != 0:
            behind = out("rev-list", "--count", f"{built}..{main_sha}")
            missing = (f"{behind} commit{'s' if behind != '1' else ''} on main"
                       if behind else "main's latest commits")
            stale_reason = (f"build lacks {missing}: built at "
                            f"{stamp.get('git_short') or built[:7]}, main now at {main_sha[:7]}")
            # Files main changed since the build's base (three dots).
            diff = out("diff", "--name-only", f"{built}...{main_sha}")
            changed_files = [f for f in diff.splitlines() if f][:10]

    rebuild_blocker = ""
    checkout = {}
    if bundled:
        checkout = _rebuild_checkout(repo)
        rebuild_blocker = _rebuild_blocker(checkout)

    return {
        "built_at":        stamp.get("built_at"),
        "git_sha":         stamp.get("git_sha"),
        "git_short":       stamp.get("git_short"),
        "git_branch":      stamp.get("git_branch"),
        "dirty":           stamp.get("dirty", False),
        "main_sha":        main_sha,
        # The source checkout's HEAD, which may be any branch.
        "running_sha":     head_sha,
        "checkout_branch": checkout.get("branch"),
        "rebuild_blocker": rebuild_blocker,
        "stale":           bool(stale_reason),
        "stale_reason":    stale_reason,
        "changed_files":   changed_files,
        "uptime_s":        int(time.time() - _start_time),
        "dev_mode":        dev_mode,
        "bundle_mode":     bundled,
    }


# The banner asks every 30 s while the window shows.
BUILD_HEALTH_MAX_AGE = 20
_build_health = LastResult(lambda: _compute_build_health(), BUILD_HEALTH_MAX_AGE,
                           name="build-health-refresh")


@app.get("/api/dev/token")
def dev_token(request: Request):
    """Return the local token for browser-based dev mode (Vite at localhost:5173).

    Only works when DECK_DEV=1 and the request is from loopback.
    The pywebview app injects the token automatically; the browser cannot do
    that, so this endpoint lets the Vite dev page bootstrap itself.

    Safe: loopback-only, dev-only, returns nothing in the installed app.
    """
    if not os.environ.get("DECK_DEV"):
        return JSONResponse({"error": "only available in dev mode"}, status_code=404)
    if not require_local(request):
        return JSONResponse({"error": "local only"}, status_code=403)
    from backend.auth import read_local_token
    token = read_local_token() or ""
    return {"token": token, "dev": True}


# The rebuild's log, kept after the app quits: install-app.sh writes the end of
# the install there once the app it was started from is gone.
_REBUILD_LOG_DIR = STATE_DIR / "logs"
# The line scripts/install-app.sh prints just before it quits the app.
_REBUILD_QUITTING = "__QUITTING__"
_REBUILD_POLL_S = 0.2
# The running build, so a second click (another window, the phone) does not
# start a second build-app.sh in the same checkout.
_rebuild_lock = threading.Lock()
_rebuild_proc = None


def _rebuild_checkout(repo: Path) -> dict:
    """Branch, commit and uncommitted changes of the checkout a rebuild builds."""
    def git(*args):
        r = subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                           text=True, timeout=10)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or f"git {args[0]} failed")
        return r.stdout
    try:
        return {
            "branch": git("rev-parse", "--abbrev-ref", "HEAD").strip(),
            "sha": git("rev-parse", "HEAD").strip(),
            # No optional locks: other sessions may be working in this checkout.
            "changes": [l for l in git("--no-optional-locks", "status", "--porcelain").splitlines() if l],
        }
    except Exception as exc:
        return {"error": str(exc)}


def _rebuild_refusal(repo: Path, checkout: dict) -> str:
    """Why the in-app rebuild must not build this checkout, or "" when it may.

    build-app.sh builds the checkout as it stands. On 2026-12-06 the main
    checkout was on another session's two-month-old branch with that session's
    uncommitted files, and the rebuild installed exactly that over a current
    build. The rebuild now builds only a clean main.
    """
    head = "✗ Rebuild refused: it builds only a clean main checkout.\n"
    if "error" in checkout:
        return f"{head}  Could not read the git state of {repo}: {checkout['error']}\n"
    lines = []
    if checkout["branch"] != "main":
        where = "a detached HEAD" if checkout["branch"] == "HEAD" else f"branch {checkout['branch']}"
        lines.append(f"  {repo} is on {where} at {checkout['sha'][:7]}, not main.\n")
    if checkout["changes"]:
        n = len(checkout["changes"])
        lines.append(f"  It has {n} uncommitted change{'s' if n != 1 else ''}:\n")
        lines += [f"    {c}\n" for c in checkout["changes"][:10]]
        if n > 10:
            lines.append(f"    … and {n - 10} more\n")
    if not lines:
        return ""
    lines.append("  Commit or move that work (a worktree keeps it out of this checkout),"
                 " switch the checkout to main, then click Rebuild again.\n")
    return head + "".join(lines)


def _follow_rebuild_log(log_path: Path, proc):
    """Yield the build's log lines as they are written, until the script exits
    or says it is about to quit the app."""
    with open(log_path, "r", encoding="utf-8", errors="replace") as log:
        partial = ""
        while True:
            chunk = log.readline()
            if chunk:
                partial += chunk
                if not partial.endswith("\n"):
                    continue
                line, partial = partial, ""
                if line.strip() == _REBUILD_QUITTING:
                    yield ("✓ Built. Quarterdeck quits now, installs the new build and opens"
                           " it again.\n")
                    yield f"  The rest of the log: {log_path}\n"
                    yield "__DONE__\n"
                    # Return at once: the app's shutdown waits for open
                    # responses, and the script is about to quit the app.
                    return
                yield line
                continue
            if proc.poll() is not None:
                rest = partial + log.read()
                if rest:
                    yield rest if rest.endswith("\n") else rest + "\n"
                break
            time.sleep(_REBUILD_POLL_S)
    if proc.returncode == 0:
        # Run from the app, a successful --install always prints the quit
        # line first, so this is a script that did not install.
        yield f"✗ build-app.sh ended without installing. Log: {log_path}\n"
        yield "__ERROR__\n"
    else:
        yield f"✗ build-app.sh --install failed (exit {proc.returncode}). Log: {log_path}\n"
        yield "__ERROR__\n"


@app.post("/api/build/rebuild")
def build_rebuild():
    """Rebuild to clear a stale-build banner.

    Repo mode (not frozen): runs ``npm run build`` then restarts via
    ``os.execv`` so the new frontend/dist is served immediately.

    Bundle mode (frozen .app): refuses unless the source checkout is on main
    with no uncommitted changes (see _rebuild_refusal). Otherwise runs
    ``./build-app.sh --install`` in its own session with its output in
    ``~/.osa-kiro/logs/rebuild-<time>.log`` and streams that file. No pipe
    connects the script to the app: the script quits the app to install, and
    a pipe would break under it (scripts/install-app.sh says how that ended).
    The script re-checks the checkout before it installs, installs, and opens
    the new app.

    Streams progress lines terminated by ``__DONE__`` or ``__ERROR__``.
    """
    bundled = getattr(sys, "frozen", False)

    def _stream():
        global _rebuild_proc
        def _run_step(label, *args, cwd=None):
            yield f"▶ {label}\n"
            proc = subprocess.Popen(
                list(args),
                cwd=str(cwd or _REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            for line in proc.stdout:
                yield line
            proc.wait()
            if proc.returncode != 0:
                yield f"✗ {label} failed (exit {proc.returncode})\n"
                raise RuntimeError(label)
            yield f"✓ {label}\n"

        try:
            if bundled:
                build_sh = _REPO_ROOT / "build-app.sh"
                if not build_sh.exists():
                    yield f"✗ build-app.sh not found in {_REPO_ROOT}\n__ERROR__\n"
                    return
                checkout = _rebuild_checkout(_REPO_ROOT)
                refusal = _rebuild_refusal(_REPO_ROOT, checkout)
                if refusal:
                    yield refusal
                    yield "__ERROR__\n"
                    return
                _REBUILD_LOG_DIR.mkdir(parents=True, exist_ok=True)
                log_path = _REBUILD_LOG_DIR / f"rebuild-{time.strftime('%Y%m%d-%H%M%S')}.log"
                env = {
                    **os.environ,
                    "QUARTERDECK_REBUILD_FROM_APP": "1",
                    "QUARTERDECK_REBUILD_LOG": str(log_path),
                    "QUARTERDECK_REBUILD_SHA": checkout["sha"],
                }
                with _rebuild_lock:
                    if _rebuild_proc is not None and _rebuild_proc.poll() is None:
                        yield (f"✗ A rebuild is already running (pid {_rebuild_proc.pid})."
                               f" Its log is in {_REBUILD_LOG_DIR}.\n__ERROR__\n")
                        return
                    with open(log_path, "ab") as log:
                        _rebuild_proc = proc = subprocess.Popen(
                            ["bash", str(build_sh), "--install"],
                            cwd=str(_REPO_ROOT),
                            stdin=subprocess.DEVNULL,
                            stdout=log,
                            stderr=subprocess.STDOUT,
                            env=env,
                            # Its own session: it outlives the app it quits.
                            start_new_session=True,
                        )
                yield f"▶ Building main at {checkout['sha'][:7]} from {_REPO_ROOT}\n"
                yield f"  Log: {log_path}\n"
                yield from _follow_rebuild_log(log_path, proc)
            else:
                # Repo mode: rebuild frontend then restart in-place.
                yield from _run_step(
                    "npm run build",
                    "npm", "run", "build",
                    cwd=_REPO_ROOT / "frontend",
                )
                yield "✓ Rebuild complete. Restarting…\n"
                yield "__DONE__\n"

                def _restart():
                    import time as _time
                    _time.sleep(1.0)
                    import os as _os
                    _os.execv(sys.executable, [sys.executable] + sys.argv)
                threading.Thread(target=_restart, daemon=True).start()

        except RuntimeError:
            yield "__ERROR__\n"

    return StreamingResponse(_stream(), media_type="text/plain")


def _atomic_write_json(path: Path, data) -> None:
    """Write JSON beside its destination, then atomically replace it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def require_local(request: Request) -> bool:
    """True when the caller is on this machine.

    Guards endpoints that act on the Mac's own GUI — a Finder window or a native
    dialog. Remotely they are at best meaningless and at worst a way to make the
    machine do something its user never asked for.
    """
    return auth.is_loopback(request)


_proc_tree_cache: dict = {"ts": 0.0, "data": {}}
_PROC_TREE_TTL = 2.0  # seconds — cheap enough to refresh every poll cycle


def _proc_tree() -> dict[int, dict]:
    """Return {pid: {ppid, cmd}} for all processes. Cached for 2s."""
    now = time.time()
    if now - _proc_tree_cache["ts"] < _PROC_TREE_TTL:
        return _proc_tree_cache["data"]
    try:
        r = subprocess.run(
            ["ps", "-eo", "pid,ppid,command"],
            capture_output=True, text=True, timeout=3
        )
        tree: dict[int, dict] = {}
        for line in r.stdout.splitlines()[1:]:
            parts = line.strip().split(None, 2)
            if len(parts) >= 2:
                try:
                    pid, ppid = int(parts[0]), int(parts[1])
                    tree[pid] = {"ppid": ppid, "cmd": parts[2] if len(parts) > 2 else ""}
                except (ValueError, IndexError):
                    pass
        _proc_tree_cache["ts"] = now
        _proc_tree_cache["data"] = tree
        return tree
    except Exception:
        return _proc_tree_cache["data"]


def _proc_children(tree: dict[int, dict]) -> dict[int, list[int]]:
    """{ppid: [child pids]} for a _proc_tree snapshot."""
    children: dict[int, list[int]] = {}
    for pid, info in tree.items():
        children.setdefault(info["ppid"], []).append(pid)
    return children


def _lock_pids(lock_files) -> dict[str, int]:
    """{session id: pid} from .lock files, through read_lock's parse cache."""
    pids: dict[str, int] = {}
    for lock_file in lock_files:
        data = read_lock(lock_file.stem)
        pid = data.get("pid", 0) if isinstance(data, dict) else 0
        if isinstance(pid, int) and pid:
            pids[lock_file.stem] = pid
    return pids


def _find_subagent_count(session_id: str, lock_data: dict | None,
                         lock_pids: dict[str, int] | None = None,
                         children: dict[int, list[int]] | None = None) -> int:
    """Count kiro-cli sub-agents spawned by this session.

    Sub-agents are kiro-cli chat processes whose ancestor chain passes through
    the bun/tui.js process of the parent session. Each sub-agent has its own
    lock file in SESSIONS_DIR.

    `lock_pids` and `children` are built once per scan by _do_sessions_scan.
    Without them this globbed *.lock across the 10,967-entry sessions folder
    for every managed session, and its descendant walk went through the whole
    process table once per visited pid.
    """
    if not lock_data:
        return 0
    parent_lock_pid = lock_data.get("pid", 0)
    if not parent_lock_pid:
        return 0
    try:
        tree = _proc_tree()

        # Walk up from the parent lock pid to find its bun/tui.js process
        parent_bun_pid = None
        p = parent_lock_pid
        for _ in range(6):
            info = tree.get(p)
            if not info:
                break
            cmd = info["cmd"]
            if "bun" in cmd or "tui.js" in cmd:
                parent_bun_pid = p
                break
            p = info["ppid"]

        if not parent_bun_pid:
            return 0

        if children is None:
            children = _proc_children(tree)
        if lock_pids is None:
            lock_pids = _lock_pids(SESSIONS_DIR.glob("*.lock"))

        # Every pid below parent_bun_pid.
        child_pids: set[int] = set()
        queue = [parent_bun_pid]
        while queue:
            for child_pid in children.get(queue.pop(), ()):
                if child_pid not in child_pids:
                    child_pids.add(child_pid)
                    queue.append(child_pid)

        return sum(1 for sid, pid in lock_pids.items()
                   if sid != session_id and pid in child_pids and is_process_alive(pid))
    except Exception:
        return 0


def is_process_alive(pid: int) -> bool:
    """Check if a process is still running."""
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def lock_path(session_id: str) -> Path:
    """Where kiro-cli keeps this session's .lock while its process runs.

    V1/V2 sessions keep it beside their .json in SESSIONS_DIR. V3 (`sess_*`)
    sessions keep it inside their own folder, <workspace-hash>/<id>/.lock.
    Looking only in SESSIONS_DIR made every live V3 session look stopped:
    Resume then killed it mid-approval and started it again (Atena meeting
    protocol, 9 Dec 2026: two fs_write approvals cancelled this way).
    """
    if v3mod.is_v3_session(session_id):
        p = v3mod.lock_path(session_id)
        if p:
            return p
    return SESSIONS_DIR / f"{session_id}.lock"


def all_lock_files() -> list[tuple[str, Path]]:
    """(session_id, lock path) for every session holding a .lock, V1 and V3."""
    v1 = [(p.stem, p) for p in SESSIONS_DIR.glob("*.lock")] if SESSIONS_DIR.exists() else []
    return v1 + v3mod.lock_files()


def read_lock(session_id: str) -> dict | None:
    """Read .lock file if it exists. Parsed once per change: see cached_json."""
    return cached_json(lock_path(session_id), None)


def read_metadata(session_id: str) -> dict | None:
    """Read session .json metadata (V1 or V3)."""
    # V3: sess_* prefix → workspace-hash directory layout
    if v3mod.is_v3_session(session_id):
        return v3mod.read_metadata(session_id)
    # Parsed once per change. A pool of its own, bounded, because the projects
    # view reads every session's metadata and must not evict settings.
    return cached_json(SESSIONS_DIR / f"{session_id}.json", None, cache=metadata_json)


def _read_metadata_view(session_id: str) -> dict | None:
    """read_metadata for a pass over the whole archive: read-only, uncopied.

    The projects view reads all 5,050 .json files (65 MB). Copying each, and
    pushing each through the 256-entry pool, cost more than parsing it.
    """
    if v3mod.is_v3_session(session_id):
        return v3mod.read_metadata(session_id)
    return cached_json(SESSIONS_DIR / f"{session_id}.json", None, cache=metadata_json,
                       copy=False, store=False)


# ponytail: per-session mtime+size cache for tail_jsonl; avoids re-reading unchanged files
# on every poll cycle. Key: session_id, value: (mtime, size, lines_list).
# Capped, not a bare dict: each entry is up to 64KB of decoded text, and a bare
# dict kept one per session the process ever read — 558 of them in this archive.
_tail_cache: LruCache = LruCache(maxsize=64)

def tail_jsonl(session_id: str, lines: int = TAIL_LINES) -> list[str]:
    """Read last N lines from .jsonl file, skipping the read when the file hasn't changed."""
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    if not jsonl_path.exists():
        return []
    try:
        st = jsonl_path.stat()
        mtime, size = st.st_mtime, st.st_size
        cached = _tail_cache.get(session_id)
        if cached and cached[0] == mtime and cached[1] == size:
            return cached[2][-lines:]
        # Fast tail: read from end
        with open(jsonl_path, "rb") as f:
            f.seek(0, 2)
            # Read last 64KB max (enough for tail)
            chunk_size = min(size, 65536)
            f.seek(size - chunk_size)
            content = f.read().decode("utf-8", errors="replace")
            result = content.strip().split("\n")
        _tail_cache[session_id] = (mtime, size, result)
        return result[-lines:]
    except OSError:
        return []


def get_last_output(session_id: str) -> str:
    """Get the last assistant message from a session (V1 or V3)."""
    if v3mod.is_v3_session(session_id):
        return v3mod.get_last_output(session_id)
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    if not jsonl_path.exists():
        return ""
    try:
        with open(jsonl_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            chunk_size = min(size, 262144)
            f.seek(size - chunk_size)
            content = f.read().decode("utf-8", errors="replace")

        last_output = ""
        for line in content.strip().split("\n"):
            try:
                entry = json.loads(line)
                if entry.get("kind") != "AssistantMessage":
                    continue
                text_parts = []
                for block in entry.get("data", {}).get("content", []):
                    if isinstance(block, dict) and block.get("kind") == "text":
                        t = block.get("data", "").strip()
                        if t:
                            text_parts.append(t)
                combined = "\n".join(text_parts)
                if combined:
                    last_output = combined  # always overwrite — last one wins
            except (json.JSONDecodeError, KeyError):
                continue
        return last_output
    except OSError:
        return ""


# --- Transcript, addressed by line ---
#
# The conversation is an append-only JSONL, so an entry's line index is a stable
# identity for it: nothing is ever rewritten above it. That is what makes "cut
# the session here" expressible as a number, and it is why `seq` is counted from
# the start of the file rather than from the tail — a tail-relative index moves
# every time the agent writes.

# Per-message caps. Generous enough that a full agent turn is never cut mid-thought
# (the old 16k ceiling silently dropped the tail of long turns), while still bounding
# any single message so a runaway line can't turn the session into a megabyte of JSON.
# Tool-result lines are excluded upstream, so this only applies to prose.
MESSAGE_TEXT_MAX = 100000
MESSAGE_LIMIT_DEFAULT = 200
MESSAGE_LIMIT_MAX = 2000
# A single jsonl line above this is not parsed. Tool results are one line each
# and can be enormous — 100MB in one real session here — and none of their
# content is returned, so decoding them buys nothing and costs seconds.
MESSAGE_LINE_MAX = 1 << 20
# Bytes of jsonl tail read to find a session's last spoken line. The listing
# calls this for every waiting session on a two-second poll, so it is a tail
# read and a cache, never a full parse.
LAST_MESSAGE_TAIL = 65536
LAST_MESSAGE_MAX = 400

_ROLE_OF_KIND = {
    "Prompt": "user",
    "AssistantMessage": "assistant",
    "ToolResults": "tool",
}


def _content_blocks(entry: dict) -> list:
    data = entry.get("data")
    if not isinstance(data, dict):
        return []
    content = data.get("content")
    return content if isinstance(content, list) else []


def _block_text(entry: dict) -> str:
    """The spoken text of an entry — its `text` blocks, joined."""
    parts = []
    for block in _content_blocks(entry):
        if isinstance(block, dict) and block.get("kind") == "text":
            text = block.get("data")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return "\n".join(parts)


def _block_tools(entry: dict) -> list[dict]:
    """Tool calls an entry asks for: id, name and a one-line summary.

    Never the arguments: they can be a whole file's contents. The summary is
    the command, path, pattern or query, capped at TOOL_SUMMARY_MAX.
    """
    tools = []
    for block in _content_blocks(entry):
        if not isinstance(block, dict) or block.get("kind") != "toolUse":
            continue
        data = block.get("data")
        if not isinstance(data, dict):
            continue
        name = data.get("name") or "tool"
        tools.append({
            "id": data.get("toolUseId") or "",
            "name": name,
            "summary": _tool_summary(name, data.get("input")),
        })
    return tools


def _result_count(entry: dict) -> int:
    return sum(1 for b in _content_blocks(entry)
               if isinstance(b, dict) and b.get("kind") == "toolResult")


def _transcript_entry(seq: int, entry: dict) -> dict:
    """One addressable transcript entry.

    `is_turn` is the field the branch feature needs: a `Prompt` carrying text a
    human typed. Not every `Prompt` is one — kiro-cli also delivers tool results
    inside a `Prompt` entry, and cutting there would cut mid-turn.
    """
    kind = entry.get("kind") or ""
    text = _block_text(entry)
    data = entry.get("data")
    if not isinstance(data, dict):
        data = {}
    meta = data.get("meta")
    if not isinstance(meta, dict):
        meta = {}
    return {
        "seq": seq,
        "kind": kind,
        "role": _ROLE_OF_KIND.get(kind, "other"),
        "text": text[:MESSAGE_TEXT_MAX],
        "truncated": len(text) > MESSAGE_TEXT_MAX,
        "is_turn": kind == "Prompt" and bool(text),
        "tools": _block_tools(entry),
        "results": _result_count(entry),
        "timestamp": meta.get("timestamp"),
        "message_id": data.get("message_id") or "",
    }


def _oversized_entry(seq: int, size: int) -> dict:
    """Placeholder for a line too big to parse. Keeps `seq` continuous."""
    return {
        "seq": seq,
        "kind": "",
        "role": "other",
        "text": "",
        "truncated": True,
        "is_turn": False,
        "tools": [],
        "results": 0,
        "timestamp": None,
        "message_id": "",
        "bytes": size,
    }


def _v3_jsonl_mtime(session_id: str) -> float:
    """Modification time of a V3 session's messages.jsonl, 0 when absent."""
    try:
        path = v3mod.messages_jsonl(session_id)
        return path.stat().st_mtime if path and path.exists() else 0
    except OSError:
        return 0


def _is_crew_session(session_id: str) -> bool:
    """True if the session lives in CREW_SESSIONS_DIR."""
    return session_id.startswith("dashboard_chat-") or \
           (CREW_SESSIONS_DIR / f"{session_id}.jsonl").exists()


def _crew_transcript_entry(seq: int, entry: dict) -> dict:
    """Translate a crew-schema event (role: user/assistant/tool) to transcript shape."""
    role = entry.get("role", "")
    content = entry.get("content", "")
    if isinstance(content, list):
        content = " ".join(
            c.get("data", "") if isinstance(c, dict) else str(c)
            for c in content
        )
    content = str(content)
    kind_map = {"user": "Prompt", "assistant": "AssistantMessage", "tool": "ToolResults",
                "inject": "Prompt", "nudge": "Prompt", "system": "Prompt"}
    kind = kind_map.get(role, "Prompt")
    ts = entry.get("ts")
    return {
        "seq": seq,
        "kind": kind,
        "role": role if role in ("user", "assistant") else "other",
        "text": content[:MESSAGE_TEXT_MAX],
        "truncated": len(content) > MESSAGE_TEXT_MAX,
        "is_turn": role == "user" and bool(content),
        "tools": [],
        "results": 0,
        "timestamp": ts,
        "message_id": "",
    }


def read_transcript(session_id: str, after: int = -1,
                    limit: int = MESSAGE_LIMIT_DEFAULT) -> dict:
    """Read a kiro-cli session transcript from its JSONL file (V1 or V3)."""
    if v3mod.is_v3_session(session_id):
        return v3mod.read_transcript(session_id, after=after, limit=limit)
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    limit = max(1, min(limit, MESSAGE_LIMIT_MAX))
    from collections import deque
    tail_mode = after < 0
    wanted: deque | list = deque(maxlen=limit) if tail_mode else []
    total = 0
    oversized = 0
    try:
        with open(jsonl_path, "rb") as f:
            for seq, raw in enumerate(f):
                total = seq + 1
                if len(raw) > 2_000_000:
                    oversized += 1
                    continue
                if seq > after:
                    if tail_mode or len(wanted) < limit:
                        wanted.append(seq)
    except FileNotFoundError:
        return {"error": "Transcript not found"}
    except OSError as exc:
        return {"error": f"Could not read transcript: {exc}"}

    wanted_set = set(wanted)
    messages = []
    malformed = 0
    try:
        with open(jsonl_path, "rb") as f:
            for seq, raw in enumerate(f):
                if seq not in wanted_set:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if isinstance(entry, dict):
                    messages.append(_transcript_entry(seq, entry))
    except OSError as exc:
        return {"error": f"Could not read transcript: {exc}"}

    wanted_list = list(wanted)
    return {
        "session_id": session_id,
        "messages": messages,
        "count": len(messages),
        "total": total,
        "more_before": tail_mode and bool(wanted_list) and wanted_list[0] > 0,
        "more_after": bool(wanted_list) and wanted_list[-1] < total - 1,
        "malformed": malformed,
        "oversized": oversized,
    }


def read_crew_transcript(session_id: str, after: int = -1,
                         limit: int = MESSAGE_LIMIT_DEFAULT) -> dict:
    """Read a crew-schema session transcript."""
    jsonl_path = CREW_SESSIONS_DIR / f"{session_id}.jsonl"
    limit = max(1, min(limit, MESSAGE_LIMIT_MAX))
    from collections import deque
    tail_mode = after < 0
    wanted = deque(maxlen=limit) if tail_mode else []
    total = 0
    try:
        with open(jsonl_path, "rb") as f:
            offset = 0
            for seq, raw in enumerate(f):
                total = seq + 1
                end = offset + len(raw)
                if seq > after:
                    if tail_mode or len(wanted) < limit:
                        wanted.append((seq, offset, end))
                offset = end
    except FileNotFoundError:
        return {"error": "Transcript not found"}
    except OSError as exc:
        return {"error": f"Could not read transcript: {exc}"}

    messages = []
    malformed = 0
    try:
        with open(jsonl_path, "rb") as f:
            f.seek(0)
            seq = 0
            for raw in f:
                if seq not in {w[0] for w in wanted}:
                    seq += 1
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    malformed += 1
                    seq += 1
                    continue
                if isinstance(entry, dict) and entry.get("_type") != "metadata":
                    messages.append(_crew_transcript_entry(seq, entry))
                seq += 1
    except OSError as exc:
        return {"error": f"Could not read transcript: {exc}"}

    return {
        "session_id": session_id,
        "messages": messages,
        "count": len(messages),
        "total": total,
        "more_before": tail_mode and bool(wanted) and list(wanted)[0][0] > 0,
        "more_after": bool(wanted) and list(wanted)[-1][0] < total - 1,
        "malformed": malformed,
        "oversized": 0,
    }



    """Read a session's transcript as line-addressed entries.

    Two passes, deliberately. The first walks the file for line offsets without
    decoding anything, the second parses only the lines being returned. That
    split is not premature: a real session here is 545MB with a single 100MB
    tool-result line in it, where parsing every line costs six seconds and
    walking them costs a third of one. Nothing in the payload comes from those
    giant lines anyway.
    """
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    limit = max(1, min(limit, MESSAGE_LIMIT_MAX))
    from collections import deque
    # No cursor means "give me the latest page"; an explicit cursor means
    # "continue forward from here". Using the same maxlen deque for both made
    # `after=10` return the end of the file instead of entries 11..N.
    tail_mode = after < 0
    wanted = deque(maxlen=limit) if tail_mode else []
    total = 0
    try:
        with open(jsonl_path, "rb") as f:
            offset = 0
            for seq, raw in enumerate(f):
                total = seq + 1
                end = offset + len(raw)
                if seq > after:
                    if tail_mode or len(wanted) < limit:
                        wanted.append((seq, offset, end))
                offset = end
    except FileNotFoundError:
        return {"error": "Transcript not found"}
    except OSError as exc:
        return {"error": f"Could not read transcript: {exc}"}

    messages: list[dict] = []
    malformed = 0
    oversized = 0
    try:
        with open(jsonl_path, "rb") as f:
            for seq, start, end in wanted:
                if end - start > MESSAGE_LINE_MAX:
                    # A line this big is a tool result, and its content is not
                    # part of the payload. Skipping it keeps the entry's `seq`
                    # addressable — a hole in the numbering would break the one
                    # guarantee this endpoint makes.
                    oversized += 1
                    messages.append(_oversized_entry(seq, end - start))
                    continue
                f.seek(start)
                raw = f.read(end - start).decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if not isinstance(entry, dict):
                    malformed += 1
                    continue
                messages.append(_transcript_entry(seq, entry))
    except OSError as exc:
        return {"error": f"Could not read transcript: {exc}"}

    return {
        "session_id": session_id,
        "messages": messages,
        "count": len(messages),
        "total": total,
        # True when entries before the first one returned were left out, so a
        # caller knows the window is a window rather than the whole file.
        "more_before": tail_mode and bool(wanted) and wanted[0][0] > 0,
        "more_after": bool(wanted) and wanted[-1][0] < total - 1,
        "malformed": malformed,
        "oversized": oversized,
    }


# Cached by (mtime, size), because the sessions listing asks for this on every
# poll and the answer only changes when the file does.
# Capped for the same reason as _tail_cache. Only ever popped when the file
# disappeared, so without a cap this grew for the life of the process.
_last_message_cache: LruCache = LruCache(maxsize=64)


def last_message(session_id: str, max_chars: int = LAST_MESSAGE_MAX) -> str:
    """The agent's last spoken line, for the card that says it needs you.

    Quoting, not describing: it costs no tokens and cannot be wrong. Read
    backwards from the end of the file and stop at the first assistant entry
    that actually said something — most `AssistantMessage` entries are tool
    calls with an empty text block.
    """
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    try:
        stat = jsonl_path.stat()
    except OSError:
        _last_message_cache.pop(session_id, None)
        return ""

    cached = _last_message_cache.get(session_id)
    if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]

    text = ""
    try:
        with open(jsonl_path, "rb") as f:
            chunk = min(stat.st_size, LAST_MESSAGE_TAIL)
            f.seek(stat.st_size - chunk)
            lines = f.read().decode("utf-8", errors="replace").split("\n")
        # The first line of a mid-file seek is usually a fragment; a failed
        # parse drops it, so no special case is needed.
        _PASTE_RE = re.compile(r"^\[pasted document:", re.IGNORECASE)
        found_assistant = False
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            kind = entry.get("kind", "")
            if not found_assistant:
                if kind != "AssistantMessage":
                    continue
                said = _block_text(entry)
                if said:
                    text = said
                    found_assistant = True
                    # Keep scanning to check the preceding user turn
            else:
                # Check if the immediately preceding human message was paste-only
                if kind == "HumanMessage":
                    human_text = _block_text(entry).strip()
                    # All lines are paste references → suppress card preview
                    if human_text and all(
                        _PASTE_RE.match(ln.strip()) or not ln.strip()
                        for ln in human_text.splitlines()
                    ):
                        text = ""
                break
    except OSError:
        return ""

    # Collapse to a single paragraph: the card clamps to a few lines, and blank
    # lines inside the excerpt spend that budget saying nothing.
    text = re.sub(r"\n{2,}", "\n", text).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "…"
    _last_message_cache[session_id] = (stat.st_mtime, stat.st_size, text)
    return text


# Statuses where the last thing the agent said is worth carrying in the
# listing. A working session's excerpt is stale before it renders, and an
# archived one is not being triaged.
LAST_MESSAGE_STATUSES = {"idle", "awaiting-approval", "error"}


# Exact strings from a real kiro-cli permission prompt:
#     shell requires approval
#     ❯ Yes, single permission
#       Trust, always allow in this session
#       No (Tab to edit)
#     esc to close · ↑↓ to navigate · ↵ to select · Tab to edit
# It is an arrow-key menu, not a y/n/t question — which is why answering it
# takes navigation keys rather than a single letter.
def pane_awaiting_approval(pane: str) -> bool:
    """True when the TUI is showing its permission menu."""
    if not pane:
        return False
    tail = pane[-3000:]
    return "requires approval" in tail and ("to select" in tail or "to navigate" in tail)


# How much of the pane counts as the footer. kiro-cli's footer is the composer
# line, the model/context line and the path line; a dozen covers it with room
# for wrapping, and stops the conversation above being read as status.
FOOTER_LINES = 12


# What kiro-cli prints when its agent link drops mid-session. The TUI itself
# survives: the composer still takes keystrokes, but every submit dies the same
# way and never reaches the JSONL, so the session cannot be recovered in place.
# Observed twice on 2026-09-04 (sessions 4ed031ea and 43be4af1) — retrying by
# hand reproduced the banner immediately both times, which is why reanimate
# respawns rather than nudging.
# There is more than one way for kiro-cli to say its agent is unusable while
# the TUI carries on. The close is what a dropped link looks like mid-session;
# the not-responding line is what a *resumed* session shows when the agent
# backend never answers at all — observed on 43be4af1 after a successful
# --resume-id, which is why resuming did not help. Both leave a live composer
# in front of an agent that cannot take work, so both are the same state here.
LINK_DROPPED_BANNERS = (
    "Agent connection closed unexpectedly",
    "Agent not responding. The backend may be misconfigured or unresponsive",
)

# Kept for callers and tests that name the original single banner.
LINK_DROPPED_BANNER = LINK_DROPPED_BANNERS[0]


def _banner_on(line: str) -> str:
    """The stall banner this line ends with, or "" if it is not one."""
    for banner in LINK_DROPPED_BANNERS:
        if banner in line:
            return banner
    return ""


def _pane_body(pane: str) -> list[str]:
    """Pane lines above the footer rule, i.e. the conversation itself.

    kiro-cli always draws a full-width rule between the transcript and its
    footer, which is a steadier landmark than a fixed line count: the footer
    grows and shrinks with wrapping.
    """
    lines = pane.rstrip().splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip().startswith("──"):
            return lines[:i]
    return lines


def pane_link_dropped(pane: str) -> bool:
    """True when the last thing the TUI said is that its agent link closed.

    Deliberately anchored to the *last* transcript line rather than anywhere in
    the tail: the banner stays in scrollback, and a session that recovered has
    agent output below it. Anchoring this way makes the state self-clearing.
    """
    if not pane or not any(b in pane for b in LINK_DROPPED_BANNERS):
        return False
    for line in reversed(_pane_body(pane)):
        stripped = line.strip()
        if not stripped:
            continue
        return bool(_banner_on(stripped))
    return False


def pane_unsent_prompt(pane: str) -> str:
    """The prompt sitting above the link-dropped banner, never delivered.

    A submit into a dropped link writes nothing to the JSONL, so the pane is
    the only copy of what the user asked. Reanimate carries it across to the
    resumed session — without this, the last thing you typed is simply gone.

    The discriminator is the turn rule, not indentation. kiro-cli renders a
    user prompt as unprefixed text directly below a full-width rule, and its
    own prose exactly the same way minus the rule — so requiring the rule is
    what stops the agent's half-finished narration being fed back to it as a
    question. Observed on 43be4af1: a drop mid-answer left "No new replies
    since I posted mine…" as the last unprefixed block, which an
    indentation-only reading carried as a prompt.

    Returns "" whenever the block above the banner is not provably a prompt.
    Carrying nothing loses a retype; carrying the wrong thing puts words in
    the user's mouth.
    """
    if not pane_link_dropped(pane):
        return ""
    body = _pane_body(pane)
    # Walk back past the banner itself, then collect until a stop mark.
    idx = len(body) - 1
    while idx >= 0 and not _banner_on(body[idx].strip()):
        idx -= 1
    collected: list[str] = []
    stopped_on_rule = False
    for line in reversed(body[:idx]):
        stripped = line.strip()
        if not stripped:
            if collected:
                break
            continue
        if stripped.startswith("──"):
            stopped_on_rule = True
            break
        if stripped.startswith(("●", "╰")):
            break
        collected.append(stripped)
    if not stopped_on_rule:
        return ""
    return " ".join(reversed(collected))[:2000]


def pane_status(pane: str) -> str | None:
    """Status read straight off the TUI, or None if the pane is inconclusive.

    kiro-cli swaps its footer depending on what it is doing, which makes this
    exact rather than inferred:
        idle     " ask a question or describe a task"
        working  " Kiro is working · Type to steer · Ctrl+S to queue"
        prompt   " esc to close · up/down to navigate · enter to select"
    """
    if not pane:
        return None
    if pane_awaiting_approval(pane):
        return "awaiting-approval"
    # Before idle: a link-dropped session shows the same composer line as an
    # idle one, so matching idle first would hide the stall behind "waiting for
    # you" — and the session would sit there accepting input that goes nowhere.
    if pane_link_dropped(pane):
        return "stalled"
    # Only the footer, and matched at the start of a line. Searching the whole
    # tail for "Kiro is working" caught kiro-cli's own tip — "Type while Kiro is
    # working to steer it mid-turn" — which sits above the composer of an *idle*
    # session, so a finished session reported thinking until it scrolled away.
    footer = [line.strip() for line in pane.rstrip().splitlines()[-FOOTER_LINES:]]
    # Idle first: when kiro-cli is working, this line is replaced by the working
    # one, so its presence is the stronger claim of the two.
    # Current Kiro renders a leading composer marker in capture-pane output.
    # Without it, recovery waits forever for an already-ready composer.
    if any(line.startswith(("ask a question or describe a task",
                            "›  ask a question or describe a task",
                            "› ask a question or describe a task")) for line in footer):
        return "idle"
    if any(line.startswith("Kiro is working") or line.startswith("esc to cancel")
           for line in footer):
        return "thinking"
    return None


# A line that begins a tool call / result block in the TUI, or the agent's own
# bullet. Anything at or below the last one of these is not in-progress prose.
_PANE_BLOCK_MARKS = ("●", "◔", "◐", "◑", "◒", "◓", "╭", "╰", "│", "└", "├")


def pane_live_text(pane: str) -> str:
    """The agent's in-progress narration as the TUI is drawing it right now.

    V1 (tmux) sessions commit whole `AssistantMessage` blocks to the JSONL only
    when a step finishes, so mid-turn there is nothing to read there. The pane
    is the only witness to what the model is saying as it says it. This lifts
    that text out of the reflowed TUI.

    kiro-cli interleaves prose and tool blocks: the model narrates, then a
    `● Tool …` block appears below, then it narrates again. The text we want is
    the most recent *prose* block. Naively cutting at the last tool marker made
    the bubble vanish the instant a tool ran (the tail was then the tool line,
    so the prose above it was skipped and empty was returned). Instead: skip any
    trailing tool blocks, then collect the prose block above them. That keeps
    the last thing the model said on screen while a tool runs, rather than
    blanking to the spinner.

    Returns "" only when there is no prose block at all above the tools.
    """
    if not pane:
        return ""
    body = _pane_body(pane)
    idx = len(body) - 1
    # 1) Walk back over trailing blank + tool/chrome lines to reach real prose.
    while idx >= 0:
        stripped = body[idx].strip()
        if not stripped or stripped in ("esc to cancel", "esc to close") \
                or stripped.startswith(_PANE_BLOCK_MARKS):
            idx -= 1
            continue
        break
    # 2) Collect the prose block, stopping at the next marker/blank above it.
    collected: list[str] = []
    while idx >= 0:
        stripped = body[idx].strip()
        if not stripped:
            break
        if stripped.startswith(_PANE_BLOCK_MARKS):
            break
        if stripped in ("esc to cancel", "esc to close"):
            idx -= 1
            continue
        collected.append(stripped)
        idx -= 1
    return "\n".join(reversed(collected)).strip()


def detect_status(session_id: str, lock_data: dict | None, pane: str = "") -> str:
    """Derive session status from the pane when we have one, else from files.

    The pane is authoritative when it is conclusive; file mtimes and jsonl kinds
    are the fallback for sessions we do not own.

    For V3 sessions with an ACP observer attached, ACP session/update events
    take precedence over pane-scraping — they arrive within milliseconds of the
    state change and do not depend on TUI rendering.
    """
    # ACP observer path (Task 4): if we have a live side-channel, derive status
    # from the most recent session/update notification. Fall through if the
    # observer has no relevant event yet (returns None).
    if acp_observer.is_attached(session_id):
        from_acp = acp_observer.detect_status(session_id)
        if from_acp is not None:
            return from_acp

    # V3 sessions without ACP: use messages.jsonl payload.type
    if v3mod.is_v3_session(session_id):
        return v3mod.detect_status(session_id)

    if lock_data is None:
        # A missing .lock is not evidence the session ended. kiro-cli drops it
        # when its agent link dies, and a resumed session can run without ever
        # writing one — 43be4af1 was observed mid-turn, thinking, with no lock
        # at all. Reporting "done" for those hid live sessions from the grid
        # and left stalled ones with no recovery action on the card.
        #
        # The pane is the witness the lock is not: it shows the composer, the
        # working line, or the stall banner as of right now. Only when the pane
        # says nothing definite does a missing lock mean the session is over.
        from_pane = pane_status(pane)
        if from_pane:
            return from_pane
        return "done"

    pid = lock_data.get("pid")
    if pid and not is_process_alive(pid):
        return "error"

    # The pane wins whenever it says something definite: it reflects the TUI as
    # it is right now, while the jsonl only gains entries once a turn finishes.
    from_pane = pane_status(pane)
    if from_pane:
        return from_pane

    # A preToolUse hook request is a structural approval signal — more reliable
    # than TUI scraping, and works for sessions without a readable pane.
    if any(a["session_id"] == session_id for a in tmux.pending_approvals()):
        return "awaiting-approval"

    # Check file freshness — if jsonl was modified in last 10s, agent is actively working
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    json_path = SESSIONS_DIR / f"{session_id}.json"

    now = time.time()
    last_modified = 0
    if jsonl_path.exists():
        last_modified = max(last_modified, jsonl_path.stat().st_mtime)
    if json_path.exists():
        last_modified = max(last_modified, json_path.stat().st_mtime)

    # A `stop` hook records the moment kiro-cli finished answering. When one has
    # fired since the session files last changed, the turn is over — that is a
    # fact rather than the inference the freshness window below makes, and it is
    # the only signal available for a session with no pane to read.
    ended = tmux.turn_ended_at(session_id)
    if ended and ended >= last_modified:
        return "idle"

    freshness = now - last_modified if last_modified > 0 else 9999

    # Read last jsonl entry for kind
    lines = tail_jsonl(session_id, 3)
    last_kind = ""
    if lines:
        try:
            last_kind = json.loads(lines[-1]).get("kind", "")
        except json.JSONDecodeError:
            pass

    # Approval is decided by the pane alone (see pane_awaiting_approval, called
    # before this point). It used to be guessed from phrasing — "shall i",
    # "proceed?", a trailing question mark — which flagged every ordinary
    # question the agent asked as a permission request. A question is not an
    # approval prompt, so that heuristic is gone rather than merely tuned.

    # 1. File modified in last 10 seconds = actively thinking
    if freshness < 10:
        return "thinking"

    # 2. Last entry is ToolResults or Prompt = mid-turn (thinking)
    if last_kind in ("ToolResults", "Prompt"):
        return "thinking"

    # 3. Last entry is AssistantMessage = turn complete (idle)
    if last_kind == "AssistantMessage":
        return "idle"

    return "idle"


def get_last_activity(session_id: str) -> str:
    """Get a snippet of the last meaningful activity."""
    lines = tail_jsonl(session_id, 10)
    for line in reversed(lines):
        try:
            entry = json.loads(line)
            kind = entry.get("kind", "")
            if kind == "AssistantMessage":
                data = entry.get("data", {})
                content = data.get("content", []) if isinstance(data, dict) else []
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("kind") == "text":
                            text = block.get("data", "").strip()
                            if text:
                                return text[:200]
        except json.JSONDecodeError:
            continue
    return ""


def shorten_path(path: str) -> str:
    """Shorten a path for display."""
    home = str(Path.home())
    if path.startswith(home):
        path = "~" + path[len(home):]
    path = path.replace("/Documents/PROJECTS", "/…")
    return path


def get_full_prompt(session_id: str) -> str:
    """Read the full first user prompt from JSONL."""
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    if not jsonl_path.exists():
        return ""
    try:
        first_line = jsonl_path.open().readline()
        entry = json.loads(first_line)
        if entry.get("kind") != "Prompt":
            return ""
        text = entry.get("data", {}).get("content", [{}])[0].get("data", "")
        # If it's a /goal prompt, extract the actual goal
        marker = "goal for you to achieve:\n\n"
        idx = text.find(marker)
        if idx >= 0:
            return text[idx + len(marker):].split("\n## ")[0].strip()[:2000]
        return text.strip()[:2000]
    except Exception:
        return ""


def meta_title(meta: dict) -> str:
    """Return the display title for a session metadata dict.

    Prefers the deck-owned rename stored in ``~/.osa-kiro/names.json`` so that
    kiro-cli replacing the whole session JSON (new inode on every write) cannot
    clobber a user rename.  Falls back to the kiro-cli ``title`` field, then to
    the first user prompt in the JSONL, then to the task stored in managed.json.
    The last two cover the 3-4 second window where kiro-cli has written the
    session files but hasn't populated the title field yet.
    """
    session_id = meta.get("session_id", "")
    if session_id:
        deck_name = _get_deck_name(session_id)
        if deck_name:
            return deck_name
    title = meta.get("title") or ""
    if title:
        return title
    if not session_id:
        return ""
    # Title not written yet — try the first user prompt from the JSONL.
    prompt = get_full_prompt(session_id)
    if prompt:
        return prompt[:200]
    # JSONL also not written yet — fall back to the task recorded in managed.json
    # at spawn time. This is the dispatch task text, available immediately.
    try:
        state = tmux.load_state()
        task = state["managed"].get(session_id, {}).get("task", "")
        if task:
            return task[:200]
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Deck-owned rename store — lives in STATE_DIR/names.json, completely separate
# from the kiro-cli session files that get replaced on every agent turn.
# ---------------------------------------------------------------------------
_NAMES_FILE = STATE_DIR / "names.json"
_names_lock = threading.Lock()


def _load_names() -> dict:
    # Called once per session per scan (meta_title), and the projects view
    # reads every session: 5,050 reads of this file cost 0.4 s a pass.
    return cached_json(_NAMES_FILE, {})


def _save_names(names: dict) -> None:
    _NAMES_FILE.write_text(json.dumps(names))


def _get_deck_name(session_id: str) -> str:
    # Read-only, so no copy: this runs once per session in a projects pass.
    names = cached_json(_NAMES_FILE, {}, copy=False)
    return names.get(session_id, "") if isinstance(names, dict) else ""


def _set_deck_name(session_id: str, name: str) -> None:
    with _names_lock:
        names = _load_names()
        names[session_id] = name
        _save_names(names)


def _clear_deck_name(session_id: str) -> None:
    with _names_lock:
        names = _load_names()
        names.pop(session_id, None)
        _save_names(names)


def clean_title(title: str, session_id: str) -> str:
    """Extract actual user goal from /goal template titles."""
    if not title or not title.startswith("## Objective"):
        return title
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    if not jsonl_path.exists():
        return title
    try:
        first_line = jsonl_path.open().readline()
        entry = json.loads(first_line)
        text = entry.get("data", {}).get("content", [{}])[0].get("data", "")
        marker = "goal for you to achieve:\n\n"
        idx = text.find(marker)
        if idx >= 0:
            goal = text[idx + len(marker):].split("\n")[0].strip()
            if goal:
                return goal
    except Exception:
        pass
    return title


def _context_pct(pane: str) -> str:
    """Extract the context usage percentage from a tmux pane capture.

    kiro-cli renders '◑ 31%' in its status bar line. Several Unicode circle
    chars are used depending on version: ◔ (U+25D4), ◉ (U+25C9), ◑ (U+25D1).
    Returns e.g. '31%' or '' if not found.
    """
    import re as _re
    m = _re.search(r'[◔◉◑◐◕]\s*(\d+(?:\.\d+)?%)', pane)
    return m.group(1) if m else ""


def _session_model_effort(meta: dict) -> tuple[str, str]:
    """Extract current model and effort from session_state.rts_model_state.

    Returns (model_id, effort) — both may be empty strings if not present.
    kiro-cli stores the active model and effort level in the session .json so
    that /model and /effort switches survive across sessions.
    """
    try:
        rts = meta.get("session_state", {}).get("rts_model_state", {})
        model_id = rts.get("model_info", {}).get("model_id", "") or ""
        effort = (
            rts.get("additional_fields", {})
               .get("overrides", {})
               .get("output_config", {})
               .get("effort", "")
        ) or ""
        return model_id, effort
    except Exception:
        return "", ""


def _is_stalled(session_id: str, status: str, meta: dict) -> bool:
    """True if session is thinking/running but JSONL hasn't grown for stall_minutes."""
    if status not in ("thinking", "running"):
        return False
    settings = _load_settings()
    stall_minutes = float(settings.get("stall-minutes", 10))
    if stall_minutes <= 0:
        return False
    jsonl = SESSIONS_DIR / f"{session_id}.jsonl"
    try:
        age = time.time() - jsonl.stat().st_mtime
        return age > stall_minutes * 60
    except OSError:
        return False


def _ownership_fields(session_id: str) -> dict:
    """Return ownership-related fields for a session record.

    These are additive: existing callers that don't read them are unaffected.
    Defaults are always safe: human-owned, handoverable, visible.
    """
    o = ownership.get_ownership(session_id)
    # kiro_profile is recorded at dispatch time; fall back to the currently
    # active profile so older sessions that pre-date profile tracking still
    # show a value. Cached to avoid a SQLite read per session per poll.
    profile = o.get("kiro_profile") or _cached_active_profile()
    # profile_verified: true when the profile was recorded at dispatch AND no
    # global switch has happened since that session spawned.
    # A kiro-cli process holds the credentials it loaded at launch; a global
    # switch cannot reach into it. After a switch the badge is unverified.
    recorded_at_dispatch = bool(o.get("kiro_profile"))
    if recorded_at_dispatch:
        spawn_ts = o.get("spawned_at", 0.0)
        switch_ts = _last_switch_ts()
        # Two conditions must both hold:
        # 1. The recorded name still matches the live active profile (cheap, catches
        #    the case where mtime is unavailable).
        # 2. No switch happened after this session spawned (survives restarts via
        #    _last_switch_ts() which reads _previous.jsonl mtime).
        profile_verified = (
            profile == _cached_active_profile()
            and (switch_ts == 0.0 or spawn_ts >= switch_ts)
        )
    else:
        # Fallback value — we don't know when it spawned relative to any switch
        profile_verified = False
    return {
        "owner": o.get("owner", "human"),
        "role": o.get("role", "primary"),
        "group_id": o.get("group_id"),
        "handoverable": o.get("handoverable", True),
        "visible": o.get("visible", True),
        "kiro_profile": profile,
        "kiro_profile_arn": o.get("kiro_profile_arn", ""),
        "profile_verified": profile_verified,
        # Experiment brief (roadmap 2b): the brief only. Credits are shown when
        # the user finishes the experiment, not while it runs.
        "experiment": experiments.public(session_id),
    }


_active_profile_cache: tuple[float, str] = (0.0, "")
_ACTIVE_PROFILE_TTL = 60.0  # seconds — profile only changes on explicit switch
# Timestamp of the last global profile switch. Sessions spawned before this
# time have an unverified profile label (the running process may be on the
# old profile). Zero means no switch has occurred this session.
_last_profile_switch_at: float = 0.0


def _last_switch_ts() -> float:
    """Wall-clock of the last profile switch, persisted across restarts.

    `_last_profile_switch_at` is a module-level float that resets to 0.0 on
    every backend restart. That caused every session to show profile_verified:
    true after a restart, even if a switch had happened before the restart.
    The fix: _previous.jsonl is rewritten on every switch, so its mtime *is*
    the last-switch time and it already survives restarts. Take the max of the
    in-memory value (exact, covers the current session) and the mtime (covers
    across restarts).
    """
    try:
        file_ts = _profile_data_path("_previous").stat().st_mtime
    except OSError:
        file_ts = 0.0
    return max(_last_profile_switch_at, file_ts)


def _cached_active_profile() -> str:
    ts, val = _active_profile_cache
    if time.time() - ts < _ACTIVE_PROFILE_TTL:
        return val
    return _fresh_active_profile()


def _fresh_active_profile() -> str:
    """Look up the active profile now, refreshing the cache.

    kiro-cli holds data.sqlite3 busy for long stretches and the lookup uses a
    0.5s timeout. A lock timeout says nothing about which profile is active,
    so keep the last known name instead of reporting "no profile" — that made
    the pill drop to the bare email every time the DB was contended.
    """
    global _active_profile_cache
    try:
        val = _active_profile_name()
    except Exception:
        return _active_profile_cache[1]
    _active_profile_cache = (time.time(), val)
    return val


def _delivery_notes(session_id: str, agent_name: str, cwd: str) -> list[str]:
    """Return a brief list of steering delivery notes for the session grid.

    This is a lightweight summary, not the full delivery record. For the full
    record use GET /api/sessions/{id}/delivery.
    """
    try:
        rec = delivery.record_session_delivery(session_id, agent_name, cwd)
        return rec.get("notes", [])
    except Exception:
        return []


# ── Sessions list cache ──────────────────────────────────────────────────────
# list_sessions does significant work (tmux calls, file reads, process checks).
# When multiple clients poll at the same interval and the thread pool is busy,

@app.get("/api/sessions/debug-timing")
def sessions_debug_timing():
    """Internal: time each step of list_sessions to find bottlenecks."""
    import time as _time
    steps = {}
    t = _time.time(); tmux.managed_sessions(); steps["managed_sessions"] = round((_time.time()-t)*1000)
    t = _time.time(); tmux.reap_pendings(); steps["reap_pendings"] = round((_time.time()-t)*1000)
    t = _time.time(); tmux.sweep_hook_reports(); tmux.sweep_turn_marks(); tmux.sweep_approvals(); tmux.sweep_gates(); steps["sweeps"] = round((_time.time()-t)*1000)
    lock_files = list(SESSIONS_DIR.glob("*.lock")) if SESSIONS_DIR.exists() else []
    steps["lock_files"] = len(lock_files)
    t = _time.time()
    for lf in lock_files[:3]:
        sid = lf.stem; lock_data = read_lock(sid); detect_status(sid, lock_data, "")
    steps["3x_detect_status"] = round((_time.time()-t)*1000)
    t = _time.time()
    for lf in lock_files[:3]:
        _ownership_fields(lf.stem)
    steps["3x_ownership_fields"] = round((_time.time()-t)*1000)
    t = _time.time(); _cached_active_profile(); steps["cached_active_profile"] = round((_time.time()-t)*1000)
    json_files = sorted(SESSIONS_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:40]
    t = _time.time()
    for jf in json_files[:20]:
        read_metadata(jf.stem)
    steps["20x_read_metadata"] = round((_time.time()-t)*1000)
    return steps


# Only one scan may run at a time, including background and cold-start scans.
# A slow refresh must not cause polling clients to start competing scans.
# `dir` records which SESSIONS_DIR produced `data`: a scan of one directory is
# not an answer about another, and without it the first scan is served for every
# later caller whatever they are asking about.
_sessions_cache: dict = {"data": None, "ts": 0.0, "dir": None}
_sessions_cache_lock = threading.Lock()
_sessions_scan_lock = threading.Lock()
_sessions_cache_generation = 0
_SESSIONS_BG_INTERVAL = 2.5  # background refresh — longer than the 2s UI poll to avoid GIL starvation
# Stale polls request a background refresh while returning the last good data.
_SESSIONS_TTL = _SESSIONS_BG_INTERVAL * 2


def _invalidate_sessions_cache() -> None:
    """Call after any operation that changes session state (dispatch, kill, etc.).

    Drops the data, not just the timestamp. Zeroing `ts` alone did nothing,
    because the read path returned any non-None `data` without looking at its
    age — so a dispatch or a kill went on showing the pre-change list until the
    background thread happened to refresh it.
    """
    global _sessions_cache_generation
    with _sessions_cache_lock:
        _sessions_cache_generation += 1
        _sessions_cache["data"] = None
        _sessions_cache["ts"] = 0.0


_last_sweep_ts: float = 0.0
_SWEEP_INTERVAL = 30.0  # seconds between directory sweeps (1659 file stats each)


def _sweep_if_due() -> None:
    """Run the directory sweeps at most once per _SWEEP_INTERVAL.

    sweep_turn_marks iterates TURNS_DIR which can have 1000+ files (1 stat each)
    and takes 100-1800ms when NFS or disk is slow. Running it on every
    list_sessions poll (every 2 seconds) makes the sessions endpoint 30-60×
    slower than necessary.
    """
    global _last_sweep_ts
    now = time.time()
    if now - _last_sweep_ts < _SWEEP_INTERVAL:
        return
    _last_sweep_ts = now
    tmux.sweep_hook_reports()
    tmux.sweep_turn_marks()
    tmux.sweep_approvals()
    tmux.sweep_gates()
    # The LaunchAgent log: launchd will not rotate it and cannot be asked to.
    if rotate_if_big(REMOTE_LOG, REMOTE_LOG_MAX_BYTES):
        print(f"[deck] rotated {REMOTE_LOG.name} (kept its tail in "
              f"{REMOTE_LOG.name}.1)", file=sys.stderr)
    # Observers whose subprocess died: detach() only runs on the paths where we
    # end a session ourselves, so an agent that exited on its own left its ACP
    # side-channel — and its subprocess tree — behind for good.
    try:
        gone = acp_observer.prune()
        if gone:
            print(f"[deck] pruned {len(gone)} dead ACP observer(s): "
                  f"{', '.join(gone)}", file=sys.stderr)
    except Exception as exc:
        print(f"[deck] observer prune failed: {exc}", file=sys.stderr)


_last_reap_ts: float = 0.0
_REAP_INTERVAL = 3600.0  # seconds between dead-pane reaps


def _reap_ttl() -> float:
    """How long a dead pane is kept, in seconds. 0 disables the reaper."""
    hours = _load_settings().get("reap_dead_panes_hours")
    if hours is None:
        return tmux.DEAD_PANE_TTL
    try:
        return max(0.0, float(hours)) * 3600
    except (TypeError, ValueError):
        return tmux.DEAD_PANE_TTL


def _reap_if_due(force: bool = False) -> dict | None:
    """Kill long-dead panes at most once an hour.

    Cheap in absolute terms (one list-panes per live managed session) but not
    free, and nothing about a corpse changes minute to minute — an hour is
    plenty often for something measured in a day.
    """
    global _last_reap_ts
    now = time.time()
    if not force and now - _last_reap_ts < _REAP_INTERVAL:
        return None
    _last_reap_ts = now
    ttl = _reap_ttl()
    if ttl <= 0:
        return None
    try:
        return tmux.reap_dead_panes(ttl=ttl)
    except Exception as exc:  # housekeeping must never break a poll
        print(f"[deck] dead-pane reap failed: {exc}", file=sys.stderr)
        return None


def _run_sessions_scan() -> dict:
    """Execute the full sessions scan and return the result dict.

    Separated from list_sessions so it can be called from both the request
    handler (first call, no cache yet) and the background refresh thread.
    """
    # Import here to avoid circular; these are all module-level in api.py.
    return _do_sessions_scan()


def _refresh_sessions_cache(background: bool = False):
    """Reserve one scan without parking polling requests behind its I/O."""
    if not _sessions_scan_lock.acquire(blocking=False):
        return None
    with _sessions_cache_lock:
        generation = _sessions_cache_generation
        directory = str(SESSIONS_DIR)

    def scan():
        try:
            result = _run_sessions_scan()
            with _sessions_cache_lock:
                # A mutation during this scan invalidates its snapshot too.
                if generation != _sessions_cache_generation or directory != str(SESSIONS_DIR):
                    return None
                _sessions_cache.update(data=result, ts=time.time(), dir=directory)
            return result
        except Exception as exc:
            if not background:
                raise
            print(f"[deck] sessions refresh failed: {exc}", file=sys.stderr)
        finally:
            _sessions_scan_lock.release()

    if background:
        try:
            threading.Thread(target=scan, daemon=True, name="sessions-poll-refresh").start()
        except BaseException:
            _sessions_scan_lock.release()
            raise
        return None
    return scan()


# The scan forks tmux for every managed session and stats every lock file. It
# ran every 2.5 s for as long as the process lived, whether or not anything was
# reading the list. It now pauses once no client has asked for the list for
# _SESSIONS_IDLE_AFTER seconds and no event stream is open, and the next poll
# or stream wakes it. While every open stream's page is hidden and nobody
# polls, it runs every _SESSIONS_HIDDEN_INTERVAL instead: the Dock badge still
# follows the list, but nobody is watching it change by the second.
_SESSIONS_IDLE_AFTER = 30.0
_SESSIONS_HIDDEN_INTERVAL = 10.0
_sessions_last_poll = time.time()  # import time: the warm-up scans run before any poll
_sessions_scanning = threading.Event()
_sessions_scanning.set()
# Cuts the wait between two scans short: a page became visible, or a stream
# opened. Without it a page shown after a hidden stretch waited up to 10 s.
_sessions_wake = threading.Event()


def _note_sessions_poll() -> None:
    """Record that a client read the list; wakes a paused background scan."""
    global _sessions_last_poll
    _sessions_last_poll = time.time()
    if not _sessions_scanning.is_set():
        _sessions_scanning.set()


def _polled_recently() -> bool:
    return time.time() - _sessions_last_poll < _SESSIONS_IDLE_AFTER


def _sessions_idle() -> bool:
    return not _polled_recently() and _events_hub.demand() is None


def _sessions_scan_interval() -> float:
    if not _polled_recently() and _events_hub.demand() == "hidden":
        return _SESSIONS_HIDDEN_INTERVAL
    return _SESSIONS_BG_INTERVAL


def _on_events_demand() -> None:
    """A stream opened or closed: rescan now at the pace it calls for."""
    _sessions_scanning.set()
    _sessions_wake.set()


def _sessions_bg_refresh(initial_delay: float = 3.0,
                         stop: threading.Event | None = None) -> None:
    """Background thread: refresh the sessions cache every 2.5 s (10 s while
    only hidden pages listen).

    Runs independently of HTTP requests so the cache is always warm and
    request handlers return the cached result instantly without competing for
    thread pool capacity with the expensive scan. Sleeps while nobody polls
    or listens. `stop` ends the loop; only tests pass it.
    """
    import time as _time
    # Initial delay: let startup complete before first scan.
    _time.sleep(initial_delay)
    reported_error: set[str] = set()
    while stop is None or not stop.is_set():
        if _sessions_idle():
            _sessions_scanning.clear()
            # Checked again after clearing: a poll that landed in between has
            # already found the flag set and will not set it again.
            if _sessions_idle():
                _sessions_scanning.wait()
                continue
        try:
            _refresh_sessions_cache()
        except Exception as exc:
            key = f"{type(exc).__name__}: {exc}"
            if key not in reported_error:
                reported_error.add(key)
                print(f"[deck] sessions bg-refresh failed: {key}", file=sys.stderr)
        _sessions_wake.wait(_sessions_scan_interval())
        _sessions_wake.clear()


@app.get("/api/sessions")
def list_sessions(show_hidden: bool = False):
    """List all active and recent sessions.

    Returns the last good snapshot while one background scan refreshes it.
    Only one cold caller scans; concurrent cold polls receive a retry response.
    
    Sessions whose title starts with any prefix in the "hidden-title-prefixes"
    setting are filtered out by default. Pass ?show_hidden=1 to include them.
    """
    now = time.time()
    _note_sessions_poll()
    with _sessions_cache_lock:
        cached = _sessions_cache["data"]
        usable = cached is not None and _sessions_cache["dir"] == str(SESSIONS_DIR)
        stale = now - _sessions_cache["ts"] >= _SESSIONS_TTL
    if usable:
        # After a pause the snapshot can be minutes old. It is still answered at
        # once, like any stale one: polls never wait on a scan. The refresh
        # below and the woken background thread make the next poll current.
        result = cached
        if stale:
            _refresh_sessions_cache(background=True)
    else:
        result = _refresh_sessions_cache()
        if result is None:
            return JSONResponse({"error": "Sessions are refreshing; retry shortly"},
                                status_code=503, headers={"Retry-After": "2"})
    if show_hidden:
        return result
    return _without_hidden_titles(result)


def _hidden_title_prefixes() -> tuple:
    # Read-only and called twice a second by the event stream: the shared
    # parse, not _load_settings' copy.
    settings = cached_json(SETTINGS_FILE, {}, copy=False)
    if not isinstance(settings, dict):
        return ()
    return tuple(settings.get("hidden-title-prefixes", ["You are Bosun"]) or ())


def _without_hidden_titles(result: dict, prefixes: tuple | None = None) -> dict:
    """The list without sessions whose title starts with a hidden prefix."""
    if prefixes is None:
        prefixes = _hidden_title_prefixes()
    if not prefixes:
        return result
    filtered = [s for s in result.get("sessions", [])
                if not any(s.get("title", "").startswith(p) for p in prefixes)]
    return {"sessions": filtered}


# --- Event stream (roadmap 1b, "Push instead of poll") ---
#
# The sources run on the hub's producer thread every 0.5 s while a page
# listens. Each hands back the same object while nothing changed, so the hub
# skips encoding it; see backend/events.py.

class _SessionsSource:
    """The cached list as the stream sends it: all sessions, or without the
    hidden titles. Never scans on the producer thread; a cold or invalidated
    cache asks the background refresh for a scan and sends nothing yet. An
    old list is left to the background loop, which sets the pace (10 s while
    only hidden pages listen); asking here on the poll TTL made it 5 s."""

    def __init__(self, show_hidden: bool) -> None:
        self.show_hidden = show_hidden
        self._data = None       # the cache object the value came from
        self._prefixes = None
        self._value = None

    def __call__(self):
        with _sessions_cache_lock:
            data = _sessions_cache["data"]
            usable = data is not None and _sessions_cache["dir"] == str(SESSIONS_DIR)
        if not usable:
            _refresh_sessions_cache(background=True)
            return _events.SKIP
        prefixes = None if self.show_hidden else _hidden_title_prefixes()
        # Held and compared by identity: an id() alone can be reused by the
        # next cache object once the old one is freed.
        if data is not self._data or prefixes != self._prefixes:
            self._data, self._prefixes = data, prefixes
            self._value = data if self.show_hidden else _without_hidden_titles(data, prefixes)
        return self._value


class _ApprovalsSource:
    """Held tool calls, read again when the folder changes and every 5 s.

    `pending_approvals` also applies deny patterns and trust windows to new
    requests, which used to happen on each /api/approvals poll; the periodic
    read keeps that going for a pattern added while a request waits. The sweep
    of expired requests runs at that pace too.
    """

    FULL_READ_EVERY = 5.0

    def __init__(self) -> None:
        self._sig = None
        self._at = 0.0
        self._value = None

    def __call__(self):
        try:
            st = tmux.APPROVALS_DIR.stat()
            sig = (st.st_ino, st.st_mtime_ns)
        except OSError:
            sig = None
        now = time.time()
        if self._value is not None and sig == self._sig and now - self._at < self.FULL_READ_EVERY:
            return self._value
        tmux.sweep_approvals(ttl=tmux.APPROVAL_TIMEOUT)
        approvals = tmux.pending_approvals()
        try:  # what the sweep and the read just changed is not news
            st = tmux.APPROVALS_DIR.stat()
            self._sig = (st.st_ino, st.st_mtime_ns)
        except OSError:
            self._sig = None
        self._at = now
        value = {"approvals": approvals}
        if value != self._value:
            self._value = value
        return self._value


def _badge_source():
    """The label on the Dock tile now, or None without a native Dock (dev and
    headless servers). The page compares it with its own count and posts the
    count again when they differ, which replaces the 5 s re-post it used to
    send to catch a tile left stale by a restart."""
    from .dock_badge import badge
    return badge.state()


_events_hub = _events.EventHub(
    {
        "sessions": _SessionsSource(show_hidden=False),
        "sessions_all": _SessionsSource(show_hidden=True),
        "approvals": _ApprovalsSource(),
        "badge": _badge_source,
    },
    on_demand=_on_events_demand,
)
_events.close_on_server_exit(_events_hub)


@app.get("/api/events")
async def events_stream(show_hidden: bool = False, visible: bool = True):
    """Server-sent events for the page: `sessions`, `approvals` and `badge`.

    Each event carries the same JSON as /api/sessions, /api/approvals and the
    Dock tile's label. A topic is sent when the stream opens and again when
    it changes; a comment line every 15 s keeps idle connections open.
    `visible=false` says the page is hidden; while every open stream says so
    and nobody polls, the session scan runs every 10 s instead of 2.5 s.
    Auth is the middleware's, as for any route: the local token or the
    device cookie. Not gzipped: the gzip middleware passes event streams through.
    """
    topics = ("sessions_all" if show_hidden else "sessions", "approvals", "badge")
    return StreamingResponse(
        _events_hub.stream(topics, visible=visible),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# `dir` for the same reason the sessions cache carries one: a listing of one
# directory must never be handed back as a listing of another.
_json_files_cache: dict = {"ts": 0.0, "dir_mtime": 0.0, "files": [], "dir": None}

def _sorted_json_files() -> list:
    """Return .json files in SESSIONS_DIR sorted by mtime descending.

    Avoids calling stat() on all 1300+ files every scan by caching the
    sorted list for 10s. The sort order only matters for RECENT_SESSIONS_LIMIT
    truncation — a 10s delay before a brand-new session appears in the grid
    is acceptable (it shows via its .lock file immediately anyway).
    """
    now = time.time()
    cached = _json_files_cache
    if (cached["files"] and cached["dir"] == str(SESSIONS_DIR)
            and (now - cached["ts"]) < 10.0):
        return cached["files"]
    entries = []
    for path in SESSIONS_DIR.glob("*.json") if SESSIONS_DIR.exists() else []:
        try:
            entries.append((path.stat().st_mtime, path))
        except OSError:
            continue  # deletion can race the directory listing
    files = [path for _, path in sorted(entries, key=lambda item: item[0], reverse=True)]
    _json_files_cache["ts"] = now
    _json_files_cache["files"] = files
    _json_files_cache["dir"] = str(SESSIONS_DIR)
    return files


def _do_sessions_scan() -> dict:
    """Execute the full sessions scan and return {"sessions": [...]}."""
    sessions = []
    seen_ids = set()
    now = time.time()

    managed = tmux.managed_sessions()

    # Pendings whose owning backend died leave a card nothing can remove, so
    # reap them here rather than only on startup. Then find which of the
    # survivors already have a session on disk, so one agent yields one card
    # instead of a placeholder plus an unrecognised "foreign" twin.
    tmux.reap_pendings()
    # Sweeps scan directories with many files (turns: 1000+ items) and can take
    # 100-1800ms. Run at most once every 30 seconds rather than on every poll.
    _sweep_if_due()
    # Dead panes are a slower leak on a longer clock — hourly, not every poll.
    _reap_if_due()
    gated = tmux.gated_sessions()
    pending_owners = tmux.pending_owners()
    starting_ids = set(pending_owners.values())

    # First pass: find active sessions (those with .lock files)
    # Get the concierge session ID to filter it out (it's internal to Quarterdeck)
    concierge_session_id = concierge._session_id
    if not concierge_session_id and concierge.is_alive():
        concierge_session_id = concierge._find_session_id()

    # One listing of the lock files per scan, shared with the subagent counts
    # below; the pid map and process-children map are built on first need.
    lock_files = list(SESSIONS_DIR.glob("*.lock")) if SESSIONS_DIR.exists() else []
    subagent_inputs: tuple | None = None

    for lock_file in lock_files:
        session_id = lock_file.stem
        
        # Skip the concierge session — it's internal to Quarterdeck
        if session_id == concierge_session_id:
            continue
        
        seen_ids.add(session_id)
        lock_data = read_lock(session_id)
        meta = read_metadata(session_id)
        if meta is None:
            continue

        # Clean up stale locks (process is dead)
        pid = lock_data.get("pid") if lock_data else None
        if pid and not is_process_alive(pid):
            try:
                lock_file.unlink()
            except OSError:
                pass
            continue

        raw_cwd = meta.get("cwd") or ""

        # Infrastructure: KiroCrew workers and Quarterdeck's own summary worker.
        if is_hidden_session(raw_cwd, meta.get("title") or ""):
            continue

        raw_title = clean_title(meta_title(meta) or "Untitled", session_id) or "Untitled"

        record = managed.get(session_id)
        is_managed = bool(record and record.get("alive"))
        # Ours, but correlation has not finished renaming its tmux session yet.
        # Reporting it as `foreign` would invite a takeover that kills a process
        # we are in the middle of adopting.
        is_starting = not is_managed and session_id in starting_ids
        pane = tmux.capture(session_id, 30) if is_managed else ""
        status = detect_status(session_id, lock_data, pane)
        subagent_count = 0
        if is_managed:
            if subagent_inputs is None:
                subagent_inputs = (_lock_pids(lock_files), _proc_children(_proc_tree()))
            subagent_count = _find_subagent_count(session_id, lock_data, *subagent_inputs)
        sessions.append({
            "id": session_id,
            "title": raw_title[:200],
            "name": raw_title[:120] or (Path(raw_cwd).name if raw_cwd else ""),
            "folder": Path(raw_cwd).name if raw_cwd else "",
            "cwd": raw_cwd,
            "cwd_display": shorten_path(raw_cwd),
            "status": status,
            # What it last said, for the sessions that are waiting on you. Comes
            # from this pass rather than a per-card fetch: the grid polls every
            # two seconds, so one request per card would multiply that by the
            # number of sessions on screen.
            "last_message": (last_message(session_id)
                             if status in LAST_MESSAGE_STATUSES else ""),
            # managed: we own the tmux session, so input is possible.
            # foreign: alive but started elsewhere — read-only until taken over.
            "control": "managed" if is_managed else ("starting" if is_starting else "foreign"),
            "attach": record["attach"] if is_managed else "",
            "agent": record.get("agent", "") if is_managed else "",
            "status_source": "pane" if is_managed else "files",
            # Whether this session's tool calls are held for a human decision.
            "gated": session_id in gated,
            "created_at": meta.get("created_at") or "",
            "updated_at": meta.get("updated_at") or "",
            "last_activity": get_last_activity(session_id),
            "parent_id": meta.get("parent_id") or "",
            "branch_point": meta.get("branch_point"),
            "summary": (_read_summary(session_id) or {}).get("text") or "",
            "stalled": _is_stalled(session_id, status, meta),
            "trust_until": _trust_until(session_id) or None,
            "context_pct": _context_pct(pane),
            "subagent_count": subagent_count,
            # jsonl mtime — lets the frontend detect when a session's conversation
            # has not changed and skip re-fetching or back off poll frequency.
            "jsonl_mtime": (SESSIONS_DIR / f"{session_id}.jsonl").stat().st_mtime
                           if (SESSIONS_DIR / f"{session_id}.jsonl").exists() else 0,
            **_ownership_fields(session_id),
            **dict(zip(("model", "effort"), _session_model_effort(meta))),
            "sq_depth": len(sq_list(session_id)),
            "delivery_notes": _delivery_notes(session_id,
                                               record.get("agent", "") if is_managed else "",
                                               raw_cwd),
        })

    # Second pass (1.5): managed sessions that have no lock file.
    # These are alive tmux windows whose kiro process has finished (no .lock),
    # so pass 1 (lock-file scan) never sees them. They must appear in the grid
    # regardless of sort order or RECENT_SESSIONS_LIMIT cutoff.
    for session_id, record in managed.items():
        if session_id in seen_ids:
            continue
        if not record.get("alive"):
            continue  # dead tmux session — handled by the mtime pass below

        seen_ids.add(session_id)
        meta = read_metadata(session_id)
        if meta is None:
            continue

        raw_cwd = meta.get("cwd") or ""

        # Infrastructure: KiroCrew workers and Quarterdeck's own summary worker.
        if is_hidden_session(raw_cwd, meta.get("title") or ""):
            continue

        raw_title = clean_title(meta_title(meta) or "Untitled", session_id)
        pane = tmux.capture(session_id, 30)
        status = detect_status(session_id, None, pane)

        sessions.append({
            "id": session_id,
            "title": raw_title[:200],
            "name": (raw_title[:120] if raw_title and raw_title != "Untitled"
                     else (Path(raw_cwd).name if raw_cwd else "")),
            "folder": Path(raw_cwd).name if raw_cwd else "",
            "cwd": raw_cwd,
            "cwd_display": shorten_path(raw_cwd),
            "status": status,
            "last_message": (last_message(session_id)
                             if status in LAST_MESSAGE_STATUSES else ""),
            "control": "managed",
            "attach": record["attach"],
            "agent": record.get("agent", ""),
            "status_source": "pane",
            "gated": session_id in gated,
            "created_at": meta.get("created_at") or "",
            "updated_at": meta.get("updated_at") or "",
            "last_activity": get_last_activity(session_id),
            "parent_id": meta.get("parent_id") or "",
            "branch_point": meta.get("branch_point"),
            "summary": (_read_summary(session_id) or {}).get("text") or "",
            "stalled": _is_stalled(session_id, status, meta),
            "trust_until": _trust_until(session_id) or None,
            "context_pct": _context_pct(pane),
            "subagent_count": 0,
            **_ownership_fields(session_id),
            **dict(zip(("model", "effort"), _session_model_effort(meta))),
            "sq_depth": len(sq_list(session_id)),
            "delivery_notes": _delivery_notes(session_id, record.get("agent", ""), raw_cwd),
            "jsonl_mtime": (SESSIONS_DIR / f"{session_id}.jsonl").stat().st_mtime
                           if (SESSIONS_DIR / f"{session_id}.jsonl").exists() else 0,
        })

    # Second pass: recent non-active sessions (by modification time)
    # ponytail: sorting 1300+ files by mtime calls stat() on every file.
    # Cache the sorted list for 5s and only re-sort when the dir mtime changes.
    json_files = _sorted_json_files()
    for json_file in json_files[:RECENT_SESSIONS_LIMIT * 2]:
        session_id = json_file.stem
        if session_id in seen_ids:
            continue
        seen_ids.add(session_id)

        meta = read_metadata(session_id)
        if meta is None:
            continue

        raw_cwd = meta.get("cwd") or ""

        # Infrastructure: KiroCrew workers and Quarterdeck's own summary worker.
        if is_hidden_session(raw_cwd, meta.get("title") or ""):
            continue

        raw_title = clean_title(meta_title(meta) or "Untitled", session_id)

        sessions.append({
            "id": session_id,
            "title": raw_title[:200],
            "name": (raw_title[:120] if raw_title and raw_title != "Untitled"
                     else (Path(raw_cwd).name if raw_cwd else "")),
            "folder": Path(raw_cwd).name if raw_cwd else "",
            "cwd": raw_cwd,
            "cwd_display": shorten_path(raw_cwd),
            "status": "done",
            # Not triaged, so not worth a tail read each poll — but present, so
            # the field is never conditionally absent.
            "last_message": "",
            "control": "archived",
            "attach": "",
            "status_source": "files",
            "created_at": meta.get("created_at") or "",
            "updated_at": meta.get("updated_at") or "",
            "last_activity": "",
            "parent_id": meta.get("parent_id") or "",
            "branch_point": meta.get("branch_point"),
            **dict(zip(("model", "effort"), _session_model_effort(meta))),
            "sq_depth": len(sq_list(session_id)),
        })

        if len(sessions) >= RECENT_SESSIONS_LIMIT:
            break

    # Third pass: V3 sessions (workspace-hash directory layout)
    archived_marks = _archived_sessions()
    v3_sessions = sorted(
        v3mod.all_v3_sessions(),
        key=lambda t: (t[1] / "session.json").stat().st_mtime if (t[1] / "session.json").exists() else 0,
        reverse=True,
    )
    for v3_id, v3_dir in v3_sessions[:RECENT_SESSIONS_LIMIT]:
        if v3_id in seen_ids:
            continue
        seen_ids.add(v3_id)

        meta = v3mod.read_metadata(v3_id)
        if meta is None:
            continue

        raw_cwd = meta.get("cwd") or ""

        # Infrastructure: KiroCrew workers and Quarterdeck's own summary worker;
        # also script and scheduled runs, which nobody can reply to.
        if meta.get("non_interactive") or is_hidden_session(raw_cwd, meta.get("title") or ""):
            continue

        raw_title = meta.get("title") or "Untitled"
        status = v3mod.detect_status(v3_id)
        if (not acp_observer.is_attached(v3_id)
                and _is_marked_archived(v3_id, archived_marks, _v3_jsonl_mtime(v3_id))):
            status = "done"
        last_msg = v3mod.last_message(v3_id)
        ctx_pct = v3mod.context_pct(v3_id)

        sessions.append({
            "id": v3_id,
            "title": raw_title[:200],
            "name": raw_title[:120] or (Path(raw_cwd).name if raw_cwd else ""),
            "folder": Path(raw_cwd).name if raw_cwd else "",
            "cwd": raw_cwd,
            "cwd_display": shorten_path(raw_cwd),
            "status": status,
            "last_message": last_msg,
            "control": "acp" if acp_observer.is_attached(v3_id) else "archived",
            "attach": "",
            "agent": meta.get("agent_mode") or "",
            "model": meta.get("model") or "",
            "status_source": "files",
            "gated": False,
            "created_at": meta.get("created_at") or "",
            "updated_at": meta.get("updated_at") or "",
            "last_activity": meta.get("updated_at") or "",
            "parent_id": "",
            "branch_point": None,
            "summary": (_read_summary(v3_id) or {}).get("text") or "",
            "stalled": False,
            "trust_until": None,
            "context_pct": ctx_pct,
            "format": "v3",
            # Same signal the V1 branch reports: the detail panel syncs its
            # transcript when this moves, so a line written after the session
            # went idle still reaches the open panel.
            "jsonl_mtime": _v3_jsonl_mtime(v3_id),
            **_ownership_fields(v3_id),
            "delivery_notes": [],
        })

        if len(sessions) >= RECENT_SESSIONS_LIMIT * 2:
            break

    # Sessions that have started but whose id has not been correlated yet. They
    # are real running processes, so showing them beats an empty grid.
    for nonce, entry in tmux.load_state()["pending"].items():
        # Its real session is already in the list above, marked `starting`.
        if nonce in pending_owners:
            continue
        cwd_ = entry.get("cwd", "")
        sessions.insert(0, {
            "id": f"pending:{nonce}",
            # Exposed so the UI can cancel a spawn that never correlated. It has
            # no session id, so none of the id-keyed endpoints can touch it.
            "nonce": nonce,
            "title": entry.get("task", "") or "Starting…",
            "name": entry.get("task", "") or "Starting…",
            "folder": Path(cwd_).name if cwd_ else "",
            "cwd": cwd_,
            "cwd_display": shorten_path(cwd_),
            "status": "thinking",
            "control": "starting",
            "attach": "",
            "last_message": "",
            "status_source": "pending",
            "created_at": "", "updated_at": "", "last_activity": "",
            "unresolved": bool(entry.get("unresolved")),
        })

    # Tag every session with the nonce it was spawned under. A dispatch returns
    # before kiro-cli has an id, so the UI only knows the nonce; this lets it
    # follow its new chat from `pending:<nonce>` to the real session id.
    nonce_by_id = {sid: n for n, sid in pending_owners.items()}
    for sid, rec in managed.items():
        if rec.get("nonce"):
            nonce_by_id.setdefault(sid, rec["nonce"])
    for s in sessions:
        n = s.get("nonce") or nonce_by_id.get(s["id"])
        if n:
            s["spawn_nonce"] = n

    # Sort: active first (thinking, awaiting-approval), then most recently active first within each status group
    status_order = {"thinking": 0, "running": 0, "awaiting-approval": 1, "idle": 2, "error": 3, "done": 4}
    # First sort by status, then by updated_at descending
    # This ensures groupby works correctly (requires sorted input)
    sessions.sort(key=lambda s: (status_order.get(s["status"], 5), s.get("updated_at", "") or ""), reverse=False)
    # Now apply descending updated_at within each status group
    from itertools import groupby
    sorted_sessions = []
    for _, group in groupby(sessions, key=lambda s: status_order.get(s["status"], 5)):
        g = list(group)
        g.sort(key=lambda s: s.get("updated_at", "") or "", reverse=True)
        sorted_sessions.extend(g)
    sessions = sorted_sessions

    # Crew pass: read-only sessions from ~/.kiro/crew/sessions (dashboard_chat-*.jsonl)
    # These use a different schema (role: user/assistant/tool) and are never managed.
    if CREW_SESSIONS_DIR.exists():
        crew_seen = set()
        for jsonl_file in sorted(
            CREW_SESSIONS_DIR.glob("dashboard_chat-*.jsonl"),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )[:RECENT_SESSIONS_LIMIT]:
            crew_id = jsonl_file.stem
            if crew_id in crew_seen or crew_id in seen_ids:
                continue
            crew_seen.add(crew_id)
            try:
                # Read first line only for metadata
                with open(jsonl_file) as f:
                    first_line = f.readline().strip()
                if not first_line:
                    continue
                import json as _json
                meta = _json.loads(first_line)
                if meta.get("_type") != "metadata":
                    continue
                title = meta.get("title", "") or crew_id
                created_at = meta.get("created_at", "")
                mtime = jsonl_file.stat().st_mtime
                import datetime as _dt
                updated_at = _dt.datetime.fromtimestamp(mtime).isoformat()
                sessions.append({
                    "id": crew_id,
                    "title": title[:200],
                    "name": title[:120] or crew_id,
                    "folder": "crew",
                    "cwd": str(CREW_SESSIONS_DIR),
                    "cwd_display": "~/.kiro/crew/sessions",
                    "status": "idle",
                    "last_message": "",
                    "control": "crew",
                    "attach": "",
                    "agent": meta.get("agent", ""),
                    "status_source": "files",
                    "gated": False,
                    "created_at": created_at,
                    "updated_at": updated_at,
                    "last_activity": updated_at,
                    "parent_id": "",
                    "branch_point": None,
                    "summary": "",
                    "stalled": False,
                    "trust_until": None,
                })
            except Exception:
                continue

    return {"sessions": sessions}


@app.get("/api/sessions/{session_id}")
def get_session_detail(session_id: str):
    """Get terminal-like output for a session."""
    # Crew sessions: return detail with activity output populated
    if _is_crew_session(session_id):
        jsonl_path = CREW_SESSIONS_DIR / f"{session_id}.jsonl"
        if not jsonl_path.exists():
            return {"error": "Session not found"}
        try:
            with open(jsonl_path) as f:
                first_line = f.readline().strip()
            meta = json.loads(first_line) if first_line else {}
        except Exception:
            meta = {}

        # Read last 60 lines for activity view
        try:
            with open(jsonl_path, "rb") as f:
                from collections import deque
                last_lines = list(deque(f, maxlen=60))
        except Exception:
            last_lines = []

        output = []
        last_output = ""
        for raw in last_lines:
            try:
                entry = json.loads(raw)
            except Exception:
                continue
            role = entry.get("role", "")
            content = entry.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    c.get("data", "") if isinstance(c, dict) else str(c)
                    for c in content
                )
            content = str(content).strip()
            if not content:
                continue

            if role == "user":
                # Skip injected system prompts (too long, not typed by user)
                if len(content) < 2000:
                    output.append({"type": "user", "text": content[:500]})
            elif role == "assistant":
                if content:
                    output.append({"type": "assistant", "text": content[:1000]})
                    last_output = content.strip()
            elif role == "tool":
                # Tool events have an icon prefix — show as tool line
                text = content[:200]
                output.append({"type": "tool", "text": text, "detail": ""})

        import datetime as _dt
        mtime = jsonl_path.stat().st_mtime
        updated_at = _dt.datetime.fromtimestamp(mtime).isoformat()
        return {
            "id": session_id,
            "title": meta.get("title", session_id),
            "prompt": "",
            "cwd": str(CREW_SESSIONS_DIR),
            "cwd_display": "~/.kiro/crew/sessions",
            "status": "idle",
            "control": "crew",
            "attach": "",
            "agent": meta.get("agent", ""),
            "output": output,
            "last_output": last_output,
            "created_at": meta.get("created_at", ""),
            "updated_at": updated_at,
            "gated": False,
            "stalled": False,
        }

    meta = read_metadata(session_id)
    if meta is None:
        return {"error": "Session not found"}

    # V3 session: build detail from v3 module
    if v3mod.is_v3_session(session_id):
        status = v3mod.detect_status(session_id)
        transcript = v3mod.read_transcript(session_id, after=-1, limit=60)
        output = [
            {"type": m["role"], "text": m.get("text", "")}
            for m in transcript.get("messages", [])
            if m.get("role") in ("user", "assistant") and m.get("text")
        ]
        last_output = v3mod.get_last_output(session_id)
        raw_cwd = meta.get("cwd") or ""
        return {
            "id": session_id,
            "title": meta.get("title") or "Untitled",
            "prompt": next((m["text"] for m in transcript.get("messages", []) if m.get("role") == "user"), ""),
            "cwd": raw_cwd,
            "cwd_display": shorten_path(raw_cwd),
            "status": status,
            "control": "acp" if acp_observer.is_attached(session_id) else "archived",
            "attach": "",
            "agent": meta.get("agent_mode") or "",
            "model": meta.get("model") or "",
            "output": output,
            "last_output": last_output,
            "created_at": meta.get("created_at") or "",
            "updated_at": meta.get("updated_at") or "",
            "gated": False,
            "stalled": False,
            "format": "v3",
        }

    lock_data = read_lock(session_id)
    record_ = tmux.managed_sessions().get(session_id)
    pane = tmux.capture(session_id, 30) if (record_ and record_.get("alive")) else ""
    status = detect_status(session_id, lock_data, pane)
    last_lines = tail_jsonl(session_id, 60)

    # Build terminal-like output stream
    output = []
    last_output = ""
    for line in last_lines:
        try:
            entry = json.loads(line)
            kind = entry.get("kind", "")
            data = entry.get("data", {})
            if not isinstance(data, dict):
                continue
            content = data.get("content", [])
            if not isinstance(content, list):
                continue

            if kind == "Prompt":
                for block in content:
                    if isinstance(block, dict) and block.get("kind") == "text":
                        text = block.get("data", "").strip()
                        if text:
                            output.append({"type": "user", "text": text[:500]})

            elif kind == "AssistantMessage":
                msg_text = ""
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("kind") == "text":
                        text = block.get("data", "").strip()
                        if text:
                            output.append({"type": "assistant", "text": text[:1000]})
                            msg_text += text + "\n"
                    elif block.get("kind") == "toolUse":
                        td = block.get("data", {})
                        if isinstance(td, dict):
                            name = td.get("name", "tool")
                            detail = _tool_summary(name, td.get("input"))
                            output.append({"type": "tool", "text": name, "detail": detail})
                if msg_text:
                    last_output = msg_text.strip()

            elif kind == "ToolResults":
                for block in content:
                    if isinstance(block, dict) and block.get("kind") == "toolResult":
                        td = block.get("data", {})
                        if isinstance(td, dict):
                            rc_list = td.get("content", [])
                            if isinstance(rc_list, list):
                                for rc in rc_list:
                                    if isinstance(rc, dict) and rc.get("kind") == "text":
                                        text = rc.get("data", "").strip()
                                        if text:
                                            output.append({"type": "result", "text": text[:400]})
        except json.JSONDecodeError:
            continue

    raw_cwd = meta.get("cwd") or ""
    record = record_
    is_managed = bool(record and record.get("alive"))
    if is_managed:
        control = "managed"
    elif lock_data and is_process_alive(lock_data.get("pid") or 0):
        control = "foreign"
    else:
        control = "archived"

    return {
        "id": session_id,
        # A renamed session must keep its name: meta_title() checks the
        # deck-owned sidecar (~/.osa-kiro/names.json) first, so kiro-cli
        # replacing the whole session JSON never clobbers a user rename.
        "title": meta_title(meta)
                 or clean_title(meta.get("title") or "", session_id)
                 or get_full_prompt(session_id) or "Untitled",
        "prompt": get_full_prompt(session_id),
        "cwd": raw_cwd,
        "cwd_display": shorten_path(raw_cwd),
        "status": status,
        "control": control,
        "awaiting_prompt": pane_awaiting_approval(pane),
        "gated": tmux.gate_enabled(session_id),
        "attach": record["attach"] if is_managed else "",
        "agent": (record.get("agent", "") if is_managed and record else ""),
        "dead_pane": bool(record and record.get("dead_pane")),
        "created_at": meta.get("created_at") or "",
        "updated_at": meta.get("updated_at") or "",
        "output": output[-40:],
        "last_output": get_last_output(session_id)[:5000],
    }


@app.get("/api/sessions/{session_id}/messages")
def get_messages(session_id: str, after: int = -1,
                 limit: int = MESSAGE_LIMIT_DEFAULT):
    """The conversation as line-addressed entries.

    `after` walks forward from a `seq` the caller already has; without it the
    last `limit` entries come back. The whole point of the endpoint is that
    every entry carries a `seq` stable enough to branch from — the detail
    panel's own rendering is positional and cannot be pointed at.
    """
    if _is_crew_session(session_id):
        return read_crew_transcript(session_id, after=after, limit=limit)
    if read_metadata(session_id) is None:
        return {"error": "Session not found"}
    return read_transcript(session_id, after=after, limit=limit)


@app.get("/api/sessions/{session_id}/export")
def export_session_markdown(session_id: str):
    """Render a session's JSONL as a readable markdown transcript."""
    """Render a session's JSONL as a readable markdown transcript."""
    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    title = meta_title(meta) or "Untitled"
    cwd = meta.get("cwd") or ""
    created = (meta.get("created_at") or "")[:10]

    transcript = read_transcript(session_id, after=-1, limit=MESSAGE_LIMIT_MAX)
    messages = transcript.get("messages", [])

    lines = [f"# {title}", ""]
    if cwd:
        lines.append(f"**Directory:** `{cwd}`")
    if created:
        lines.append(f"**Date:** {created}")
    parent_id = meta.get("parent_id")
    branch_point = meta.get("branch_point")
    if parent_id:
        bp = f" at turn {branch_point}" if branch_point is not None else ""
        lines.append(f"**Branch of:** `{parent_id[:8]}`{bp}")
    lines += ["", "---", ""]

    for msg in messages:
        role = msg.get("role", "other")
        text = (msg.get("text") or "").strip()
        tools = msg.get("tools") or []
        if role == "user" and text:
            lines += [f"> **You:** {text}", ""]
        elif role == "assistant" and text:
            lines += [text, ""]
        elif tools:
            tool_names = [t if isinstance(t, str) else t.get('name', str(t)) for t in tools]
            lines += [f"*⚙ {', '.join(tool_names)}*", ""]
        if msg.get("truncated"):
            lines += ["*[…truncated]*", ""]

    body = "\n".join(lines)
    safe_title = "".join(c if c.isalnum() or c in "-_ " else "_" for c in title)[:60].strip()
    filename = f"{safe_title or session_id[:8]}.md"
    return FastAPIResponse(
        content=body,
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/sessions/{session_id}/export-open")
def export_session_open(session_id: str, request: Request):
    """Write the transcript to ~/Downloads and open it with the default app.

    WKWebView (pywebview) intercepts HTTP downloads and renders them inline
    instead of saving. This endpoint bypasses that by writing the file to disk
    directly and calling `open` to hand it to the OS.
    """
    if not require_local(request):
        return {"error": "local only"}
    # Re-use the export function to get the body
    resp = export_session_markdown(session_id)
    if not hasattr(resp, "body"):
        return {"error": "Export failed"}
    body = resp.body.decode()
    meta = read_metadata(session_id)
    title = (meta_title(meta) or "session") if meta else "session"
    safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in title)[:60].strip()
    downloads = Path.home() / "Downloads"
    downloads.mkdir(exist_ok=True)
    out = downloads / f"{safe or session_id[:8]}.md"
    # Avoid overwriting by appending a counter
    counter = 1
    while out.exists():
        out = downloads / f"{safe or session_id[:8]}-{counter}.md"
        counter += 1
    out.write_text(body)
    subprocess.run(["open", str(out)], capture_output=True)
    return {"ok": True, "path": str(out)}


# ── Session summaries ────────────────────────────────────────────────────────

def _summary_path(session_id: str) -> Path:
    SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)
    return SUMMARIES_DIR / f"{session_id}.json"


# ---------------------------------------------------------------------------
# Slash command queue — per-session queue that drains on idle after each turn.
# Unlike the task stack (auto-advance feature), slash queues need no opt-in:
# every stop event checks and sends the front item if the session is idle.
# ---------------------------------------------------------------------------

def _sq_path(session_id: str) -> Path:
    return SLASH_QUEUES_DIR / f"{session_id}.json"


def sq_list(session_id: str) -> list[dict]:
    try:
        return json.loads(_sq_path(session_id).read_text())
    except (OSError, json.JSONDecodeError):
        return []


def sq_push(session_id: str, text: str) -> dict:
    SLASH_QUEUES_DIR.mkdir(parents=True, exist_ok=True)
    item = {"id": str(__import__("uuid").uuid4())[:8], "text": text.strip(), "queued_at": time.time()}
    items = sq_list(session_id)
    items.append(item)
    path = _sq_path(session_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items))
    tmp.replace(path)
    return item


def sq_remove(session_id: str, item_id: str) -> bool:
    items = sq_list(session_id)
    new_items = [i for i in items if i.get("id") != item_id]
    if len(new_items) == len(items):
        return False
    path = _sq_path(session_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(new_items))
    tmp.replace(path)
    return True


def sq_pop(session_id: str) -> dict | None:
    items = sq_list(session_id)
    if not items:
        return None
    item, rest = items[0], items[1:]
    path = _sq_path(session_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rest))
    tmp.replace(path)
    return item


# ---------------------------------------------------------------------------
# Rewind checkpoints — named turn markers per session. A checkpoint is a label
# plus the prompt it marks (`seq` for ordering, `text` for identifying it in
# kiro-cli's picker). Rewinding runs kiro-cli's own /rewind at that prompt, so
# kiro-cli does the forking; Quarterdeck never truncates a conversation itself.
# ---------------------------------------------------------------------------

def _cp_path(session_id: str) -> Path:
    return CHECKPOINTS_DIR / f"{session_id}.json"


def cp_list(session_id: str) -> list[dict]:
    try:
        return json.loads(_cp_path(session_id).read_text())
    except (OSError, json.JSONDecodeError):
        return []


def cp_add(session_id: str, label: str, seq: int, text: str = "") -> dict:
    CHECKPOINTS_DIR.mkdir(parents=True, exist_ok=True)
    item = {
        "id": str(__import__("uuid").uuid4())[:8],
        "label": label.strip() or f"turn {seq}",
        # The prompt's own text. /rewind selects by prompt, not by index, so
        # this is what identifies the turn in the picker — and what we check the
        # highlight against before committing.
        "text": " ".join((text or label or "").split()),
        "seq": seq,
        "created_at": time.time(),
    }
    items = [i for i in cp_list(session_id) if i.get("seq") != seq]
    items.append(item)
    items.sort(key=lambda i: i.get("seq", 0))
    path = _cp_path(session_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items))
    tmp.replace(path)
    return item


def cp_remove(session_id: str, cp_id: str) -> bool:
    items = cp_list(session_id)
    new_items = [i for i in items if i.get("id") != cp_id]
    if len(new_items) == len(items):
        return False
    path = _cp_path(session_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(new_items))
    tmp.replace(path)
    return True


# --- driving kiro-cli's /rewind picker -------------------------------------
#
# `/rewind` has no non-interactive form in kiro-cli 2.21.4: it opens a TUI
# overlay listing your prompts newest-first, filtered by a search box, moved
# with the arrow keys and committed with Enter. Verified by driving a live
# session (see tests/test_rewind_picker.py for the parser against real pane
# text). So Quarterdeck opens the picker, moves to the checkpoint's own prompt,
# re-reads the pane to confirm the highlight really landed there, and only then
# presses Enter. On a mismatch it presses Escape and reports — a rewind to the
# wrong turn is worse than none.
#
# Committing forks the conversation into a NEW session id in the SAME pane, so
# afterwards the tmux session and Quarterdeck's records are re-pointed at the
# new id (_rewind_rebind) or the card would sit on a transcript that has
# stopped growing.

_REWIND_OPEN_MARKERS = ("Fork from a previous prompt", "Enter to fork")
_REWIND_HEADER = re.compile(r"^\s*User Prompt\s+Context used\s*$")
_REWIND_END = re.compile(r"^[\s─]+$|^\s*Response Snippet\s*$")
_REWIND_PCT = re.compile(r"\s+\d+%\s*$")
_REWIND_LOADED = re.compile(r"Loaded session ([0-9a-fA-F-]{36})")

# Per-session outcome of the last rewind, surfaced on GET /checkpoints so the
# UI can report a failure that happened seconds after the button was clicked.
_rewind_status: dict[str, dict] = {}


def _rewind_picker_open(pane: str) -> bool:
    return any(m in pane for m in _REWIND_OPEN_MARKERS)


def _rewind_rows(pane: str) -> list[dict]:
    """Parse the picker's prompt rows out of raw pane text.

    Returns [{"text": str, "selected": bool}] in screen order (newest first).
    """
    lines = pane.splitlines()
    start = None
    for i, line in enumerate(lines):
        if _REWIND_HEADER.match(line):
            start = i + 1
            break
    if start is None:
        return []
    rows: list[dict] = []
    for line in lines[start:]:
        if not line.strip():
            continue
        if _REWIND_END.match(line):
            break
        selected = line.lstrip().startswith("❯")
        body = line.lstrip()
        if selected:
            body = body[1:]
        text = _REWIND_PCT.sub("", body).strip()
        if not text:
            continue
        rows.append({"text": text, "selected": selected})
    return rows


def _rewind_norm(text: str) -> str:
    """Normalise for comparison: the picker collapses and truncates prompts."""
    return " ".join((text or "").split()).rstrip("….").lower()


def _rewind_row_matches(row_text: str, target: str) -> bool:
    row = _rewind_norm(row_text)
    tgt = _rewind_norm(target)
    if not row or not tgt:
        return False
    # The picker truncates long prompts to the column width, so a prefix match
    # in either direction is the honest comparison.
    return row.startswith(tgt) or tgt.startswith(row)


def _rewind_filter_chars(target: str) -> list[str]:
    """A short alphanumeric run from the prompt, safe to type key-by-key.

    tmux send-keys reads many punctuation characters as key names, and the
    picker's search box drops a whole string sent with `-l`, so only plain
    alphanumeric characters are typed, one at a time.
    """
    runs = ["".join(c for c in word if c.isalnum())
            for word in _rewind_norm(target).split()]
    # The longest word is the most distinctive one available, which matters:
    # a filter on "the" narrows nothing.
    best = max((r for r in runs if len(r) >= 3), key=len, default="")
    return list(best[:12])


def _rewind_expected_index(session_id: str, seq: int) -> int | None:
    """How many prompts sit above this one in a newest-first picker."""
    transcript = read_transcript(session_id, after=-1, limit=MESSAGE_LIMIT_MAX)
    if transcript.get("error"):
        return None
    turns = [m for m in transcript.get("messages", []) if m.get("is_turn")]
    if not any(m.get("seq") == seq for m in turns):
        return None
    return sum(1 for m in turns if m.get("seq", -1) > seq)


def _session_ids_on_disk() -> set[str]:
    try:
        return {q.stem for q in SESSIONS_DIR.glob("*.json")}
    except OSError:
        return set()


def _rewind_detect_fork(known: set[str], since: float, cwd: str) -> str:
    """Id of a session that appeared after `since` and was forked from ours.

    Reading kiro-cli's `Loaded session <id>` line out of the pane is not
    reliable: committing the fork replays the whole conversation, and on a long
    session that line is pushed straight out of the captured window — which is
    exactly how a working rewind came back as "did not report a forked
    session". The new session file on disk is the fact; the pane is decoration.
    """
    best, best_at = "", 0.0
    try:
        entries = list(SESSIONS_DIR.glob("*.json"))
    except OSError:
        return ""
    for q in entries:
        if q.stem in known:
            continue
        try:
            stat = q.stat()
            if stat.st_mtime < since - 2:
                continue
            data = json.loads(q.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        # A fork always records its parent, which keeps an unrelated session
        # spawned at the same moment from being mistaken for our rewind.
        if not data.get("parent_session_id"):
            continue
        if cwd and data.get("cwd") != cwd:
            continue
        if stat.st_mtime > best_at:
            best, best_at = data.get("session_id", q.stem), stat.st_mtime
    return best


def _rewind_rebind(old_id: str, new_id: str, keep_seq: int) -> dict:
    """Follow the fork: re-point tmux, ownership and checkpoints at the new id.

    The forked session is a prefix of the original's JSONL (verified: identical
    lines 0..n), so checkpoints at or before the rewind point still address the
    same turns and are carried over. Later ones no longer exist and are dropped.
    """
    result = tmux.rename(old_id, new_id)
    if not result.get("ok"):
        return result
    try:
        sidecar = ownership.read_sidecar(old_id)
        if sidecar:
            carried = dict(sidecar)
            carried["rewound_from"] = old_id
            ownership.write_sidecar(new_id, carried)
    except Exception as exc:  # ownership is a nicety; a failure must not strand the pane
        print(f"[deck] rewind: ownership carry-over failed: {exc}", file=sys.stderr)
    try:
        kept = [c for c in cp_list(old_id) if c.get("seq", 0) <= keep_seq]
        if kept:
            CHECKPOINTS_DIR.mkdir(parents=True, exist_ok=True)
            path = _cp_path(new_id)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(kept))
            tmp.replace(path)
    except OSError as exc:
        print(f"[deck] rewind: checkpoint carry-over failed: {exc}", file=sys.stderr)
    return {"ok": True, "tmux": result.get("tmux", "")}


def _rewind_drive(session_id: str, seq: int, target: str,
                  timeout: float = 20.0) -> dict:
    """Open the /rewind picker, select `target`, and fork there.

    Returns {"ok": True, "new_id": ...} once kiro-cli reports the forked
    session, or {"ok": False, "error": ...} with the picker left closed.
    """
    if not tmux.session_exists(tmux.tmux_name(session_id)):
        return {"ok": False, "error": "Session is not running"}

    sent = tmux.send_text(session_id, "/rewind")
    if not sent.get("ok"):
        return {"ok": False, "error": sent.get("error", "could not send /rewind")}

    deadline = time.time() + timeout
    pane = ""
    while time.time() < deadline:
        time.sleep(0.4)
        pane = tmux.capture_fresh(session_id)
        if _rewind_picker_open(pane) and _rewind_rows(pane):
            break
    else:
        return {"ok": False, "error": "/rewind picker did not open"}

    def _close(err: str) -> dict:
        tmux.send_key(session_id, "Escape")
        return {"ok": False, "error": err}

    rows = _rewind_rows(pane)
    index = _rewind_expected_index(session_id, seq)
    if index is None or index >= len(rows) or not _rewind_row_matches(rows[index]["text"], target):
        # Either the transcript and the picker disagree, or the prompt is below
        # the visible window. Narrow with the search box and look again.
        index = next((i for i, r in enumerate(rows)
                      if _rewind_row_matches(r["text"], target)), None)
        if index is None:
            chars = _rewind_filter_chars(target)
            if not chars:
                return _close("Could not find that turn in the rewind picker")
            for ch in chars:
                tmux.send_key(session_id, ch)
                time.sleep(0.08)
            time.sleep(1.0)
            pane = tmux.capture_fresh(session_id)
            rows = _rewind_rows(pane)
            index = next((i for i, r in enumerate(rows)
                          if _rewind_row_matches(r["text"], target)), None)
        if index is None:
            return _close("Could not find that turn in the rewind picker")

    for _ in range(index):
        tmux.send_key(session_id, "Down")
        time.sleep(0.12)
    time.sleep(0.5)

    # Confirm before committing: the highlight must be on the checkpoint's own
    # prompt. This is the guard that makes keystroke-driving safe.
    pane = tmux.capture_fresh(session_id)
    rows = _rewind_rows(pane)
    chosen = next((r for r in rows if r["selected"]), None)
    if chosen is None:
        return _close("Lost track of the rewind picker")
    if not _rewind_row_matches(chosen["text"], target):
        return _close(f"Picker landed on {chosen['text'][:40]!r}, not the checkpoint")

    known = _session_ids_on_disk()
    started = time.time()
    meta = read_metadata(session_id) or {}
    tmux.send_key(session_id, "Enter")

    # Wait for the forked session to show up. A long conversation takes a while
    # to replay, so this waits longer than the picker steps do.
    deadline = time.time() + max(timeout, 45.0)
    while time.time() < deadline:
        time.sleep(0.5)
        new_id = _rewind_detect_fork(known, started, meta.get("cwd", ""))
        if not new_id:
            # Secondary signal: on a short session the line is still on screen.
            pane = tmux.capture_fresh(session_id)
            if not _rewind_picker_open(pane):
                found = _REWIND_LOADED.findall(pane)
                new_id = next((i for i in reversed(found) if i != session_id), "")
        if new_id:
            rebound = _rewind_rebind(session_id, new_id, seq)
            return {"ok": True, "new_id": new_id,
                    "rebound": rebound.get("ok", False),
                    "rebind_error": rebound.get("error", "")}
    return {"ok": False, "error": "Rewind did not produce a forked session"}


def _rewind_run_async(session_id: str, seq: int, target: str) -> None:
    """Drive the picker off-request; the UI reads the outcome from _rewind_status."""
    _rewind_status[session_id] = {"state": "running", "at": time.time()}

    def _do():
        try:
            result = _rewind_drive(session_id, seq, target)
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        entry = {"state": "ok" if result.get("ok") else "error",
                 "at": time.time(),
                 "error": result.get("error", ""),
                 "new_id": result.get("new_id", "")}
        _rewind_status[session_id] = entry
        if result.get("new_id"):
            # The card follows the fork, so the outcome must be readable under
            # the new id too — that is the id the UI will be polling.
            _rewind_status[result["new_id"]] = entry

    threading.Thread(target=_do, daemon=True).start()


def _read_summary(session_id: str) -> dict | None:
    p = _summary_path(session_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def _write_summary(session_id: str, text: str, last_seq: int | None = None) -> None:
    data: dict = {
        "text": text,
        "generated_at": __import__("datetime").datetime.now().isoformat(),
    }
    if last_seq is not None:
        data["last_seq"] = last_seq
    _summary_path(session_id).write_text(json.dumps(data))


def _generate_summary_async(session_id: str, last_seq: int | None = None) -> None:
    """Generate a one-line summary using kiro-cli ACP (no tmux, no lock contention)."""
    meta = read_metadata(session_id)
    if not meta:
        return
    # Use the already-working last_output extractor instead of parsing JSONL
    # directly (which breaks on different session formats).
    snippet = get_last_output(session_id)[:1500].strip()
    if not snippet:
        # Fall back to transcript extraction
        if _is_crew_session(session_id):
            transcript = read_crew_transcript(session_id, after=-1, limit=60)
            messages = transcript.get("messages", [])
        else:
            raw_lines = tail_jsonl(session_id, lines=60)
            messages = []
            for seq, raw in enumerate(raw_lines):
                try:
                    entry = json.loads(raw)
                    t = _transcript_entry(seq, entry)
                    if t.get("role") in ("user", "assistant") and t.get("text"):
                        messages.append(t)
                except Exception:
                    continue
        tail = []
        for m in messages[-10:]:
            role = m.get("role", "other")
            text = (m.get("text") or "").strip()[:300]
            if not text:
                continue
            if role == "user":
                tail.append(f"User: {text}")
            elif role == "assistant":
                tail.append(f"Assistant: {text}")
        snippet = "\n".join(tail)
    if not snippet:
        return
    prompt = (
        f"Summarise what this agent session accomplished in ONE short sentence "
        f"(max 15 words). Reply with only the sentence, nothing else.\n\n{snippet}"
    )
    try:
        # Use the persistent ACP worker — one kiro-cli subprocess reused for all
        # summaries, so no new session files pile up in ~/.kiro/sessions/cli/.
        # _generate_summary_async already runs in a background thread (called via
        # threading.Thread in the stop-hook handler), so blocking here is safe.
        from . import acp_worker
        text = acp_worker.query(prompt, timeout=50.0)
        text = text.strip().splitlines()[0][:120] if text.strip() else ""
        if text:
            _write_summary(session_id, text, last_seq=last_seq)
    except Exception:
        pass


@app.get("/api/sessions/{session_id}/summary")
def get_session_summary(session_id: str):
    """Return the cached one-line summary for a session, if available."""
    s = _read_summary(session_id)
    if not s:
        return {"summary": None}
    return {"summary": s.get("text"), "generated_at": s.get("generated_at")}


@app.get("/api/sessions/{session_id}/acp-events")
def get_acp_events(session_id: str):
    """Return ACP notification events accumulated by the observer side-channel.

    Returns ``{"attached": bool, "events": [...]}`` where each event is
    ``{"method": str, "params": dict}``.  Events are ordered oldest-first,
    capped at the last 200.  Returns an empty list for sessions that have
    no ACP observer attached (non-V3, unmanaged, or observer not yet started).
    """
    return {
        "attached": acp_observer.is_attached(session_id),
        "events": acp_observer.get_events(session_id),
        "capabilities": acp_observer.get_capabilities(session_id),
        "status": acp_observer.detect_status(session_id),
    }


import asyncio as _asyncio

@app.get("/api/sessions/{session_id}/stream")
async def stream_acp_chunks(session_id: str, request: Request, after: int = -1, t: str = ""):
    """Server-Sent Events stream of agent_message_chunk text from ACP observer.

    Each event is ``data: <json>\\n\\n`` where json is
    ``{"index": int, "text": str, "done": bool}``.

    ``done: true`` signals the turn ended — client should stop listening.
    Returns 204 immediately if no ACP observer is attached.

    Auth: accepts X-Local-Token header OR ?t=<token> query param (for
    EventSource which cannot send custom headers).
    """
    # Allow token via query param for EventSource (can't send custom headers).
    # Validate it against the local token the same way the middleware does.
    if t:
        local = auth.read_local_token()
        import hmac as _hmac
        if not local or not _hmac.compare_digest(t, local):
            from fastapi.responses import Response as _Resp
            return _Resp(status_code=401)

    chunks, attached = acp_observer.get_stream_chunks(session_id, after=after)
    if not attached:
        from fastapi.responses import Response as _Resp
        return _Resp(status_code=204)

    async def _generate():
        cursor = after
        # First: replay buffered chunks since cursor
        for chunk in chunks:
            yield f"data: {json.dumps(chunk)}\n\n"
            cursor = chunk["index"]
            if chunk.get("done"):
                return
        # Then: long-poll for new ones (max 60s, 100ms ticks)
        deadline = _asyncio.get_event_loop().time() + 60.0
        while _asyncio.get_event_loop().time() < deadline:
            await _asyncio.sleep(0.1)
            new_chunks, still_attached = acp_observer.get_stream_chunks(session_id, after=cursor)
            if not still_attached:
                break
            for chunk in new_chunks:
                yield f"data: {json.dumps(chunk)}\n\n"
                cursor = chunk["index"]
                if chunk.get("done"):
                    return

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/sessions/{session_id}/summarize")
def trigger_summary(session_id: str, request: Request):
    """Kick off background summary generation (or return cached result)."""
    if not require_local(request):
        return {"error": "local only"}
    existing = _read_summary(session_id)
    if existing:
        return {"summary": existing.get("text"), "cached": True}
    # Check concierge is enabled
    settings = _load_settings()
    if settings.get("auto_summary_disabled", False):
        return {"summary": None, "reason": "auto summaries disabled"}
    threading.Thread(target=_generate_summary_async, args=(session_id,), daemon=True).start()
    return {"summary": None, "pending": True}


@app.post("/api/sessions/{session_id}/branch")
def branch_session(session_id: str):
    """Copy a session's conversation into a new session, started under tmux."""
    import shutil
    import uuid
    from datetime import datetime

    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    cwd = meta.get("cwd", "")
    if not cwd:
        return {"error": "No cwd for session"}

    new_id = str(uuid.uuid4())
    src_jsonl = SESSIONS_DIR / f"{session_id}.jsonl"
    if src_jsonl.exists():
        shutil.copy2(src_jsonl, SESSIONS_DIR / f"{new_id}.jsonl")

    new_meta = dict(meta)
    stamp = datetime.now().isoformat() + "Z"
    new_meta["session_id"] = new_id
    new_meta["created_at"] = stamp
    new_meta["updated_at"] = stamp
    new_meta["title"] = f"(branch) {meta.get('title', 'Untitled')}"
    (SESSIONS_DIR / f"{new_id}.json").write_text(json.dumps(new_meta))

    result = tmux.spawn(cwd, resume_id=new_id)
    if not result.get("ok"):
        return {"error": result.get("error", "spawn failed"), "new_id": new_id}
    return {"ok": True, "new_id": new_id, "attach": tmux.attach_command(new_id)}


@app.post("/api/sessions/{session_id}/branch-at")
def branch_at_turn(session_id: str, payload: dict):
    """Branch a session at a specific turn, creating a truncated copy.

    `after_seq` is the seq number of the last entry to keep. Everything after
    that line is dropped. The new session resumes from the truncation point,
    as if the subsequent turns never happened.

    Verified: kiro-cli tolerates a truncated JSONL on --resume-id. The file is
    read forward and missing trailing entries are simply absent from context.
    """
    import uuid
    from datetime import datetime

    after_seq = payload.get("after_seq")
    if after_seq is None or not isinstance(after_seq, int) or after_seq < 0:
        return {"error": "after_seq must be a non-negative integer"}

    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    cwd = meta.get("cwd", "")
    if not cwd:
        return {"error": "No cwd for session"}

    src_jsonl = SESSIONS_DIR / f"{session_id}.jsonl"
    if not src_jsonl.exists():
        return {"error": "No conversation history"}

    # Read lines up to and including after_seq
    kept_lines = []
    with open(src_jsonl, "r") as f:
        for seq, line in enumerate(f):
            if seq > after_seq:
                break
            kept_lines.append(line)

    if not kept_lines:
        return {"error": "No lines to keep at that seq"}

    # Validate: the last kept line should end a turn cleanly (AssistantMessage).
    # If after_seq lands mid-turn (on a ToolResults), include through the next
    # AssistantMessage to avoid a dangling tool call.
    try:
        last_kind = json.loads(kept_lines[-1]).get("kind", "")
    except (json.JSONDecodeError, IndexError):
        last_kind = ""

    if last_kind == "ToolResults":
        # Read one more line to close the turn
        with open(src_jsonl, "r") as f:
            for seq, line in enumerate(f):
                if seq == after_seq + 1:
                    kept_lines.append(line)
                    break

    new_id = str(uuid.uuid4())
    # Write truncated JSONL
    (SESSIONS_DIR / f"{new_id}.jsonl").write_text("".join(kept_lines))

    # Write metadata
    new_meta = dict(meta)
    stamp = datetime.now().isoformat() + "Z"
    new_meta["session_id"] = new_id
    new_meta["created_at"] = stamp
    new_meta["updated_at"] = stamp
    original_title = meta.get("title", "Untitled")
    new_meta["title"] = f"(branch @{after_seq}) {original_title}"
    # Record lineage
    new_meta["parent_id"] = session_id
    new_meta["branch_point"] = after_seq
    (SESSIONS_DIR / f"{new_id}.json").write_text(json.dumps(new_meta))

    # Spawn under tmux
    result = tmux.spawn(cwd, resume_id=new_id)
    if not result.get("ok"):
        return {"error": result.get("error", "spawn failed"), "new_id": new_id}
    return {
        "ok": True,
        "new_id": new_id,
        "lines_kept": len(kept_lines),
        "parent_id": session_id,
        "branch_point": after_seq,
        "attach": tmux.attach_command(new_id),
    }


@app.post("/api/sessions/{session_id}/save-as-template")
async def save_as_template(session_id: str, req: Request):
    """Snapshot a session up to a turn and save it as a reusable template.

    Body:
      after_seq  int      last JSONL line to keep (same semantics as branch-at)
      name       str      template display name
      task       str      task string with optional {{var}} slots
      vars       list     [{name, description, required}]
      cwd        str      override cwd (defaults to session's cwd)

    The frozen JSONL is written to TEMPLATE_SNAPSHOTS_DIR/<template_id>.jsonl
    once and never modified.  Every instantiation via /api/intake resumes from
    this snapshot, so all instances start from the identical context baseline.
    """
    import uuid as _uuid_st
    from datetime import datetime as _dt_st

    payload = await req.json()
    after_seq = payload.get("after_seq")
    if after_seq is None or not isinstance(after_seq, int) or after_seq < 0:
        return JSONResponse({"error": "after_seq must be a non-negative integer"}, status_code=400)

    name = (payload.get("name") or "").strip()
    task = (payload.get("task") or "").strip()
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    # task may be empty — caller can fill it later via PUT /api/templates/{id}

    meta = read_metadata(session_id)
    if not meta:
        return JSONResponse({"error": "session not found"}, status_code=404)

    src_jsonl = SESSIONS_DIR / f"{session_id}.jsonl"
    if not src_jsonl.exists():
        return JSONResponse({"error": "no conversation history"}, status_code=404)

    # Read lines up to after_seq (same logic as branch-at)
    kept_lines = []
    with open(src_jsonl, "r") as f:
        for seq, line in enumerate(f):
            if seq > after_seq:
                break
            kept_lines.append(line)

    if not kept_lines:
        return JSONResponse({"error": "no lines to keep at that seq"}, status_code=400)

    # If the cut lands on a ToolResults entry, extend to the next line so the
    # turn is complete and kiro-cli won't see a dangling tool call.
    try:
        last_kind = json.loads(kept_lines[-1]).get("kind", "")
    except (json.JSONDecodeError, IndexError):
        last_kind = ""

    if last_kind == "ToolResults":
        with open(src_jsonl, "r") as f:
            for seq, line in enumerate(f):
                if seq == after_seq + 1:
                    kept_lines.append(line)
                    break

    template_id = str(_uuid_st.uuid4())

    # Write the frozen snapshot
    TEMPLATE_SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    snapshot_path = TEMPLATE_SNAPSHOTS_DIR / f"{template_id}.jsonl"
    snapshot_path.write_text("".join(kept_lines))

    cwd = (payload.get("cwd") or "").strip() or meta.get("cwd", "")

    t = {
        "id": template_id,
        "name": name,
        "cwd": cwd,
        "task": task,
        "agent": payload.get("agent") or "",
        "model": payload.get("model") or "",
        "effort": payload.get("effort") or "",
        "vars": payload.get("vars") or [],
        # Context-seeded fields
        "source_session_id": session_id,
        "source_seq": after_seq,
        "snapshot_id": template_id,   # snapshot file == <template_id>.jsonl
        "lines_snapshotted": len(kept_lines),
        "created_at": _dt_st.utcnow().isoformat() + "Z",
    }

    with _templates_lock:
        templates = _load_templates()
        templates.append(t)
        _save_templates(templates)

    return {"ok": True, "template": t}


@app.post("/api/sessions/{session_id}/resume")
def resume_session(session_id: str, payload: dict | None = None):
    """Start an archived session under tmux, continuing its conversation."""
    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    lock_data = read_lock(session_id)
    if lock_data and is_process_alive(lock_data.get("pid") or 0):
        if tmux.is_managed(session_id):
            # Ours and alive, perhaps waiting on an approval: open it as it is.
            # The UI opens a session answered `already_running`; restarting it
            # would cancel whatever it was waiting for.
            return {"ok": True, "id": session_id, "already_running": True,
                    "attach": tmux.attach_command(session_id)}
        return {"error": "Session is already running — use takeover instead"}
    cwd = meta.get("cwd", "")
    if not cwd:
        return {"error": "No cwd for session"}

    # Send the session name as the first message so kiro inherits context on
    # restart instead of waiting silently for user input.
    title = meta_title(meta)
    kwargs = _spawn_kwargs(payload, session_id)
    if title and not kwargs.get("task"):
        kwargs["task"] = title

    # spawn() refuses a resume whenever a tmux session of that name exists, and
    # it exists for exactly the sessions most in need of resuming: a stalled
    # agent leaves the window and the TUI behind with no lock file. Resume then
    # failed with "already managed" and left the user no way forward from the
    # UI. Clearing the corpse first is what the caller meant by resume.
    if tmux.session_exists(tmux.tmux_name(session_id)):
        outcome = _kill_and_resume(session_id, cwd, kwargs)
        if outcome != "ok":
            return {"error": outcome}
        return {"ok": True, "id": session_id, "replaced": True,
                "attach": tmux.attach_command(session_id)}

    result = tmux.spawn(cwd, resume_id=session_id, **kwargs)
    if not result.get("ok"):
        return {"error": result.get("error", "spawn failed")}
    return {"ok": True, "id": session_id, "attach": tmux.attach_command(session_id)}


def _trim_dangling_tool_use(session_id: str) -> dict:
    """Drop a trailing JSONL turn that asks for a tool and never got a result.

    Bedrock rejects a conversation whose final turn carries a toolUse with no
    matching toolUseResult, so a resume from that file fails on its first turn.
    Most stalls happen between turns and leave a perfectly valid file — session
    43be4af1 ended on a clean AssistantMessage — so this only fires when the
    shape is actually broken, and keeps a .bak when it does.
    """
    path = SESSIONS_DIR / f"{session_id}.jsonl"
    if not path.exists():
        return {"trimmed": False, "reason": "no jsonl"}
    try:
        lines = [ln for ln in path.read_text().splitlines() if ln.strip()]
    except OSError as exc:
        return {"trimmed": False, "reason": str(exc)}
    if not lines:
        return {"trimmed": False, "reason": "empty jsonl"}

    try:
        last = json.loads(lines[-1])
    except json.JSONDecodeError:
        # A half-written line is itself unusable; dropping it is the repair.
        pass
    else:
        used: set[str] = set()
        answered: set[str] = set()

        def walk(node, in_result=False):
            if isinstance(node, dict):
                for key, value in node.items():
                    hit = in_result or key in ("toolUseResults", "toolUseResult", "toolResult")
                    if key == "toolUseId" and isinstance(value, str):
                        (answered if hit else used).add(value)
                    else:
                        walk(value, hit)
            elif isinstance(node, list):
                for item in node:
                    walk(item, in_result)

        walk(last)
        if not (used - answered):
            return {"trimmed": False, "reason": "trailing turn is complete"}

    backup = path.with_suffix(".jsonl.bak")
    try:
        backup.write_text("\n".join(lines) + "\n")
        path.write_text(("\n".join(lines[:-1]) + "\n") if len(lines) > 1 else "")
    except OSError as exc:
        return {"trimmed": False, "reason": str(exc)}
    return {"trimmed": True, "backup": str(backup), "dropped_lines": 1}


def _kill_and_resume(session_id: str, cwd: str, spawn_kwargs: dict | None = None) -> str:
    """Stop a session's process tree and start it again on the same id.

    Extracted from restart_visible_sessions — every wait in here answers a race
    that bit once already: the lock has to be gone before tmux dies, the tmux
    session has to be gone before spawn runs, and the managed.json entry has to
    be gone or spawn refuses with "already managed".

    Returns "ok" or an error string.
    """
    lock_data = read_lock(session_id)
    pid = lock_data.get("pid") if lock_data else None
    if pid and is_process_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            deadline = time.time() + 5
            while is_process_alive(pid) and time.time() < deadline:
                time.sleep(0.1)
        except Exception:
            pass

    lock_file = lock_path(session_id)
    lock_deadline = time.time() + 5
    while lock_file.exists() and time.time() < lock_deadline:
        time.sleep(0.1)
    if lock_file.exists():
        try:
            lock_file.unlink()
        except OSError:
            pass

    tmux_session_name = tmux.tmux_name(session_id)
    if tmux.session_exists(tmux_session_name):
        tmux._tmux("kill-session", "-t", tmux_session_name, check=False)
        dead_deadline = time.time() + 3
        while tmux.session_exists(tmux_session_name) and time.time() < dead_deadline:
            time.sleep(0.05)

    state = tmux.load_state()
    if session_id in state["managed"]:
        state["managed"].pop(session_id, None)
        tmux.save_state(state)

    result = tmux.spawn(cwd, resume_id=session_id, **(spawn_kwargs or {}))
    return "ok" if result.get("ok") else result.get("error", "failed")


# How long to wait for a reanimated session to reach its composer before giving
# up on delivering the carried prompt. A resume replays the JSONL, so a long
# conversation takes a while to be ready.
REANIMATE_READY_TIMEOUT = 90.0

# How often to look at the pane while waiting for that composer.
REANIMATE_POLL_SECONDS = 1.0


def _deliver_carried_prompt(session_id: str, text: str,
                            timeout: float = REANIMATE_READY_TIMEOUT) -> bool:
    """Send *text* once the reanimated session is ready to take it.

    Waiting for idle rather than sending straight away matters: a resume
    replays the whole JSONL first, and text typed into the composer before the
    TUI is ready is dropped on the floor. Returns whether it was delivered.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(REANIMATE_POLL_SECONDS)
        if pane_status(tmux.capture(session_id)) == "idle":
            tmux.send_text(session_id, text)
            print(f"[deck] reanimate: carried prompt delivered to {session_id}")
            return True
    print(f"[deck] reanimate: {session_id} never reached its composer, "
          f"prompt not sent: {text[:120]!r}", file=sys.stderr)
    return False


@app.post("/api/sessions/{session_id}/reanimate")
def reanimate_session(session_id: str, payload: dict | None = None):
    """Recover a session whose agent link dropped, keeping its id and history.

    Respawn, not a nudge. Typing into a dropped link reproduces the banner
    instead of reconnecting — verified by hand on 43be4af1, twice — so there is
    nothing to be gained by sending keystrokes first.

    The prompt the user typed into the dead link exists nowhere but the pane, so
    it is read off the pane before the kill and re-sent once the resumed session
    reaches its composer. `prompt` in the body overrides what was scraped;
    `carry: false` skips the re-send. `force` allows reanimating a session the
    pane does not report as stalled.
    """
    payload = payload or {}
    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    cwd = meta.get("cwd", "")
    if not cwd:
        return {"error": "No cwd for session"}

    pane = tmux.capture(session_id)
    stalled = pane_link_dropped(pane)
    if not stalled and not payload.get("force"):
        lock_data = read_lock(session_id)
        if lock_data and is_process_alive(lock_data.get("pid") or 0):
            return {"error": "Session is running — reanimate is for a dropped link"}
        return {"error": "Session does not show a dropped link — use resume or restart"}

    carry = ""
    if payload.get("carry", True):
        carry = str(payload.get("prompt") or pane_unsent_prompt(pane))

    repair = _trim_dangling_tool_use(session_id)
    outcome = _kill_and_resume(session_id, cwd, _spawn_kwargs(payload, session_id))
    if outcome != "ok":
        return {"error": outcome, "repair": repair}

    if carry:
        threading.Thread(target=_deliver_carried_prompt,
                         args=(session_id, carry), daemon=True).start()

    return {
        "ok": True,
        "id": session_id,
        "was_stalled": stalled,
        "carried_prompt": carry,
        "repair": repair,
        "attach": tmux.attach_command(session_id),
    }


@app.post("/api/sessions/{session_id}/duplicate")
def duplicate_session(session_id: str):
    """Start a new session in the same cwd with the same opening task.

    The opening task is the text of the first user-prompt turn in the session's
    JSONL. If no JSONL exists (e.g. an empty session), falls back to the session
    title. The new session is independent — the original is untouched.
    """
    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    cwd = meta.get("cwd", "")
    if not cwd:
        return {"error": "No cwd for session"}

    # Extract the first user-prompt turn as the task
    task = ""
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    if jsonl_path.exists():
        try:
            with jsonl_path.open("rb") as f:
                for raw_line in f:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("kind") == "Prompt":
                        for block in entry.get("data", {}).get("content", []):
                            if isinstance(block, dict) and block.get("kind") == "text":
                                task = (block.get("data") or "").strip()
                                break
                        if task:
                            break
        except OSError:
            pass

    # Fall back to title if no prompt text found
    if not task:
        task = clean_title(meta_title(meta) or "", session_id) or "Continue"

    result = tmux.spawn(cwd, task=task, wait=False, **_spawn_kwargs({}, session_id))
    if not result.get("ok"):
        return {"error": result.get("error", "spawn failed")}

    nonce = result.get("nonce", "")
    new_id = result.get("session_id", "")
    if nonce:
        threading.Thread(
            target=tmux.resolve_pending, args=(nonce,), daemon=True
        ).start()

    # Re-index the new session after it starts (background, non-blocking)
    def _reindex_new(sid: str, nonce_: str):
        deadline = time.time() + 30
        while time.time() < deadline:
            state = tmux.load_state()
            if nonce_ and nonce_ not in state.get("pending", {}):
                new_ids = set(state.get("managed", {})) - {session_id}
                if new_ids:
                    sid = next(iter(new_ids))
                break
            time.sleep(0.5)
        if sid:
            search_mod.index_session(sid, SESSIONS_DIR,
                                     title=task[:80], cwd=cwd)
    threading.Thread(
        target=_reindex_new, args=(new_id, nonce), daemon=True
    ).start()

    return {"ok": True, "id": new_id or nonce, "task": task[:80]}


@app.post("/api/sessions/{session_id}/takeover")
def takeover_session(session_id: str, payload: dict | None = None):
    """Adopt a foreign session: kill its process, then re-spawn it under tmux.

    Killing first is what keeps two processes off one session id. The lock file
    disappearing is the signal that the old process is really gone, so the
    re-spawn waits for it rather than assuming.
    """
    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    cwd = meta.get("cwd", "")
    if not cwd:
        return {"error": "No cwd for session"}
    if tmux.is_managed(session_id):
        return {"error": "Session is already managed"}

    handoverable, reason = ownership.is_handoverable(session_id)
    if not handoverable:
        return {"error": reason}

    lock_data = read_lock(session_id)
    pid = lock_data.get("pid") if lock_data else None
    killed = False
    if pid and is_process_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            killed = True
        except (ProcessLookupError, PermissionError) as e:
            return {"error": f"Could not signal pid {pid}: {e}"}
        deadline = time.time() + 5
        while is_process_alive(pid) and time.time() < deadline:
            time.sleep(0.1)
        if is_process_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    # The old process removes its lock on exit; a leftover lock would make the
    # resumed session look foreign again.
    deadline = time.time() + 5
    lock_path = SESSIONS_DIR / f"{session_id}.lock"
    while lock_path.exists() and time.time() < deadline:
        time.sleep(0.1)
    if lock_path.exists():
        try:
            lock_path.unlink()
        except OSError:
            return {"error": "Old process still holds the session lock"}

    # Send the session name as the first message so kiro inherits context on
    # takeover instead of waiting silently for user input.
    title = meta_title(meta)
    kwargs = _spawn_kwargs(payload, session_id)
    if title and not kwargs.get("task"):
        kwargs["task"] = title

    result = tmux.spawn(cwd, resume_id=session_id, **kwargs)
    if not result.get("ok"):
        return {"error": result.get("error", "spawn failed"), "killed_pid": pid}
    return {
        "ok": True, "id": session_id, "killed_pid": pid if killed else None,
        "attach": tmux.attach_command(session_id),
    }


@app.post("/api/sessions/{session_id}/release")
def release_session(session_id: str):
    """Set released=True on the ownership sidecar, restoring handoverability.

    This is the only sanctioned path from machine-owned back to human-owned.
    A session with no sidecar is already human-owned, so this is a no-op.
    """
    ownership.release_sidecar(session_id)
    return {"ok": True, "session_id": session_id, **_ownership_fields(session_id)}


@app.get("/api/sessions/{session_id}/ownership")
def get_session_ownership(session_id: str):
    """Return the ownership record for a session."""
    return ownership.get_ownership(session_id)


@app.put("/api/sessions/{session_id}/ownership")
def set_session_ownership(session_id: str, payload: dict):
    """Write or update the ownership sidecar for a session.

    Only Quarterdeck-internal callers (dispatch, SuperChat) should use this.
    The sidecar must be written before the session's first prompt.
    """
    allowed = {"owner", "role", "group_id", "handoverable", "visible", "released"}
    data = {k: v for k, v in payload.items() if k in allowed}
    if not data:
        return {"error": "No recognised ownership fields provided"}
    ownership.write_sidecar(session_id, data)
    return {"ok": True, "session_id": session_id, **_ownership_fields(session_id)}


@app.get("/api/sessions/{session_id}/delivery")
def get_delivery(session_id: str):
    """Return steering delivery records for a session.

    Includes static inference (which steering files should have been delivered
    based on agent config) and any probe echo observations recorded manually.
    """
    return delivery.get_session_delivery(session_id)


@app.post("/api/sessions/{session_id}/delivery/probe")
def record_probe(session_id: str, payload: dict):
    """Record the result of a manual probe echo test.

    Body: {mode, token, delivered, agent?, scope?}
    delivered=true means the model echoed the token back.
    """
    mode = payload.get("mode", "")
    token = payload.get("token", "")
    delivered = bool(payload.get("delivered", False))
    if not mode or not token:
        return {"error": "mode and token are required"}
    agent = payload.get("agent", "")
    scope = payload.get("scope", "workspace")
    rec = delivery.record_probe_observation(session_id, mode, token, delivered, agent, scope)
    return {"ok": True, **rec}


@app.post("/api/sessions/{session_id}/corrections")
def add_correction(session_id: str, payload: dict):
    """Record a correction on one keypress.

    Pulls last_message_seq and rules_in_context automatically from session state.
    Optional body fields: group_id, owner, note.
    """
    # Get latest message seq from the messages API
    last_seq = None
    assistant_message = ""
    try:
        result = get_messages(session_id, after=-1, limit=1)
        msgs = result.get("messages", []) if isinstance(result, dict) else []
        if msgs:
            last_msg = msgs[-1]
            last_seq = last_msg.get("seq")
            # Capture the text if it's an assistant message
            if last_msg.get("role") == "assistant":
                assistant_message = (last_msg.get("text") or "")[:2000]
            else:
                # Last message was a tool/user — look back for the most recent assistant text.
                # after= is exclusive, so after=last_seq-50 returns up to 50 msgs ending at last_seq.
                # Use -1 when last_seq is small so we don't skip the first message.
                try:
                    lookback_after = last_seq - 50 if last_seq is not None and last_seq >= 50 else -1
                    lookback = get_messages(session_id, after=lookback_after, limit=50)
                    for m in reversed(lookback.get("messages", [])):
                        if m.get("role") == "assistant" and m.get("text"):
                            assistant_message = m["text"][:2000]
                            break
                except Exception:
                    pass
    except Exception:
        pass

    # Get rules in context from delivery records
    delivery_data = delivery.get_session_delivery(session_id)
    rules = delivery_data.get("expected_files", [])

    # Get steering tree git hash
    steering_commit = None
    try:
        import subprocess
        r = subprocess.run(
            ["git", "-C", str(Path.home() / ".kiro" / "steering"), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3
        )
        if r.returncode == 0:
            steering_commit = r.stdout.strip()
    except Exception:
        pass

    # Ownership info
    owner_rec = ownership.get_ownership(session_id)
    group_id = payload.get("group_id") or (owner_rec.get("group_id") if owner_rec else None)
    owner = payload.get("owner") or (owner_rec.get("owner") if owner_rec else None)

    rec = corrections.record_correction(
        session_id=session_id,
        group_id=group_id,
        owner=owner,
        last_message_seq=last_seq,
        steering_commit=steering_commit,
        rules_in_context=rules,
        assistant_message=assistant_message,
    )
    return {"ok": True, **rec}


@app.get("/api/corrections")
def get_all_corrections_endpoint(limit: int = 200):
    """Return all corrections across sessions for the dashboard."""
    return {"corrections": corrections.get_all_corrections(limit=limit)}


@app.post("/api/sessions/{session_id}/unverified-claim")
def add_unverified_claim(session_id: str, payload: dict):
    """Record a machine-detected unverified claim from the stop hook.

    Body fields (all optional):
      claim_text:       the sentence that triggered keyword detection
      observed_tools:   list of tool names run after the last user message ([] = none)
      last_message_seq: message sequence at detection time
    """
    # Resolve delivery rules for context
    delivery_data = delivery.get_session_delivery(session_id)
    rules = delivery_data.get("expected_files", [])

    # Ownership info
    owner_rec = ownership.get_ownership(session_id)
    group_id = payload.get("group_id") or (owner_rec.get("group_id") if owner_rec else None)

    rec = corrections.record_unverified_claim(
        session_id=session_id,
        claim_text=payload.get("claim_text", ""),
        observed_tools=payload.get("observed_tools", []),
        last_message_seq=payload.get("last_message_seq"),
        group_id=group_id,
        rules_in_context=rules,
    )
    return {"ok": True, **rec}


@app.patch("/api/corrections/{correction_id}")
def update_correction(correction_id: str, payload: dict):
    """Confirm or withdraw a correction.

    Body: {status: "confirmed" | "withdrawn" | "open", note?: "..."}
    """
    status = payload.get("status", "")
    note = payload.get("note", "")
    if status not in ("open", "confirmed", "withdrawn"):
        return {"error": "status must be confirmed, withdrawn, or open"}
    updated = corrections.update_correction(correction_id, status, note)
    if updated is None:
        return {"error": "correction not found"}
    return {"ok": True, **updated}


@app.get("/api/sessions/{session_id}/corrections")
def get_corrections(session_id: str):
    """Return all corrections for a session."""
    return {"corrections": corrections.get_session_corrections(session_id)}


@app.get("/api/corrections/summary")
def corrections_summary():
    """Per-session confirmed correction counts."""
    return corrections.get_correction_summary()


# ---------------------------------------------------------------------------
# Task 7: Duration endpoints
# ---------------------------------------------------------------------------

@app.get("/api/stats/duration")
def get_duration_stats(type_tag: str = "", project: str = ""):
    """Calibrated p50/p90 duration estimate for a type+project combination."""
    return duration.estimate(project, type_tag)


@app.get("/api/sessions/{session_id}/duration")
def get_session_duration(session_id: str):
    """Return the task record for a session, or null if not yet recorded."""
    rec = duration.get_record(session_id)
    if rec is None:
        return {"ok": True, "record": None}
    return {"ok": True, "record": rec}


@app.post("/api/sessions/{session_id}/duration/type-tag")
def set_session_type_tag(session_id: str, payload: dict):
    """Let the user correct the auto-classified type tag."""
    tag = (payload.get("tag") or "").strip()
    if tag not in duration.VALID_TAGS:
        return {"error": f"invalid tag; must be one of {sorted(duration.VALID_TAGS)}"}
    ok = duration.update_type_tag(session_id, tag)
    if not ok:
        return {"error": "no duration record for this session yet"}
    return {"ok": True, "tag": tag}


def _can_read_files(session_id: str) -> bool:
    """True when the session can read a paste file without a tool-approval prompt.

    False when preToolUse gating is active (GATES_DIR/<id> exists).
    A managed session with DEFAULT_TRUST_TOOLS="fs_read" will read silently;
    a gated or ACP-only session needs the content inlined instead.
    """
    gate_file = GATES_DIR / session_id
    return not gate_file.exists()


@app.post("/api/sessions/{session_id}/input")
def send_input(session_id: str, payload: dict):
    """Type text into a managed session and submit it.

    Optional attachments: [{session_id, name}] — paste files to prepend as
    reference lines (if the session can read files) or inline content (gated).
    For V3 sessions with an ACP observer, routes via ACP session/prompt.
    Falls back to tmux on any error.
    """
    text = payload.get("text", payload.get("task", "")) or ""
    attachments = payload.get("attachments") or []

    # Build the full prompt: attachment references + typed text
    parts = []
    for att in attachments:
        att_sid = att.get("session_id") or "_unassigned"
        att_name = att.get("name", "")
        if not att_name:
            continue
        try:
            if _can_read_files(session_id):
                # send a one-line file reference the agent reads via fs_read
                att_meta_lines = att.get("lines", 0)
                att_meta_size = att.get("size_display", "")
                ref = paste_store.reference_line(att_sid, att_name, att_meta_lines, att_meta_size)
                parts.append(ref)
            else:
                # gated session: inline the content with newlines preserved
                content = paste_store.read(att_sid, att_name)
                parts.append(content)
        except (FileNotFoundError, ValueError):
            pass  # stale attachment — skip silently

    if text.strip():
        parts.append(text)

    if not parts:
        return {"error": "No text provided"}

    # For inline/gated delivery, use newlines-preserved path via tmux load-buffer
    # (tmux_manager already handles >1024 chars with bracketed-paste).
    # For reference-line delivery (short single line), flatten normally.
    has_inline = any(
        not _can_read_files(session_id) and (att.get("name")) for att in attachments
    )
    if has_inline:
        full_text = "\n\n".join(parts)
    else:
        full_text = " ".join(p.strip() for p in parts if p.strip())
        full_text = " ".join(full_text.split())  # collapse internal whitespace

    flat = full_text

    # ACP-observed sessions (V3 foreign) bypass the tmux is_managed gate —
    # they communicate directly via the ACP session/prompt channel.
    if acp_observer.is_attached(session_id):
        try:
            if flat.startswith("/"):
                if acp_observer.execute_command(session_id, flat):
                    return {"ok": True, "sent": flat[:200], "via": "acp-cmd"}
            else:
                acp_observer.send_prompt(session_id, flat)
                return {"ok": True, "sent": flat[:200], "via": "acp"}
        except Exception:
            pass  # fall through to tmux

    if not tmux.is_managed(session_id):
        return {"error": "Session is not managed — take it over first"}

    result = tmux.send_text(session_id, flat)
    if not result.get("ok"):
        return {"error": result.get("error", "send failed")}
    return {"ok": True, "sent": flat[:200]}


@app.post("/api/sessions/{session_id}/send")
def send_to_session(session_id: str, payload: dict):
    """Deprecated alias for /input, kept for the existing frontend."""
    return send_input(session_id, payload)


RESPOND_KEYS = {"Enter", "Escape", "C-c", "C-x", "Up", "Down", "Tab", "y", "n", "t", "DC"}

# The permission menu opens with the first entry selected, so each answer is
# "move down N times, then select".
PROMPT_CHOICES = {
    "allow": ["Enter"],                    # Yes, single permission
    "trust": ["Down", "Enter"],            # Trust, always allow in this session
    "deny": ["Down", "Down", "Enter"],     # No
    "dismiss": ["Escape"],
}


@app.post("/api/sessions/{session_id}/respond")
def respond_to_prompt(session_id: str, payload: dict):
    """Answer a pending permission prompt.

    Accepts a named choice (allow / trust / deny / dismiss) which expands to the
    menu navigation kiro-cli expects, or raw `keys` for anything else.
    """
    # ACP-observed V3 sessions bypass the tmux gate — approval keys sent via tmux
    # if the session also has a pane, otherwise returns an error noting ACP-only.
    is_acp = acp_observer.is_attached(session_id)
    if not is_acp and not tmux.is_managed(session_id):
        return {"error": "Session is not managed — take it over first"}

    choice = str(payload.get("choice", "")).strip()
    keys = payload.get("keys")
    if choice in PROMPT_CHOICES:
        keys = PROMPT_CHOICES[choice]
    elif choice:
        keys = [choice]
    if not isinstance(keys, list) or not keys:
        return {"error": f"choice must be one of {sorted(PROMPT_CHOICES)}, or pass keys[]"}
    bad = [k for k in keys if k not in RESPOND_KEYS]
    if bad:
        return {"error": f"unsupported keys: {bad}"}

    for key in keys:
        if not tmux.is_managed(session_id):
            # ACP-only session: no tmux pane to send keys to
            return {"error": "No tmux pane for this session — approval keys require a managed pane"}
        result = tmux.send_key(session_id, key)
        if not result.get("ok"):
            return {"error": result.get("error", "send failed")}
        time.sleep(0.12)  # let the TUI redraw between navigation keys
    return {"ok": True, "keys": keys}


# --- housekeeping: strays we did not spawn, corpses we did ---

@app.get("/api/tmux/strays")
def list_strays():
    """Stray kiro-* tmux sessions reconcile() held back instead of adopting.

    Non-empty means sessions Quarterdeck did not spawn are sitting on the tmux
    server — typically a tmux-continuum restore replaying a saved snapshot.
    They are deliberately left out of the session list until claimed, so the
    UI does not present them as the user's work and the summary worker does not
    queue one summary per resurrected agent.
    """
    strays = tmux.unclaimed_sessions()
    return {"strays": strays, "count": len(strays),
            "adopt_limit": tmux.ADOPT_LIMIT}


@app.post("/api/tmux/strays/claim")
def claim_strays(payload: dict | None = None):
    """Adopt strays into managed state. Omit `names` to claim all of them."""
    return tmux.claim_unclaimed((payload or {}).get("names"))


@app.post("/api/tmux/strays/kill")
def kill_strays(payload: dict | None = None):
    """Kill strays. Dry run unless `dry_run: false` is passed explicitly.

    These panes hold live kiro-cli processes. Unwanted is not the same as
    empty — a resurrected pane can be parked in a half-finished login — so the
    default answer is a list of what would go, not a kill.
    """
    body = payload or {}
    return tmux.kill_unclaimed(body.get("names"),
                               dry_run=bool(body.get("dry_run", True)))


@app.post("/api/tmux/reap-idle")
def reap_idle_sessions_now(payload: dict | None = None):
    """Quit managed sessions alive but idle longer than `hours` (default 6).

    Dry run unless `dry_run: false`. This ends running agents — the answer to
    "kill what nobody is using" — so it never runs on a timer, and sessions
    with a gate, a pending approval, or a queued stack item are left alone
    whatever their idle time says.
    """
    body = payload or {}
    try:
        hours = float(body.get("hours", 6))
    except (TypeError, ValueError):
        return {"error": "hours must be a number"}
    return tmux.reap_idle_sessions(idle=max(0.0, hours) * 3600,
                                   dry_run=bool(body.get("dry_run", True)))


@app.post("/api/tmux/reap")
def reap_dead_panes_now(payload: dict | None = None):
    """Kill tmux sessions whose process exited and stayed dead past the TTL.

    Runs hourly on its own; this is the on-demand version. `hours` overrides
    the configured TTL for this call, `dry_run: false` actually kills. Only
    panes tmux reports as dead are eligible, so a running agent is never a
    candidate whatever is passed.
    """
    body = payload or {}
    hours = body.get("hours")
    try:
        ttl = max(0.0, float(hours)) * 3600 if hours is not None else _reap_ttl()
    except (TypeError, ValueError):
        return {"error": "hours must be a number"}
    return tmux.reap_dead_panes(ttl=ttl, dry_run=bool(body.get("dry_run", True)))


@app.get("/api/sessions/{session_id}/pane")
def get_pane(session_id: str, lines: int = CAPTURE_LINES):
    """Raw tmux pane tail — what the TUI is actually showing, plus scrollback."""
    if not tmux.is_managed(session_id):
        return {"managed": False, "pane": "", "awaiting_prompt": False}
    # The count comes from a browser, and tmux will happily be asked for a
    # million lines. Bound it: past the scrollback limit there is nothing more
    # to return anyway, only a larger response to build.
    lines = max(1, min(int(lines), MAX_CAPTURE_LINES))
    pane = tmux.capture(session_id, lines)
    size = tmux.pane_geometry(session_id)
    body = {"managed": True, "pane": pane,
            "cols": size[0] if size else 0, "rows": size[1] if size else 0,
            "awaiting_prompt": pane_awaiting_approval(pane)}
    # tmux timed out: `pane` is the last good capture, not the screen now.
    if tmux.capture_is_stale(session_id):
        body["stale"] = True
    return body


@app.get("/api/sessions/{session_id}/live")
def get_live_text(session_id: str, lines: int = CAPTURE_LINES):
    """In-progress assistant narration for a managed V1 session, from the pane.

    ACP (V3) sessions already stream word-by-word over `/stream`; this is the
    equivalent for tmux sessions, which have no incremental JSONL to read. The
    transcript's live bubble polls this so the text appears as it is generated
    rather than only when the finished `AssistantMessage` lands.
    """
    # ACP sessions have a real streaming channel — don't double up.
    if acp_observer.is_attached(session_id):
        return {"managed": True, "text": "", "acp": True}
    if not tmux.is_managed(session_id):
        return {"managed": False, "text": ""}
    lines = max(1, min(int(lines), MAX_CAPTURE_LINES))
    pane = tmux.capture(session_id, lines)
    return {"managed": True, "text": pane_live_text(pane)}


@app.post("/api/sessions/{session_id}/resize")
def resize_session(session_id: str, payload: dict):
    """Match the session's tmux geometry to the viewer's pane.

    A detached session keeps the size it was created with, so the TUI would
    otherwise render a small fixed frame no matter how big the window is.
    """
    try:
        cols = int(payload.get("cols", 0))
        rows = int(payload.get("rows", 0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "cols and rows must be numbers"}
    if cols <= 0 or rows <= 0:
        return {"ok": False, "error": "cols and rows must be positive"}
    return tmux.resize(session_id, cols, rows)


@app.post("/api/pending/{nonce}/cancel")
def cancel_pending_spawn(nonce: str):
    """Abandon a spawn that never reported a session id.

    Kills its tmux session if one is still there. Separate from
    `/api/sessions/{id}/kill` because a pending spawn has no session id yet,
    which is exactly why it was previously impossible to clear from the UI.
    """
    return tmux.cancel_pending(nonce)


@app.get("/api/managed")
def get_managed():
    """tmux/session reconciliation state, for debugging."""
    return {
        "tmux_available": tmux.tmux_available(),
        "sessions": tmux.managed_sessions(),
        "pending": tmux.load_state()["pending"],
    }


def remembered_agent(session_id: str) -> str:
    """The agent a session was started under, if Quarterdeck spawned it.

    kiro-cli does not record the agent in session metadata, so this is the only
    source. Resuming or handing off without it would silently run the session
    under a different agent than it began with.
    """
    record = tmux.managed_sessions().get(session_id) or {}
    agent = record.get("agent", "")
    return agent if isinstance(agent, str) else ""


def _spawn_kwargs(payload: dict | None, session_id: str = "", cwd: str = "") -> dict:
    """Map an optional request body onto tmux.spawn's optional arguments.

    `session_id` lets a resume or takeover inherit the agent the session was
    first spawned with, unless the caller names a different one.

    `cwd` is given for a new session only. Its folder rule (see
    folder_model_rule) fills a model or effort the caller left out, before the
    global dispatch defaults. A chosen agent whose config names a model keeps
    it: the folder rule is a default, the agent a deliberate pick.
    """
    payload = payload or {}
    kwargs = {}
    if session_id and not payload.get("agent"):
        inherited = remembered_agent(session_id)
        if inherited:
            kwargs["agent"] = inherited
    if payload.get("trust_all"):
        kwargs["trust_all"] = True
    elif "trust_tools" in payload:
        kwargs["trust_tools"] = payload["trust_tools"] or None
    # Stored defaults fill in what the caller left out. Read once, and only when
    # something is actually missing, so the common fully-specified dispatch does
    # not pay for a file read.
    stored = _load_settings() if not (payload.get("model") and payload.get("effort")) else {}
    rule = folder_model_rule(cwd, stored)["rule"] if cwd and stored else None
    if rule and rule.get("model") and payload.get("agent") \
            and _agent_model(str(payload["agent"]), cwd):
        rule = {**rule, "model": ""}
    rule = rule or {}
    model = payload.get("model") or rule.get("model") or stored.get("dispatch-model") or ""
    effort = payload.get("effort") or rule.get("effort") or stored.get("dispatch-effort") or ""
    engine = payload.get("engine") or stored.get("dispatch-engine") or ""
    if model:
        kwargs["model"] = model
    if effort:
        kwargs["effort"] = effort
    if engine and engine in ("v1", "v2", "v3"):
        kwargs["engine"] = engine
    if payload.get("agent"):
        kwargs["agent"] = str(payload["agent"])
    # Only wait for the hook's answer if the agent actually carries it. Without
    # this the grace period would be spent on every spawn, waiting for something
    # that is never going to arrive.
    kwargs["expect_hook"] = agent_has_spawn_hook(
        kwargs.get("agent", ""), payload.get("cwd", ""))
    # Shell prelude for a new session. This is arbitrary command execution by
    # design — the same trust boundary as the agent itself, which can already run
    # commands — so it stays behind the API token like everything else.
    if payload.get("pre_command"):
        kwargs["pre_command"] = str(payload["pre_command"])
    return kwargs


# --- Model per folder ---
# Settings key "folder-models": {"/abs/folder": {"model": "...", "effort": "..."}}.
# A rule covers its folder and every folder below it; the deepest one wins, so a
# project can differ from the workspace that holds it. Like OpenCode's
# opencode.json found walking up from the project, kept in Quarterdeck because
# kiro-cli has no per-folder model setting.
FOLDER_MODELS_KEY = "folder-models"


def _norm_folder(cwd: str) -> str:
    p = os.path.expanduser((cwd or "").strip())
    return p.rstrip("/") or "/" if p else ""


def folder_model_rule(cwd: str, settings: dict | None = None) -> dict:
    """The rule that applies to *cwd*: {"folder", "rule"}; both empty if none."""
    settings = _load_settings() if settings is None else settings
    rules = settings.get(FOLDER_MODELS_KEY) or {}
    target = _norm_folder(cwd)
    best = ""
    if target and isinstance(rules, dict):
        for folder in rules:
            f = _norm_folder(folder)
            if f and (target == f or target.startswith(f.rstrip("/") + "/")) and len(f) > len(best):
                best = folder
    rule = rules.get(best) if best else None
    return {"folder": best, "rule": rule if isinstance(rule, dict) else None}


def _agent_model(agent: str, cwd: str) -> str:
    """The model an agent's own config names, or ""."""
    for a in list_agents(cwd):
        if a["name"] == agent and a.get("path"):
            config = _read_agent_config(Path(a["path"])) or {}
            m = config.get("model")
            return m if isinstance(m, str) and m else ""
    return ""


@app.get("/api/folder-models")
def get_folder_models(cwd: str = ""):
    """All folder rules, and the one that applies to *cwd* when given."""
    settings = _load_settings()
    rules = settings.get(FOLDER_MODELS_KEY) or {}
    out = {"rules": [{"folder": f, **r} for f, r in sorted(rules.items()) if isinstance(r, dict)]}
    if cwd:
        out["match"] = folder_model_rule(cwd, settings)
    return out


@app.post("/api/folder-models")
def put_folder_model(payload: dict):
    """Set the rule for one folder. Empty model and effort remove it."""
    folder = _norm_folder(str(payload.get("folder") or ""))
    if not folder or not os.path.isabs(folder):
        return JSONResponse({"error": "folder must be an absolute path"}, status_code=400)
    model = str(payload.get("model") or "")
    effort = str(payload.get("effort") or "")
    if model and model not in available_models():
        return JSONResponse({"error": f"Unknown model: {model}"}, status_code=400)
    if effort and effort not in tmux.EFFORTS:
        return JSONResponse({"error": f"Unknown effort: {effort}"}, status_code=400)
    settings = _load_settings()
    rules = dict(settings.get(FOLDER_MODELS_KEY) or {})
    if model or effort:
        rules[folder] = {k: v for k, v in (("model", model), ("effort", effort)) if v}
    else:
        rules.pop(folder, None)
    settings[FOLDER_MODELS_KEY] = rules
    _save_settings(settings)
    return {"ok": True, "rules": [{"folder": f, **r} for f, r in sorted(rules.items())]}


def _as_string(value: str) -> str:
    """Escape a Python string for embedding in an AppleScript literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _launch_in_terminal(terminal: str, command: str, cwd: str) -> dict:
    """Open `command` in a new window/tab of the chosen terminal app."""
    if terminal in ("terminal", "iterm"):
        literal = _as_string(command)
        if terminal == "terminal":
            script = (
                'tell application "Terminal"\n'
                "  activate\n"
                f'  do script "{literal}"\n'
                "end tell"
            )
        else:
            script = (
                'tell application "iTerm"\n'
                "  activate\n"
                "  set w to (create window with default profile)\n"
                f'  tell current session of w to write text "{literal}"\n'
                "end tell"
            )
        result = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=20
        )
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr.strip() or "osascript failed"}
        return {"ok": True, "ran_command": True}

    if terminal == "ghostty":
        # On macOS the Ghostty binary cannot launch the GUI directly; `open -na`
        # with --args is the documented route.
        result = subprocess.run(
            ["open", "-na", "Ghostty.app", "--args", "-e", command],
            capture_output=True, text=True, timeout=20,
        )
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr.strip() or "open failed"}
        return {"ok": True, "ran_command": True}

    if terminal == "warp":
        subprocess.run(
            ["open", f"warp://action/new_tab?path={quote(cwd)}"],
            capture_output=True, timeout=20,
        )
        try:
            subprocess.run(["pbcopy"], input=command, text=True, timeout=5)
            copied = True
        except (OSError, subprocess.TimeoutExpired):
            copied = False
        return {"ok": True, "ran_command": False, "clipboard": copied}

    return {"ok": False, "error": f"Unknown terminal: {terminal}"}


@app.post("/api/sessions/{session_id}/handoff")
def handoff_session(session_id: str, payload: dict | None = None):
    """Hand a managed session back to a real terminal.

    Quits our tmux session cleanly first, then opens the terminal running
    `cd <cwd> && kiro-cli chat --resume-id <id>`. The quit has to come first:
    two kiro-cli processes on one session id would fight over its files.

    Afterwards the session is no longer ours, so it shows up as foreign.
    """
    payload = payload or {}
    terminal = payload.get("terminal", "terminal")
    if terminal not in TERMINALS:
        return {"error": f"terminal must be one of {sorted(TERMINALS)}"}

    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    cwd = meta.get("cwd", "")
    if not cwd or not Path(cwd).is_dir():
        return {"error": f"Session directory not available: {cwd or '(none)'}"}

    # Read the agent while we still own the session — killing it drops the
    # record that remembers which agent it was started under.
    agent = remembered_agent(session_id)

    quit_mode = "not-managed"
    if tmux.is_managed(session_id):
        result = tmux.kill(session_id, graceful=True)
        if not result.get("ok"):
            return {"error": result.get("error", "Could not release the tmux session")}
        quit_mode = result.get("mode", "kill")

    # Wait for the lock to clear so the resumed process starts unobstructed.
    lock_path = SESSIONS_DIR / f"{session_id}.lock"
    deadline = time.time() + 5
    while lock_path.exists() and time.time() < deadline:
        time.sleep(0.1)

    # Carry the agent across, quoted — it lands in a shell command line.
    agent_flag = f" --agent {shlex.quote(agent)}" if agent else ""
    command = (f"cd {shlex.quote(cwd)} && kiro-cli chat"
               f"{agent_flag} --resume-id {shlex.quote(session_id)}")
    launched = _launch_in_terminal(terminal, command, cwd)
    if not launched.get("ok"):
        return {"error": launched.get("error", "Could not open the terminal"),
                "quit_mode": quit_mode, "command": command}
    return {
        "ok": True, "terminal": terminal, "quit_mode": quit_mode,
        "ran_command": launched.get("ran_command", False),
        "clipboard": launched.get("clipboard", False),
        "command": command,
    }


def finder_folder() -> str:
    """POSIX path of the frontmost Finder window, or "" if there isn't one.

    Convenience only — used to default a new session's directory. Unlike the
    Warp control path this replaced, nothing depends on it: every failure mode
    (Finder not running, no window open, automation permission denied,
    osascript missing) falls through to "" and the caller uses $HOME.
    """
    script = '''
    tell application "System Events"
        if not (exists process "Finder") then return ""
    end tell
    tell application "Finder"
        if (count of Finder windows) is 0 then return ""
        return POSIX path of (target of front Finder window as alias)
    end tell
    '''
    try:
        result = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    path = result.stdout.strip().rstrip("/")
    return path if path and Path(path).is_dir() else ""


@app.get("/api/cwd-suggestion")
def cwd_suggestion():
    """Directory a new session would use if the user picks none.

    Controlled by the 'dispatch-cwd-mode' setting:
      'auto'   (default) — frontmost Finder window
      'last'   — cwd of the most recently active or modified session
      'fixed'  — the path stored in 'dispatch-cwd-fixed'
    """
    settings = _load_settings()
    mode = settings.get("dispatch-cwd-mode", "auto")

    if mode == "fixed":
        fixed = settings.get("dispatch-cwd-fixed", "")
        if fixed and Path(fixed).is_dir():
            return {"path": fixed, "source": "fixed"}
        # Fixed path missing or gone — fall through to auto
        mode = "auto"

    if mode == "last":
        # Most recently modified session .json that has a real cwd
        json_files = sorted(
            SESSIONS_DIR.glob("*.json"),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
        for jf in json_files[:20]:
            try:
                meta = json.loads(jf.read_text())
                raw_cwd = meta.get("cwd", "")
                if raw_cwd and Path(raw_cwd).is_dir() and raw_cwd != str(Path.home()):
                    return {"path": raw_cwd, "source": "last"}
            except Exception:
                continue
        # No usable last session — fall through to auto
        mode = "auto"

    # auto (default)
    path = finder_folder()
    return {
        "path": path or str(Path.home()),
        "source": "finder" if path else "home",
    }


def default_agent_name(cwd: str = "") -> str:
    """The agent kiro-cli would use if `--agent` were not passed.

    kiro-cli checks the workspace for a local kiro_default before falling back
    to the global settings default — mirror that resolution here so the
    Launcher's dropdown shows the right label.
    """
    if cwd:
        local_default = Path(cwd).expanduser() / WORKSPACE_AGENTS_SUBDIR / "kiro_default.json"
        if local_default.exists():
            return "kiro_default"
    try:
        settings = json.loads(KIRO_CLI_SETTINGS.read_text())
    except (json.JSONDecodeError, OSError):
        return ""
    value = settings.get(DEFAULT_AGENT_KEY, "")
    return value if isinstance(value, str) else ""


def _read_agent_config(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) else None


def list_agents(cwd: str = "") -> list[dict]:
    """Agents that `--agent` will accept, discovered from disk.

    Global agents live in ~/.kiro/agents; a directory can also carry its own in
    .kiro/agents, and a workspace agent of the same name wins — so the same
    shadowing kiro-cli applies is applied here. Built-ins have no file at all.

    `hooks_possible` says whether the agent could carry Quarterdeck's hooks. A built-in
    cannot, because there is nothing on disk to add them to; see
    docs/ROADMAP.md section 4.
    """
    found: dict[str, dict] = {}
    for name in BUILTIN_AGENTS:
        found[name] = {
            "name": name, "description": "", "source": "builtin",
            "path": "", "hooks_possible": False, "has_hooks": False,
        }

    directories = [(AGENTS_DIR, "global")]
    if cwd:
        workspace_dir = Path(cwd).expanduser() / WORKSPACE_AGENTS_SUBDIR
        # Workspace second: it shadows a global agent of the same name.
        directories.append((workspace_dir, "workspace"))

    for directory, source in directories:
        if not directory.is_dir():
            continue
        for config_path in sorted(directory.glob("*.json")):
            config = _read_agent_config(config_path)
            if config is None:
                continue
            name = config.get("name") or config_path.stem
            if not isinstance(name, str) or not name:
                continue
            hooks = config.get("hooks")
            found[name] = {
                "name": name,
                "description": (config.get("description") or "")[:200],
                "source": source,
                "path": str(config_path),
                "hooks_possible": True,
                "has_hooks": bool(isinstance(hooks, dict) and hooks),
                "deck_hook": _has_deck_hook(config),
                # Per hook, not only "all three present". A config written before
                # a hook was added carries some and not others, and "installed:
                # no" with no way to see which part is missing is the kind of
                # answer that sends people to read JSON by hand.
                "deck_hooks": _deck_hooks_present(config),
                # Present but running an older command. Reported separately
                # because the fix is different: missing needs an install,
                # stale needs a re-install, and "installed" for both is a lie.
                "deck_hooks_stale": _deck_hooks_stale(config),
            }

    agents = sorted(found.values(), key=lambda a: (a["source"] == "builtin", a["name"].lower()))
    default = default_agent_name(cwd)
    for agent in agents:
        agent["is_default"] = agent["name"] == default
    return agents


@app.get("/api/agents")
def get_agents(cwd: str = ""):
    """Selectable agents, and which one a spawn without `--agent` would use."""
    return {"agents": list_agents(cwd), "default": default_agent_name(cwd)}


# --- the agentSpawn hook, installed into the user's agent configs ---
#
# These are the user's files, and some belong to other tools entirely (the
# default agent here is a bridge for CMUX). So: add one entry, never replace the
# array; back the file up before the first write; make install idempotent; and
# make uninstall remove exactly what was added and nothing else.

# Which hooks Quarterdeck installs, as (event, command, marker, timeout_ms).
#
# preToolUse is here despite blocking on a human, because it is opt-in per
# session: without a gate file for the session it returns at once, so installing
# it costs a hooked session nothing until someone asks for gating. Its timeout
# is its own — the 5s the other two use would kill it while the phone was still
# in a pocket.
DECK_HOOKS = (
    ("agentSpawn", tmux.SPAWN_HOOK_COMMAND, tmux.HOOK_MARKER, 5000),
    ("stop", tmux.STOP_HOOK_COMMAND, tmux.STOP_HOOK_MARKER, 5000),
    ("preToolUse", tmux.PRETOOL_HOOK_COMMAND, tmux.PRETOOL_HOOK_MARKER,
     tmux.PRETOOL_HOOK_TIMEOUT_MS),
    # postToolUse carries `tool_response` as well as the input — measured against
    # kiro-cli 2.14.2, since the docs do not say and the roadmap's table had no
    # row for this event. That makes the audit trail a side effect of a hook
    # already being installed rather than a feature of its own.
    ("postToolUse", audit.HOOK_COMMAND, audit.HOOK_MARKER, audit.HOOK_TIMEOUT_MS),
)
DECK_MARKERS = {marker for _, _, marker, _ in DECK_HOOKS}

# What each one buys, in the terms the settings pane has to explain it in.
HOOK_PURPOSE = {
    "agentSpawn": "kiro-cli reports the session id it chose, so Quarterdeck can check "
                  "the one it inferred",
    "stop": "an exact end-of-turn, instead of guessing from file timestamps",
    "preToolUse": "lets a session be gated: every tool call held until you "
                  "allow it. Does nothing until you switch gating on for a "
                  "session",
    "postToolUse": "records every tool call and how it went, so there is an "
                   "answer to what a session did while you were not watching",
}


def _hooks_for(config: dict, event: str) -> list:
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return []
    entries = hooks.get(event)
    return entries if isinstance(entries, list) else []


def _deck_entry(config: dict, event: str, marker: str) -> dict | None:
    """Quarterdeck's own entry for one event, if this config carries one."""
    return next(
        (e for e in _hooks_for(config, event)
         if isinstance(e, dict) and e.get("deck") == marker),
        None,
    )


def _deck_hooks_present(config: dict) -> list[str]:
    """Events this config carries a Quarterdeck entry for, current or not."""
    return [event for event, _, marker, _ in DECK_HOOKS
            if _deck_entry(config, event, marker) is not None]


def _deck_hooks_stale(config: dict) -> list[str]:
    """Events whose Quarterdeck entry is present but runs an out-of-date command.

    Matching on the marker alone is not enough to call a hook installed. When a
    hook's command changes — as the approval hook's poll interval just did — the
    old entry still carries the marker, so the pane would report it installed
    while the session ran the previous version. That is the failure this repo
    keeps hitting from the other side: the roadmap ticks something off and the
    machine does not do it. `_install_into` already patches a drifted command in
    place, so a stale entry only needs saying out loud to be fixable.
    """
    stale = []
    for event, command, marker, timeout_ms in DECK_HOOKS:
        entry = _deck_entry(config, event, marker)
        if entry is None:
            continue
        if entry.get("command") != command or entry.get("timeout_ms") != timeout_ms:
            stale.append(event)
    return stale


def _has_deck_hook(config: dict) -> bool:
    """True once every hook Quarterdeck installs is present *and current*.

    A partial install is not installed, or a later addition would never be
    applied to older configs — and neither is an install running last version's
    command.
    """
    return (len(_deck_hooks_present(config)) == len(DECK_HOOKS)
            and not _deck_hooks_stale(config))


def agent_has_spawn_hook(agent: str = "", cwd: str = "") -> bool:
    """Whether the agent a spawn will use carries Quarterdeck's spawn hook.

    An empty name means kiro-cli's default agent, which is what a spawn without
    `--agent` gets.
    """
    wanted = agent or default_agent_name()
    if not wanted:
        return False
    return any(a["name"] == wanted and a.get("deck_hook") for a in list_agents(cwd))


def agent_has_pretool_hook(session_id: str) -> bool:
    """Whether this session runs under an agent carrying the approval hook.

    Quarterdeck installs all three hooks together, so this is the same question as the
    spawn hook — asked about the agent the session was started with. A session
    Quarterdeck did not start has no remembered agent, so the default agent is the best
    available guess, and a wrong guess here only mislabels a hint in the UI.
    """
    return agent_has_spawn_hook(remembered_agent(session_id))


def _agent_config_paths(cwd: str = "") -> list[Path]:
    return [Path(a["path"]) for a in list_agents(cwd) if a.get("path")]


def _install_into(path: Path) -> str:
    """Add or update the hook in one agent config. Returns what happened."""
    config = _read_agent_config(path)
    if config is None:
        return "unreadable"
    backup = path.with_suffix(path.suffix + ".deck-backup")
    if not backup.exists():
        try:
            backup.write_text(path.read_text())
        except OSError:
            return "backup-failed"
    hooks = config.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return "unexpected-hooks-shape"
    changed = False
    for event, command, marker, timeout_ms in DECK_HOOKS:
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            return "unexpected-hooks-shape"
        existing = next(
            (i for i, e in enumerate(entries)
             if isinstance(e, dict) and e.get("deck") == marker),
            None,
        )
        if existing is None:
            entries.append({"command": command, "deck": marker,
                            "timeout_ms": timeout_ms})
            changed = True
        elif (entries[existing].get("command") != command
              or entries[existing].get("timeout_ms") != timeout_ms):
            # Command or timeout was updated — patch in place so re-install
            # refreshes it rather than leaving an older entry that still matches
            # by marker and so is never touched again.
            entries[existing]["command"] = command
            entries[existing]["timeout_ms"] = timeout_ms
            changed = True
    if not changed:
        return "already-present"
    try:
        _atomic_write_json(path, config)
    except OSError:
        return "write-failed"
    return "installed"


def _uninstall_from(path: Path) -> str:
    config = _read_agent_config(path)
    if config is None:
        return "unreadable"
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return "not-present"
    # Remove by marker, over every event Quarterdeck has ever installed into — not only
    # the ones it installs today, or an older config would keep a stale entry.
    removed_any = False
    for event in {e for e, _, _, _ in DECK_HOOKS} | set(hooks):
        entries = _hooks_for(config, event)
        kept = [e for e in entries
                if not (isinstance(e, dict) and e.get("deck") in DECK_MARKERS)]
        if len(kept) == len(entries):
            continue
        removed_any = True
        if kept:
            hooks[event] = kept
        else:
            # Leave no empty scaffolding behind in someone else's file.
            hooks.pop(event, None)
    if not removed_any:
        return "not-present"
    if not hooks:
        config.pop("hooks", None)
    try:
        _atomic_write_json(path, config)
    except OSError:
        return "write-failed"
    # The file is back to the state the backup holds, so keeping it is clutter in
    # a directory that belongs to kiro-cli.
    backup = path.with_suffix(path.suffix + ".deck-backup")
    try:
        backup.unlink()
    except OSError:
        pass
    return "removed"


@app.get("/api/hooks/status")
def hooks_status(cwd: str = ""):
    """Where the spawn hook is installed, and whether it is being used.

    `correlated_via` on each managed session records which route found its id,
    so this can report whether the hook actually works here rather than only
    whether it is configured.
    """
    agents = list_agents(cwd)
    installed = [a["name"] for a in agents if a.get("deck_hook")]
    eligible = [a["name"] for a in agents if a["hooks_possible"]]
    routes: dict[str, int] = {}
    for record in tmux.managed_sessions().values():
        routes[record.get("correlated_via") or "unknown"] = (
            routes.get(record.get("correlated_via") or "unknown", 0) + 1)
    return {
        "installed": installed,
        "eligible": eligible,
        "missing": [n for n in eligible if n not in installed],
        # Carrying a Quarterdeck entry whose command has since changed. These need the
        # same re-install as a missing one, but they look installed from the
        # outside, so they have to be named or nobody will run it.
        "stale": [a["name"] for a in agents if a.get("deck_hooks_stale")],
        # What each hook is for, and how far it has actually got — the pane
        # cannot explain "0 of 15" without this, and the approval gate in the
        # detail panel does nothing until `preToolUse` is in the agent's config.
        "hooks": [
            {"event": event,
             "purpose": HOOK_PURPOSE.get(event, ""),
             "installed": [a["name"] for a in agents
                           if event in (a.get("deck_hooks") or [])],
             "stale": [a["name"] for a in agents
                       if event in (a.get("deck_hooks_stale") or [])]}
            for event, _, _, _ in DECK_HOOKS
        ],
        # Built-ins ship inside kiro-cli and have no file to add hooks to, so a
        # session started on one always falls back to the process-tree walk.
        "cannot_hook": [a["name"] for a in agents if not a["hooks_possible"]],
        "correlated_via": routes,
        "command": tmux.SPAWN_HOOK_COMMAND,
    }


@app.post("/api/hooks/install")
def hooks_install(payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Add the spawn hook to agent configs. Local callers only.

    Writing to the user's kiro-cli configuration is a local, GUI-adjacent act
    with no meaning from another device, so it is loopback-only like the folder
    endpoints.
    """
    if request is not None and not require_local(request):
        return {"error": "local only"}
    payload = payload or {}
    cwd = payload.get("cwd", "")
    only = payload.get("agents")
    results = {}
    for agent in list_agents(cwd):
        if not agent.get("path"):
            continue
        if only and agent["name"] not in only:
            continue
        results[agent["name"]] = _install_into(Path(agent["path"]))
    return {"ok": True, "results": results,
            "installed": sorted(n for n, r in results.items()
                                if r in ("installed", "already-present"))}


@app.post("/api/hooks/uninstall")
def hooks_uninstall(payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Remove Quarterdeck's spawn hook, leaving everything else in the file alone."""
    if request is not None and not require_local(request):
        return {"error": "local only"}
    payload = payload or {}
    results = {}
    for path in _agent_config_paths(payload.get("cwd", "")):
        results[path.stem] = _uninstall_from(path)
    return {"ok": True, "results": results}


# ── Denied command patterns ──────────────────────────────────────────────────

from . import deny as _deny_mod  # noqa: E402


@app.get("/api/deny-patterns")
def list_deny_patterns():
    return {"patterns": _deny_mod.list_patterns()}


# Static sub-paths MUST be registered before /{pattern_id} to avoid
# FastAPI matching "packs" as a pattern_id value.
@app.get("/api/deny-patterns/packs")
def list_deny_packs():
    return {"packs": _deny_mod.list_packs()}


@app.post("/api/deny-patterns/packs/{pack_id}/install")
def install_deny_pack(pack_id: str, request: Request):
    if not require_local(request):
        return {"error": "local only"}
    try:
        added, skipped = _deny_mod.install_pack(pack_id)
        return {"ok": True, "added": added, "skipped": skipped}
    except ValueError as e:
        return {"error": str(e)}


@app.delete("/api/deny-patterns/packs/{pack_id}")
def remove_deny_pack(pack_id: str, request: Request):
    if not require_local(request):
        return {"error": "local only"}
    try:
        removed = _deny_mod.remove_pack(pack_id)
        return {"ok": True, "removed": removed}
    except ValueError as e:
        return {"error": str(e)}


@app.post("/api/deny-patterns")
def add_deny_pattern(payload: dict, request: Request):
    if not require_local(request):
        return {"error": "local only"}
    tool = payload.get("tool", "execute_bash")
    pattern = payload.get("pattern", "")
    note = payload.get("note", "")
    if not pattern:
        return {"error": "pattern required"}
    try:
        import re; re.compile(pattern)
    except re.error as e:
        return {"error": f"invalid regex: {e}"}
    return {"pattern": _deny_mod.add_pattern(tool, pattern, note)}


@app.patch("/api/deny-patterns/{pattern_id}")
def update_deny_pattern(pattern_id: str, payload: dict, request: Request):
    if not require_local(request):
        return {"error": "local only"}
    if "enabled" in payload:
        ok = _deny_mod.set_enabled(pattern_id, bool(payload["enabled"]))
        return {"ok": ok}
    return {"error": "nothing to update"}


@app.delete("/api/deny-patterns/{pattern_id}")
def delete_deny_pattern(pattern_id: str, request: Request):
    if not require_local(request):
        return {"error": "local only"}
    ok = _deny_mod.remove_pattern(pattern_id)
    return {"ok": ok}


# ── Per-project secrets ───────────────────────────────────────────────────────

from . import secrets as _secrets_mod  # noqa: E402

# Deny patterns injected when secrets exist for a project.
# Prevents the agent from echoing secret values or reading the secrets store.
_SECRETS_AUTO_DENY = [
    {"id": "auto-secrets-fs", "tool": "fs_read",
     "pattern": r"\.osa-kiro/secrets", "note": "block fs_read on secrets store"},
    {"id": "auto-secrets-echo", "tool": "execute_bash",
     "pattern": r"(echo|printf|cat|printenv|env)\s.*\$[A-Z_]{3,}",
     "note": "block printing env var values"},
]


def _ensure_secrets_deny_patterns() -> None:
    """Add auto-deny patterns for the secrets store if not already present."""
    existing_ids = {p.get("id") for p in _deny_mod.list_patterns()}
    for p in _SECRETS_AUTO_DENY:
        if p["id"] not in existing_ids:
            _deny_mod.add_pattern(p["tool"], p["pattern"], p["note"])
            # Preserve the stable id so we don't duplicate on restart
            pats = _deny_mod.list_patterns()
            for pat in pats:
                if pat.get("pattern") == p["pattern"] and pat.get("id") != p["id"]:
                    pat["id"] = p["id"]
            from .config import STATE_DIR
            import json as _json
            (_deny_mod.DENY_FILE).write_text(_json.dumps(pats, indent=2))


@app.get("/api/secrets")
def list_secrets(cwd: str = "", request: Request = None):  # type: ignore[assignment]
    """List secret names (never values) for a project folder."""
    if request is not None and not require_local(request):
        return {"error": "local only"}
    if not cwd:
        return {"error": "cwd required"}
    return {"secrets": _secrets_mod.list_secrets(cwd)}


@app.post("/api/secrets")
def set_secret(payload: dict, request: Request):
    """Add or update a secret for a project folder. Value never returned."""
    if not require_local(request):
        return {"error": "local only"}
    cwd = payload.get("cwd", "").strip()
    name = payload.get("name", "").strip()
    value = payload.get("value", "")
    if not cwd:
        return {"error": "cwd required"}
    if not name:
        return {"error": "name required"}
    if not value:
        return {"error": "value required"}
    entry = _secrets_mod.set_secret(cwd, name, value)
    # Ensure deny patterns exist to protect the secrets store
    _ensure_secrets_deny_patterns()
    return {"ok": True, "secret": entry}


@app.delete("/api/secrets/{name}")
def delete_secret(name: str, cwd: str = "", request: Request = None):  # type: ignore[assignment]
    """Remove a secret from a project folder."""
    if request is not None and not require_local(request):
        return {"error": "local only"}
    if not cwd:
        return {"error": "cwd required"}
    ok = _secrets_mod.delete_secret(cwd, name)
    return {"ok": ok}


# ---------------------------------------------------------------------------
# Folder scripts
# ---------------------------------------------------------------------------

from . import scripts as _scripts_mod  # noqa: E402


@app.get("/api/scripts")
def list_scripts(cwd: str = "", request: Request = None):  # type: ignore[assignment]
    """List scripts for a project folder (or all if cwd omitted)."""
    if request is not None and not require_local(request):
        return {"error": "local only"}
    if not cwd:
        return {"error": "cwd required"}
    return {"scripts": _scripts_mod.list_scripts(cwd)}


@app.post("/api/scripts")
def add_script(payload: dict, request: Request):
    """Create a new script for a project folder."""
    if not require_local(request):
        return {"error": "local only"}
    cwd = payload.get("cwd", "").strip()
    name = payload.get("name", "").strip()
    command = payload.get("command", "").strip()
    if not cwd or not name or not command:
        return {"error": "cwd, name, and command required"}
    try:
        entry = _scripts_mod.add_script(
            cwd, name, command,
            description=payload.get("description", ""),
            confirm=bool(payload.get("confirm", False)),
        )
    except ValueError as e:
        return {"error": str(e)}
    return {"ok": True, "script": entry}


@app.patch("/api/scripts/{script_id}")
def update_script(script_id: str, payload: dict, request: Request):
    """Update name, command, description, or confirm for a script."""
    if not require_local(request):
        return {"error": "local only"}
    cwd = payload.get("cwd", "").strip()
    if not cwd:
        return {"error": "cwd required"}
    fields = {k: v for k, v in payload.items()
              if k in ("name", "command", "description", "confirm")}
    result = _scripts_mod.update_script(script_id, cwd, **fields)
    if result is None:
        return {"error": "script not found"}
    return {"ok": True, "script": result}


@app.delete("/api/scripts/{script_id}")
def delete_script(script_id: str, cwd: str = "", request: Request = None):  # type: ignore[assignment]
    """Delete a script and kill any active run."""
    if request is not None and not require_local(request):
        return {"error": "local only"}
    if not cwd:
        return {"error": "cwd required"}
    ok = _scripts_mod.delete_script(script_id, cwd)
    return {"ok": ok}


@app.post("/api/scripts/{script_id}/run")
def run_script(script_id: str, payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Start running a script. Replaces any in-progress run for this script."""
    if request is not None and not require_local(request):
        return {"error": "local only"}
    cwd = (payload or {}).get("cwd", "").strip()
    if not cwd:
        return {"error": "cwd required"}
    result = _scripts_mod.run_script(script_id, cwd)
    if result is None:
        return {"error": "script not found"}
    return result


@app.delete("/api/scripts/{script_id}/run")
def kill_script_run(script_id: str, request: Request = None):  # type: ignore[assignment]
    """Kill the active run for a script."""
    if request is not None and not require_local(request):
        return {"error": "local only"}
    ok = _scripts_mod.kill_script(script_id)
    return {"ok": ok}


@app.get("/api/scripts/{script_id}/output")
def script_output(script_id: str, after: int = 0):
    """Poll script output lines.  Use ?after=N to get only new lines."""
    return _scripts_mod.get_output(script_id, after)


@app.get("/api/scripts/imports")
def detect_script_imports(cwd: str = ""):
    """Detect importable targets from Makefile / package.json in cwd."""
    if not cwd:
        return {"error": "cwd required"}
    return {"imports": _scripts_mod.detect_imports(cwd)}
# "project-settings:{cwd}". No separate file needed; the main settings store
# is a flat JSON dict that handles arbitrary keys fine.
# ---------------------------------------------------------------------------

@app.get("/api/project-settings")
def get_project_settings(cwd: str = "", request: Request = None):  # type: ignore[assignment]
    if request is not None and not require_local(request):
        return {"error": "local only"}
    if not cwd:
        return {"error": "cwd required"}
    settings = _load_settings()
    return settings.get(f"project-settings:{cwd}", {})


@app.post("/api/project-settings")
def save_project_settings(payload: dict, request: Request):
    if not require_local(request):
        return {"error": "local only"}
    cwd = payload.pop("cwd", "").strip()
    if not cwd:
        return {"error": "cwd required"}
    with _settings_lock:
        settings = _load_settings()
        key = f"project-settings:{cwd}"
        existing = settings.get(key, {})
        existing.update(payload)
        settings[key] = existing
        _save_settings(settings)
    return {"ok": True}


@app.get("/api/sessions/{session_id}/gate")
def get_gate(session_id: str):
    """Whether this session's tool calls are held for a human decision."""
    return {"enabled": tmux.gate_enabled(session_id),
            # A gate on a session whose agent carries no preToolUse hook is a
            # switch wired to nothing, so say so rather than let the UI imply
            # protection that is not there.
            "hooked": agent_has_pretool_hook(session_id)}


@app.post("/api/sessions/{session_id}/gate")
def set_gate(session_id: str, payload: dict | None = None):
    """Turn approval gating on or off for one session."""
    payload = payload or {}
    enabled = bool(payload.get("enabled", False))
    if not tmux.set_gate(session_id, enabled):
        return {"error": "Invalid session id"}
    if not enabled:
        # Anything already held was held under the old setting. Releasing the
        # gate without answering them would leave those calls waiting out the
        # full timeout and then being denied, which reads as the toggle breaking
        # the session.
        for a in tmux.pending_approvals():
            if a["session_id"] == session_id:
                tmux.respond_approval(session_id, a["request_id"], allow=True)
                # Allowed because gating was switched off, not because anyone
                # looked at this call. Recorded as such.
                audit.append("decision", session=session_id,
                             request=a["request_id"], allow=True,
                             how="gate-off", tool=a.get("tool_name"),
                             input=a.get("tool_input"))
    return {"ok": True, "enabled": enabled,
            "hooked": agent_has_pretool_hook(session_id)}


# ── Per-session trust TTL ────────────────────────────────────────────────────

def _trust_path(session_id: str) -> Path:
    d = STATE_DIR / "trust"
    d.mkdir(parents=True, exist_ok=True)
    return d / session_id


def _trust_until(session_id: str) -> float:
    """Return the trust expiry timestamp, or 0 if not trusted."""
    try:
        return float(_trust_path(session_id).read_text().strip())
    except (OSError, ValueError):
        return 0


def _is_trusted(session_id: str) -> bool:
    return time.time() < _trust_until(session_id)


@app.post("/api/sessions/{session_id}/trust")
def trust_session(session_id: str, payload: dict | None = None):
    """Grant temporary trust: auto-allow all tool calls for N minutes."""
    payload = payload or {}
    minutes = float(payload.get("minutes", 30))
    minutes = max(1, min(minutes, 480))  # 1 min – 8 hrs
    expires = time.time() + minutes * 60
    _trust_path(session_id).write_text(str(expires))
    # Auto-allow any currently pending approvals for this session.
    for a in tmux.pending_approvals():
        if a["session_id"] == session_id:
            tmux.respond_approval(session_id, a["request_id"], allow=True)
    return {"ok": True, "trust_until": expires, "minutes": minutes}


@app.delete("/api/sessions/{session_id}/trust")
def revoke_trust(session_id: str):
    """Revoke trust TTL for a session."""
    try:
        _trust_path(session_id).unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": True}


@app.get("/api/sessions/{session_id}/trust")
def get_trust(session_id: str):
    until = _trust_until(session_id)
    remaining = max(0, until - time.time())
    return {"trusted": remaining > 0, "trust_until": until if remaining > 0 else None,
            "remaining_seconds": int(remaining)}


@app.get("/api/approvals")
def list_approvals():
    """Tool calls currently waiting for a human decision."""
    # Sweep expired files on every read so stale banners clear within one poll cycle.
    tmux.sweep_approvals(ttl=tmux.APPROVAL_TIMEOUT)
    return {"approvals": tmux.pending_approvals()}


@app.post("/api/approvals/dismiss-all")
def dismiss_all_approvals(request: Request = None):  # type: ignore[assignment]
    """Deny and remove all pending approvals — clears the banner immediately."""
    approvals = tmux.pending_approvals()
    for a in approvals:
        tmux.respond_approval(a["session_id"], a["request_id"], allow=False)
        # `how` separates this from a per-call answer. One click denying nine
        # tool calls is a different act from nine decisions, and an audit that
        # renders them identically is misleading in the direction that matters.
        audit.append("decision", session=a["session_id"],
                     request=a["request_id"], allow=False, how="dismiss-all",
                     actor=audit.actor_of(request) if request is not None else None,
                     tool=a.get("tool_name"), input=a.get("tool_input"))
    # Give hook processes a moment to pick up the deny signal, then sweep.
    time.sleep(0.2)
    tmux.sweep_approvals(ttl=0)
    return {"ok": True, "dismissed": len(approvals)}


def _held_call(session_id: str, request_id: str) -> dict:
    """The pending request's tool and input, for the decision record.

    Read *before* the answer is sent: answering retires the request, and with it
    the only record of which tool was being held. The whole claim of the approval
    gate is that a person decided — this is what makes the claim checkable.
    """
    for a in tmux.pending_approvals():
        if a["session_id"] == session_id and a["request_id"] == request_id:
            return {"tool": a.get("tool_name", ""), "input": a.get("tool_input")}
    return {}


@app.post("/api/approvals/{request_id}/allow")
def allow_tool(request_id: str, payload: dict | None = None,
               request: Request = None):  # type: ignore[assignment]
    """Allow a pending preToolUse hook call."""
    payload = payload or {}
    session_id = payload.get("session_id", "")
    if not session_id:
        return {"error": "session_id required"}
    held = _held_call(session_id, request_id)
    ok = tmux.respond_approval(session_id, request_id, allow=True)
    if ok:
        audit.append("decision", session=session_id, request=request_id,
                     allow=True, how="api", actor=audit.actor_of(request),
                     tool=held.get("tool"), input=held.get("input"))
    return {"ok": ok} if ok else {"error": "No such pending approval"}


@app.post("/api/approvals/{request_id}/deny")
def deny_tool(request_id: str, payload: dict | None = None,
              request: Request = None):  # type: ignore[assignment]
    """Deny a pending preToolUse hook call (kiro-cli will not run the tool)."""
    payload = payload or {}
    session_id = payload.get("session_id", "")
    if not session_id:
        return {"error": "session_id required"}
    held = _held_call(session_id, request_id)
    ok = tmux.respond_approval(session_id, request_id, allow=False)
    if ok:
        audit.append("decision", session=session_id, request=request_id,
                     allow=False, how="api", actor=audit.actor_of(request),
                     tool=held.get("tool"), input=held.get("input"))
    return {"ok": ok} if ok else {"error": "No such pending approval"}


# --- task stack ---

@app.get("/api/stacks")
def get_all_stacks():
    """Return all sessions that have pending stack items, with their items and session metadata."""
    results = []
    for stack_file in STACKS_DIR.glob("*.json"):
        session_id = stack_file.stem
        try:
            items = tmux.stack_get(session_id)
        except Exception:
            continue
        if not items:
            continue
        # Get session metadata from the sessions list cache (title, cwd, status)
        meta_file = SESSIONS_DIR / f"{session_id}.json"
        title = session_id[:8]
        cwd = ""
        status = "unknown"
        if meta_file.exists():
            try:
                meta = json.loads(meta_file.read_text())
                title = meta.get("title") or meta.get("name") or title
                cwd = meta.get("cwd") or ""
                status = meta.get("status") or "unknown"
            except Exception:
                pass
        results.append({
            "session_id": session_id,
            "title": title,
            "cwd": cwd,
            "status": status,
            "items": items,
            "count": len(items),
        })
    results.sort(key=lambda x: x["count"], reverse=True)
    return {"sessions": results, "total_items": sum(r["count"] for r in results)}


@app.get("/api/sessions/{session_id}/stack")
def get_stack(session_id: str):
    """Return the task queue for a session."""
    return {"items": tmux.stack_get(session_id)}


@app.post("/api/sessions/{session_id}/stack")
def add_to_stack(session_id: str, payload: dict):
    """Append an item to the session's task queue.

    Accepts optional ``attachments`` in the same shape as ``send_input`` so
    paste documents are included as reference lines in the queued task text.
    """
    text = str(payload.get("text", "")).strip()
    attachments = payload.get("attachments") or []

    # Build reference lines for any paste attachments (same logic as send_input)
    parts = []
    for att in attachments:
        att_sid = att.get("session_id") or "_unassigned"
        att_name = att.get("name", "")
        if not att_name:
            continue
        try:
            att_meta_lines = att.get("lines", 0)
            att_meta_size = att.get("size_display", "")
            ref = paste_store.reference_line(att_sid, att_name, att_meta_lines, att_meta_size)
            parts.append(ref)
        except Exception:
            pass
    if text:
        parts.append(text)

    full_text = " ".join(p.strip() for p in parts if p.strip())
    full_text = " ".join(full_text.split())  # collapse whitespace

    if not full_text:
        return {"error": "text required"}
    item = tmux.stack_add(session_id, full_text)
    return {"ok": True, "item": item, "items": tmux.stack_get(session_id)}


@app.delete("/api/sessions/{session_id}/stack/{item_id}")
def delete_stack_item(session_id: str, item_id: str):
    """Remove one item from the task queue."""
    ok = tmux.stack_delete(session_id, item_id)
    return {"ok": ok, "items": tmux.stack_get(session_id)}


@app.patch("/api/sessions/{session_id}/stack/{item_id}")
def update_stack_item(session_id: str, item_id: str, payload: dict):
    """Edit the text of one stack item."""
    text = (payload.get("text") or "").strip()
    if not text:
        return {"error": "text required"}
    items = tmux.stack_update(session_id, item_id, text)
    if items is None:
        return {"error": "item not found"}
    return {"ok": True, "items": items}


@app.post("/api/sessions/{session_id}/stack/reorder")
def reorder_stack(session_id: str, payload: dict):
    """Reorder the stack to match the provided id sequence."""
    ids = payload.get("ids", [])
    if not isinstance(ids, list):
        return {"error": "ids must be a list"}
    items = tmux.stack_reorder(session_id, ids)
    return {"ok": True, "items": items}


@app.post("/api/sessions/{session_id}/stack/send-next")
def send_next_stack_item(session_id: str):
    """Pop the first item from the stack and send it to the session."""
    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    if not tmux.is_managed(session_id):
        return {"error": "Session is not managed"}

    lock_data = read_lock(session_id)
    status = detect_status(session_id, lock_data, tmux.capture(session_id))
    if status == "awaiting-approval":
        return {"error": "Session is awaiting approval — not safe to send"}

    item = tmux.stack_pop(session_id)
    if not item:
        return {"error": "Stack is empty"}

    result = tmux.send_text(session_id, item["text"])
    if not result.get("ok"):
        # Put it back at the front so it is not lost
        items = tmux.stack_get(session_id)
        tmux.stack_save(session_id, [item] + items)
        return {"error": result.get("error", "send failed")}

    return {"ok": True, "sent": item, "remaining": tmux.stack_get(session_id)}


@app.post("/api/sessions/{session_id}/stack/auto-advance")
def set_auto_advance(session_id: str, payload: dict):
    """Enable or disable auto-advance for a session's task stack."""
    enabled = bool(payload.get("enabled", False))
    settings = _load_settings()
    key = f"stack-auto:{session_id}"
    if enabled:
        settings[key] = True
    else:
        settings.pop(key, None)
    _save_settings(settings)
    return {"ok": True, "enabled": enabled}


@app.get("/api/sessions/{session_id}/stack/auto-advance")
def get_auto_advance(session_id: str):
    """Return whether auto-advance is on for this session."""
    settings = _load_settings()
    return {"enabled": bool(settings.get(f"stack-auto:{session_id}", False))}


# ---------------------------------------------------------------------------
# Slash command queue endpoints
# ---------------------------------------------------------------------------

@app.get("/api/sessions/{session_id}/slash-queue")
def get_slash_queue(session_id: str):
    """Return the pending slash commands for this session."""
    return {"items": sq_list(session_id)}


@app.post("/api/sessions/{session_id}/slash-queue")
def push_slash_queue(session_id: str, payload: dict):
    """Enqueue a slash command (or any text) to send after the current turn ends."""
    text = (payload.get("text") or "").strip()
    if not text:
        return {"error": "text required"}
    item = sq_push(session_id, text)
    return {"ok": True, "item": item, "queue": sq_list(session_id)}


@app.delete("/api/sessions/{session_id}/slash-queue/{item_id}")
def delete_slash_queue_item(session_id: str, item_id: str):
    """Remove one queued item by id."""
    removed = sq_remove(session_id, item_id)
    return {"ok": removed, "queue": sq_list(session_id)}


@app.get("/api/sessions/{session_id}/checkpoints")
def get_checkpoints(session_id: str):
    """Named rewind checkpoints for this session, ordered by turn.

    `rewind` carries the outcome of the last rewind for this session: driving
    the picker takes a few seconds, so the button returns before it is done and
    the UI reads the result from here.
    """
    return {"checkpoints": cp_list(session_id),
            "rewind": _rewind_status.get(session_id)}


@app.post("/api/sessions/{session_id}/checkpoints")
def add_checkpoint(session_id: str, payload: dict):
    """Mark a turn as a named checkpoint.

    `seq` must be the transcript line index of a user prompt — that is what
    kiro-cli's /rewind accepts. Anything else (assistant reply, tool result)
    would make /rewind fail with "Entry at index N is not a user prompt", so we
    reject it here rather than let the command fail later.
    """
    seq = payload.get("seq")
    if not isinstance(seq, int) or seq < 0:
        return {"error": "seq must be a non-negative integer"}
    if read_metadata(session_id) is None:
        return {"error": "Session not found"}

    transcript = read_transcript(session_id, after=-1, limit=MESSAGE_LIMIT_MAX)
    if transcript.get("error"):
        return {"error": transcript["error"]}
    entry = next((m for m in transcript.get("messages", []) if m.get("seq") == seq), None)
    if entry is None:
        return {"error": f"No turn at seq {seq}"}
    if not entry.get("is_turn"):
        return {"error": "Checkpoints can only mark a turn you typed"}

    label = payload.get("label") or (entry.get("text") or "")[:60]
    item = cp_add(session_id, label, seq, entry.get("text") or "")
    return {"ok": True, "checkpoint": item, "checkpoints": cp_list(session_id)}


@app.delete("/api/sessions/{session_id}/checkpoints/{cp_id}")
def delete_checkpoint(session_id: str, cp_id: str):
    """Forget a checkpoint. Does not touch the conversation."""
    removed = cp_remove(session_id, cp_id)
    return {"ok": removed, "checkpoints": cp_list(session_id)}


@app.post("/api/sessions/{session_id}/checkpoints/{cp_id}/rewind")
def rewind_to_checkpoint(session_id: str, cp_id: str):
    """Dispatch `/rewind <seq>` for the given checkpoint.

    Behavior A: fire immediately when the session is idle, otherwise queue the
    command to run when the current turn ends. Same dispatch path (ACP, falling
    back to tmux) every other slash command in Quarterdeck uses. kiro-cli does
    the actual rewind — Quarterdeck only sends the command.
    """
    cp = next((c for c in cp_list(session_id) if c.get("id") == cp_id), None)
    if cp is None:
        return {"error": "Checkpoint not found"}
    seq = cp.get("seq")
    if not isinstance(seq, int):
        return {"error": "Checkpoint has no turn"}
    target = cp.get("text") or cp.get("label") or ""

    # Aliveness is judged from tmux, not the lock file: kiro-cli drops the lock
    # for the old id when /rewind forks, so a session that has already been
    # rewound once has no lock under the id we are holding — but its pane is
    # very much alive and is exactly what we need to type into.
    name = tmux.tmux_name(session_id)
    if not tmux.session_exists(name) or tmux.pane_dead(name):
        return {"error": "Rewind needs a running session — resume it first"}

    status = detect_status(session_id, read_lock(session_id), tmux.capture(session_id))
    if status in ("thinking", "awaiting-approval"):
        # Behaviour A: queue it for the end of the current turn. The queue drain
        # routes /rewind back through the picker driver — see _sq_send_delayed.
        item = sq_push(session_id, f"/rewind {seq}")
        return {"ok": True, "dispatched": "queued", "command": f"/rewind {seq}",
                "item": item}

    _rewind_run_async(session_id, seq, target)
    return {"ok": True, "dispatched": "now", "command": "/rewind"}


@app.get("/api/options")
def get_options(cwd: str = "", session_id: str = ""):
    """Model, effort, agent, engine, and quick-command choices the UI offers.

    When session_id is given, resolve the session's recorded profile and return
    its memoised model list (written at save/switch time). Falls back to the
    global live list when no cached list exists. Returns a 'source' field so the
    UI knows where the list came from:
      'profile-cache' — session's profile's cached entitlements (most accurate)
      'live'          — currently active profile's live entitlements
      'fallback'      — kiro-cli unreachable; hardcoded fallback list
    """
    models_source = "live"
    models_list = list(available_models())

    if session_id:
        # Try to serve the session-scoped list.
        try:
            o = ownership.get_ownership(session_id) or {}
            session_profile = o.get("kiro_profile", "")
            if session_profile:
                meta_path = _profile_meta_path(session_profile)
                if meta_path.exists():
                    meta_data = json.loads(meta_path.read_text())
                    cached = meta_data.get("models")
                    if cached and isinstance(cached, list) and len(cached) > 0:
                        models_list = cached
                        models_source = "profile-cache"
        except Exception:
            pass  # fall back to live list

    # Detect fallback (config.MODELS is the hardcoded list; if live == MODELS,
    # we cannot tell if it's a real match or a --list-models failure, but we
    # can at least label it so the UI can show provenance).
    from .config import MODELS as _MODELS
    if tuple(models_list) == _MODELS:
        models_source = "fallback"
    elif models_source == "live":
        models_source = "live"

    return {"models": models_list, "efforts": list(EFFORTS),
            "engines": ["v1", "v2", "v3"],
            "commands": [dict(c) for c in QUICK_COMMANDS],
            "terminals": [{"id": k, **v} for k, v in TERMINALS.items()],
            "agents": list_agents(cwd), "default_agent": default_agent_name(cwd),
            "models_source": models_source}


@app.post("/api/open-folder")
def open_folder(payload: dict, request: Request):
    """Open a folder in Finder. Local callers only."""
    if not require_local(request):
        return {"error": "local only"}
    raw_path = payload.get("path", "").strip()
    if not raw_path:
        return {"error": "No path"}
    # Callers send the raw cwd, never the shortened cwd_display. This used to
    # try to reverse shorten_path()'s "/…/" abbreviation, which could not work:
    # a shortened path also begins with "~/", so that branch matched first and
    # left the ellipsis in place. Every folder under the abbreviated prefix
    # failed to open.
    if "…" in raw_path:
        return {"error": "Path is a display string, not a real path"}
    path = Path(raw_path).expanduser()
    if not path.is_dir():
        return {"error": "Not a directory"}
    subprocess.run(["open", str(path)], capture_output=True)
    return {"ok": True}


@app.post("/api/pick-folder")
def pick_folder(request: Request):
    """Open macOS native folder picker dialog. Local callers only."""
    if not require_local(request):
        return {"path": None, "error": "local only"}
    # Use a simple choose folder dialog without requiring System Events activation.
    # The with timeout block ensures it doesn't hang if the dialog is dismissed.
    script = 'POSIX path of (choose folder with prompt "Select folder")'
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, timeout=120, text=True
        )
        path = result.stdout.strip().rstrip("/")
        if result.returncode == 0 and path:
            return {"path": path}
        # User cancelled (returncode 1) — not an error
        return {"path": None}
    except subprocess.TimeoutExpired:
        return {"path": None, "error": "dialog timed out"}
    except Exception as e:
        return {"path": None, "error": str(e)}


@app.post("/api/files/reveal")
def reveal_file(payload: dict, request: Request):
    """Reveal a file or folder in Finder. Local callers only.

    Body: {"path": "/absolute/path/to/file"}
    Uses `open -R` to select the file in its parent Finder window.
    Falls back to opening the parent folder if the file doesn't exist.
    """
    if not require_local(request):
        return {"error": "local only"}
    path = (payload.get("path") or "").strip()
    if not path:
        return {"error": "path required"}
    # Security: only absolute paths, no shell expansion
    p = Path(path).expanduser().resolve()
    if p.exists():
        # -R selects the item in Finder without opening it
        subprocess.run(["open", "-R", str(p)], timeout=5)
    elif p.parent.exists():
        subprocess.run(["open", str(p.parent)], timeout=5)
    else:
        return {"error": "path not found"}
    return {"ok": True}


@app.post("/api/sessions/{session_id}/kill")
def kill_session(session_id: str, force: bool = False):
    """End a session.

    Managed sessions get a clean `/quit` first so their conversation survives
    and the session stays resumable; pass force=true to skip straight to
    killing the tmux session. Foreign sessions are signalled by pid.
    """
    # Detach any ACP observer side-channel regardless of session type.
    was_observed = acp_observer.is_attached(session_id)
    acp_observer.detach(session_id)
    # Every path below changes what /api/sessions lists. Its cache otherwise
    # keeps serving the session for seconds, and the next poll put the card
    # back after the UI had removed it.
    _invalidate_sessions_cache()

    if tmux.is_managed(session_id):
        if force:
            result = tmux.kill(session_id, graceful=False)
            _invalidate_sessions_cache()
            if not result.get("ok"):
                return {"error": result.get("error", "kill failed")}
            return {"ok": True, "mode": result.get("mode", "kill")}
        # A clean /quit can take several seconds to land. Doing it inline made
        # the UI hang on every close, so it runs in the background and the
        # caller returns at once; /api/sessions reflects the result when done.
        def _quit_then_refresh():
            try:
                tmux.kill(session_id, graceful=True)
            finally:
                _invalidate_sessions_cache()
        threading.Thread(target=_quit_then_refresh, daemon=True).start()
        return {"ok": True, "mode": "quitting", "pending": True}

    # A V3 session Quarterdeck only observes over ACP has no process of its own
    # to end: detaching the observer is what ends it, and the list then shows
    # it as archived. It used to fall through to the V1 lock lookup and fail
    # with "Session not active", so ending (archiving) it looked broken.
    if v3mod.is_v3_session(session_id) and was_observed:
        return {"ok": True, "mode": "detach"}
    if v3mod.is_v3_session(session_id):
        if not v3mod.session_dir(session_id):
            return {"error": "Session not found"}
        _mark_archived(session_id)
        _invalidate_sessions_cache()
        return {"ok": True, "mode": "archive"}

    lock_data = read_lock(session_id)
    if lock_data is None:
        return {"error": "Session not active"}
    pid = lock_data.get("pid")
    if not pid:
        return {"error": "No PID found"}
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError as e:
        return {"error": str(e)}
    # Clear any stale record left by a pane that died unnoticed.
    tmux.kill(session_id)
    _invalidate_sessions_cache()
    return {"ok": True, "mode": "signal", "pid": pid}


# V3 sessions with no process Quarterdeck can end (finished runs, scheduled
# routines) used to stay in the Active list for good: ending one failed with
# "Session not active". Archiving one records it here, and the list reports it
# as done, which is what V1 sessions without a process already are. A session
# written to after it was archived (resumed in a terminal) shows again.
_ARCHIVED_SESSIONS_FILE = STATE_DIR / "archived-sessions.json"


def _archived_sessions() -> dict:
    try:
        data = json.loads(_ARCHIVED_SESSIONS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _mark_archived(session_id: str) -> None:
    data = _archived_sessions()
    data[session_id] = time.time()
    try:
        _atomic_write_json(_ARCHIVED_SESSIONS_FILE, data)
    except Exception:
        pass


def _unmark_archived(session_id: str) -> None:
    data = _archived_sessions()
    if data.pop(session_id, None) is not None:
        try:
            _atomic_write_json(_ARCHIVED_SESSIONS_FILE, data)
        except Exception:
            pass


def _is_marked_archived(session_id: str, marks: dict, modified: float) -> bool:
    at = marks.get(session_id)
    return at is not None and modified <= at


@app.post("/api/sessions/{session_id}/restart-here")
def restart_here(session_id: str):
    """Archive the current session and spawn a fresh one preserving name, cwd,
    queue, favourites, and composer history/draft.

    From the user's perspective the session is cleared; the old one is preserved
    in archive with an 'ARCHIVE <timestamp>' prefix on its name.
    """
    from datetime import datetime

    # 1. Read current metadata — title, cwd, and whether session is a favourite.
    meta = read_metadata(session_id)
    original_title = meta_title(meta or {"session_id": session_id})
    cwd = (meta or {}).get("cwd") or str(Path.home())

    # 2. Capture queue items before killing.
    old_stack = tmux.stack_get(session_id)

    # 3. Check if this session is a favourite (before we archive it).
    was_favourite = any(f.get("id") == session_id for f in _load_favourites())

    # 4. Capture composer history + draft from prefs before archiving.
    history_key = f"composer-history:{session_id}"
    draft_key = f"draft:{session_id}"
    old_prefs = _load_prefs()
    old_history = old_prefs.get(history_key)  # list or None
    old_draft = old_prefs.get(draft_key)       # str or None

    # 5. Rename old session with ARCHIVE prefix.
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    archive_name = f"ARCHIVE {ts} {original_title}" if original_title else f"ARCHIVE {ts}"
    _set_deck_name(session_id, archive_name)

    # 6a. Build a conversation summary from the old session before killing it.
    #     Mirrors side_chat_fork: last 20 messages → compact continuation prompt.
    #     Capped at 4000 chars so the CLI arg stays reasonable.
    restart_task = " "  # fallback: empty (original behaviour)
    try:
        transcript = read_transcript(session_id, after=-1, limit=20)
        context_lines = []
        for msg in transcript.get("messages", []):
            role = msg.get("role", "")
            text = (msg.get("text") or "").strip()
            if role and text:
                context_lines.append(f"[{role.upper()}]: {text[:800]}")
        if context_lines:
            context_text = "\n\n".join(context_lines)[-4000:]
            restart_task = (
                "This session was restarted. Here is a summary of the previous "
                "conversation so you have context — do NOT re-execute anything, "
                "just resume naturally from where we left off.\n\n"
                f"=== Previous conversation ===\n{context_text}\n=== End ==="
            )
    except Exception:
        pass  # silently fall back to blank task

    # 6b. Force-kill old session inline (must complete before spawn).
    if tmux.is_managed(session_id):
        acp_observer.detach(session_id)
        tmux.kill(session_id, graceful=False)

    # 7. Spawn fresh session — wait=True so we get the new session_id
    #    synchronously and can apply all metadata without a race.
    result = tmux.spawn(cwd, task=restart_task, wait=True)
    if not result.get("ok"):
        return {"error": result.get("error", "spawn failed")}

    new_session_id = result.get("session_id", "")
    nonce = result.get("nonce", "")

    def _apply(resolved_id: str) -> None:
        if not resolved_id:
            return
        # Name
        _set_deck_name(resolved_id, original_title)
        # Queue
        if old_stack:
            tmux.stack_save(resolved_id, old_stack)
        # Favourites — add new session if old one was starred
        if was_favourite:
            with _favourites_lock:
                favs = _load_favourites()
                if not any(f.get("id") == resolved_id for f in favs):
                    new_meta = read_metadata(resolved_id) or {}
                    favs.append({
                        "id": resolved_id,
                        "title": original_title,
                        "cwd": cwd,
                        "cwd_display": shorten_path(cwd),
                        "name": Path(cwd).name,
                    })
                    _save_favourites(favs)
        # Composer history + draft — copy into prefs under new session's keys
        if old_history is not None or old_draft is not None:
            with _prefs_lock:
                prefs = _load_prefs()
                if old_history is not None:
                    prefs[f"composer-history:{resolved_id}"] = old_history
                if old_draft is not None:
                    prefs[f"draft:{resolved_id}"] = old_draft
                _atomic_write_json(_CLIENT_PREFS_FILE, prefs)

    if new_session_id:
        _apply(new_session_id)
    else:
        # wait=True didn't resolve (unusual) — fall back to background polling
        def _wait_and_apply() -> None:
            import time
            resolved = nonce and ""
            for _ in range(150):  # up to 15 s
                time.sleep(0.1)
                for sid, info in tmux.load_state().get("managed", {}).items():
                    if info.get("nonce") == nonce:
                        resolved = sid
                        break
                if resolved:
                    break
            _apply(resolved)
        threading.Thread(target=_wait_and_apply, daemon=True).start()

    return {"ok": True, "new_session_id": new_session_id or nonce, "nonce": nonce}


@app.post("/api/sessions/{session_id}/dismiss")
def dismiss_session(session_id: str):
    """Archive a crew session by moving its JSONL to the archive subfolder.

    Crew sessions cannot be killed (no tmux/pid), but they can be hidden from
    the active list by moving them to ~/.kiro/crew/sessions/archive/.
    """
    if not _is_crew_session(session_id):
        return {"error": "Only crew sessions can be dismissed this way"}
    src = CREW_SESSIONS_DIR / f"{session_id}.jsonl"
    if not src.exists():
        return {"error": "Session file not found"}
    archive_dir = CREW_SESSIONS_DIR / "archive"
    archive_dir.mkdir(exist_ok=True)
    dst = archive_dir / f"{session_id}.jsonl"
    try:
        src.rename(dst)
    except OSError as e:
        return {"error": str(e)}
    # Record duration data for dismissed crew sessions — additive, never raises.
    threading.Thread(target=duration.write_record, args=(session_id,), daemon=True).start()
    _invalidate_sessions_cache()
    return {"ok": True}


SESSION_FILE_EXTENSIONS = (".json", ".jsonl", ".lock", ".history")


# What a kiro session's own process looks like in `ps`. The lock records the
# pid of kiro-cli itself, which is `kiro-cli chat …` — under tmux, under a login
# shell, or exec'd from a prelude, all of which leave the binary's name in the
# command line.
KIRO_PROCESS_MARKERS = ("kiro-cli", "kiro ", "/kiro", "tmux")


def _pid_looks_like_kiro(pid: int) -> bool | None:
    """Whether this pid is the kiro session it claims to be.

    True / False when `ps` answers, None when it could not be asked — the three
    cases have to stay distinct, because "no answer" must not be read as "yes,
    kill it".
    """
    try:
        import subprocess as _sp
        r = _sp.run(["ps", "-p", str(pid), "-o", "command="],
                    capture_output=True, text=True, timeout=2)
    except Exception:
        return None
    cmd = r.stdout.strip().lower()
    if not cmd:
        return False  # exited between the liveness check and this one
    return any(marker in cmd for marker in KIRO_PROCESS_MARKERS)


def _session_is_active(session_id: str) -> bool:
    """Conservatively decide whether deleting session files is unsafe.

    Identification is positive: the pid has to look like kiro. It used to be a
    deny-list of GUI apps with an explicit "never skip Python/tmux/shell", which
    meant any live pid that was not Safari or Slack counted as the session —
    and since delete now kills before deleting, a stale lock holding a reused
    pid got that process a SIGTERM. The test suite proved it by signalling
    itself: the lock named `os.getpid()`, the guard said "could be kiro", and
    pytest killed its own process at 14%.
    """
    lock_path = SESSIONS_DIR / f"{session_id}.lock"
    if not lock_path.exists():
        return False
    lock_data = read_lock(session_id)
    if not lock_data:
        return True
    pid = lock_data.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return True
    if not is_process_alive(pid):
        return False
    looks_like_kiro = _pid_looks_like_kiro(pid)
    if looks_like_kiro is False:
        # Alive, but it is not this session — the session died and the kernel
        # handed its pid to something else. The lock is stale, so the files are
        # safe to remove, and the process it names is safe from us.
        return False
    # True, or unknown because ps could not be asked. Both mean: leave it alone.
    return True


def _delete_session_files(session_id: str) -> list[str]:
    """Delete the known files for one already-verified archived session."""
    deleted = []
    for ext in SESSION_FILE_EXTENSIONS:
        path = SESSIONS_DIR / f"{session_id}{ext}"
        if path.exists():
            path.unlink()
            deleted.append(ext)
    return deleted


def _path_is_within(raw_path: str, root: Path) -> bool:
    """True when raw_path is root or a descendant, respecting path boundaries."""
    try:
        candidate = Path(raw_path).expanduser().resolve(strict=False)
        candidate.relative_to(root)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _invalidate_projects_cache() -> None:
    """Drop the project scan cache after session metadata changes."""
    cache = globals().get("_projects_cache")
    lock = globals().get("_projects_state_lock")
    if isinstance(cache, dict) and lock is not None:
        with lock:
            cache["data"] = None
            cache["ts"] = 0.0
            cache["gen"] = cache.get("gen", 0) + 1


@app.post("/api/sessions/{session_id}/delete")
def delete_session(session_id: str, payload: dict = None):
    """Delete a session's files, killing it first if it is still running.

    Previously callers had to end the session manually before deleting. That
    made the delete button silently fail for idle managed sessions: the process
    is alive (waiting at the prompt), _session_is_active() returns True, and
    the backend refused with 'session_active'. Now the endpoint kills the
    session synchronously before deleting when it is still active.
    """
    if payload is None:
        payload = {}

    # V3 session: end it, then delete the directory. Removing the directory
    # under a live kiro-cli left the process writing to it, so the session
    # stayed listed and the delete seemed to do nothing.
    if v3mod.is_v3_session(session_id):
        acp_observer.detach(session_id)
        if tmux.is_managed(session_id):
            tmux.kill(session_id, graceful=False)
        d = v3mod.session_dir(session_id)
        if not d or not d.exists():
            _invalidate_sessions_cache()
            return {"ok": True, "deleted": []}
        import shutil as _shutil
        _shutil.rmtree(str(d), ignore_errors=True)
        _unmark_archived(session_id)
        _remove_favourites({session_id})
        tmux.clear_gate(session_id)
        _invalidate_projects_cache()
        _invalidate_sessions_cache()
        return {"ok": True, "deleted": [str(d)]}

    if _session_is_active(session_id):
        # Kill the session so its files become deletable.
        acp_observer.detach(session_id)
        if tmux.is_managed(session_id):
            # Keyed by session id, so it can only reach a pane we own.
            tmux.kill(session_id, graceful=False)
        else:
            lock_data = read_lock(session_id)
            pid = (lock_data or {}).get("pid")
            # Signal only a pid positively identified as this session. An
            # unidentified one is either a reused pid or a `ps` we could not
            # run, and neither is worth killing a stranger's process over — the
            # delete below is refused instead, which is the recoverable failure.
            if pid and _pid_looks_like_kiro(pid) is True:
                try:
                    os.kill(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
            else:
                return {
                    "error": "Session is active and could not be identified; "
                             "end it yourself before deleting",
                    "code": "session_active",
                }
        # Give the process a moment to release its lock file.
        import time as _time
        for _ in range(10):
            if not _session_is_active(session_id):
                break
            _time.sleep(0.3)

    deleted = _delete_session_files(session_id)
    _remove_favourites({session_id})
    tmux.clear_gate(session_id)
    _invalidate_projects_cache()
    _invalidate_sessions_cache()
    return {"ok": True, "deleted": deleted}


def _resolve_project_root(payload: dict) -> tuple[Path | None, dict | None]:
    """Validate a caller's project path. Returns (root, error) — one of each."""
    cwd = payload.get("cwd", "").strip()
    if not cwd:
        return None, {"error": "No cwd provided"}
    root = Path(cwd).expanduser()
    if not root.is_absolute():
        return None, {"error": "cwd must be an absolute path"}
    root = root.resolve(strict=False)
    if root == Path(root.anchor) or root == Path.home().resolve():
        return None, {"error": "Refusing to delete sessions for a broad system path"}
    return root, None


def _match_project_sessions(project_root: Path) -> tuple[list[str], list[str]]:
    """Sessions at or below project_root, and which of those are still running.

    Matching is by path containment, so a session in a subdirectory of the
    project counts as part of it. That is usually what a caller means, but note
    that extract_project() names a project after the first meaningful path
    segment, so a nested directory can be listed as its own project while still
    living inside this one — deleting the outer project takes the inner project's
    sessions with it. The preview endpoint exists so a caller can see the real
    set before agreeing to it.

    Sessions without a `<id>.json` are invisible here: metadata is where the cwd
    is recorded, so there is nothing to match them against.
    """
    matches = []
    for json_file in SESSIONS_DIR.glob("*.json"):
        session_id = json_file.stem
        meta = read_metadata(session_id)
        raw_cwd = meta.get("cwd", "") if meta else ""
        if raw_cwd and _path_is_within(raw_cwd, project_root):
            matches.append(session_id)
    active = [session_id for session_id in matches if _session_is_active(session_id)]
    return matches, active


@app.post("/api/projects/delete-preview")
def preview_project_deletion(payload: dict):
    """Report what deleting this project would remove, without removing it.

    The count a confirmation dialog shows has to come from the code that does
    the deleting, or it is a guess that happens to agree most of the time.
    """
    project_root, error = _resolve_project_root(payload)
    if error:
        return error
    assert project_root is not None
    matches, active = _match_project_sessions(project_root)
    return {
        "ok": True,
        "session_count": len(matches),
        "session_ids": matches,
        "active_sessions": active,
    }


@app.post("/api/projects/delete")
def delete_project_sessions(payload: dict):
    """Delete every session at or below a project path.

    See _match_project_sessions() for what "below" includes.
    """
    project_root, error = _resolve_project_root(payload)
    if error:
        return error
    assert project_root is not None
    matches, active = _match_project_sessions(project_root)

    # Preflight the full set. A project delete should never become a partial
    # delete because one of its sessions happened to be running.
    if active:
        return {
            "error": "Project has active sessions; end them before deleting",
            "code": "project_has_active_sessions",
            "active_sessions": active,
        }

    for session_id in matches:
        _delete_session_files(session_id)
    _remove_favourites(set(matches))
    _invalidate_projects_cache()
    return {
        "ok": True,
        "deleted_sessions": len(matches),
        "session_ids": matches,
    }


@app.post("/api/sessions/{session_id}/rename")
def rename_session(session_id: str, payload: dict):
    """Rename a session's title.

    Writes to ``~/.osa-kiro/names.json`` — a Quarterdeck-owned sidecar that
    kiro-cli never touches.  kiro-cli replaces the whole session JSON on every
    agent turn (new inode), so any field written into that file is lost
    immediately.  The sidecar survives because it is a completely separate file.
    """
    new_title = payload.get("title", "").strip()
    if not new_title:
        return {"error": "No title provided"}
    if read_metadata(session_id) is None:
        return {"error": "Session not found"}
    try:
        _set_deck_name(session_id, new_title)
        return {"ok": True}
    except Exception as e:
        return {"error": str(e)}


def _when_session_known(session_id: str, nonce: str, fn, timeout: float = 30.0) -> None:
    """Call fn(session id) on a thread once a spawned session has its kiro id.
    The resolver keeps the dispatch nonce on the managed entry, so the match
    is exact even when several sessions start at once."""
    if session_id:
        fn(session_id)
        return
    if not nonce:
        return

    def run():
        deadline = time.time() + timeout
        while time.time() < deadline:
            managed = tmux.load_state().get("managed", {})
            sid = next((k for k, e in managed.items() if (e or {}).get("nonce") == nonce), None)
            if sid:
                fn(sid)
                return
            time.sleep(0.5)

    threading.Thread(target=run, daemon=True, name="session-known").start()


@app.post("/api/dispatch")
def dispatch_task(payload: dict):
    """Start a new kiro-cli session under tmux with an initial task."""
    task = payload.get("task", "")
    # No directory given: use the configured cwd mode (auto/last/fixed).
    cwd = payload.get("cwd") or cwd_suggestion()["path"] or str(Path.home())
    # allow_empty starts a blank interactive session — kiro-cli chat with no
    # initial prompt — so the "+" tab opens a fresh session you type into. The
    # normal launcher path still requires a task.
    allow_empty = bool(payload.get("allow_empty"))
    if not task.strip() and not allow_empty:
        return {"error": "No task provided"}

    # Prepend paste attachment references to the task (dispatch sessions read
    # files freely — no gating at session start).
    attachments = payload.get("attachments") or []
    ref_lines = []
    for att in attachments:
        att_sid = att.get("session_id") or "_unassigned"
        att_name = att.get("name", "")
        if not att_name:
            continue
        try:
            ref = paste_store.reference_line(att_sid, att_name,
                                             att.get("lines", 0),
                                             att.get("size_display", ""))
            ref_lines.append(ref)
        except (ValueError, Exception):
            pass
    if ref_lines:
        task = "\n".join(ref_lines) + "\n" + task

    # Return as soon as tmux has the process: waiting for kiro-cli to write its
    # session id took seconds and made the UI feel dead. Correlation continues
    # on a background thread, and the pending entry shows up in /api/sessions
    # immediately so the card appears at once.
    result = tmux.spawn(cwd, task=" ".join(task.split()), wait=False,
                        **_spawn_kwargs(payload, cwd=cwd))
    if not result.get("ok"):
        return {"error": result.get("error", "spawn failed")}

    nonce = result.get("nonce", "")
    session_id = result.get("session_id", "")
    # Gating asked for at dispatch is applied before correlation finishes, keyed
    # by the nonce the hook can see in the environment. Waiting for the id would
    # miss the session's first tool calls, which are the ones worth holding.
    if payload.get("gate"):
        if session_id:
            tmux.set_gate(session_id, True)
        elif nonce:
            tmux.set_pending_gate(nonce, True)
    if nonce:
        threading.Thread(
            target=tmux.resolve_pending, args=(nonce,), daemon=True
        ).start()

    # Tag the new session with the currently active profile name so the card
    # can show which account it runs under. Written asynchronously: correlation
    # may not have resolved the session_id yet, so we wait for it in a thread.
    active_profile = _fresh_active_profile()
    if active_profile:
        # Snapshot existing managed keys before this spawn completes correlation,
        # so the thread can identify the new session_id by set difference.
        managed_before = set(tmux.load_state()["managed"])
        # Capture the ARN at dispatch time so we have something more stable than
        # the profile name (names are user-editable; ARNs are not).
        active_profile_arn = ""
        try:
            meta_path = _profile_meta_path(active_profile)
            if meta_path.exists():
                active_profile_arn = json.loads(meta_path.read_text()).get("profile_arn", "")
        except Exception:
            pass

        def _tag_profile(sid: str, nonce_: str, profile: str, profile_arn: str, before: set) -> None:
            if not sid:
                # Wait for nonce→session correlation. The resolver moves the
                # pending entry to managed once it finds the session_id.
                # Polling for the nonce to leave pending state is reliable;
                # managed_sessions() has no nonce field to match against.
                deadline = time.time() + 30
                while time.time() < deadline:
                    state = tmux.load_state()
                    if nonce_ not in state["pending"]:
                        new_ids = set(state["managed"]) - before
                        if new_ids:
                            sid = next(iter(new_ids))
                        break
                    time.sleep(0.5)
            if sid:
                o = ownership.get_ownership(sid) or {}
                o["kiro_profile"] = profile
                o["kiro_profile_arn"] = profile_arn  # stable identifier; name may change
                o["spawned_at"] = time.time()  # used to mark badge unverified after a switch
                ownership.write_sidecar(sid, o)
        threading.Thread(
            target=_tag_profile, args=(session_id, nonce, active_profile, active_profile_arn, managed_before),
            daemon=True,
        ).start()

    # For V3 sessions, start an ACP observation side-channel. Uses the same
    # nonce→session_id wait pattern as _tag_profile above. A failed attach is
    # non-fatal — tmux is still the source of truth; ACP is best-effort events.
    brief = experiments.clean_brief(payload.get("experiment"))
    if brief:
        _when_session_known(session_id, nonce,
                            lambda sid: experiments.save_brief(sid, brief, cwd=cwd))

    engine = (payload.get("engine") or "").strip()
    if engine == "v3":
        def _attach_observer(sid: str, nonce_: str, cwd_: str) -> None:
            if not sid:
                deadline = time.time() + 30
                while time.time() < deadline:
                    state = tmux.load_state()
                    if nonce_ not in state["pending"]:
                        managed_ids = set(state["managed"])
                        if managed_ids:
                            sid = next(iter(managed_ids))
                        break
                    time.sleep(0.5)
            if sid:
                acp_observer.attach(sid, cwd=cwd_)
        threading.Thread(
            target=_attach_observer, args=(session_id, nonce, cwd),
            daemon=True, name=f"acp-obs-{nonce or session_id[:8]}",
        ).start()

    return {
        "ok": True, "pending": not session_id, "nonce": nonce,
        "id": session_id or None,
        "attach": tmux.attach_command(session_id) if session_id else "",
        "cwd": cwd,
        "message": f"Dispatched: {task[:50]}",
    }


def _active_profile_name() -> str:
    """Return the name of the saved profile that matches the current auth, or ''.

    Raises on SQLite errors (lock timeout) so callers can keep the last known
    name rather than treating "DB busy" as "no profile".

    Matching, most specific first:
      1. State-table ARN matches and the live tokens are the saved ones.
      2. Live tokens match some saved snapshot (a stale ARN must not outvote
         the tokens that are actually in use).
      3. State-table ARN matches and the live tokens belong to the same login
         (same SSO start_url) but were rotated by kiro-cli. The OIDC refresh
         token changes on refresh, so the fingerprint stops matching within
         the hour; without this step the active profile was "lost" every time
         kiro-cli refreshed. The snapshot is re-saved so a later switch back
         restores the current tokens, not the rotated-out ones.
    """
    if not _KIRO_AUTH_DB.exists():
        return ""
    import sqlite3 as _sqlite3
    # timeout=0.5: the DB is held by 5+ kiro processes; fail fast and let the
    # caller fall back to the cached value rather than blocking for seconds.
    con = _sqlite3.connect(str(_KIRO_AUTH_DB), timeout=0.5)
    try:
        row = con.execute(
            "SELECT value FROM state WHERE key = 'api.codewhisperer.profile'"
        ).fetchone()
    finally:
        con.close()
    live_rows: list[dict] = []
    try:
        live_rows = _dump_auth_rows()
    except Exception:
        pass
    current_fp = _token_fingerprint(live_rows) if live_rows else ""
    state_arn = ""
    if row and row[0]:
        try:
            state_arn = json.loads(row[0]).get("arn", "")
        except Exception:
            pass

    saved: list[tuple[str, dict, list[dict]]] = []
    for data_path in sorted(_PROFILES_DIR.glob("*.jsonl")):
        name = data_path.stem
        if name == "_previous":
            continue
        try:
            rows = [json.loads(line) for line in data_path.read_text().splitlines() if line.strip()]
        except Exception:
            continue
        try:
            meta = json.loads(_profile_meta_path(name).read_text())
        except Exception:
            meta = {}
        saved.append((name, meta, rows))

    arn_matches = [s for s in saved if state_arn and s[1].get("profile_arn", "") == state_arn]
    for name, meta, rows in arn_matches:
        saved_fp = meta.get("token_fingerprint", "") or _token_fingerprint(rows)
        if not current_fp or not saved_fp or saved_fp == current_fp:
            return name
    if not current_fp:
        return ""
    for name, meta, rows in saved:
        if _token_fingerprint(rows) == current_fp:
            return name
    live_url = _token_start_url(live_rows)
    if live_url:
        same_login = [s for s in arn_matches if _token_start_url(s[2]) == live_url]
        if len(same_login) == 1:
            name = same_login[0][0]
            _resave_rotated_tokens(name, same_login[0][1], live_rows)
            return name
    return ""


def _token_login(rows: list[dict]) -> dict:
    """SSO start_url and region of the kiro-cli login — no secrets."""
    for r in rows:
        if r.get("key") == "kirocli:odic:token":
            try:
                tok = json.loads(r.get("value", ""))
            except Exception:
                return {}
            return {"start_url": tok.get("start_url", "") or "", "region": tok.get("region", "") or ""}
    return {}


def _token_start_url(rows: list[dict]) -> str:
    """SSO start_url of the kiro-cli login — stable across token refreshes."""
    return _token_login(rows).get("start_url", "")


def _resave_rotated_tokens(name: str, meta: dict, rows: list[dict]) -> None:
    """Replace a profile's token snapshot after kiro-cli rotated its tokens."""
    try:
        data_path = _profile_data_path(name)
        data_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        data_path.chmod(0o600)  # contains live OAuth tokens — owner-only
        meta = dict(meta, token_fingerprint=_token_fingerprint(rows))
        _profile_meta_path(name).write_text(json.dumps(meta))
    except OSError:
        pass


def _save_live_into_snapshot(live_rows: list[dict], exclude: str = "") -> None:
    """Write the live login into the saved profile it belongs to.

    Matched by refresh-token fingerprint only — never by start_url or ARN, which
    a mixed login (one account's tokens, another's subscription) would satisfy
    for the wrong profile.
    """
    fp = _token_fingerprint(live_rows)
    if not fp:
        return
    for data_path in sorted(_PROFILES_DIR.glob("*.jsonl")):
        name = data_path.stem
        if name in ("_previous", exclude):
            continue
        try:
            rows = [json.loads(line) for line in data_path.read_text().splitlines() if line.strip()]
            meta = json.loads(_profile_meta_path(name).read_text())
        except (OSError, ValueError):
            continue
        if _token_fingerprint(rows) == fp:
            if rows != live_rows:
                _resave_rotated_tokens(name, meta, live_rows)
            return


# Last known health of each saved login: {name: {"status", "checked_at"}}.
# Kept apart from the profile files so a check never rewrites credentials it
# did not refresh.
_PROFILE_HEALTH_FILE = STATE_DIR / "profile-health.json"
_PROFILE_CHECK_INTERVAL = 600.0


def _profile_health() -> dict:
    try:
        data = json.loads(_PROFILE_HEALTH_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _record_profile_health(name: str, status: str) -> None:
    data = _profile_health()
    data[name] = {"status": status, "checked_at": time.time()}
    try:
        _atomic_write_json(_PROFILE_HEALTH_FILE, data)
    except Exception:
        pass


@app.post("/api/sessions/restart-visible")
def restart_visible_sessions(payload: dict):
    """Kill and resume all sessions whose ids are passed in the payload."""
    session_ids: list[str] = payload.get("ids", [])
    if not session_ids:
        return {"error": "No session ids provided"}
    results = {}
    for session_id in session_ids:
        try:
            meta = read_metadata(session_id)
            if not meta:
                results[session_id] = "not found"
                continue
            cwd = meta.get("cwd", "")
            if not cwd:
                results[session_id] = "no cwd"
                continue
            results[session_id] = _kill_and_resume(session_id, cwd)
            continue
        except Exception as e:
            results[session_id] = str(e)
    ok_count = sum(1 for v in results.values() if v == "ok")
    return {"ok": True, "restarted": ok_count, "results": results}


# How long a "log in again" for a saved profile waits for the login to land.
_RELOGIN_TIMEOUT = 900.0


def _is_builder_id_url(url: str) -> bool:
    """AWS Builder ID logins have no start URL of their own in the login form."""
    return not url or url.startswith("https://view.awsapps.com")


def _same_start_url(a: str, b: str) -> bool:
    if _is_builder_id_url(a) or _is_builder_id_url(b):
        return _is_builder_id_url(a) and _is_builder_id_url(b)
    return a.strip().rstrip("/").lower() == b.strip().rstrip("/").lower()


def _relogin_done_marker(name: str) -> Path:
    """Touched by the Terminal command once `kiro-cli profile` has set a subscription."""
    return STATE_DIR / f"relogin-{name}.done"


def _watch_relogin(name: str, prior_fp: str, start_url: str, moved: bool = False) -> None:
    """Wait for the new login of a profile being logged into again, then adopt it.

    `kiro-cli login` runs in a terminal, so its end is only visible as new
    tokens in the auth DB. A login to some other account is left alone.

    `moved` means the profile's account now lives at another start URL (its
    Identity Center was moved). The saved subscription belongs to the old
    instance and may be refused there, so the one picked with `kiro-cli
    profile` after the login is saved instead.
    """
    deadline = time.time() + _RELOGIN_TIMEOUT
    while time.time() < deadline:
        time.sleep(3)
        try:
            live = _dump_auth_rows()
        except Exception:
            continue  # DB busy
        fp = _token_fingerprint(live)
        if not fp or fp == prior_fp:
            continue
        if not _same_start_url(_token_start_url(live), start_url):
            return
        try:
            if moved:
                _adopt_moved_login(name, deadline)
            else:
                _adopt_relogin(name)
        except Exception:
            import logging
            logging.getLogger(__name__).warning("re-login: could not save the new login into %r", name)
        return


def _adopt_moved_login(name: str, deadline: float) -> None:
    """Save the live login and its newly picked subscription as the profile.

    Waits for the marker the Terminal command touches after `kiro-cli profile`
    succeeds. The picked subscription can be the same ARN as before, so a
    change in the state table cannot tell that the pick is done.
    """
    marker = _relogin_done_marker(name)
    while True:
        if marker.exists():
            marker.unlink(missing_ok=True)
            break
        if time.time() >= deadline:
            import logging
            logging.getLogger(__name__).warning(
                "re-login: no subscription was picked for %r; save it in Settings", name)
            return
        time.sleep(3)
    with _profile_switch_lock:
        result = save_profile({"name": name})
    if result.get("error"):
        raise RuntimeError(result["error"])
    global _active_profile_cache, _last_profile_switch_at
    _active_profile_cache = (time.time(), name)
    _last_profile_switch_at = time.time()
    _invalidate_sessions_cache()
    from . import acp_worker
    acp_worker.restart()


def _adopt_relogin(name: str) -> None:
    """Give the live login the profile's subscription and save it as that profile."""
    meta = json.loads(_profile_meta_path(name).read_text())
    state_profile = meta.get("state_profile", "")
    if not state_profile:
        return
    with _profile_switch_lock:
        con = _sqlite3.connect(str(_KIRO_AUTH_DB), timeout=5)
        try:
            con.execute("BEGIN IMMEDIATE")
            rows = [{"key": k, "value": v} for k, v in
                    con.execute("SELECT key, value FROM auth_kv").fetchall()]
            con.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                        ("api.codewhisperer.profile", state_profile))
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        _resave_rotated_tokens(name, dict(meta, saved_at=time.strftime("%Y-%m-%dT%H:%M:%S%z")), rows)
        _record_profile_health(name, kiro_oidc.VALID)
        _set_selected_profile(name)
    global _active_profile_cache, _last_profile_switch_at
    _active_profile_cache = (time.time(), name)
    _last_profile_switch_at = time.time()
    _invalidate_sessions_cache()
    from . import acp_worker
    acp_worker.restart()


@app.post("/api/kiro/login")
def kiro_login(payload: dict):
    """Trigger kiro-cli login in a terminal window.

    With `profile`, logs in again to that saved profile's account and, once the
    login lands, saves it back into the profile with its subscription — the
    fix for a profile whose saved login expired. `identity_provider` and
    `region` sent with `profile` replace the saved ones, for an account whose
    Identity Center moved to a new start URL; the login then asks for the
    subscription with `kiro-cli profile`, because the saved one belongs to
    the old instance.
    """
    # A new login is a deliberate change of account: stop re-applying the old
    # choice, or the next spawn would undo a login not yet saved as a profile.
    _set_selected_profile("")
    license_type = payload.get("license", "free")  # free | pro
    identity_provider = payload.get("identity_provider", "")
    region = payload.get("region", "")

    relogin = payload.get("profile", "")
    if relogin:
        if not isinstance(relogin, str) or relogin == "_previous" or any(c in relogin for c in "/\\"):
            return {"error": "Invalid profile name"}
        try:
            saved_rows = [json.loads(line) for line in
                          _profile_data_path(relogin).read_text().splitlines() if line.strip()]
            if not json.loads(_profile_meta_path(relogin).read_text()).get("state_profile"):
                raise ValueError("no subscription")
        except (OSError, ValueError):
            return {"error": f"Profile '{relogin}' is incomplete. Log in, then save it under that name."}
        saved_login = _token_login(saved_rows)
        saved_url = saved_login.get("start_url", "")
        start_url = (payload.get("identity_provider") or "").strip() \
            if "identity_provider" in payload else saved_url
        moved = not _same_start_url(start_url, saved_url)
        if not _is_builder_id_url(start_url):
            license_type = "pro"
            identity_provider = start_url
            region = (payload.get("region") or "").strip() if "region" in payload else ""
            region = region or saved_login.get("region", "") or "eu-central-1"
        else:
            license_type, identity_provider, region = "free", "", ""
        try:
            prior_fp = _token_fingerprint(_dump_auth_rows())
        except Exception:
            prior_fp = ""

    cmd_parts = ["kiro-cli", "login", "--license", license_type]
    if identity_provider:
        cmd_parts += ["--identity-provider", identity_provider]
    if region:
        cmd_parts += ["--region", region]

    # kiro-cli refuses to log in over a live login ("Already logged in, please
    # logout with kiro-cli logout first"). Keep the live login's newest tokens
    # in the profile it belongs to, then log out in the same Terminal command.
    try:
        live_rows = _dump_auth_rows()
    except Exception:
        live_rows = []
    if live_rows:
        _save_live_into_snapshot(live_rows)
    command = "kiro-cli logout >/dev/null 2>&1; " + " ".join(shlex.quote(p) for p in cmd_parts)
    if relogin and moved:
        marker = _relogin_done_marker(relogin)
        marker.unlink(missing_ok=True)
        command += " && kiro-cli profile && touch " + shlex.quote(str(marker))
    # Use configured terminal from settings, fall back to "terminal"
    terminal = _load_settings().get("terminal", "terminal")
    if terminal not in TERMINALS:
        terminal = "terminal"
    result = _launch_in_terminal(terminal, command, str(Path.home()))
    if relogin and not result.get("error"):
        threading.Thread(target=_watch_relogin, args=(relogin, prior_fp, start_url, moved),
                         daemon=True, name=f"relogin-{relogin}").start()
    return result


@app.post("/api/kiro/logout")
def kiro_logout():
    """Run kiro-cli logout."""
    try:
        result = subprocess.run(
            ["kiro-cli", "logout"],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode != 0:
            return {"error": result.stderr.strip() or "logout failed"}
        _set_selected_profile("")
        from . import acp_worker
        acp_worker.restart()
        return {"ok": True, "message": result.stdout.strip() or "Logged out"}
    except Exception as e:
        return {"error": str(e)}


# --- CLI binding ---
#
# Connects external kiro-cli tmux panes to Quarterdeck sessions so the user
# can send chat from the detail panel and see the CLI's idle/busy state.

from . import cli_bindings as _cli


@app.get("/api/cli/list")
def cli_list():
    """Discover all kiro-cli panes visible in tmux, with their status."""
    return {"instances": _cli.discover_cli_instances()}


@app.get("/api/cli/status/{session_id}")
def cli_status(session_id: str):
    """Return the binding + live status for a session's bound CLI pane."""
    return _cli.get_status(session_id)


@app.post("/api/cli/bind")
def cli_bind(payload: dict):
    """Bind a Quarterdeck session to a CLI tmux pane.

    Body: { "session_id": "...", "tmux_session": "..." }
    """
    session_id = payload.get("session_id", "")
    tmux_session = payload.get("tmux_session", "")
    if not session_id or not tmux_session:
        return {"ok": False, "error": "session_id and tmux_session required"}
    return _cli.bind(session_id, tmux_session)


@app.delete("/api/cli/bind/{session_id}")
def cli_unbind(session_id: str):
    """Remove the CLI binding for a session."""
    return _cli.unbind(session_id)


@app.post("/api/cli/send")
def cli_send(payload: dict):
    """Send text to the CLI pane bound to a session.

    Body: { "session_id": "...", "text": "..." }

    Returns ok=False with busy=True when the CLI is running a task, so the
    frontend can offer "New session here" instead.
    """
    session_id = payload.get("session_id", "")
    text = payload.get("text", "")
    if not session_id:
        return {"ok": False, "error": "session_id required"}
    return _cli.send(session_id, text)


# --- Concierge assistant ---

@app.post("/api/assist")
def assist(payload: dict):
    """Send a natural-language query to the concierge kiro-cli session.

    The concierge parses intent, queries Quarterdeck's own API, and returns a
    structured JSON response the command bar can render.
    """
    query_text = payload.get("query", "").strip()
    if not query_text:
        return {"type": "error", "title": "Empty query", "narrative": "Ask something.", "items": [], "actions": []}
    return concierge.query(query_text)


@app.get("/api/assist/status")
def assist_status():
    """Health check for the concierge session."""
    return concierge.status()


# --- Side chat ---

@app.post("/api/sessions/{session_id}/side-chat/open")
def side_chat_open(session_id: str):
    """Open a side chat for a session, injecting its recent transcript as frozen context."""
    # Build context from recent transcript
    transcript = read_transcript(session_id, after=-1, limit=40)
    context_lines = []
    for msg in transcript.get("messages", []):
        role = msg.get("role", "")
        text = msg.get("text", "") or ""
        if role and text:
            context_lines.append(f"[{role.upper()}]: {text[:1000]}")
    context_text = "\n\n".join(context_lines)
    if not context_text:
        # Fall back to last_output
        context_text = get_last_output(session_id) or "(no context available)"
    return side_chat.open_session(session_id, context_text)


@app.post("/api/sessions/{session_id}/side-chat/send")
def side_chat_send(session_id: str, payload: dict):
    """Send a message to the side chat."""
    text = payload.get("text", "").strip()
    if not text:
        return {"error": "empty message"}
    return side_chat.send(session_id, text)


@app.get("/api/sessions/{session_id}/side-chat/poll")
def side_chat_poll(session_id: str):
    """Poll the side chat pane state."""
    return side_chat.poll(session_id)


@app.post("/api/sessions/{session_id}/side-chat/close")
def side_chat_close(session_id: str):
    """Close (kill) the side chat for a session."""
    return side_chat.close(session_id)


@app.post("/api/sessions/{session_id}/side-chat/fork")
def side_chat_fork(session_id: str):
    """Fork the side chat into a standalone kiro-cli session.

    Task is passed as a CLI arg (the only supported input method).
    After spawn resolves we pin the display name via _set_deck_name so the
    transcript blob never leaks into the title shown in Quarterdeck.
    """
    meta = read_metadata(session_id)
    cwd = (meta or {}).get("cwd") or str(Path.home())
    # Use meta_title() — checks names.json (user renames) before kiro's own title
    base_name = meta_title(meta or {}) or (meta or {}).get("name") or "side-chat"
    import re as _re
    base_name = _re.sub(r'-\d+$', '', base_name).strip() or "side-chat"

    existing_titles = set()
    try:
        for s in list_sessions().get("sessions", []):
            t = s.get("title") or s.get("name") or ""
            existing_titles.add(t.strip())
    except Exception:
        pass

    fork_name = base_name
    n = 1
    while fork_name in existing_titles:
        fork_name = f"{base_name}-{n}"
        n += 1

    transcript = side_chat.get_transcript(session_id)
    if not transcript:
        return {"error": "No side chat transcript available"}

    # Task text: short directive first so kiro starts immediately, then context.
    # No .split() — preserve the structure so kiro reads it as a coherent brief.
    task = (
        f"You are continuing a side chat that was promoted to a full session. "
        f"Resume the work below — do NOT start over or re-investigate.\n\n"
        f"=== Conversation so far ===\n"
        f"{transcript[-4000:]}\n"
        f"=== End ===\n\n"
        f"Continue from where the conversation left off."
    )

    # wait=True so we get the session_id back and can pin the display name.
    result = tmux.spawn(cwd, task=task, wait=True)
    if result.get("ok") and result.get("session_id"):
        _set_deck_name(result["session_id"], fork_name)
        side_chat.close(session_id)
    elif result.get("ok"):
        # pending (hook-based correlation) — best effort close
        side_chat.close(session_id)
    return result


# --- Screenshots folder ---

@app.get("/api/screenshots/status")
def screenshots_status(request: Request):
    """Current screenshot watcher status."""
    if not require_local(request):
        return {"error": "local only"}
    return screenshots.status()


@app.post("/api/screenshots/configure")
def screenshots_configure(request: Request, payload: dict):
    """Set or clear the watched folder path. Starts/stops the watcher."""
    if not require_local(request):
        return {"error": "local only"}
    path = payload.get("path", "").strip()
    with _settings_lock:
        settings = _load_settings()
        if path:
            settings["screenshots_folder"] = path
        else:
            settings.pop("screenshots_folder", None)
        _save_settings(settings)
    if path:
        return screenshots.start(path)
    else:
        screenshots.stop()
        return {"ok": True, "watching": False}


@app.get("/api/screenshots/pending")
def screenshots_pending():
    """Return and clear new screenshots since last check."""
    return {"items": screenshots.pending()}


@app.get("/api/screenshots/recent")
def screenshots_recent():
    """Return last 10 screenshots (newest last), never clears."""
    return {"items": screenshots.recent()}


@app.get("/api/screenshots/recent-files")
def screenshots_recent_files(minutes: int = 5):
    """Scan watched folder for image files modified in the last N minutes."""
    return {"items": screenshots.recent_files(minutes)}


@app.get("/api/screenshots/file")
def screenshots_file(path: str):
    """Serve a screenshot file by absolute path (read-only)."""
    from fastapi.responses import FileResponse
    import mimetypes
    p = Path(path).expanduser().resolve()
    if not p.exists() or not p.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    # Only serve image files from the configured screenshots folder
    cfg_path = screenshots.configured_path()
    if not cfg_path:
        return JSONResponse({"error": "no screenshots folder configured"}, status_code=403)
    cfg_resolved = Path(cfg_path).expanduser().resolve()
    try:
        p.relative_to(cfg_resolved)
    except ValueError:
        return JSONResponse({"error": "path outside screenshots folder"}, status_code=403)
    mime, _ = mimetypes.guess_type(str(p))
    return FileResponse(str(p), media_type=mime or "image/png")


# --- A plain shell ---
#
# Each session is spawned as one command, so there was nowhere to run an
# interactive command that is not kiro-cli — `kiro login` and `kiro logout`
# above all. See backend/shell.py for why this is a singleton and why it is no
# wider than what /dispatch and `pre_command` already allow. `/input` shares the
# input rate-limit bucket; see auth._INPUT_PATH.

@app.get("/api/shell")
def shell_status():
    return shell.status()


@app.post("/api/shell/open")
def shell_open(payload: dict | None = None):
    return shell.open_shell((payload or {}).get("cwd", "~"))


@app.get("/api/shell/pane")
def shell_pane(lines: int = CAPTURE_LINES):
    lines = max(1, min(lines, MAX_CAPTURE_LINES))
    return {"pane": shell.capture(lines), **shell.status()}


@app.post("/api/shell/input")
def shell_input(payload: dict):
    text = payload.get("text", "")
    if not isinstance(text, str):
        return {"ok": False, "error": "text must be a string"}
    return shell.send_text(text, submit=payload.get("submit", True) is not False)


@app.post("/api/shell/key")
def shell_key(payload: dict):
    key = payload.get("key", "")
    return shell.send_key(key if isinstance(key, str) else "")


@app.post("/api/shell/resize")
def shell_resize(payload: dict):
    cols, rows = payload.get("cols"), payload.get("rows")
    if not isinstance(cols, int) or not isinstance(rows, int) \
       or isinstance(cols, bool) or isinstance(rows, bool) \
       or cols < 1 or rows < 1:
        return {"ok": False, "error": "cols and rows must be positive integers"}
    return shell.resize(min(cols, 500), min(rows, 200))


@app.post("/api/shell/close")
def shell_close():
    return shell.close()


# --- Multi-shell API (per-folder named sessions) ---

@app.get("/api/shells")
def shells_list():
    """List all running named shell sessions."""
    return {"shells": shell.list_shells()}


@app.post("/api/shells/open")
def shells_open(payload: dict):
    """Open (or return existing) shell for a cwd. Body: {cwd: str}"""
    return shell.open_for(payload.get("cwd", "~"))


@app.get("/api/shells/{shell_id}/pane")
def shells_pane(shell_id: str, lines: int = CAPTURE_LINES):
    lines = max(1, min(lines, MAX_CAPTURE_LINES))
    return shell.get_pane_named(shell_id, lines)


@app.post("/api/shells/{shell_id}/input")
def shells_input(shell_id: str, payload: dict):
    text = payload.get("text", "")
    if not isinstance(text, str):
        return {"ok": False, "error": "text must be a string"}
    return shell.send_text_named(shell_id, text,
                                  submit=payload.get("submit", True) is not False)


@app.post("/api/shells/{shell_id}/key")
def shells_key(shell_id: str, payload: dict):
    return shell.send_key_named(shell_id, payload.get("key", ""), raw=bool(payload.get("raw", False)))


@app.post("/api/shells/{shell_id}/resize")
def shells_resize(shell_id: str, payload: dict):
    cols, rows = payload.get("cols"), payload.get("rows")
    if not isinstance(cols, int) or not isinstance(rows, int) \
       or isinstance(cols, bool) or isinstance(rows, bool) \
       or cols < 1 or rows < 1:
        return {"ok": False, "error": "cols and rows must be positive integers"}
    return shell.resize_named(shell_id, min(cols, 500), min(rows, 200))


@app.delete("/api/shells/{shell_id}")
def shells_close(shell_id: str):
    return shell.close_named(shell_id)


# --- Right pane: the open session's working folder (read-only) ---

def _session_cwd(session_id: str) -> str:
    meta = read_metadata(session_id) or {}
    return str(Path(meta.get("cwd") or "").expanduser()) if meta.get("cwd") else ""


@app.get("/api/sessions/{session_id}/workspace")
def session_workspace(session_id: str):
    """Folder and git state of a session's working folder for the right pane."""
    cwd = _session_cwd(session_id)
    if not cwd:
        return {"error": "Session has no folder"}
    return {
        "cwd": cwd,
        "cwd_display": shorten_path(cwd),
        "exists": Path(cwd).is_dir(),
        "git": workspace.git_info(cwd),
    }


@app.get("/api/sessions/{session_id}/files")
def session_files(session_id: str, path: str = "", hidden: bool = False):
    """One level of the session's folder. `path` is relative to it and may
    not leave it."""
    cwd = _session_cwd(session_id)
    if not cwd:
        return {"error": "Session has no folder"}
    return workspace.list_dir(cwd, path, show_hidden=hidden)


# ── PTY terminal WebSocket ───────────────────────────────────────────────────
# Real PTY-backed shell for xterm.js — full ANSI/VT100, cursor, colours.
# GET /api/pty/{shell_id}/ws  (WebSocket upgrade)
#   - Binary frames FROM server: raw PTY output bytes → xterm.js writes directly
#   - Text frames FROM client:   JSON {"type":"data","data":"..."} for keystroke input
#                                JSON {"type":"resize","cols":N,"rows":N} for terminal resize
#   - Text frames FROM client:   {"type":"open","cwd":"/path"} to open/verify session

from starlette.websockets import WebSocket as StarletteWebSocket, WebSocketDisconnect
from backend import pty_shell
from backend import search as search_mod


@app.websocket("/api/pty/{shell_id}/ws")
async def pty_ws(websocket: StarletteWebSocket, shell_id: str):
    """WebSocket bridge for a PTY shell session.

    Auth: requires X-Local-Token header or 'token' query param (same as REST).
    """
    import asyncio

    # Auth check — same local token as REST endpoints.
    token_hdr = websocket.headers.get("x-local-token", "")
    token_qp = websocket.query_params.get("token", "")
    local = auth.read_local_token()
    if local:
        import hmac
        candidate = token_hdr or token_qp
        if not hmac.compare_digest(candidate, local):
            await websocket.close(code=4401)
            return

    await websocket.accept()

    # We push PTY data to the WebSocket from the reader thread using an asyncio queue.
    loop = asyncio.get_event_loop()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    def on_data(data: bytes) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, data)

    sess: pty_shell.PtySession | None = None

    async def sender():
        """Forward PTY output to the WebSocket."""
        while True:
            chunk = await queue.get()
            if chunk is None:
                break
            try:
                await websocket.send_bytes(chunk)
            except Exception:
                break

    try:
        sender_task = asyncio.ensure_future(sender())

        while True:
            try:
                msg = await asyncio.wait_for(websocket.receive_json(), timeout=30)
            except asyncio.TimeoutError:
                # Send a keep-alive (zero-length frame) so the connection stays open
                try:
                    await websocket.send_bytes(b"")
                except Exception:
                    break
                continue

            mtype = msg.get("type", "")

            if mtype == "open":
                cwd = msg.get("cwd") or str(Path.home())
                cols = int(msg.get("cols") or 220)
                rows = int(msg.get("rows") or 50)
                try:
                    sess = pty_shell.get_or_create(cwd, cols, rows)
                    sess.set_on_data(on_data)
                    await websocket.send_json({"type": "ready", "shell_id": sess.shell_id})
                except Exception as e:
                    await websocket.send_json({"type": "error", "error": str(e)})

            elif mtype == "data":
                raw = msg.get("data", "")
                if sess and isinstance(raw, str):
                    sess.write(raw.encode("utf-8", errors="replace"))

            elif mtype == "resize":
                cols = int(msg.get("cols") or 80)
                rows = int(msg.get("rows") or 24)
                if sess:
                    sess.resize(cols, rows)

            elif mtype == "close":
                break

    except (WebSocketDisconnect, Exception):
        pass
    finally:
        if sess:
            sess.set_on_data(None)
        queue.put_nowait(None)
        try:
            await asyncio.wait_for(sender_task, timeout=1)
        except Exception:
            pass


@app.get("/api/assist/activity")
def assist_activity():
    """Get the concierge's current pane activity for live status display."""
    if not concierge.is_alive():
        return {"activity": "Starting assistant…", "tools": []}
    
    pane = concierge._capture(25)
    
    # Extract API calls the concierge is making to Quarterdeck
    lines = pane.strip().split('\n')
    api_calls = []
    is_thinking = False
    
    for line in lines:
        line = line.strip()
        # Skip empty lines and JSON output
        if not line or line.startswith('{') or line.startswith('"') or line.startswith('['):
            continue
        
        # Look for curl calls to Quarterdeck API
        if ('● Shell' in line or '● shell' in line) and 'curl' in line and f'127.0.0.1:{PORT}' in line:
            match = re.search(r'/api/([a-z_/-]+)', line)
            if match:
                endpoint = match.group(1).split('?')[0].split('"')[0]
                api_calls.append(f"/api/{endpoint}")
        
        # Check for thinking indicator
        if '◔' in line:
            is_thinking = True
    
    # Deduplicate
    seen = set()
    unique_calls = []
    for call in api_calls:
        if call not in seen:
            seen.add(call)
            unique_calls.append(call)
    
    # Build response
    if unique_calls:
        activity = f"Querying {unique_calls[-1]}"
        tools = [{"type": "api", "detail": c} for c in unique_calls[-3:]]
    elif is_thinking:
        activity = "Thinking…"
        tools = []
    else:
        activity = "Processing…"
        tools = []
    
    return {"activity": activity, "tools": tools}


# --- audit trail ---

@app.get("/api/audit")
def get_audit(limit: int = 200, kind: str = "", session: str = ""):
    """Recent audit records, newest first.

    Readable remotely on purpose: the phone is where approvals are answered, so
    it is also where "what did I just allow" gets asked. The records carry no
    secret — the token is redacted at write time, not at read time, so there is
    nothing here that a client holding a valid token should not see.
    """
    limit = max(1, min(int(limit or 200), 2000))
    return {"records": audit.read(limit=limit, kind=kind, session=session),
            **audit.stats()}


@app.post("/api/audit/enabled")
def set_audit_enabled(payload: dict | None = None):
    """Turn recording on or off, in the setting and in the hook's flag file."""
    payload = payload or {}
    on = bool(payload.get("enabled", True))
    # Through the one serialised read-modify-write path, like every other
    # setting: two clients toggling at once must not lose one of the changes.
    try:
        with _settings_lock:
            settings = _load_settings()
            settings[audit.SETTINGS_KEY] = on
            _save_settings(settings)
    except OSError:
        return {"error": "Could not save that setting"}
    # The hook reads a file, not the settings, so the two have to be moved
    # together or the shell hook keeps writing after the switch says it stopped.
    audit.set_enabled(on)
    return {"ok": True, **audit.stats()}


@app.post("/api/assist/restart")
def assist_restart():
    """Kill and respawn the concierge session."""
    concierge.kill()
    ok = concierge.ensure_alive()
    return {"ok": ok, **concierge.status()}


@app.post("/api/assist/stop")
def assist_stop():
    """Kill the concierge session without respawning. Disabling is a settings key."""
    concierge.kill()
    return {"ok": True, **concierge.status()}


# --- Snapshot persistence ---
# Both live in ~/.osa-kiro, imported rather than rebuilt here: computing the path
# from `__file__` put them inside the .app bundle, where a reinstall deletes them
# and a read-only bundle refuses the write. See config for the whole story.

_snapshots_lock = threading.RLock()
_settings_lock = threading.RLock()
_favourites_lock = threading.RLock()


def _load_snapshots() -> list:
    """Return snapshot collections in the legacy flat shape for the frontend.

    Shape: [{id, name, date, time, sessions:[{id, name, title, cwd}]}]
    Each snapshot collection (source=snapshot) becomes one entry.
    """
    colls = _collections.load_collections()
    result = []
    for c in colls:
        if c.get("source") != "snapshot":
            continue
        # Parse date/time from created_at for display
        ts = c.get("created_at", "")
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(ts).astimezone()
            date_str = dt.strftime("%b %-d")
            time_str = dt.strftime("%I:%M %p").lstrip("0")
        except Exception:
            date_str = ""
            time_str = ""
        sessions = [
            {
                "id": m.get("session_id"),
                "name": Path(m.get("cwd") or "").name or m.get("session_id", "")[:8],
                "title": m.get("title") or "",
                "cwd": m.get("cwd") or "",
            }
            for m in c.get("members", [])
            if m.get("session_id")
        ]
        result.append({
            "id": c["id"],
            "name": c.get("name", ""),
            "date": date_str,
            "time": time_str,
            "sessions": sessions,
        })
    # Most recent first
    result.sort(key=lambda x: x.get("id", ""), reverse=True)
    return result


def _save_snapshots(data: list):
    # No-op: snapshots are now created directly as collections via /api/collections.
    # Kept for backward compat — the frontend's saveSnapshots effect still fires
    # but nothing needs to be written (collections.json is the source of truth).
    pass


@app.get("/api/snapshots")
def get_snapshots():
    return {"snapshots": _load_snapshots()}


@app.post("/api/snapshots")
def save_snapshots(payload: dict):
    snapshots = payload.get("snapshots", [])
    _save_snapshots(snapshots)
    return {"ok": True, "count": len(snapshots)}


def _load_settings() -> dict:
    # Reads SETTINGS_FILE through this module's own name rather than calling
    # config.read_settings(), so tests that repoint the file still repoint it.
    # concierge.py uses the config helper because it cannot import this module.
    # Parsed once per change (cached_json) and handed out as a copy, since
    # callers update the dict and pass it to _save_settings.
    with _settings_lock:
        return cached_json(SETTINGS_FILE, {})


def _save_settings(data: dict):
    with _settings_lock:
        _atomic_write_json(SETTINGS_FILE, data)


@app.get("/api/settings")
def get_settings():
    return _load_settings()


@app.post("/api/settings")
def save_settings(payload: dict):
    with _settings_lock:
        settings = _load_settings()
        settings.update(payload)
        _save_settings(settings)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Client preferences — UI state that must survive WKWebView process restarts.
# WKWebView batches localStorage writes and may drop them on fast close.
# This file-backed store is written synchronously on every update.
# ---------------------------------------------------------------------------
from .config import CLIENT_PREFS_FILE as _CLIENT_PREFS_FILE
_prefs_lock = threading.Lock()

def _load_prefs() -> dict:
    try:
        return json.loads(_CLIENT_PREFS_FILE.read_text())
    except Exception:
        return {}

@app.get("/api/prefs")
def get_prefs():
    return _load_prefs()

@app.post("/api/prefs")
async def set_prefs(request: Request):
    """Merge patch: POST {"key": value} to set individual keys."""
    body = await request.json()
    with _prefs_lock:
        prefs = _load_prefs()
        prefs.update(body)
        _atomic_write_json(_CLIENT_PREFS_FILE, prefs)
    return {"ok": True}


# --- Kiro CLI profile switching ---
# Profiles are snapshots of the auth_kv table in kiro-cli's SQLite DB.
# This lets users save multiple logins (Identity Center accounts, Builder ID)
# and switch between them without re-authenticating each time.

import sqlite3 as _sqlite3

_KIRO_AUTH_DB = Path.home() / "Library" / "Application Support" / "kiro-cli" / "data.sqlite3"
_PROFILES_DIR = Path.home() / ".kiro" / "profiles"
_PROFILES_DIR.mkdir(parents=True, exist_ok=True)


def _profile_meta_path(name: str) -> Path:
    return _PROFILES_DIR / f"{name}.meta.json"


def _profile_data_path(name: str) -> Path:
    return _PROFILES_DIR / f"{name}.jsonl"


def _dump_auth_rows() -> list[dict]:
    """Read all rows from auth_kv as a list of {key, value} dicts."""
    if not _KIRO_AUTH_DB.exists():
        return []
    con = _sqlite3.connect(str(_KIRO_AUTH_DB), timeout=0.5)  # fail fast — DB is heavily contended
    try:
        rows = con.execute("SELECT key, value FROM auth_kv").fetchall()
        return [{"key": k, "value": v} for k, v in rows]
    finally:
        con.close()


def _restore_auth_rows(rows: list[dict]) -> None:
    """Replace auth_kv content with the given rows."""
    con = _sqlite3.connect(str(_KIRO_AUTH_DB), timeout=5)
    try:
        con.execute("DELETE FROM auth_kv")
        for row in rows:
            con.execute("INSERT INTO auth_kv (key, value) VALUES (?, ?)", (row["key"], row["value"]))
        con.commit()
    finally:
        con.close()


def _token_fingerprint(rows: list[dict]) -> str:
    """Return a stable fingerprint for a set of auth rows.

    Uses a hash of the refresh_token (stable across access_token rotations)
    from the kirocli:odic:token key. Falls back to hashing the full access_token.
    This is unique per Identity Center account/role even when the start_url is identical.
    """
    import hashlib
    keys = {r["key"]: r["value"] for r in rows}
    token_key = "kirocli:odic:token"
    if token_key not in keys:
        return ""
    try:
        tok = json.loads(keys[token_key])
        # refresh_token survives access_token rotation — prefer it
        secret = tok.get("refresh_token") or tok.get("access_token", "")
        if not secret:
            return ""
        # Use first 16 chars of sha256 — enough to distinguish, not a full credential
        return hashlib.sha256(secret.encode()).hexdigest()[:16]
    except Exception:
        return ""


def _current_profile_identity() -> dict:
    """Run kiro-cli whoami and parse the output."""
    try:
        result = subprocess.run(
            ["kiro-cli", "whoami"],
            capture_output=True, text=True, timeout=10,
        )
        lines = result.stdout.strip().splitlines()
        email = ""
        provider = lines[0] if lines else "unknown"
        profile_arn = ""
        for i, line in enumerate(lines):
            if line.lower().startswith("email:"):
                email = line.split(":", 1)[1].strip()
            if line.startswith("arn:"):
                profile_arn = line.strip()
        return {"email": email, "provider": provider, "profile_arn": profile_arn}
    except Exception:
        return {"email": "unknown", "provider": "unknown", "profile_arn": ""}


@app.get("/api/profiles")
def list_profiles():
    """List all saved profiles with metadata."""
    profiles = []
    health = _profile_health()
    for meta_path in sorted(_PROFILES_DIR.glob("*.meta.json")):
        name = meta_path.stem.removesuffix(".meta")
        data_path = _profile_data_path(name)
        if not data_path.exists():
            continue
        if name == "_previous":
            continue
        try:
            meta = json.loads(meta_path.read_text())
        except Exception:
            meta = {}
        try:
            login = _token_login([json.loads(line) for line in data_path.read_text().splitlines() if line.strip()])
        except Exception:
            login = {}
        start_url = login.get("start_url", "")
        if start_url.startswith("https://view.awsapps.com"):
            start_url = ""  # AWS Builder ID — login form's blank-URL path
        profiles.append({
            "name": name,
            "start_url": start_url,
            "region": login.get("region", ""),
            "email": meta.get("email", "?"),
            "provider": meta.get("provider", "?"),
            "profile_arn": meta.get("profile_arn", ""),
            "saved_at": meta.get("saved_at", ""),
            "health": health.get(name, {}).get("status", ""),
        })
    return {"profiles": profiles}


@app.post("/api/profiles/check")
def check_profiles(payload: dict | None = None):
    """Check that each saved login other than the live one can still refresh.

    A refresh that works is written back into the profile, so a later switch
    starts from a fresh token. Throttled: a profile checked in the last ten
    minutes is skipped unless `force` is set.
    """
    force = bool((payload or {}).get("force"))
    if not _profile_switch_lock.acquire(blocking=False):
        return {"health": {k: v.get("status", "") for k, v in _profile_health().items()}}
    try:
        try:
            live_fp = _token_fingerprint(_dump_auth_rows())
        except Exception:
            live_fp = ""
        known = _profile_health()
        now = time.time()
        for data_path in sorted(_PROFILES_DIR.glob("*.jsonl")):
            name = data_path.stem
            if name == "_previous":
                continue
            if not force and now - known.get(name, {}).get("checked_at", 0) < _PROFILE_CHECK_INTERVAL:
                continue
            try:
                rows = [json.loads(line) for line in data_path.read_text().splitlines() if line.strip()]
                meta = json.loads(_profile_meta_path(name).read_text())
            except (OSError, ValueError):
                continue
            if live_fp and _token_fingerprint(rows) == live_fp:
                # kiro-cli owns the live login and refreshes it itself; a
                # refresh from here could race it. It works if it is in use.
                _record_profile_health(name, kiro_oidc.VALID)
                continue
            status, refreshed = kiro_oidc.check(rows)
            if refreshed:
                _resave_rotated_tokens(name, meta, refreshed)
            _record_profile_health(name, status)
    finally:
        _profile_switch_lock.release()
    return {"health": {k: v.get("status", "") for k, v in _profile_health().items()}}


@app.get("/api/profiles/current")
def current_profile():
    """Return the currently active identity."""
    active_name = _fresh_active_profile()
    selected = _selected_profile()
    # The live login no longer matches the chosen profile (a running session of
    # another account refreshed into it). Keep naming the choice — the next
    # session re-applies it — and say that it drifted.
    drift = bool(selected and active_name != selected)
    if drift:
        active_name = selected
    elif not active_name:
        # Nothing chosen through Quarterdeck yet: the subscription ARN is only
        # written by a switch (token refreshes leave it alone), so the profile
        # it names is the best guess at what was chosen last.
        guess = _profile_by_state_arn()
        if guess:
            active_name, drift = guess, True
    info = {}
    if active_name:
        try:
            info = json.loads(_profile_meta_path(active_name).read_text())
        except (OSError, ValueError):
            pass
    if not info:
        info = _current_profile_identity()
    return {
        "email": info.get("email", ""),
        "provider": info.get("provider", ""),
        "profile_arn": info.get("profile_arn", ""),
        "active_profile": active_name or None,
        "drift": drift,
        # True when the name is only a guess from the subscription ARN: nothing
        # is re-applied until a profile is picked once.
        "guessed": drift and not selected,
    }


@app.post("/api/profiles/save")
def save_profile(payload: dict):
    """Save the current auth state as a named profile."""
    name = payload.get("name", "").strip()
    if not name or name == "_previous":
        return {"error": "Invalid profile name"}
    if "/" in name or "\\" in name:
        return {"error": "Profile name cannot contain slashes"}
    rows = _dump_auth_rows()
    if not rows:
        return {"error": "No auth data found — are you logged in?"}
    # Write data
    data_path = _profile_data_path(name)
    data_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    data_path.chmod(0o600)  # contains live OAuth tokens — owner-only
    # Write metadata — include fingerprint, profile_arn, and the full state
    # profile entry so switch_profile can restore the exact ARN kiro-cli needs.
    info = _current_profile_identity()
    state_profile = ""
    if _KIRO_AUTH_DB.exists():
        try:
            import sqlite3 as _sqlite3
            con = _sqlite3.connect(str(_KIRO_AUTH_DB), timeout=5)
            row = con.execute("SELECT value FROM state WHERE key='api.codewhisperer.profile'").fetchone()
            if row:
                state_profile = row[0]
            con.close()
        except Exception:
            pass
    # Capture the model entitlement list at save time — the only moment when
    # this profile is definitely active and its entitlements are available.
    try:
        current_models = list(available_models(force=True))
    except Exception:
        current_models = []
    meta = {
        "email": info["email"],
        "provider": info["provider"],
        "profile_arn": info.get("profile_arn", ""),
        "state_profile": state_profile,
        "token_fingerprint": _token_fingerprint(rows),
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "models": current_models,
        "models_refreshed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    _profile_meta_path(name).write_text(json.dumps(meta))
    _set_selected_profile(name)  # saving the live login is choosing it
    _record_profile_health(name, kiro_oidc.VALID)  # it is the login in use
    return {"ok": True, "email": info["email"]}


_profile_switch_lock = threading.Lock()


@app.post("/api/profiles/switch")
def switch_profile(payload: dict):
    """Commit credentials and subscription together, or leave both unchanged."""
    name = payload.get("name", "")
    if not isinstance(name, str) or not name.strip() or name.strip() == "_previous" or any(c in name for c in "/\\"):
        return {"error": "Invalid profile name"}
    name = name.strip()
    if not _profile_switch_lock.acquire(blocking=False):
        return {"error": "Another profile switch is in progress. Please retry shortly."}
    try:
        return _switch_profile(name)
    except Exception:
        # Do not include SQLite values or credential-file contents in errors.
        return {"error": "Could not switch profiles. Your previous login is unchanged. Please retry."}
    finally:
        _profile_switch_lock.release()


def _switch_profile(name: str) -> dict:
    data_path = _profile_data_path(name)
    if not data_path.exists():
        return {"error": f"Profile '{name}' not found"}
    try:
        rows = [json.loads(line) for line in data_path.read_text().splitlines() if line.strip()]
        meta = json.loads(_profile_meta_path(name).read_text())
        if not rows or any(not isinstance(r, dict) or not isinstance(r.get("key"), str)
                           or not isinstance(r.get("value"), str) for r in rows):
            raise ValueError("Invalid credentials")
        if len({r["key"] for r in rows}) != len(rows) or not _token_fingerprint(rows):
            raise ValueError("Missing token")
        state_profile = meta.get("state_profile", "")
        profile_arn = meta.get("profile_arn", "")
        if state_profile:
            saved_state = json.loads(state_profile)
            arn = saved_state.get("arn", "")
            if profile_arn and arn != profile_arn:
                raise ValueError("Conflicting subscription metadata")
            profile_arn = arn
        elif profile_arn:
            return {"error": f"Profile '{name}' is missing its saved subscription details. Log in to that account and save it again. No changes were made."}
        if not profile_arn:
            return {"error": f"Profile '{name}' is missing its subscription. Log in to that account and save the profile again. No changes were made."}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"error": f"Profile '{name}' is incomplete or damaged. Log in to that account and save it again. No changes were made."}

    # Make sure the saved login still works before it replaces the live one.
    # A dead refresh token is only discovered at kiro-cli's next refresh, which
    # then drops the shared login and takes every running session down with it.
    # The live login is kiro-cli's own and is never refreshed from here.
    warning = ""
    try:
        live_fp = _token_fingerprint(_dump_auth_rows())
    except Exception:
        live_fp = ""
    if _token_fingerprint(rows) != live_fp:
        health, refreshed = kiro_oidc.check(rows)
        _record_profile_health(name, health)
        if health == kiro_oidc.EXPIRED:
            return {"error": f"The login saved in '{name}' has expired. Log in to that account "
                             "and save the profile again. No changes were made.",
                    "expired": True}
        if refreshed:
            rows = refreshed
            _resave_rotated_tokens(name, meta, rows)
        elif health == kiro_oidc.UNKNOWN:
            warning = (f"Could not confirm the login in '{name}' is still valid (offline?). "
                       "If sessions lose their login, log in to that account again.")

    if not _KIRO_AUTH_DB.exists():
        return {"error": "Kiro login database was not found. Log in first."}
    con = _sqlite3.connect(str(_KIRO_AUTH_DB), timeout=3)
    try:
        # Serializes switches across dev/stable processes too. A failed state
        # write rolls back the credential write in this same transaction.
        con.execute("BEGIN IMMEDIATE")
        current_rows = [{"key": k, "value": v} for k, v in
                        con.execute("SELECT key, value FROM auth_kv").fetchall()]
        row = con.execute("SELECT value FROM state WHERE key='api.codewhisperer.profile'").fetchone()
        current_state = row[0] if row else ""
        try:
            current_arn = json.loads(current_state).get("arn", "")
        except (ValueError, AttributeError):
            current_arn = ""
        same_tokens = _token_fingerprint(rows) == _token_fingerprint(current_rows)
        unchanged = same_tokens and current_arn == profile_arn
        if not unchanged:
            if current_rows:
                # Keep the outgoing profile's own copy current, not only
                # _previous: switching back then restores today's login rather
                # than whatever was saved when the profile was created.
                _save_live_into_snapshot(current_rows, exclude=name)
                prev_path = _profile_data_path("_previous")
                prev_path.write_text("\n".join(json.dumps(r) for r in current_rows) + "\n")
                prev_path.chmod(0o600)
                _profile_meta_path("_previous").write_text(json.dumps({"state_profile": current_state}))
            if not same_tokens:
                con.execute("DELETE FROM auth_kv")
                con.executemany("INSERT INTO auth_kv (key, value) VALUES (?, ?)",
                                [(r["key"], r["value"]) for r in rows])
            con.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                        ("api.codewhisperer.profile", state_profile))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    global _active_profile_cache, _last_profile_switch_at
    _active_profile_cache = (time.time(), name)
    _set_selected_profile(name)
    if not unchanged:
        _last_profile_switch_at = time.time()
        _invalidate_sessions_cache()
        # The summary worker still holds the old login and would write it back
        # over the one just restored on its next token refresh.
        from . import acp_worker
        acp_worker.restart()
    # Saved entitlements make switching immediate; options can discover models
    # lazily if this old snapshot does not contain a model list.
    from . import config as cfg
    models = meta.get("models")
    cfg._models_cache = ((time.time(), tuple(models)) if isinstance(models, list)
                         and models and all(isinstance(m, str) for m in models) else None)
    return {"ok": True, "name": name, "active_profile": name,
            "email": meta.get("email", ""), "provider": meta.get("provider", ""),
            "profile_arn": profile_arn, "unchanged": unchanged,
            "state_profile_written": True, **({"warning": warning} if warning else {})}


# The profile the user chose last. kiro-cli keeps one login for every process,
# and a running session from another account writes its refreshed token back
# into it — an hour after a switch the live login can be account A's tokens with
# account B's subscription, matching no saved profile. Remembering the choice
# lets the UI keep naming it, and lets a new session get it back.
_SELECTED_PROFILE_FILE = STATE_DIR / "selected-profile.json"


def _selected_profile() -> str:
    try:
        name = json.loads(_SELECTED_PROFILE_FILE.read_text()).get("name", "")
    except (OSError, ValueError, AttributeError):
        return ""
    return name if name and _profile_data_path(name).exists() else ""


def _set_selected_profile(name: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        _SELECTED_PROFILE_FILE.write_text(json.dumps({"name": name, "at": time.time()}))
    except OSError:
        pass


def _profile_by_state_arn() -> str:
    """The saved profile whose subscription ARN is the live one, or ''."""
    try:
        con = _sqlite3.connect(str(_KIRO_AUTH_DB), timeout=0.5)
        try:
            row = con.execute(
                "SELECT value FROM state WHERE key = 'api.codewhisperer.profile'").fetchone()
        finally:
            con.close()
        arn = json.loads(row[0]).get("arn", "") if row and row[0] else ""
    except Exception:
        return ""
    if not arn:
        return ""
    for meta_path in sorted(_PROFILES_DIR.glob("*.meta.json")):
        name = meta_path.name.removesuffix(".meta.json")
        if name == "_previous":
            continue
        try:
            if json.loads(meta_path.read_text()).get("profile_arn") == arn:
                return name
        except (OSError, ValueError):
            continue
    return ""


def _live_login_is_new() -> bool:
    """True when the live login's start URL belongs to no saved profile.

    Drift comes from a running session writing back the refreshed login of a
    saved account, so its start URL is a saved one. A start URL no profile has
    can only come from a deliberate new login. Raises when the DB is busy.
    """
    live_url = _token_start_url(_dump_auth_rows())
    if not live_url:
        return False
    for data_path in _PROFILES_DIR.glob("*.jsonl"):
        if data_path.stem == "_previous":
            continue
        try:
            rows = [json.loads(line) for line in data_path.read_text().splitlines() if line.strip()]
        except (OSError, ValueError):
            continue
        if _same_start_url(_token_start_url(rows), live_url):
            return False
    return True


def _ensure_selected_profile() -> None:
    """Re-apply the chosen profile if the live login drifted away from it.

    Runs before every spawn: kiro-cli reads its login once at start, so this is
    the moment that decides which account the new session works under.
    """
    selected = _selected_profile()
    if not selected:
        return
    # Known dead: re-applying it would only hand every session an unusable
    # login. Wait for a fresh login or for the next check to clear it.
    seen = _profile_health().get(selected, {})
    if (seen.get("status") == kiro_oidc.EXPIRED
            and time.time() - seen.get("checked_at", 0) < _PROFILE_CHECK_INTERVAL):
        return
    try:
        if _active_profile_name() == selected:
            return
        if _live_login_is_new():
            # A login made by hand in a terminal (e.g. at a moved Identity
            # Center's new start URL). Re-applying would throw it away.
            _set_selected_profile("")
            return
    except Exception:
        return  # DB busy — do not guess
    if not _profile_switch_lock.acquire(blocking=False):
        return
    try:
        _switch_profile(selected)
    finally:
        _profile_switch_lock.release()


tmux.PRE_SPAWN_HOOKS.append(_ensure_selected_profile)


@app.post("/api/profiles/delete")
def delete_profile(payload: dict):
    """Delete a saved profile."""
    name = payload.get("name", "").strip()
    if not name or name == "_previous":
        return {"error": "Invalid profile name"}
    data_path = _profile_data_path(name)
    meta_path = _profile_meta_path(name)
    if not data_path.exists():
        return {"error": f"Profile '{name}' not found"}
    data_path.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)
    return {"ok": True}


# --- Remote access ---

# Holds the subprocess handle when we spawned the remote listener ourselves.
_remote_process: subprocess.Popen | None = None
_remote_lock = threading.Lock()
_remote_server: None = None  # kept for compat; proxy mode doesn't use it
_remote_thread: threading.Thread | None = None


def _start_proxy(ts_ip: str) -> None:
    """TCP proxy: listen on ts_ip:REMOTE_PORT, forward to localhost:PORT.

    Used instead of a second uvicorn in the frozen app — sharing a FastAPI
    app object across two event loops causes deadlocks under load.
    """
    import socket, select, threading as _t

    proxy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proxy_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        proxy_sock.bind((ts_ip, REMOTE_PORT))
    except OSError:
        return  # already bound
    proxy_sock.listen(32)
    proxy_sock.settimeout(1.0)

    def _pipe(src, dst):
        try:
            while True:
                r, _, _ = select.select([src], [], [], 0.5)
                if r:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
        except Exception:
            pass
        finally:
            for s in (src, dst):
                try: s.close()
                except Exception: pass

    def _handle(client):
        try:
            backend = socket.create_connection(("127.0.0.1", PORT), timeout=5)
            _t.Thread(target=_pipe, args=(client, backend), daemon=True).start()
            _t.Thread(target=_pipe, args=(backend, client), daemon=True).start()
        except Exception:
            try: client.close()
            except Exception: pass

    while True:
        try:
            client, _ = proxy_sock.accept()
            _t.Thread(target=_handle, args=(client,), daemon=True).start()
        except socket.timeout:
            if getattr(threading.current_thread(), '_stop_proxy', False):
                break
        except Exception:
            break
    try: proxy_sock.close()
    except Exception: pass


LAUNCHAGENT_LABEL = "com.osa-kiro.remote"
LAUNCHAGENT_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHAGENT_LABEL}.plist"


def _tailscale_ip() -> str:
    # The packaged app runs with a minimal PATH that may not include
    # /usr/local/bin. Try known locations before giving up.
    candidates = [
        "tailscale",
        "/usr/local/bin/tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/tailscale",
    ]
    for cmd in candidates:
        try:
            r = subprocess.run([cmd, "ip", "-4"], capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                ip = r.stdout.strip().split("\n")[0]
                if ip:
                    return ip
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return ""


def _uvicorn_cmd() -> list[str]:
    """Return a command prefix that can run uvicorn as a subprocess.

    In the packaged .app there is no `uvicorn` on PATH — it is bundled as a
    Python module, not a CLI. We need to find a Python binary that has uvicorn
    importable and use `python -m uvicorn` instead. Candidates in preference
    order:
      1. The Python that is running us right now (sys.executable) — works in
         dev where sys.executable is the venv python.
      2. The Python framework binary shipped inside the .app bundle.
      3. `uvicorn` on PATH as a last resort (works in dev if the venv is active).
    """
    import sys
    import shutil

    # In a PyInstaller bundle sys.executable is the Quarterdeck binary itself,
    # which cannot run -m uvicorn. Detect that case via sys.frozen.
    if not getattr(sys, "frozen", False):
        # Dev environment: sys.executable is the venv python.
        return [sys.executable, "-m", "uvicorn"]

    # Bundled app: look for the Python framework binary next to the bundle.
    bundle_dir = Path(sys.executable).parent.parent  # .../Quarterdeck.app/Contents
    candidates = [
        bundle_dir / "Frameworks" / "python3.14",
        bundle_dir / "Resources" / "python3.14",
    ]
    for p in candidates:
        if p.is_file() and os.access(p, os.X_OK):
            return [str(p), "-m", "uvicorn"]

    # Last resort: hope uvicorn is on PATH (works if launched from a shell).
    uvicorn_bin = shutil.which("uvicorn")
    if uvicorn_bin:
        return [uvicorn_bin]
    return ["uvicorn"]  # will raise FileNotFoundError if missing — caller handles it


def _remote_running() -> bool:
    global _remote_process, _remote_thread
    with _remote_lock:
        if _remote_thread and _remote_thread.is_alive():
            return True
        if _remote_process and _remote_process.poll() is None:
            return True
    # Detect any listener actually bound to the Tailscale address on our port.
    # This is the authoritative check — a process is running only if the socket
    # exists. _launchagent_loaded() alone is not sufficient: the agent may be
    # installed but the socket not yet bound (e.g. after a Stop that unloaded it).
    ts_ip = _tailscale_ip()
    if ts_ip:
        try:
            r = subprocess.run(
                ["lsof", "-i", f"TCP@{ts_ip}:{REMOTE_PORT}", "-sTCP:LISTEN", "-t"],
                capture_output=True, text=True, timeout=3,
            )
            if r.stdout.strip():
                return True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
    return False


def _launchagent_loaded() -> bool:
    try:
        r = subprocess.run(["launchctl", "list", LAUNCHAGENT_LABEL],
                           capture_output=True, text=True, timeout=3)
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _battery_state() -> dict:
    """Whether the Mac is on battery and battery percentage.

    On battery, caffeinate's sleep assertion is ignored and the Mac will sleep
    with the lid closed — making it unreachable. Worth showing in the UI.
    """
    try:
        r = subprocess.run(
            ["pmset", "-g", "batt"], capture_output=True, text=True, timeout=3)
        if r.returncode != 0:
            return {}
        output = r.stdout
        on_battery = "'Battery Power'" in output
        # Parse percentage: "99%; charging" or "99%; discharging"
        import re as _re
        match = _re.search(r"(\d+)%", output)
        percent = int(match.group(1)) if match else None
        return {"on_battery": on_battery, "percent": percent}
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {}


@app.get("/api/remote/status")
def remote_status(request: Request):
    """Tailscale address, token presence, running state, LaunchAgent state."""
    if not require_local(request):
        return {"error": "local only"}
    ts_ip = _tailscale_ip()
    token = auth.read_token()
    port = REMOTE_PORT
    # Battery state: on battery means sleep assertion is ignored and the Mac
    # will sleep with the lid closed, making it unreachable.
    battery = _battery_state()
    remote_info = auth.last_remote_request_info()
    return {
        "tailscale_ip": ts_ip,
        "tailscale_up": bool(ts_ip),
        "token_set": bool(token),
        "token_masked": (token[:4] + "…" + token[-4:]) if len(token) >= 8 else ("set" if token else ""),
        "running": _remote_running(),
        "launchagent_installed": LAUNCHAGENT_PLIST.exists(),
        "launchagent_loaded": _launchagent_loaded(),
        "url": f"http://{ts_ip}:{port}/app/" if ts_ip else "",
        "port": port,
        "on_battery": battery.get("on_battery"),
        "battery_percent": battery.get("percent"),
        "last_remote_at": remote_info["last_remote_at"],
        "last_remote_ip": remote_info["last_remote_ip"],
    }


@app.post("/api/remote/start")
def remote_start(request: Request):
    """Spawn a remote uvicorn listener on the Tailscale address."""
    global _remote_process, _remote_server, _remote_thread
    if not require_local(request):
        return {"error": "local only"}
    ts_ip = _tailscale_ip()
    if not ts_ip:
        return {"error": "Tailscale is not up — no IPv4 address found"}
    token = auth.read_token()
    if not token:
        token = auth.generate_token()
        auth.write_token(token)
    with _remote_lock:
        # Already running in-thread?
        if _remote_thread and _remote_thread.is_alive():
            return {"ok": True, "already_running": True, "url": f"http://{ts_ip}:{REMOTE_PORT}/app/"}
        # Already running as subprocess?
        if _remote_process and _remote_process.poll() is None:
            return {"ok": True, "already_running": True, "url": f"http://{ts_ip}:{REMOTE_PORT}/app/"}

        import sys
        env = {**os.environ, "OSA_KIRO_TOKEN": token}

        if getattr(sys, "frozen", False):
            # Packaged app: use the TCP proxy (see _start_proxy above).
            _remote_server = None
            _remote_thread = threading.Thread(
                target=_start_proxy, args=(ts_ip,), daemon=True, name="remote-proxy")
            _remote_thread.start()
        else:
            # Dev/repo install: spawn a subprocess so caffeinate keeps the Mac awake.
            _remote_process = subprocess.Popen(
                ["caffeinate", "-si",
                 *_uvicorn_cmd(), "backend.api:app",
                 "--host", ts_ip, "--port", str(REMOTE_PORT)],
                cwd=str(Path(__file__).parent.parent),
                env=env,
            )
    s = _load_settings(); s["remote-autostart"] = True; _save_settings(s)
    return {"ok": True, "url": f"http://{ts_ip}:{REMOTE_PORT}/app/", "token_masked": token[:4] + "…" + token[-4:]}


@app.post("/api/remote/stop")
def remote_stop(request: Request):
    """Stop the remote listener — whether started by the app or externally."""
    global _remote_process, _remote_server, _remote_thread
    if not require_local(request):
        return {"error": "local only"}

    # Persist intent BEFORE any kill so a crash mid-stop cannot leave
    # remote-autostart=True and have the lifespan hook restart the listener.
    s = _load_settings(); s["remote-autostart"] = False; _save_settings(s)

    stopped = False

    # Unload the LaunchAgent first so launchd does not respawn the listener
    # the moment we kill it. Silent if not installed.
    if _launchagent_loaded():
        try:
            subprocess.run(
                ["launchctl", "unload", str(LAUNCHAGENT_PLIST)],
                capture_output=True, timeout=5,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

    with _remote_lock:
        # Stop thread-based proxy (packaged app).
        if _remote_thread and _remote_thread.is_alive():
            _remote_thread._stop_proxy = True  # type: ignore[attr-defined]
            _remote_thread = None
            stopped = True
        # Stop thread-based uvicorn server (legacy path).
        if _remote_server:
            _remote_server.should_exit = True
            _remote_server = None
            _remote_thread = None
            stopped = True
        # Kill subprocess (dev/repo caffeinate+uvicorn).
        if _remote_process:
            _remote_process.terminate()
            _remote_process = None
            stopped = True

    # Kill any *other* process bound to the Tailscale address on our port.
    # Exclude our own PID — the proxy socket is owned by this process and
    # lsof would otherwise return our own PID, causing a self-SIGTERM.
    our_pid = os.getpid()
    ts_ip = _tailscale_ip()
    if ts_ip:
        try:
            r = subprocess.run(
                ["lsof", "-ti", f"TCP@{ts_ip}:{REMOTE_PORT}", "-sTCP:LISTEN"],
                capture_output=True, text=True, timeout=3,
            )
            for pid_str in r.stdout.strip().split():
                try:
                    pid = int(pid_str)
                    if pid == our_pid:
                        continue
                    os.kill(pid, 15)  # SIGTERM
                    stopped = True
                except (ValueError, OSError):
                    pass
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

    return {"ok": True, "stopped": stopped}


@app.get("/api/remote/token")
def get_remote_token(request: Request):
    """Return token info + QR code data URI for the phone setup screen."""
    if not require_local(request):
        return {"error": "local only"}
    token = auth.read_token()
    if not token:
        return {"token_set": False, "qr": None}
    ts_ip = _tailscale_ip()
    url = f"http://{ts_ip}:{REMOTE_PORT}/app/" if ts_ip else ""
    # Auto-login URL: scanning this QR logs the phone in immediately, no manual
    # entry. It carries a single-use code rather than the token — a URL is
    # written to the phone's history and this server's access log, and the token
    # is long-lived and shared, so it must not be the thing in the query string.
    # The code expires in two minutes, so the QR is only good while it is on
    # screen; reopening this panel mints a fresh one.
    login_url = ""
    if ts_ip:
        code = auth.mint_exchange_code()
        login_url = f"http://{ts_ip}:{REMOTE_PORT}/login?c={code}&next=/app/"
    qr_data = _make_qr_svg(login_url) if login_url else ""
    return {
        "token_set": True,
        "token_masked": token[:4] + "…" + token[-4:],
        "token": token,
        "url": url,
        "login_url": login_url,
        "qr_svg": qr_data,
    }


@app.post("/api/remote/rotate")
def rotate_token(request: Request):
    """Generate a new token. All existing sessions are logged out."""
    if not require_local(request):
        return {"error": "local only"}
    new_token = auth.generate_token()
    auth.write_token(new_token)
    return {"ok": True, "token_masked": new_token[:4] + "…" + new_token[-4:]}


@app.post("/api/remote/launchagent/install")
def launchagent_install(request: Request):
    """Write a LaunchAgent plist so remote serving survives a reboot."""
    if not require_local(request):
        return {"error": "local only"}
    import sys
    if getattr(sys, "frozen", False):
        # In the packaged app there is no separate uvicorn binary to run via
        # LaunchAgent. Remote serving auto-restarts via the remote-autostart
        # setting instead. The LaunchAgent approach only works for source installs.
        return {"error": "LaunchAgent not supported in the packaged app — remote access auto-restarts with Quarterdeck instead. Start Quarterdeck at login via System Settings → General → Login Items."}
    ts_ip = _tailscale_ip()
    if not ts_ip:
        return {"error": "Tailscale is not up"}
    project_dir = str(Path(__file__).parent.parent)
    python = str(Path(project_dir) / "venv" / "bin" / "python3")
    if not Path(python).exists():
        python = "python3"
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LAUNCHAGENT_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>caffeinate</string><string>-si</string>
    <string>uvicorn</string><string>backend.api:app</string>
    <string>--host</string><string>{ts_ip}</string>
    <string>--port</string><string>{REMOTE_PORT}</string>
  </array>
  <key>WorkingDirectory</key><string>{project_dir}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:{Path(project_dir) / "venv" / "bin"}</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{REMOTE_LOG}</string>
  <key>StandardErrorPath</key><string>{REMOTE_LOG}</string>
</dict>
</plist>"""
    LAUNCHAGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
    LAUNCHAGENT_PLIST.write_text(plist)
    # A KeepAlive agent that crash-loops appends a traceback per restart, so
    # start it against a log of a known size rather than whatever was there.
    rotate_if_big(REMOTE_LOG, REMOTE_LOG_MAX_BYTES)
    subprocess.run(["launchctl", "load", str(LAUNCHAGENT_PLIST)], capture_output=True)
    return {"ok": True, "path": str(LAUNCHAGENT_PLIST)}


@app.post("/api/remote/launchagent/uninstall")
def launchagent_uninstall(request: Request):
    """Stop and remove the LaunchAgent."""
    if not require_local(request):
        return {"error": "local only"}
    subprocess.run(["launchctl", "unload", str(LAUNCHAGENT_PLIST)], capture_output=True)
    try:
        LAUNCHAGENT_PLIST.unlink()
    except FileNotFoundError:
        pass
    return {"ok": True}


def _make_qr_svg(text: str) -> str:
    """Generate a minimal QR code SVG without external dependencies.

    Uses the `qrcode` library if available, otherwise returns an empty string.
    The endpoint still works without it — the UI hides the QR element.
    """
    try:
        import qrcode  # type: ignore
        import qrcode.image.svg  # type: ignore
        import io
        factory = qrcode.image.svg.SvgPathImage
        img = qrcode.make(text, image_factory=factory, box_size=6)
        buf = io.BytesIO()
        img.save(buf)
        return buf.getvalue().decode("utf-8")
    except Exception:
        return ""


# --- Per-device tokens ---

from . import devices as _devices


@app.get("/api/devices")
def list_devices(request: Request):
    """List all registered device tokens (masked)."""
    if not require_local(request):
        return {"error": "local only"}
    return {"devices": _devices.list_devices()}


@app.post("/api/devices")
def create_device(request: Request, payload: dict):
    """Create a new device token. Returns the full token once."""
    if not require_local(request):
        return {"error": "local only"}
    name = payload.get("name", "unnamed")
    result = _devices.create_device(name)
    if "error" in result:
        return result
    return {"ok": True, **result}


@app.post("/api/devices/{device_id}/revoke")
def revoke_device(device_id: str, request: Request):
    """Revoke a device token by its id."""
    if not require_local(request):
        return {"error": "local only"}
    return _devices.revoke_device(device_id)


@app.post("/api/devices/{device_id}/rename")
def rename_device(device_id: str, request: Request, payload: dict):
    """Rename a device."""
    if not require_local(request):
        return {"error": "local only"}
    name = payload.get("name", "")
    if not name.strip():
        return {"error": "Name cannot be empty"}
    return _devices.rename_device(device_id, name)


# --- Favourites ---
# Backed by the "Favourites" collection (source=favourites) in collections.json.
# The legacy favourites.json is read once by _migrate_legacy() in collections.py
# on first load, then left in place as a backup.

def _load_favourites() -> list:
    """Return favourites as the legacy flat list [{id, title, cwd, ...}]."""
    coll = _collections.get_favourites_collection()
    if coll is None:
        return []
    return [
        {
            "id": m.get("session_id"),
            "title": m.get("title") or "",
            "cwd": m.get("cwd") or "",
            "name": Path(m.get("cwd") or "").name,
        }
        for m in coll.get("members", [])
        if m.get("session_id")
    ]


def _save_favourites(data: list):
    """Persist a flat favourites list back into the Favourites collection."""
    coll = _collections.ensure_favourites_collection()
    coll_id = coll["id"]
    members = [
        {
            "session_id": f.get("id"),
            "cwd": f.get("cwd"),
            "title": f.get("title"),
            "agent": None,
            "model": None,
            "prompt": None,
        }
        for f in data
        if f.get("id")
    ]
    with _collections._lock:
        collections = _collections.load_collections()
        for c in collections:
            if c["id"] == coll_id:
                c["members"] = members
                c["updated_at"] = _collections._now_iso()
                _collections.save_collections(collections)
                break


def _remove_favourites(session_ids: set[str]) -> None:
    """Remove several sessions without exposing a read-modify-write race."""
    if not session_ids:
        return
    with _favourites_lock:
        favs = [
            favourite for favourite in _load_favourites()
            if favourite.get("id") not in session_ids
        ]
        _save_favourites(favs)


@app.get("/api/favourites")
def get_favourites():
    # Derive the display path on read rather than migrating the file: entries
    # written before cwd_display existed would otherwise render as full paths.
    return {
        "favourites": [
            {**fav, "cwd_display": shorten_path(fav.get("cwd", "") or "")}
            for fav in _load_favourites()
        ]
    }


@app.post("/api/favourites")
def save_favourites(payload: dict):
    _save_favourites(payload.get("favourites", []))
    return {"ok": True}


@app.post("/api/favourites/add")
def add_favourite(payload: dict):
    session_id = payload.get("id", "")
    if not session_id:
        return {"error": "No id"}
    meta = read_metadata(session_id)
    if not meta:
        return {"error": "Session not found"}
    with _favourites_lock:
        favs = _load_favourites()
        # Don't duplicate
        if any(f.get("id") == session_id for f in favs):
            return {"ok": True, "message": "Already favourited"}
        favs.append({
            "id": session_id,
            "title": clean_title(meta.get("title", "Untitled"), session_id),
            "cwd": meta.get("cwd", ""),
            "cwd_display": shorten_path(meta.get("cwd", "")),
            "name": Path(meta.get("cwd", "")).name,
        })
        _save_favourites(favs)
    return {"ok": True}


@app.post("/api/favourites/remove")
def remove_favourite(payload: dict):
    session_id = payload.get("id", "")
    _remove_favourites({session_id})
    return {"ok": True}


@app.post("/api/favourites/purge-stale")
def purge_stale_favourites():
    """Remove favourites whose cwd no longer exists on disk."""
    with _favourites_lock:
        favs = _load_favourites()
        stale = {f["id"] for f in favs if f.get("cwd") and not Path(f["cwd"]).exists()}
        if stale:
            _remove_favourites(stale)
    return {"ok": True, "removed": len(stale)}


# --- Collections ---

from . import collections as _collections


def _enrich_members(collection: dict) -> dict:
    """Annotate each member with availability status."""
    c = dict(collection)
    c["members"] = list(c.get("members", []))
    for m in c["members"]:
        sid = m.get("session_id")
        if not sid:
            m["availability"] = "recipe"
        elif read_metadata(sid):
            lock = read_lock(sid)
            m["availability"] = "active" if (lock and is_process_alive(lock.get("pid", 0))) else "done"
        else:
            m["availability"] = "missing"
    return c


def _remove_from_all_collections(session_ids: set) -> None:
    """Remove deleted sessions from every collection they appear in."""
    if not session_ids:
        return
    collections = _collections.load_collections()
    changed = False
    for c in collections:
        before = len(c.get("members", []))
        c["members"] = [
            m for m in c.get("members", [])
            if m.get("session_id") not in session_ids
        ]
        if len(c["members"]) < before:
            c["updated_at"] = _collections._now_iso()
            changed = True
    if changed:
        _collections.save_collections(collections)


@app.get("/api/collections")
def list_collections():
    """List all collections (no availability annotation — use /enriched for that)."""
    return {"collections": _collections.load_collections()}


@app.get("/api/collections/enriched")
def list_collections_enriched():
    """List all collections with member availability annotations."""
    colls = _collections.load_collections()
    return {"collections": [_enrich_members(c) for c in colls]}


@app.get("/api/collections/{collection_id}")
def get_one_collection(collection_id: str):
    """Get a single collection by ID."""
    c = _collections.get_collection(collection_id)
    if not c:
        return {"error": "Collection not found"}
    return {"collection": c}


@app.get("/api/collections/{collection_id}/enriched")
def get_collection_enriched(collection_id: str):
    """Get a single collection with member availability annotations."""
    c = _collections.get_collection(collection_id)
    if not c:
        return {"error": "Collection not found"}
    return {"collection": _enrich_members(c)}


@app.post("/api/collections")
def create_collection(payload: dict):
    """Create a new collection."""
    name = payload.get("name", "").strip()
    if not name:
        return {"error": "Name is required"}
    source = payload.get("source", "manual")
    members = payload.get("members", [])
    meta = payload.get("meta")
    c = _collections.create_collection(name, source=source, members=members, meta=meta)
    return {"ok": True, "collection": c}


@app.post("/api/collections/{collection_id}/rename")
def rename_collection(collection_id: str, payload: dict):
    name = payload.get("name", "").strip()
    if not name:
        return {"error": "Name is required"}
    c = _collections.rename_collection(collection_id, name)
    if not c:
        return {"error": "Collection not found"}
    return {"ok": True, "collection": c}


@app.delete("/api/collections/{collection_id}")
def delete_collection(collection_id: str):
    if _collections.delete_collection(collection_id):
        return {"ok": True}
    return {"error": "Collection not found"}


@app.post("/api/collections/{collection_id}/members")
def add_collection_member(collection_id: str, payload: dict):
    """Add a member (session or recipe) to a collection."""
    member = {
        "session_id": payload.get("session_id"),
        "cwd": payload.get("cwd"),
        "title": payload.get("title"),
        "agent": payload.get("agent"),
        "model": payload.get("model"),
        "prompt": payload.get("prompt"),
    }
    c = _collections.add_member(collection_id, member)
    if not c:
        return {"error": "Collection not found"}
    return {"ok": True, "collection": c}


@app.post("/api/collections/{collection_id}/members/remove")
def remove_collection_member(collection_id: str, payload: dict):
    """Remove a member by session_id."""
    session_id = payload.get("session_id", "")
    if not session_id:
        return {"error": "session_id is required"}
    c = _collections.remove_member(collection_id, session_id)
    if not c:
        return {"error": "Collection not found"}
    return {"ok": True, "collection": c}


@app.post("/api/collections/{collection_id}/reorder")
def reorder_collection(collection_id: str, payload: dict):
    ids = payload.get("session_ids") or payload.get("ids", [])
    if not ids:
        return {"error": "session_ids is required"}
    c = _collections.reorder_members(collection_id, ids)
    if not c:
        return {"error": "Collection not found"}
    return {"ok": True, "collection": c}


@app.post("/api/collections/{collection_id}/start")
def start_collection(collection_id: str):
    """Spawn sessions for members that aren't running."""
    c = _collections.get_collection(collection_id)
    if not c:
        return {"error": "Collection not found"}
    started = []
    failed = []
    for m in c.get("members", []):
        sid = m.get("session_id")
        cwd = m.get("cwd")
        # Skip already-running sessions
        if sid:
            lock = read_lock(sid)
            if lock and is_process_alive(lock.get("pid", 0)):
                continue
        # Need a cwd to spawn
        if not cwd:
            if sid:
                meta = read_metadata(sid)
                cwd = meta.get("cwd") if meta else None
            if not cwd:
                failed.append({"session_id": sid, "reason": "no cwd"})
                continue
        # Spawn or resume
        kwargs = {}
        if m.get("agent"):
            kwargs["agent"] = m["agent"]
        if m.get("model"):
            kwargs["model"] = m["model"]
        if sid:
            result = tmux.spawn(cwd, resume_id=sid, **kwargs)
        else:
            result = tmux.spawn(cwd, **kwargs)
        if result.get("ok"):
            started.append({"session_id": sid or result.get("id"), "cwd": cwd})
        else:
            failed.append({"session_id": sid, "reason": result.get("error", "spawn failed")})
    return {"ok": True, "started": started, "failed": failed}


# --- Archive search ---
# --- Stats ---
_stats_jsonl_lock = threading.Lock()
_stats_jsonl_cache: dict[str, dict] = {}


def _stats_jsonl_counts(path: Path, mtime: float, size: int) -> dict:
    """Assistant messages and tool uses in one transcript, cached by mtime and size."""
    key = str(path)
    with _stats_jsonl_lock:
        hit = _stats_jsonl_cache.get(key)
        if hit and hit["mtime"] == mtime and hit["size"] == size:
            return hit
    messages = 0
    tools: dict[str, int] = {}
    try:
        with open(path) as f:
            for line in f:
                if '"AssistantMessage"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get("kind") != "AssistantMessage":
                    continue
                messages += 1
                for block in entry.get("data", {}).get("content", []):
                    if isinstance(block, dict) and block.get("kind") == "toolUse":
                        name = block.get("data", {}).get("name", "")
                        tools[name] = tools.get(name, 0) + 1
    except OSError:
        pass
    result = {"mtime": mtime, "size": size, "messages": messages, "tools": tools}
    with _stats_jsonl_lock:
        _stats_jsonl_cache[key] = result
    return result


def _project_of(cwd: str) -> tuple[str | None, str | None]:
    """(project name, project folder) for a session folder, for Stats."""
    if "/PROJECTS/" in cwd:
        parts = cwd.split("/")
        idx = parts.index("PROJECTS")
        for i in range(idx + 1, min(idx + 4, len(parts))):
            if parts[i] not in ("PERSONAL", "PORSCHE", "ACTUAL", "RESEARCH", ""):
                return parts[i], "/".join(parts[:i+1])
    elif "Obsidian" in cwd:
        return "Obsidian Vault", cwd
    elif cwd:
        return Path(cwd).name, cwd
    return None, None


_stats_results: dict[tuple, dict] = {}
_stats_results_lock = threading.Lock()
_stats_refreshing: set[tuple] = set()
STATS_MAX_AGE = 60


@app.get("/api/stats")
def get_stats(period: str = "all", date_from: str = "", date_to: str = ""):
    """Session statistics. Answers from the last result for these arguments;
    one older than STATS_MAX_AGE is refreshed in the background, so the page
    opens at once and shows fresh figures on its next visit. Computing takes
    about 1 s, the first call after launch included: the archive index loads
    from its saved file. With no saved index it parses every session file
    first (16 to 40 s)."""
    key = (period, date_from, date_to)
    with _stats_results_lock:
        hit = _stats_results.get(key)
        stale = hit is not None and time.time() - hit["ts"] > STATS_MAX_AGE
        start = stale and key not in _stats_refreshing
        if start:
            _stats_refreshing.add(key)
    if hit is None:
        return _stats_refresh(key)
    if start:
        threading.Thread(target=_stats_refresh, args=(key,), daemon=True, name="stats-refresh").start()
    return hit["data"]


def _stats_refresh(key: tuple) -> dict:
    try:
        data = _compute_stats(*key)
        with _stats_results_lock:
            _stats_results[key] = {"data": data, "ts": time.time()}
        return data
    finally:
        with _stats_results_lock:
            _stats_refreshing.discard(key)


def _compute_stats(period: str = "all", date_from: str = "", date_to: str = ""):
    """Compute session statistics from all session files."""
    from collections import Counter
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    # Determine date range
    range_start = None
    range_end = None
    if period == "7d":
        range_start = now - timedelta(days=7)
    elif period == "30d":
        range_start = now - timedelta(days=30)
    elif period == "90d":
        range_start = now - timedelta(days=90)
    elif period == "custom" and date_from:
        try:
            range_start = datetime.fromisoformat(date_from + "T00:00:00+00:00")
        except:
            pass
        if date_to:
            try:
                range_end = datetime.fromisoformat(date_to + "T23:59:59+00:00")
            except:
                pass

    if not SESSIONS_DIR.exists():
        return {"total_sessions": 0}

    total = 0
    home = str(Path.home())

    projects_sessions = Counter()
    projects_messages = Counter()
    projects_cwd = {}  # project_name → full cwd path
    months = Counter()
    weekdays = Counter()
    tools = Counter()
    message_count = 0
    session_durations = []
    longest_sessions = []
    empty_sessions = []
    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    extract_project = _project_of

    # Metadata comes from the archive index, which re-reads a session file only
    # when its mtime or size changed. Reading all 5000+ files took about 4 s.
    names = _load_names()
    entries = {e["id"]: e for e in _archive_snapshot() if e.get("format") == "v1"}
    jsonl_sizes = {}
    for f in SESSIONS_DIR.glob("*.jsonl"):
        try:
            st = f.stat()
        except OSError:
            continue
        jsonl_sizes[f.stem] = (st.st_mtime, st.st_size)

    for session_id, e in entries.items():
        try:
            cwd = e["cwd"]
            created = e["created_at"] or ""
            updated = e["updated_at"] or ""
            title = names.get(session_id) or e["title"] or "Untitled"

            # Date range filter
            if range_start or range_end:
                if not created:
                    continue
                try:
                    dt_created = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    if range_start and dt_created < range_start:
                        continue
                    if range_end and dt_created > range_end:
                        continue
                except:
                    continue

            total += 1
            proj_name, proj_path = extract_project(cwd)
            if proj_name:
                projects_sessions[proj_name] += 1
                if proj_path and proj_name not in projects_cwd:
                    projects_cwd[proj_name] = proj_path

            if created:
                try:
                    dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    months[dt.strftime("%Y-%m")] += 1
                    weekdays[day_names[dt.weekday()]] += 1
                except:
                    pass

            # Duration
            dur_min = 0
            if created and updated:
                try:
                    dt1 = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    dt2 = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                    dur_min = (dt2 - dt1).total_seconds() / 60
                    if 0 < dur_min < 1440:
                        session_durations.append(dur_min)
                        longest_sessions.append({"id": session_id, "title": title[:60], "cwd": cwd, "cwd_display": shorten_path(cwd), "duration_min": round(dur_min)})
                except:
                    pass

            # Detect empty sessions (no jsonl or tiny jsonl)
            if jsonl_sizes.get(session_id, (0, 0))[1] < 100:
                empty_sessions.append({"id": session_id, "title": title[:60], "cwd": cwd, "cwd_display": shorten_path(cwd), "created_at": created[:10] if created else ""})
        except:
            continue

    # Sort longest sessions
    longest_sessions.sort(key=lambda s: s["duration_min"], reverse=True)
    longest_sessions = longest_sessions[:10]

    # Count messages per project from JSONL files
    monthly_messages = Counter()
    recent = sorted(jsonl_sizes.items(), key=lambda kv: kv[1][0], reverse=True)[:100]
    for session_id, (mtime, size) in recent:
        try:
            if size > 2_000_000:
                continue
            e = entries.get(session_id)
            if not e:
                continue
            cwd = e["cwd"]
            created = e["created_at"] or ""

            # Apply same date filter to message counting
            if range_start or range_end:
                if not created:
                    continue
                try:
                    dt_created = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    if range_start and dt_created < range_start:
                        continue
                    if range_end and dt_created > range_end:
                        continue
                except:
                    continue

            session_month = created[:7] if created else ""
            proj_name, _ = extract_project(cwd)
            counts = _stats_jsonl_counts(SESSIONS_DIR / f"{session_id}.jsonl", mtime, size)
            msg_in_session = counts["messages"]
            message_count += msg_in_session
            tools.update(counts["tools"])
            if proj_name:
                projects_messages[proj_name] += msg_in_session
            if session_month:
                monthly_messages[session_month] += msg_in_session
        except:
            continue

    avg_duration = sum(session_durations) / len(session_durations) if session_durations else 0

    # Build top projects with messages and paths
    top_projects = []
    for name, msg_count in projects_messages.most_common(10):
        top_projects.append({
            "name": name,
            "messages": msg_count,
            "sessions": projects_sessions.get(name, 0),
            "cwd": projects_cwd.get(name, ""),
            "cwd_display": shorten_path(projects_cwd.get(name, "")),
        })

    return {
        "total_sessions": total,
        "avg_duration_min": round(avg_duration, 1),
        "messages_sampled": message_count,
        "top_projects": top_projects,
        "monthly_activity": sorted(months.items())[-6:],
        "monthly_messages": sorted(monthly_messages.items())[-6:],
        "weekday_activity": [[d, weekdays.get(d, 0)] for d in day_names],
        "top_tools": tools.most_common(10),
        "longest_sessions": longest_sessions,
        "empty_sessions": empty_sessions[:20],
    }


# --- Cleanup / Zombie detection ---
@app.get("/api/cleanup/preview")
def preview_cleanup():
    """
    Identify zombie sessions:
    - 0-1 turns AND <5 min duration → auto-archive candidates
    - Inactive >24h (has lock but process dead, or idle >24h) → prompt to close
    Returns lists for preview before deletion.
    """
    from datetime import datetime, timezone, timedelta

    if not SESSIONS_DIR.exists():
        return {"zombies": [], "stale": [], "summary": {}}

    now = datetime.now(timezone.utc)
    zombies = []  # 0-1 turns, <5 min
    stale = []    # inactive >24h

    # Retention setting: sessions older than this many days are stale
    settings = _load_settings()
    retention_days = settings.get("retention-days")
    retention_hours = retention_days * 24 if isinstance(retention_days, (int, float)) and retention_days > 0 else None

    for json_file in SESSIONS_DIR.glob("*.json"):
        session_id = json_file.stem
        meta = read_metadata(session_id)
        if not meta:
            continue

        created = meta.get("created_at", "")
        updated = meta.get("updated_at", "")
        title = clean_title(meta.get("title", "Untitled"), session_id)
        cwd = meta.get("cwd", "")

        # Calculate duration
        dur_min = 0
        if created and updated:
            try:
                dt1 = datetime.fromisoformat(created.replace("Z", "+00:00"))
                dt2 = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                dur_min = (dt2 - dt1).total_seconds() / 60
            except:
                pass

        # Count turns from JSONL
        jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
        turn_count = 0
        if jsonl_path.exists():
            try:
                with open(jsonl_path) as f:
                    for line in f:
                        try:
                            entry = json.loads(line)
                            if entry.get("kind") == "Prompt":
                                turn_count += 1
                        except:
                            continue
            except:
                pass

        # Check if active (has live process)
        lock_data = read_lock(session_id)
        is_active = lock_data and is_process_alive(lock_data.get("pid", 0))

        # Skip active sessions
        if is_active:
            # But check if idle >24h (or retention threshold, whichever is shorter)
            stale_threshold = min(24, retention_hours) if retention_hours else 24
            if updated:
                try:
                    dt_updated = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                    hours_idle = (now - dt_updated).total_seconds() / 3600
                    if hours_idle > stale_threshold:
                        stale.append({
                            "id": session_id,
                            "title": title[:60],
                            "cwd": cwd,
                            "cwd_display": shorten_path(cwd),
                            "turns": turn_count,
                            "duration_min": round(dur_min),
                            "hours_idle": round(hours_idle),
                            "reason": "idle_24h",
                        })
                except:
                    pass
            continue

        # Zombie detection: 0-1 turns AND <5 min duration
        if turn_count <= 1 and dur_min < 5:
            zombies.append({
                "id": session_id,
                "title": title[:60],
                "cwd": cwd,
                "cwd_display": shorten_path(cwd),
                "turns": turn_count,
                "duration_min": round(dur_min, 1),
                "created_at": created[:10] if created else "",
                "reason": "one_shot",
            })
        # Retention check: sessions older than retention_days
        elif retention_hours and updated:
            try:
                dt_updated = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                hours_old = (now - dt_updated).total_seconds() / 3600
                if hours_old > retention_hours:
                    stale.append({
                        "id": session_id,
                        "title": title[:60],
                        "cwd": cwd,
                        "cwd_display": shorten_path(cwd),
                        "turns": turn_count,
                        "duration_min": round(dur_min),
                        "hours_idle": round(hours_old),
                        "reason": f"older_than_{retention_days}d",
                    })
            except:
                pass

    paste_bytes = paste_store.storage_bytes()
    return {
        "zombies": zombies,
        "stale": stale,
        "paste_bytes": paste_bytes,
        "paste_size_display": paste_store._fmt_bytes(paste_bytes),
        "summary": {
            "zombie_count": len(zombies),
            "stale_count": len(stale),
            "total_cleanable": len(zombies) + len(stale),
        }
    }


@app.post("/api/cleanup/apply")
def apply_cleanup(payload: dict):
    """
    Delete specified sessions.
    payload: { "session_ids": ["id1", "id2", ...] }
    """
    session_ids = payload.get("session_ids", [])
    deleted = []
    failed = []

    for session_id in session_ids:
        try:
            # V3 session: delete the sess_<uuid>/ directory
            if v3mod.is_v3_session(session_id):
                d = v3mod.session_dir(session_id)
                if d and d.exists():
                    import shutil as _shutil
                    _shutil.rmtree(str(d))
                    deleted.append(session_id)
                else:
                    failed.append({"id": session_id, "reason": "not_found"})
                continue

            # Don't delete active sessions
            lock_data = read_lock(session_id)
            if lock_data and is_process_alive(lock_data.get("pid", 0)):
                failed.append({"id": session_id, "reason": "still_active"})
                continue

            # Delete all session files
            for ext in (".json", ".jsonl", ".lock", ".history"):
                p = SESSIONS_DIR / f"{session_id}{ext}"
                if p.exists():
                    p.unlink()
            deleted.append(session_id)
        except Exception as e:
            failed.append({"id": session_id, "reason": str(e)})

    _remove_favourites(set(deleted))
    if deleted:
        _invalidate_projects_cache()
    # Sweep expired paste files alongside session cleanup
    paste_store.sweep()
    return {"deleted": deleted, "failed": failed, "count": len(deleted)}


# --- Organize: usage-pattern-driven auto-archive ----------------------------

def _is_captain_session(sess: dict) -> bool:
    """True if a session belongs to Captain/Crew rather than the human.

    Uses the same signals the grid uses to hide these behind the 🧭 Captain
    toggle: the machine owns them, so they should not be swept up by an
    archive pass aimed at the user's own chats.
    """
    if sess.get("control") == "crew":
        return True
    if sess.get("owner") and sess.get("owner") != "human":
        return True
    cwd = sess.get("cwd") or ""
    if is_hidden_session(cwd, sess.get("title") or ""):
        return True
    title = sess.get("title") or sess.get("name") or ""
    settings = _load_settings()
    prefixes = settings.get("hidden-title-prefixes", ["You are Bosun"]) or []
    return any(title.startswith(p) for p in prefixes)


def _count_prompts(session_id: str) -> int:
    """Count user turns (Prompt entries) in a session's JSONL. Cheap tail read."""
    jsonl_path = SESSIONS_DIR / f"{session_id}.jsonl"
    if not jsonl_path.exists():
        return 0
    n = 0
    try:
        with open(jsonl_path, "rb") as f:
            for line in f:
                # Substring test avoids json.loads on every line of a big log.
                if b'"Prompt"' in line:
                    try:
                        if json.loads(line).get("kind") == "Prompt":
                            n += 1
                    except Exception:
                        continue
    except OSError:
        pass
    return n


def _organize_score(sess: dict, now, turns: int) -> tuple[float, str]:
    """Score a session by keep-importance from its usage pattern.

    Higher score = more worth keeping alive. Returns (score, reason) where
    reason is a short human-readable explanation the UI shows so the user can
    judge and give feedback on the heuristic.

    Signals:
    - recency of last activity  (recent = likely to be resumed → keep)
    - span of use (first→last)  (used over several days = ongoing work → keep)
    - conversation depth        (more turns = more invested → keep)
    - idle staleness            (untouched for days → archive)
    """
    from datetime import datetime

    def _parse(ts):
        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            return None

    created = _parse(sess.get("created_at"))
    updated = _parse(sess.get("updated_at")) or created

    idle_h = None
    if updated:
        idle_h = max(0.0, (now - updated).total_seconds() / 3600.0)
    span_h = None
    if created and updated:
        span_h = max(0.0, (updated - created).total_seconds() / 3600.0)

    score = 0.0
    bits = []

    # 1. Recency of last activity — the strongest keep signal.
    if idle_h is None:
        score += 1.0
    elif idle_h < 6:
        score += 5.0
        bits.append("active in the last few hours")
    elif idle_h < 24:
        score += 3.5
        bits.append("used today")
    elif idle_h < 72:
        score += 1.5
        bits.append(f"last touched {round(idle_h/24)}d ago")
    elif idle_h < 24 * 7:
        score += 0.3
        bits.append(f"idle {round(idle_h/24)}d")
    else:
        score -= 1.0
        bits.append(f"idle {round(idle_h/24)}d — likely finished")

    # 2. Span of use: a session touched across several days is repeated,
    #    ongoing work rather than a one-shot — worth keeping.
    if span_h is not None and span_h > 24 and (idle_h is None or idle_h < 24 * 3):
        score += 2.0
        bits.append(f"ongoing over {round(span_h/24)}d")
    elif span_h is not None and span_h < 0.5 and turns <= 1:
        score -= 1.5
        bits.append("one-shot, never revisited")

    # 3. Conversation depth.
    if turns >= 15:
        score += 1.5
        bits.append(f"{turns} turns of work")
    elif turns >= 5:
        score += 0.6
        bits.append(f"{turns} turns")
    elif turns <= 1:
        score -= 0.5

    reason = "; ".join(bits) if bits else "no clear usage signal"
    return score, reason


@app.get("/api/organize/preview")
def organize_preview(keep: int = 5, include_captain: bool = False):
    """Score the sessions on the grid by usage pattern and preselect which to
    archive, keeping the most important ones alive.

    "Archiving" a session here means ending its process (kill) — it stays in
    the Archive view and can be resumed, so the action is reversible.

    Query param `keep` bounds how many sessions stay alive (clamped 3..7).

    Response:
      {
        "keep": N,
        "keep_sessions":    [ {id,title,cwd_display,status,turns,idle_hours,score,reason,decision} ],
        "archive_sessions": [ ... same shape, decision="archive" ],
        "summary": {"eligible": M, "keep_count": K, "archive_count": A}
      }
    Sessions that need the user (awaiting-approval, error), that are still
    thinking/running, that are favourites, or that Quarterdeck cannot end are
    never proposed for archiving.
    """
    from datetime import datetime, timezone

    keep = max(3, min(7, int(keep) if isinstance(keep, (int, float, str)) and str(keep).lstrip("-").isdigit() else 5))
    now = datetime.now(timezone.utc)

    with _sessions_cache_lock:
        listing = _sessions_cache.get("data")
    if not listing:
        listing = _refresh_sessions_cache()
    if not listing:
        return {"keep": keep, "keep_sessions": [], "archive_sessions": [],
                "summary": {"eligible": 0, "keep_count": 0, "archive_count": 0},
                "retry": True}
    all_sessions = listing.get("sessions", [])

    fav_ids = {f.get("id") for f in _load_favourites()}

    # Statuses that mean "do not touch": the user is mid-flight or being asked.
    BUSY = {"thinking", "running", "awaiting-approval", "error"}
    # Only sessions Quarterdeck can end belong in the proposal. Foreign/starting
    # sessions and internal ones are left alone.
    ARCHIVABLE_CONTROL = {"managed", "acp", "archived", "foreign"}

    scored = []
    protected = []  # kept alive for a reason other than score (shown, not scored)
    captain_skipped = 0

    for s in all_sessions:
        sid = s.get("id")
        if not sid:
            continue
        # Captain/Crew sessions are machine-owned. Leave them out by default so
        # an archive pass only touches the user's own chats; include_captain=1
        # opts them back in.
        if not include_captain and _is_captain_session(s):
            captain_skipped += 1
            continue
        status = s.get("status", "")
        control = s.get("control", "")
        turns = _count_prompts(sid)

        base = {
            "id": sid,
            "title": (s.get("title") or s.get("name") or "Untitled")[:80],
            "cwd_display": s.get("cwd_display", ""),
            "status": status,
            "turns": turns,
        }

        # Already ended: nothing to archive, and not in the Active list.
        if status == "done":
            continue
        # Protected: never auto-archive.
        if sid in fav_ids:
            protected.append({**base, "score": 999, "reason": "favourite — pinned to keep", "decision": "keep"})
            continue
        if status in BUSY:
            protected.append({**base, "score": 999, "reason": f"{status} — needs you, left alone", "decision": "keep"})
            continue
        if control not in ARCHIVABLE_CONTROL:
            protected.append({**base, "score": 999, "reason": f"{control} session — not archivable", "decision": "keep"})
            continue

        score, reason = _organize_score(s, now, turns)
        updated = s.get("updated_at")
        idle_h = None
        if updated:
            try:
                dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                idle_h = round(max(0.0, (now - dt).total_seconds() / 3600.0), 1)
            except Exception:
                pass
        scored.append({**base, "score": round(score, 2), "reason": reason,
                       "idle_hours": idle_h})

    # Rank by keep-importance. Protected sessions (busy / favourite / not
    # archivable) are kept regardless and do NOT consume the keep budget — the
    # budget bounds how many *archivable* sessions stay alive, which is what the
    # user is choosing between.
    scored.sort(key=lambda x: x["score"], reverse=True)

    keep_sessions = list(protected)
    archive_sessions = []
    for i, item in enumerate(scored):
        if i < keep:
            item["decision"] = "keep"
            keep_sessions.append(item)
        else:
            item["decision"] = "archive"
            archive_sessions.append(item)

    # Keep list reads best most-recent-first regardless of protected ordering.
    keep_sessions.sort(key=lambda x: x["score"], reverse=True)

    return {
        "keep": keep,
        "include_captain": include_captain,
        "keep_sessions": keep_sessions,
        "archive_sessions": archive_sessions,
        "summary": {
            "eligible": len(scored),
            "keep_count": len(keep_sessions),
            "archive_count": len(archive_sessions),
            "captain_skipped": captain_skipped,
        },
    }


# ── Disk status & Time Machine snapshots ────────────────────────────────────

def _du_mb(path: str) -> int:
    """Return size of path in MB, or -1 on error."""
    import subprocess as _sp
    try:
        r = _sp.run(["du", "-sm", path], capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return int(r.stdout.split()[0])
    except Exception:
        pass
    return -1


def _fmt_mb(mb: int) -> str:
    if mb < 0:
        return "—"
    if mb >= 1024:
        return f"{mb / 1024:.1f} GB"
    return f"{mb} MB"


@app.get("/api/disk/status")
def disk_status():
    """
    Return sizes for the main disk consumers Quarterdeck knows about.
    All sizes in MB; display strings included.
    Slow paths (Documents, App Support) run with a generous timeout.
    """
    import shutil as _shutil
    import subprocess as _sp
    from concurrent.futures import ThreadPoolExecutor, as_completed

    home = str(Path.home())
    kiro_cli = f"{home}/Library/Application Support/kiro-cli"

    # Disk free
    total_gb = used_gb = free_gb = -1
    try:
        usage = _shutil.disk_usage("/")
        total_gb = round(usage.total / 1024**3, 1)
        used_gb  = round(usage.used  / 1024**3, 1)
        free_gb  = round(usage.free  / 1024**3, 1)
    except Exception:
        pass

    # Fast paths only (sub-second). Large dirs (Documents, App Support)
    # are omitted to keep the scan under 10 s.
    paths = {
        "kiro_cli_data": kiro_cli,
        "kiro_sqlite":   f"{kiro_cli}/data.sqlite3",
        "kiro_kas":      f"{kiro_cli}/kas",
        "docker":        f"{home}/Library/Containers/com.docker.docker",
        "homebrew":      "/opt/homebrew",
        "downloads":     f"{home}/Downloads",
        "caches":        f"{home}/Library/Caches",
        "osa_kiro":      str(STATE_DIR),
    }

    def _measure(key_path):
        key, p = key_path
        return key, _du_mb(p)

    sizes = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(_measure, item): item[0] for item in paths.items()}
        for fut in as_completed(futures, timeout=30):
            try:
                key, mb = fut.result()
                sizes[key] = {"path": paths[key], "mb": mb, "display": _fmt_mb(mb)}
            except Exception:
                key = futures[fut]
                sizes[key] = {"path": paths[key], "mb": -1, "display": "—"}

    # kas versions: list dirs, identify old vs current (latest by version prefix)
    kas_versions = []
    kas_path = Path(f"{kiro_cli}/kas")
    if kas_path.exists():
        entries = sorted(
            [d for d in kas_path.iterdir() if d.is_dir() and not d.name.startswith(".")],
            key=lambda d: d.name,
        )
        for entry in entries:
            mb = _du_mb(str(entry))
            version_label = entry.name.split("-")[0]
            kas_versions.append({
                "name": entry.name,
                "version": version_label,
                "path": str(entry),
                "mb": mb,
                "display": _fmt_mb(mb),
            })
        # Mark all but the last (highest version) as old
        if len(kas_versions) > 1:
            for v in kas_versions[:-1]:
                v["old"] = True
            kas_versions[-1]["old"] = False
        elif kas_versions:
            kas_versions[0]["old"] = False

    old_kas_mb = sum(v["mb"] for v in kas_versions if v.get("old") and v["mb"] > 0)

    # Time Machine local snapshot count
    tm_count = 0
    try:
        r = _sp.run(
            ["tmutil", "listlocalsnapshots", "/"],
            capture_output=True, text=True, timeout=10,
        )
        tm_count = sum(1 for l in r.stdout.splitlines() if "TimeMachine" in l)
    except Exception:
        pass

    return {
        "disk": {"total_gb": total_gb, "used_gb": used_gb, "free_gb": free_gb},
        "sizes": sizes,
        "kas_versions": kas_versions,
        "old_kas_mb": old_kas_mb,
        "old_kas_display": _fmt_mb(old_kas_mb),
        "tm_snapshot_count": tm_count,
    }


@app.delete("/api/disk/kas-old")
def delete_old_kas():
    """Delete all kiro-cli kas bundle versions except the latest."""
    import shutil as _shutil
    home = str(Path.home())
    kas_path = Path(f"{home}/Library/Application Support/kiro-cli/kas")
    if not kas_path.exists():
        return {"deleted": [], "freed_mb": 0, "freed_display": "0 MB"}

    entries = sorted(
        [d for d in kas_path.iterdir() if d.is_dir() and not d.name.startswith(".")],
        key=lambda d: d.name,
    )
    if len(entries) <= 1:
        return {"deleted": [], "freed_mb": 0, "freed_display": "0 MB", "message": "Only one version, nothing to remove"}

    old = entries[:-1]  # keep the last (highest version)
    deleted = []
    freed_mb = 0
    for entry in old:
        mb = _du_mb(str(entry))
        try:
            _shutil.rmtree(str(entry))
            # Also remove matching .lock file if present
            lock = kas_path / f"{entry.name}.lock"
            if lock.exists():
                lock.unlink()
            deleted.append(entry.name)
            if mb > 0:
                freed_mb += mb
        except Exception as e:
            pass  # leave failed entries in place

    return {"deleted": deleted, "freed_mb": freed_mb, "freed_display": _fmt_mb(freed_mb)}


@app.get("/api/disk/tm-snapshots")
def list_tm_snapshots():
    """List local Time Machine snapshots."""
    import subprocess as _sp
    try:
        r = _sp.run(
            ["tmutil", "listlocalsnapshots", "/"],
            capture_output=True, text=True, timeout=10,
        )
        snapshots = []
        for line in r.stdout.splitlines():
            if "TimeMachine" not in line:
                continue
            # com.apple.TimeMachine.2026-08-28-163126.local → date part
            parts = line.strip().split(".")
            date_str = parts[3] if len(parts) > 3 else line.strip()
            snapshots.append({"name": line.strip(), "date": date_str})
        return {"snapshots": snapshots}
    except Exception as e:
        return {"snapshots": [], "error": str(e)}


@app.delete("/api/disk/tm-snapshots")
def delete_tm_snapshots(payload: dict = None):
    """
    Delete Time Machine local snapshots.
    payload: { "dates": ["2026-08-28-163126", ...] }  — specific dates
             { "all": true }                           — all TM snapshots
    """
    import subprocess as _sp

    if payload is None:
        payload = {}

    # Resolve which dates to delete
    if payload.get("all"):
        r = _sp.run(
            ["tmutil", "listlocalsnapshots", "/"],
            capture_output=True, text=True, timeout=10,
        )
        dates = []
        for line in r.stdout.splitlines():
            if "TimeMachine" not in line:
                continue
            parts = line.strip().split(".")
            if len(parts) > 3:
                dates.append(parts[3])
    else:
        dates = payload.get("dates", [])

    if not dates:
        return {"deleted": [], "failed": [], "message": "Nothing to delete"}

    deleted = []
    failed = []
    for date in dates:
        try:
            r = _sp.run(
                ["tmutil", "deletelocalsnapshots", date],
                capture_output=True, text=True, timeout=30,
            )
            if r.returncode == 0:
                deleted.append(date)
            else:
                failed.append({"date": date, "reason": r.stderr.strip() or "non-zero exit"})
        except Exception as e:
            failed.append({"date": date, "reason": str(e)})

    return {"deleted": deleted, "failed": failed, "count": len(deleted)}


# ── Paste store ────────────────────────────────────────────────────────────

@app.post("/api/pastes")
def create_paste(payload: dict):
    """Save a pasted document and return its metadata.

    Body: {text: str, session_id?: str, name?: str}
    Returns: {id, name, session_id, path, lines, bytes, size_display, preview}
    """
    text = payload.get("text", "")
    if not text.strip():
        return {"error": "No text provided"}
    session_id = payload.get("session_id") or None
    name = payload.get("name") or None
    try:
        meta = paste_store.save(session_id, text, name=name)
        return meta
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/pastes/{session_id}/{name}")
def get_paste(session_id: str, name: str):
    """Fetch the full text of a paste file."""
    try:
        text = paste_store.read(session_id, name)
        return {"text": text}
    except FileNotFoundError:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Paste not found")
    except ValueError as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/pastes/{session_id}/{name}")
def delete_paste(session_id: str, name: str):
    """Delete a paste file."""
    try:
        paste_store.delete(session_id, name)
        return {"ok": True}
    except ValueError as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(e))


# --- Projects view ---
# `gen` moves on every invalidation, so a refresh that started before a delete
# cannot publish the list from before it.
_projects_cache: dict = {"data": None, "ts": 0.0, "gen": 0}
PROJECTS_TTL = 60.0  # seconds; the scan walks every session file, so avoid redoing it per poll
_projects_state_lock = threading.Lock()   # guards _projects_cache and _projects_refreshing
_projects_compute_lock = threading.Lock()  # one scan at a time, however it was started
_projects_refreshing = False

# Turn and message counts per transcript, keyed by its mtime and size, kept
# across restarts. Counting meant json.loads on every line of every transcript:
# 1.3 GB, 20 s warm, logged p50 41 s and max 197 s. One 48 MB line held the GIL
# for 700 ms, and every other request in the process waited on it. Now only a
# transcript whose mtime or size moved is read again, and its lines are not
# parsed: see _transcript_counts.
PROJECTS_COUNTS_FILE = STATE_DIR / "projects-counts.json"
# The scan worker's result: {"started": epoch, "payload": <the /api/projects body>}.
PROJECTS_SCAN_FILE = STATE_DIR / "state" / "projects.json"
_PROJECTS_COUNTS_VERSION = 1
_projects_counts: dict | None = None  # name -> [mtime_ns, size, turns, messages]
_projects_counts_dir: str | None = None  # the SESSIONS_DIR those names are in
_projects_counts_lock = threading.Lock()

# kiro-cli writes every transcript line as {"version":"v1","kind":"<Kind>",...},
# so the kind can be read off the start of the line without parsing it.
_TRANSCRIPT_KIND = re.compile(rb'\{\s*"version"\s*:\s*"[^"]{0,32}"\s*,\s*"kind"\s*:\s*"([A-Za-z]+)"')
_TRANSCRIPT_CHUNK = 1024 * 1024  # longer lines are skipped unless their prefix names the kind


def _transcript_counts(path: Path) -> tuple[int, int]:
    """(turns, assistant messages) in one transcript, without parsing its lines.

    A line whose prefix names its kind is counted from that prefix. That
    includes Prompt lines over 1 MB, which carry the steering context: 107 of
    them in the 200 largest transcripts here, so skipping long lines outright
    would have dropped real turns. A line without that prefix is parsed only if
    it is under 1 MB and mentions one of the two kinds at all, the same test
    _stats_jsonl_counts uses.
    """
    turns = messages = 0
    with open(path, "rb") as f:
        while True:
            head = f.readline(_TRANSCRIPT_CHUNK)
            if not head:
                break
            tail = head
            long_line = False
            while not tail.endswith(b"\n"):
                more = f.readline(_TRANSCRIPT_CHUNK)
                if not more:
                    break
                long_line = True
                tail = more
            match = _TRANSCRIPT_KIND.match(head)
            if match:
                # A line still being written has no closing brace yet; the old
                # json.loads count skipped it too.
                if not tail.rstrip().endswith(b"}"):
                    continue
                kind = match.group(1)
            elif long_line or (b'"Prompt"' not in head and b'"AssistantMessage"' not in head):
                continue
            else:
                try:
                    entry = json.loads(head)
                except ValueError:
                    continue
                kind = entry.get("kind", "") if isinstance(entry, dict) else ""
                kind = kind.encode() if isinstance(kind, str) else b""
            if kind == b"Prompt":
                turns += 1
            elif kind == b"AssistantMessage":
                messages += 1
    return turns, messages


def _load_projects_counts(folder: str) -> dict:
    try:
        data = json.loads(PROJECTS_COUNTS_FILE.read_text())
        if (data.get("version") == _PROJECTS_COUNTS_VERSION and data.get("dir") == folder
                and isinstance(data.get("files"), dict)):
            return data["files"]
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def _projects_counts_for(names_and_stats: list[tuple[str, Path, os.stat_result]]) -> dict[str, tuple[int, int]]:
    """Counts for every listed transcript, reading only the changed ones.

    Saves the cache when anything was counted or dropped. Entries for
    transcripts no longer on disk are dropped.
    """
    global _projects_counts, _projects_counts_dir
    folder = str(SESSIONS_DIR)
    with _projects_counts_lock:
        # Names are only unique within one folder; a test or a moved archive
        # must not be answered from another folder's counts.
        if _projects_counts is None or _projects_counts_dir != folder:
            _projects_counts = _load_projects_counts(folder)
            _projects_counts_dir = folder
        cache = _projects_counts
    out: dict[str, tuple[int, int]] = {}
    changed = False
    for name, path, st in names_and_stats:
        hit = cache.get(name)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            out[name] = (hit[2], hit[3])
            continue
        try:
            turns, messages = _transcript_counts(path)
        except OSError:
            continue
        cache[name] = [st.st_mtime_ns, st.st_size, turns, messages]
        out[name] = (turns, messages)
        changed = True
    listed = {name for name, _, _ in names_and_stats}
    for name in [n for n in cache if n not in listed]:
        del cache[name]
        changed = True
    if changed:
        try:
            _atomic_write_json(PROJECTS_COUNTS_FILE,
                               {"version": _PROJECTS_COUNTS_VERSION, "dir": folder, "files": cache})
        except OSError:
            pass  # the in-memory cache still saves the work for this process
    return out


@app.get("/api/projects")
def get_projects(refresh: bool = False):
    """
    Get sessions grouped by project with:
    - Hot projects (most recent activity, most turns)
    - Abandoned threads (started but no activity in 7+ days)

    Answers from the last result. One older than PROJECTS_TTL is refreshed in
    the background, one refresh at a time, and served meanwhile. Only the first
    call, a call after an invalidation, and an explicit refresh wait for a scan.
    """
    global _projects_refreshing
    if not SESSIONS_DIR.exists():
        return {"projects": [], "hot": [], "abandoned": []}
    with _projects_state_lock:
        cached = _projects_cache["data"]
        age = time.time() - _projects_cache["ts"]
        start = (cached is not None and not refresh and age >= PROJECTS_TTL
                 and not _projects_refreshing)
        if start:
            _projects_refreshing = True
    if cached is not None and not refresh:
        if start:
            try:
                threading.Thread(target=_projects_background_refresh, daemon=True,
                                 name="projects-refresh").start()
            except BaseException:
                with _projects_state_lock:
                    _projects_refreshing = False
                raise
        return {**cached, "cached": True, "age_seconds": round(age, 1)}
    # An explicit refresh wants a scan that started after it asked; a first
    # call takes whatever a scan running meanwhile publishes.
    return _projects_refresh_now(newer_than=time.time() if refresh else None)


def _projects_background_refresh() -> None:
    global _projects_refreshing
    try:
        _projects_refresh_now(background=True)
    except Exception:
        pass  # the last result keeps being served; the next stale call retries
    finally:
        with _projects_state_lock:
            _projects_refreshing = False


def _projects_refresh_now(background: bool = False, newer_than: float | None = None):
    """Scan, publish and return the result, never two scans at once.

    A caller that finds a scan running waits for it, then returns what it
    published instead of scanning again: any result, or with `newer_than` one
    from a scan that started at or after that time. A scan that an
    invalidation overtook publishes nothing (`gen`), so the waiter scans.
    """
    with _projects_compute_lock:
        with _projects_state_lock:
            cached, ts, gen = _projects_cache["data"], _projects_cache["ts"], _projects_cache["gen"]
        if (not background and cached is not None
                and (newer_than is None or ts >= newer_than)):
            return {**cached, "cached": False, "age_seconds": round(time.time() - ts, 1)}
        started = time.time()
        payload = _compute_projects_offloaded()
        with _projects_state_lock:
            if _projects_cache["gen"] == gen:
                _projects_cache["data"] = payload
                _projects_cache["ts"] = started
    return {**payload, "cached": False, "age_seconds": 0}


def _compute_projects_offloaded() -> dict:
    """_compute_projects in the scan worker, read back through cached_json;
    here when the worker is off or gone."""
    worker = _scan_worker
    if worker is not None:
        try:
            worker.call("projects", timeout=600, sessions_dir=str(SESSIONS_DIR),
                        counts_file=str(PROJECTS_COUNTS_FILE), out=str(PROJECTS_SCAN_FILE))
            data = cached_json(PROJECTS_SCAN_FILE, None, copy=False)
            if isinstance(data, dict) and isinstance(data.get("payload"), dict):
                return data["payload"]
            print("[deck] projects: the scan worker wrote no payload; scanning here",
                  file=sys.stderr)
        except scan_worker.WorkerUnavailable:
            pass
        except (TimeoutError, RuntimeError) as exc:
            print(f"[deck] projects scan in the scan worker: {exc}; scanning here",
                  file=sys.stderr)
    return _compute_projects()


def _compute_projects() -> dict:
    """One full pass over SESSIONS_DIR: {projects, hot, abandoned}."""
    from datetime import datetime, timezone, timedelta
    from collections import defaultdict

    if not SESSIONS_DIR.exists():
        return {"projects": [], "hot": [], "abandoned": []}

    now = datetime.now(timezone.utc)
    seven_days_ago = now - timedelta(days=7)

    # Project data structure
    projects = defaultdict(lambda: {
        "sessions": [],
        "total_turns": 0,
        "total_messages": 0,
        "last_activity": "",
        "cwd": "",
    })

    abandoned = []

    def extract_project(cwd):
        """Extract project name from cwd path."""
        if not cwd:
            return None, None
        if "/PROJECTS/" in cwd:
            parts = cwd.split("/")
            idx = parts.index("PROJECTS")
            for i in range(idx + 1, min(idx + 4, len(parts))):
                if parts[i] not in ("PERSONAL", "PORSCHE", "ACTUAL", "RESEARCH", ""):
                    return parts[i], "/".join(parts[:i+1])
        elif "Obsidian" in cwd:
            return "Obsidian Vault", cwd
        elif cwd:
            return Path(cwd).name, cwd
        return None, None

    # Transcript counts first, in one pass over the folder: only transcripts
    # whose mtime or size moved since the last scan are read.
    json_files = list(SESSIONS_DIR.glob("*.json"))
    transcripts = []
    for json_file in json_files:
        jsonl_path = SESSIONS_DIR / f"{json_file.stem}.jsonl"
        try:
            transcripts.append((jsonl_path.name, jsonl_path, jsonl_path.stat()))
        except OSError:
            continue  # no transcript yet, or deleted under the scan
    counts = _projects_counts_for(transcripts)

    # Process all sessions
    for json_file in json_files:
        session_id = json_file.stem
        meta = _read_metadata_view(session_id)
        if not meta:
            continue

        cwd = meta.get("cwd", "") or ""
        created = meta.get("created_at", "") or ""
        updated = meta.get("updated_at", "") or ""
        title = clean_title(meta_title(meta) or "Untitled", session_id) or "Untitled"

        proj_name, proj_path = extract_project(cwd)
        if not proj_name:
            continue

        turn_count, msg_count = counts.get(f"{session_id}.jsonl", (0, 0))

        # Check if active
        lock_data = read_lock(session_id)
        is_active = lock_data and is_process_alive(lock_data.get("pid", 0))
        status = detect_status(session_id, lock_data) if is_active else "done"

        session_data = {
            "id": session_id,
            "title": title[:80],
            "cwd": cwd,
            "cwd_display": shorten_path(cwd),
            "created_at": created,
            "updated_at": updated,
            "turns": turn_count,
            "messages": msg_count,
            "status": status,
            "is_active": is_active,
        }

        # Add to project
        projects[proj_name]["sessions"].append(session_data)
        projects[proj_name]["total_turns"] += turn_count
        projects[proj_name]["total_messages"] += msg_count
        if not projects[proj_name]["cwd"]:
            projects[proj_name]["cwd"] = proj_path or ""

        # Track last activity
        if updated and (not projects[proj_name]["last_activity"] or updated > projects[proj_name]["last_activity"]):
            projects[proj_name]["last_activity"] = updated

        # Check for abandoned threads (7+ days inactive, had meaningful activity)
        if turn_count >= 2 and updated:
            try:
                dt_updated = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                if dt_updated < seven_days_ago and not is_active:
                    days_inactive = (now - dt_updated).days
                    abandoned.append({
                        "id": session_id,
                        "title": title[:60],
                        "project": proj_name,
                        "cwd": cwd,
                        "cwd_display": shorten_path(cwd),
                        "turns": turn_count,
                        "days_inactive": days_inactive,
                        "updated_at": updated,
                    })
            except:
                pass

    # Build final project list
    project_list = []
    for name, data in projects.items():
        # Sort sessions by updated_at descending
        data["sessions"].sort(key=lambda s: s.get("updated_at", "") or "", reverse=True)
        # Calculate active session count
        active_count = sum(1 for s in data["sessions"] if s["is_active"])

        project_list.append({
            "name": name,
            "cwd": data["cwd"],
            "cwd_display": shorten_path(data["cwd"]),
            "session_count": len(data["sessions"]),
            "active_count": active_count,
            "total_turns": data["total_turns"],
            "total_messages": data["total_messages"],
            "last_activity": data["last_activity"],
            "sessions": data["sessions"][:20],  # Limit to 20 most recent
        })

    # Sort projects by last_activity descending
    project_list.sort(key=lambda p: p.get("last_activity", "") or "", reverse=True)

    # Hot projects: most recent activity + high turn count
    # Score = recency_weight * turns_weight
    hot_projects = []
    for p in project_list[:20]:  # Consider top 20 by recency
        if p["last_activity"]:
            try:
                dt = datetime.fromisoformat(p["last_activity"].replace("Z", "+00:00"))
                hours_ago = (now - dt).total_seconds() / 3600
                # Recency score: decay over 7 days
                recency_score = max(0, 1 - (hours_ago / (7 * 24)))
                # Activity score: log scale of turns
                activity_score = min(1, p["total_turns"] / 100) if p["total_turns"] > 0 else 0
                # Combined score
                hot_score = (recency_score * 0.6) + (activity_score * 0.4)
                if hot_score > 0.1:
                    hot_projects.append({
                        "name": p["name"],
                        "cwd": p["cwd"],
                        "session_count": p["session_count"],
                        "active_count": p["active_count"],
                        "total_turns": p["total_turns"],
                        "last_activity": p["last_activity"],
                        "hot_score": round(hot_score, 2),
                    })
            except:
                pass

    # Sort hot by score
    hot_projects.sort(key=lambda p: p["hot_score"], reverse=True)

    # Sort abandoned by days_inactive descending
    abandoned.sort(key=lambda a: a["days_inactive"], reverse=True)

    return {
        "projects": project_list,
        "hot": hot_projects[:5],
        "abandoned": abandoned[:20],
    }


# --- Credit usage ---
# Sums the credits kiro-cli records per turn across every session (see
# backend/usage.py). The sidebar polls it every few minutes; one computed
# result serves all callers for 60 s.
_usage_result: dict = {}
_usage_result_lock = threading.Lock()
usage_mod.CACHE_FILE = STATE_DIR / "usage-days.json"
remote_usage.ROOT = STATE_DIR / "remote"


def _remote_hosts() -> list[dict]:
    return remote_usage.hosts_from(_load_settings())


def _usage_cwd_of(path: Path, fmt: str) -> str:
    """Folder of the session that owns a V1 json or a V3 messages.jsonl.
    Sessions mirrored from another machine answer as ``host:/folder``."""
    if remote_usage.host_of(str(path)):
        return remote_usage.cwd_of(path, fmt)
    sid = path.stem if fmt == "v1" else path.parent.name
    entry = _archive_index.get(sid)
    if entry:
        return entry.get("cwd") or ""
    meta = read_metadata(sid) if fmt == "v1" else v3mod.read_metadata(sid)
    return (meta or {}).get("cwd") or ""


def _usage_days() -> dict[str, float]:
    with _usage_result_lock:
        if _usage_result.get("days") is not None and time.time() - _usage_result.get("ts", 0) < 60:
            return _usage_result["days"]
        mirrors = remote_usage.mirrored(_remote_hosts())
        v3_dirs = [d for _, d in v3mod.all_v3_sessions()] + [d for _, _, v3 in mirrors for d in v3]
        days = usage_mod.per_day(SESSIONS_DIR, v3_dirs, cwd_of=_usage_cwd_of,
                                 extra_v1_dirs=[v1 for _, v1, _ in mirrors])
        _usage_result.update(days=days, ts=time.time())
        return days


@app.get("/api/usage")
def get_usage():
    return usage_mod.summary(_usage_days())


@app.get("/api/usage/detail")
def get_usage_detail():
    """Credits for the Stats page: the sidebar summary, the last 30 days one by
    one, and the 30-day totals per project and per model (deleted sessions
    included)."""
    from datetime import date, timedelta
    days = _usage_days()
    hosts = _remote_hosts()
    today = date.today()
    first = today - timedelta(days=29)
    last30 = [(first + timedelta(days=i)).isoformat() for i in range(30)]
    projects: dict[str, dict] = {}
    for cwd, credits in usage_mod.per_cwd(first.isoformat()).items():
        name, folder = _usage_project(cwd, hosts)
        name = name or "Unknown folder"
        p = projects.setdefault(name, {"name": name, "cwd": folder or "", "credits": 0.0})
        p["credits"] += credits
    top = sorted(projects.values(), key=lambda p: p["credits"], reverse=True)[:10]
    for p in top:
        p["credits"] = round(p["credits"], 2)
        p["cwd_display"] = shorten_path(p["cwd"]) if p["cwd"] else ""
    return {
        **usage_mod.summary(days),
        "last30": [{"day": d, "credits": round(days.get(d, 0.0), 2)} for d in last30],
        "total30": round(sum(days.get(d, 0.0) for d in last30), 2),
        "by_project": top,
        "by_model": [{"model": m, "credits": round(c, 2)} for m, c in sorted(
            usage_mod.per_model(first.isoformat()).items(), key=lambda kv: kv[1], reverse=True)],
        "by_machine": _usage_by_machine(first.isoformat(), hosts),
    }


def _usage_project(cwd: str, hosts: list[dict]) -> tuple[str | None, str | None]:
    """(project name, project folder) of a session folder for the credit
    tables. Folders mirrored from another machine read ``host: folder`` and
    have no local folder to open."""
    host, _, remote_cwd = cwd.partition(":") if cwd.startswith(tuple(
        h["host"] + ":" for h in hosts)) else ("", "", "")
    if host:
        return f"{host}: {Path(remote_cwd).name or remote_cwd or 'unknown folder'}", None
    return _project_of(cwd) if cwd else (None, None)


# --- Weekly review and experiments (roadmap 2b) ---
# Credits are reviewed once a week next to what came out of them, instead of a
# meter that is on screen during the work (backend/review.py). One computed
# review serves all callers; one older than REVIEW_MAX_AGE is rebuilt in the
# background, so its git calls never run inside a request after the first.
# git logs are cached longer (review.GIT_TTL).
experiments.FILE = STATE_DIR / "experiments.json"
REVIEW_MAX_AGE = 120


def _experiment_rows(per_session: dict[str, float]) -> list[dict]:
    """Every brief, newest first, with the credits its session used."""
    rows = []
    for sid, e in experiments.all_briefs().items():
        used = round(per_session.get(sid, 0.0), 2)
        budget = e.get("budget")
        rows.append({
            "session_id": sid,
            "hypothesis": e.get("hypothesis", ""),
            "stop_rule": e.get("stop_rule", ""),
            "show": e.get("show", ""),
            "budget": budget,
            "credits": used,
            "over_budget": bool(budget) and used > budget,
            "result": e.get("result", ""),
            "finished": bool(e.get("finished_at")),
            "created_at": e.get("created_at") or 0,
            "folder": Path(e.get("cwd") or "").name,
        })
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows


@app.get("/api/usage/review")
def get_usage_review():
    """Weekly review for Stats: credits per week next to sessions, commits and
    experiments; flagged weeks; projects ordered by what came out; machines and
    models as plain tables; every experiment brief.

    Answers from the last review and rebuilds an old one in the background.
    Building runs a git rev-parse per project folder and a git log per
    repository, which took 23 s at a high load on 2026-12-07."""
    return _review.get()


def _compute_usage_review() -> dict:
    from datetime import date
    _usage_days()  # refreshes the per-file cache the review reads
    hosts = _remote_hosts()
    today = date.today()
    starts = review_mod.week_starts(today)
    files = usage_mod.files_since(starts[0].isoformat())
    local = sorted({cwd for _, cwd, _ in files if cwd and _usage_project(cwd, hosts)[1] is not None
                    and Path(cwd).is_absolute()})
    commits = review_mod.commits_for(local, starts[0])
    data = review_mod.build(files, today, lambda cwd: _usage_project(cwd, hosts), commits,
                            experiments.all_briefs().values())
    since = data["projects_since"]
    for p in data["projects"]:
        p["cwd_display"] = shorten_path(p["cwd"]) if p["cwd"] else ""
    total = sum(sum(v for d, v in days.items() if d >= since) for _, _, days in files)
    data.update({
        "unit": "credits",
        "total": round(total, 2),
        "by_model": [{"model": m, "credits": round(c, 2)} for m, c in sorted(
            usage_mod.per_model(since).items(), key=lambda kv: kv[1], reverse=True)],
        "by_machine": _usage_by_machine(since, hosts),
        "experiments": _experiment_rows(usage_mod.per_session()),
    })
    return data


_review = LastResult(lambda: _compute_usage_review(), REVIEW_MAX_AGE, name="review-refresh")


def _experiment_view(sid: str) -> dict:
    """One brief with the credits its session used so far."""
    _usage_days()
    rows = [r for r in _experiment_rows(usage_mod.per_session()) if r["session_id"] == sid]
    return rows[0] if rows else {"error": "no experiment for this session"}


@app.get("/api/experiments/{session_id}")
def get_experiment(session_id: str):
    return _experiment_view(session_id)


@app.post("/api/experiments/{session_id}")
def save_experiment(session_id: str, payload: dict):
    """Create or change a brief: ``{hypothesis, budget, stop_rule, show}``."""
    if not experiments.save_brief(session_id, payload, cwd=str(payload.get("cwd") or "")):
        return {"error": "A brief needs a hypothesis"}
    _review.clear()
    return experiments.public(session_id)


@app.post("/api/experiments/{session_id}/result")
def finish_experiment(session_id: str, payload: dict):
    """Finish an experiment with a one-line result: ``{"result": "..."}``.
    Answers with the credits used against the budget."""
    if not experiments.save_result(session_id, payload.get("result", "")):
        return {"error": "no experiment for this session"}
    _review.clear()
    return _experiment_view(session_id)


def _usage_by_machine(since_day: str, hosts: list[dict]) -> list[dict]:
    """This Mac plus every configured remote machine, with the 30-day credits
    and the health from its last sync. Empty when no remote is configured."""
    if not hosts:
        return []
    per = usage_mod.per_source(since_day, remote_usage.host_of)
    rows = [{"host": "", "name": "This Mac", "credits": round(per.get(None, 0.0), 2)}]
    for h in hosts:
        rows.append({"host": h["host"], "name": h["label"] or h["host"],
                     "credits": round(per.get(h["host"], 0.0), 2),
                     "status": remote_usage.read_status(h["host"])})
    return rows


# --- Remote machines ---
# Kiro sessions on other machines, mirrored over SSH for the credit totals
# (backend/remote_usage.py). Hosts are ssh_config aliases kept in settings.
from fastapi import HTTPException

@app.get("/api/remote-machines")
def get_remote_machines():
    return {"machines": [{**h, "status": remote_usage.read_status(h["host"])}
                         for h in _remote_hosts()],
            "sync_every": remote_usage.SYNC_EVERY}


@app.post("/api/remote-machines")
def save_remote_machines(payload: dict):
    """Replace the list: ``{"machines": [{"host": "openclaw", "label": ""}]}``."""
    raw = payload.get("machines")
    if not isinstance(raw, list):
        raise HTTPException(400, "machines must be a list")
    machines, seen = [], set()
    for m in raw:
        host = (m or {}).get("host", "").strip() if isinstance(m, dict) else ""
        if not remote_usage.valid_host(host):
            raise HTTPException(400, f"not a valid SSH host name: {host!r}")
        if host in seen:
            continue
        seen.add(host)
        machines.append({"host": host, "label": str(m.get("label") or "").strip()[:60]})
    before = {h["host"] for h in _remote_hosts()}
    with _settings_lock:
        settings = _load_settings()
        settings[remote_usage.SETTINGS_KEY] = machines
        _save_settings(settings)
    # A removed machine takes its mirror and its credits with it.
    for host in before - seen:
        remote_usage.remove_mirror(host)
        usage_mod.forget(str(remote_usage.host_dir(host)) + "/")
    _usage_result.clear()
    return {"ok": True, "machines": machines}


@app.post("/api/remote-machines/sync")
def sync_remote_machines(host: str | None = None):
    """Sync now (all machines, or one with ?host=). Blocks until done."""
    hosts = _remote_hosts()
    if host:
        hosts = [h for h in hosts if h["host"] == host]
        if not hosts:
            raise HTTPException(404, "unknown machine")
    results = remote_usage.sync_all(hosts)
    _usage_result.clear()
    return {"results": results}


# --- Archive search ---
# The index of every session file's title, folder and dates lives in
# backend/archive_index.py, saved to ~/.osa-kiro so a launch only stats the
# files. The builders stay here, next to the metadata readers they use.
archive_index.CACHE_FILE = STATE_DIR / "archive-index.json"
_archive_index = archive_index.index  # one dict; tests clear it through this name


def _archive_entry_v1(session_id: str) -> dict | None:
    # Read-only and uncopied, and kept out of the metadata pool: a pass over
    # every file would evict it, and copying each parse cost 5.6 s of 32.
    meta = _read_metadata_view(session_id)
    if not meta:
        return None
    # Title without the deck rename: renames live in names.json and are applied
    # per request, so a rename shows up without the session file changing.
    title = meta.get("title") or ""
    if not title:
        prompt = get_full_prompt(session_id)
        title = prompt[:200] if prompt else ""
    return {
        "title": clean_title(title or "Untitled", session_id) or "Untitled",
        "cwd": meta.get("cwd") or "",
        "created_at": meta.get("created_at", ""),
        "updated_at": meta.get("updated_at", ""),
        "format": "v1",
    }


def _archive_entry_v3(session_id: str) -> dict | None:
    meta = v3mod.read_metadata(session_id)
    if not meta:
        return None
    return {
        "title": meta.get("title") or "Untitled",
        "cwd": meta.get("cwd") or "",
        "created_at": meta.get("created_at", ""),
        "updated_at": meta.get("updated_at", ""),
        "format": "v3",
    }


def _archive_entry(session_id: str, fmt: str) -> dict | None:
    return _archive_entry_v1(session_id) if fmt == "v1" else _archive_entry_v3(session_id)


def _archive_snapshot() -> list[dict]:
    """Every archived session, newest file first, refreshed by mtime."""
    files: list[tuple[str, Path, str]] = [
        (f.stem, f, "v1") for f in SESSIONS_DIR.glob("*.json")
    ]
    files += [(sid, d / "session.json", "v3") for sid, d in v3mod.all_v3_sessions()]
    return archive_index.snapshot(files, _archive_entry)


@app.get("/api/archive")
def search_archive(q: str = "", limit: int = 50, cwd: str = ""):
    """Search all sessions (active + done) by title/cwd.

    When *cwd* is given, only sessions started in that folder or one of its
    subfolders are listed (the launcher's "recent in this folder" list).

    When *q* is given, also searches session content via the FTS5 index
    (first 5 user-prompt turns of each session). Content matches are
    merged with title/cwd matches and ranked — FTS5 results first,
    then title/cwd matches, deduped.
    """
    if not SESSIONS_DIR.exists():
        return {"sessions": [], "total": 0}

    entries = _archive_snapshot()
    by_id = {e["id"]: e for e in entries}
    names = _load_names()

    q_lower = q.lower()
    favs = {f["id"] for f in _load_favourites()}

    # Build set of active session IDs to exclude
    # V3 locks too: a live V3 session listed here offered Restore, and Restore
    # killed it mid-turn.
    active_ids = set()
    for sid, _lock in all_lock_files():
        ld = read_lock(sid)
        if ld and is_process_alive(ld.get("pid", 0)):
            active_ids.add(sid)

    # --- FTS5 content search ---
    fts_ids: list[str] = []
    if q_lower:
        try:
            fts_results = search_mod.search(q, limit=limit)
            fts_ids = [r["id"] for r in fts_results if r["id"] not in active_ids]
        except Exception:
            fts_ids = []

    def _title(e: dict) -> str:
        return names.get(e["id"]) or e["title"]

    def _make_row(e: dict) -> dict:
        title = _title(e)
        row = {
            "id": e["id"],
            "title": (title[:80] + "…" if len(title) > 80 else title),
            "cwd": e["cwd"],
            "cwd_display": shorten_path(e["cwd"]),
            "created_at": e["created_at"],
            "updated_at": e["updated_at"],
            "is_favourite": e["id"] in favs,
        }
        if e["format"] == "v3":
            row["format"] = "v3"
        return row

    folder = cwd.rstrip("/")

    def _hidden(e: dict) -> bool:
        if folder and not (e["cwd"] == folder or e["cwd"].startswith(folder + "/")):
            return True
        return is_hidden_session(e["cwd"], e["title"])

    results = []
    seen: set[str] = set()
    total_matches = 0

    # 1. FTS5 content matches (ranked best-first)
    for sid in fts_ids:
        e = by_id.get(sid)
        if not e or sid in seen or sid in active_ids or _hidden(e):
            continue
        seen.add(sid)
        total_matches += 1
        if len(results) < limit:
            results.append(_make_row(e))

    # 2. Title/cwd substring matches, V1 and V3, newest file first
    for e in entries:
        sid = e["id"]
        if sid in seen or sid in active_ids or _hidden(e):
            continue
        if q_lower and q_lower not in _title(e).lower() and q_lower not in e["cwd"].lower():
            continue
        seen.add(sid)
        total_matches += 1
        if len(results) < limit:
            results.append(_make_row(e))

    # FTS5 results are already ranked; only sort title/cwd-only results by date
    if not fts_ids:
        results.sort(key=lambda s: s.get("updated_at", "") or "", reverse=True)
    return {"sessions": results[:limit], "total": total_matches}


# Serve frontend static files in production

# ---------------------------------------------------------------------------
# Self-update
# ---------------------------------------------------------------------------

def _find_repo_root() -> Path:
    """Walk up from __file__ to find the git repo root.
    Falls back to a sibling of the app bundle for packaged builds."""
    candidate = Path(__file__).resolve()
    for _ in range(8):
        candidate = candidate.parent
        if (candidate / ".git").exists():
            return candidate
    # Packaged app: source repo lives alongside the bundle by convention.
    # Try ~/Documents/PROJECTS/PERSONAL/osa-kiro as a known fallback.
    fallback = Path.home() / "Documents" / "PROJECTS" / "PERSONAL" / "osa-kiro"
    if (fallback / ".git").exists():
        return fallback
    return Path(__file__).parent.parent

_REPO_ROOT = _find_repo_root()


@app.get("/api/update/check")
def update_check():
    """Compare running commit against latest remote commit.

    Returns current/latest sha, whether an update is available, and whether
    the working tree is clean. Returns no_remote=true if no remote is configured
    (e.g. local-only repo) so the UI can explain the situation.
    """
    def _run(*args):
        r = subprocess.run(list(args), capture_output=True, text=True, cwd=str(_REPO_ROOT))
        return r.stdout.strip(), r.returncode

    current, _ = _run("git", "rev-parse", "HEAD")
    short, _ = _run("git", "rev-parse", "--short", "HEAD")

    # Check remote exists
    remote_url, rc = _run("git", "remote", "get-url", "origin")
    if rc != 0:
        return {"current": current, "short": short, "no_remote": True, "up_to_date": True}

    # Fetch latest remote HEAD without pulling
    latest, rc = _run("git", "ls-remote", "origin", "HEAD")
    if rc != 0:
        return {"current": current, "short": short, "error": "Could not reach remote", "up_to_date": True}

    latest_sha = latest.split()[0] if latest else current

    # Check working tree cleanliness
    dirty_out, _ = _run("git", "status", "--porcelain")
    clean = dirty_out == ""

    return {
        "current": current,
        "short": short,
        "latest": latest_sha,
        "latest_short": latest_sha[:7],
        "up_to_date": current == latest_sha,
        "clean": clean,
        "no_remote": False,
    }


@app.post("/api/update/apply")
def update_apply():
    """Pull, install dependencies, and rebuild frontend. Streams progress lines.

    Requires a clean working tree. After success the caller should trigger
    an app restart (the UI will handle this via a reload prompt).
    """
    def _stream():
        def _run_step(label, *args, cwd=None):
            yield f"▶ {label}\n"
            proc = subprocess.Popen(
                list(args),
                cwd=str(cwd or _REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            for line in proc.stdout:
                yield line
            proc.wait()
            if proc.returncode != 0:
                yield f"✗ {label} failed (exit {proc.returncode})\n"
                raise RuntimeError(label)
            yield f"✓ {label}\n"

        try:
            # Guard: require clean working tree
            check = subprocess.run(
                ["git", "status", "--porcelain"],
                capture_output=True, text=True, cwd=str(_REPO_ROOT)
            )
            if check.stdout.strip():
                yield "✗ Working tree is not clean — stash or commit changes before updating.\n"
                return

            yield from _run_step("git pull", "git", "pull", "--ff-only")

            venv_python = _REPO_ROOT / "venv" / "bin" / "python"
            pip = str(venv_python) if venv_python.exists() else "python3"
            yield from _run_step(
                "pip install -r requirements.txt",
                pip, "-m", "pip", "install", "-r", str(_REPO_ROOT / "requirements.txt"), "-q"
            )

            yield from _run_step(
                "npm run build",
                "npm", "run", "build",
                cwd=_REPO_ROOT / "frontend",
            )
            yield "✓ Update complete. Restarting Quarterdeck…\n"
            yield "__DONE__\n"

            # Replace the running process with a fresh one so the new code
            # takes effect immediately. Done in a short-delay thread so the
            # streaming response has time to flush before the process exits.
            import threading as _threading
            def _restart():
                import time as _time
                _time.sleep(1.5)
                import os as _os
                _os.execv(sys.executable, [sys.executable] + sys.argv)
            _threading.Thread(target=_restart, daemon=True).start()

        except RuntimeError:
            yield "__ERROR__\n"

    return StreamingResponse(_stream(), media_type="text/plain")


# ---------------------------------------------------------------------------
# Templates (intake recipes with {{var}} parameter slots)
# ---------------------------------------------------------------------------

import threading as _thr_templates
from datetime import datetime as _dt_templates

_templates_lock = _thr_templates.Lock()


def _load_templates() -> list:
    try:
        return json.loads(TEMPLATES_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return []


def _save_templates(templates: list) -> None:
    import tempfile as _tempfile
    TEMPLATES_FILE.parent.mkdir(parents=True, exist_ok=True)
    with _tempfile.NamedTemporaryFile("w", dir=TEMPLATES_FILE.parent, delete=False, suffix=".tmp") as f:
        json.dump(templates, f, indent=2)
        tmp = Path(f.name)
    tmp.replace(TEMPLATES_FILE)


@app.get("/api/templates")
def list_templates():
    with _templates_lock:
        return {"templates": _load_templates()}


@app.post("/api/templates")
async def create_template(req: Request):
    payload = await req.json()
    name = (payload.get("name") or "").strip()
    task = (payload.get("task") or "").strip()
    if not name or not task:
        return JSONResponse({"error": "name and task required"}, status_code=400)
    import uuid as _uuid
    t = {
        "id": str(_uuid.uuid4()),
        "name": name,
        "cwd": payload.get("cwd") or "",
        "task": task,
        "agent": payload.get("agent") or "",
        "model": payload.get("model") or "",
        "effort": payload.get("effort") or "",
        "vars": payload.get("vars") or [],
        "created_at": _dt_templates.utcnow().isoformat() + "Z",
    }
    with _templates_lock:
        templates = _load_templates()
        templates.append(t)
        _save_templates(templates)
    return {"ok": True, "template": t}


@app.put("/api/templates/{template_id}")
async def update_template(template_id: str, req: Request):
    payload = await req.json()
    with _templates_lock:
        templates = _load_templates()
        for i, t in enumerate(templates):
            if t.get("id") == template_id:
                for field in ("name", "cwd", "task", "agent", "model", "effort", "vars"):
                    if field in payload:
                        t[field] = payload[field]
                templates[i] = t
                _save_templates(templates)
                return {"ok": True, "template": t}
    return JSONResponse({"error": "template not found"}, status_code=404)


@app.delete("/api/templates/{template_id}")
def delete_template(template_id: str):
    with _templates_lock:
        templates = _load_templates()
        before = len(templates)
        templates = [t for t in templates if t.get("id") != template_id]
        if len(templates) == before:
            return JSONResponse({"error": "template not found"}, status_code=404)
        _save_templates(templates)
    return {"ok": True}


@app.post("/api/intake")
async def intake(req: Request):
    """Resolve a named template, substitute vars, and spawn a session.

    Body: {"template": "name-or-id", "vars": {"text": "...", ...}}
    Also accepts direct dispatch fields (cwd, task, agent, model, effort)
    as an override or bypass (no template required if task is provided directly).
    """
    payload = await req.json()
    template_name = (payload.get("template") or "").strip()
    vars_ = payload.get("vars") or {}

    if template_name:
        with _templates_lock:
            templates = _load_templates()
        tmpl = None
        for t in templates:
            if t.get("id") == template_name or t.get("name") == template_name:
                tmpl = t
                break
        if not tmpl:
            return JSONResponse({"error": f"template '{template_name}' not found"}, status_code=404)

        # Substitute {{var}} slots in task text
        task = tmpl["task"]
        for k, v in vars_.items():
            task = task.replace("{{" + k + "}}", str(v))

        # If the template has no task (e.g. snapshot-only template), fall back to
        # an explicit task in the payload so the caller can provide one at launch time.
        if not task.strip():
            task = (payload.get("task") or "").strip()

        # Check required vars still present as unfilled slots
        missing = [
            v["name"] for v in (tmpl.get("vars") or [])
            if v.get("required") and "{{" + v["name"] + "}}" in task
        ]
        if missing:
            return JSONResponse({"error": f"missing required vars: {', '.join(missing)}"}, status_code=400)

        dispatch_payload = {
            "cwd": payload.get("cwd") or tmpl.get("cwd") or "",
            "task": task,
            "agent": payload.get("agent") or tmpl.get("agent") or "",
            "model": payload.get("model") or tmpl.get("model") or "",
            "effort": payload.get("effort") or tmpl.get("effort") or "",
        }
    else:
        task = (payload.get("task") or "").strip()
        if not task:
            return JSONResponse({"error": "template or task required"}, status_code=400)
        dispatch_payload = {
            "cwd": payload.get("cwd") or "",
            "task": task,
            "agent": payload.get("agent") or "",
            "model": payload.get("model") or "",
            "effort": payload.get("effort") or "",
        }

    cwd = dispatch_payload["cwd"] or cwd_suggestion()["path"] or str(Path.home())
    task = dispatch_payload["task"]

    if not task.strip():
        return JSONResponse({"error": "resolved task is empty"}, status_code=400)

    # Context-seeded templates carry a frozen JSONL snapshot. Copy it into the
    # sessions directory so kiro-cli can --resume-id from it, then send the
    # resolved task as the first new prompt in that resumed session.
    snapshot_id = (tmpl or {}).get("snapshot_id", "") if template_name else ""
    if snapshot_id:
        snapshot_src = TEMPLATE_SNAPSHOTS_DIR / f"{snapshot_id}.jsonl"
        if not snapshot_src.exists():
            return JSONResponse({"error": f"snapshot for template '{template_name}' not found"}, status_code=500)
        import uuid as _uuid_intake
        resume_id = str(_uuid_intake.uuid4())
        import shutil as _shutil_intake
        _shutil_intake.copy2(snapshot_src, SESSIONS_DIR / f"{resume_id}.jsonl")
        # Minimal metadata so the session is discoverable
        from datetime import datetime as _dt_intake
        _stamp = _dt_intake.utcnow().isoformat() + "Z"
        (SESSIONS_DIR / f"{resume_id}.json").write_text(json.dumps({
            "session_id": resume_id,
            "title": f"(template: {(tmpl or {}).get('name', '')}) {task[:60]}",
            "cwd": cwd,
            "created_at": _stamp,
            "updated_at": _stamp,
            "template_id": snapshot_id,
        }))
        result = tmux.spawn(cwd, resume_id=resume_id, task=" ".join(task.split()),
                            wait=False, **_spawn_kwargs(dispatch_payload, cwd=cwd))
    else:
        result = tmux.spawn(cwd, task=" ".join(task.split()), wait=False,
                            **_spawn_kwargs(dispatch_payload, cwd=cwd))
    if not result.get("ok"):
        return JSONResponse({"error": result.get("error", "spawn failed")}, status_code=500)

    nonce = result.get("nonce", "")
    if nonce:
        threading.Thread(target=tmux.resolve_pending, args=(nonce,), daemon=True).start()

    return {
        "ok": True,
        "session_id": result.get("session_id"),
        "nonce": nonce,
        "template": template_name or None,
        "cwd": cwd,
    }


frontend_dist = Path(__file__).parent.parent / "frontend" / "dist"

# ---------------------------------------------------------------------------
# Dock badge
# ---------------------------------------------------------------------------

from .dock_badge import badge as _dock_badge


@app.post("/api/badge")
async def set_dock_badge(req: Request):
    """Set the macOS dock badge to the given count (0 clears it)."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return {"error": "body must be an object"}
    try:
        count = max(0, int(body.get("count", 0)))
    except (TypeError, ValueError):
        return {"error": "count must be a number"}
    label = "999+" if count > 999 else (str(count) if count else "")
    return _dock_badge.set(label)


import mimetypes as _mimetypes
from starlette.responses import Response as _StarletteResponse

# Vite names every file under dist/assets/ after a hash of its content, and a
# rebuild writes new names into a new index.html. So those files can be cached
# for good, while index.html (and the unhashed icon beside it) stays no-store:
# that is what made WKWebView pick up a rebuild, and it still does, through
# the new names. Before this every load, the phone's over Tailscale included,
# fetched 1 MB of JS and CSS again, uncompressed.
_FRONTEND_IMMUTABLE = "public, max-age=31536000, immutable"
_FRONTEND_NO_STORE = "no-store, no-cache, must-revalidate"
_FRONTEND_GZIP_TYPES = ("text/", "application/javascript", "application/json", "image/svg+xml")
# (path, mtime_ns, size) -> gzip bytes. Compressed once per build, off the event
# loop (this handler runs in the thread pool); GZipMiddleware would redo the
# bundle's 15-23 ms on every request, on the loop.
_frontend_gzip: LruCache = LruCache(maxsize=32)


@app.get("/app/{path:path}")
def serve_frontend(path: str, request: Request):
    """Serve the built frontend: hashed assets cached for good, index.html never."""
    base = frontend_dist.resolve()
    if not base.exists():
        return {"error": "frontend not built"}
    # Only files inside dist. `/app/..%2F..%2Fbackend%2Fconfig.py` used to be
    # read and returned, and /app/* skips the local-token check.
    file = (base / path).resolve()
    if not file.is_relative_to(base) or not file.is_file():
        file = base / "index.html"
    mime, _ = _mimetypes.guess_type(str(file))
    mime = mime or "application/octet-stream"
    hashed = file.parent == base / "assets"
    headers = {"Cache-Control": _FRONTEND_IMMUTABLE if hashed else _FRONTEND_NO_STORE}
    content = file.read_bytes()
    if mime.startswith(_FRONTEND_GZIP_TYPES) and len(content) >= 1000:
        headers["Vary"] = "Accept-Encoding"
        if "gzip" in request.headers.get("accept-encoding", ""):
            st = file.stat()
            key = f"{file}|{st.st_mtime_ns}|{st.st_size}"
            packed = _frontend_gzip.get(key)
            if packed is None:
                packed = gzip.compress(content, 9)
                _frontend_gzip[key] = packed
            content = packed
            headers["Content-Encoding"] = "gzip"
    return _StarletteResponse(content=content, media_type=mime, headers=headers)


@app.get("/")
def root():
    """Redirect to app."""
    if frontend_dist.exists():
        return FileResponse(
            frontend_dist / "index.html",
            headers={"Cache-Control": "no-store"},
        )
    return {"status": "Quarterdeck API running", "docs": "/docs"}
