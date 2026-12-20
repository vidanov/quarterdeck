"""Heavy scans in a separate, low-priority process (roadmap 1b).

The projects scan, the search index refresh and the delivery index ran on
threads inside the API process. Threads share one GIL, and a single C call
holds it until it returns: json.loads on one 48 MB transcript line took about
700 ms, and every request in the process waited for it. A full search index
rebuild measured 52 waits over 50 ms (worst 459 ms) on a thread that only
slept 5 ms in a loop.

This module is both ends of that move:

- The server keeps one `ScanWorker`. It starts the worker process, sends it
  jobs as JSON lines on stdin and reads JSON replies on stdout. A worker that
  dies is started again, up to `max_restarts` times; after that, or if it
  cannot start at all, callers get `WorkerUnavailable` and run the job on a
  thread as before. A job whose worker died under it, or that comes in while
  the server stops, raises `WorkerLost` instead: running an 85 s search
  rebuild in the server then would bring back the stalls this module
  removes.
- `main()` runs in the worker: `python -m backend.scan_worker` from a
  checkout, `Quarterdeck --scan-worker` in the app bundle (app.py). It runs
  at nice 10. Each job runs on its own thread, so a long search rebuild does
  not hold up a projects scan behind it. Results go to files the server
  already reads through the mtime-keyed caches in backend/cache.py: the
  projects payload to a JSON file, the search index to its SQLite file, the
  delivery index to delivery/index.json.

Every path a job touches comes in the job itself, from the server's own
settings, so the worker never decides where state lives.

`QUARTERDECK_SCAN_WORKER=0` turns the worker off: every job runs on a server
thread, as before this change.
"""
from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

NICE = 10


class WorkerUnavailable(RuntimeError):
    """The worker is off, gave up after repeated deaths, or could not start.
    The caller may run the job itself."""


class WorkerLost(RuntimeError):
    """The worker died during the job, or the server is stopping. The caller
    should not rerun a heavy job in the server: the worker restarts and the
    next scheduled run gets it."""


def enabled() -> bool:
    return os.environ.get("QUARTERDECK_SCAN_WORKER", "1").strip().lower() not in ("0", "false", "no", "off")


def worker_argv() -> list[str]:
    """How to start this module as a process.

    In the app bundle sys.executable is the Quarterdeck binary, which app.py
    dispatches on `--scan-worker`, as it does `--pty-exec` for the shell.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--scan-worker"]
    return [sys.executable, "-m", "backend.scan_worker"]


# ---------------------------------------------------------------------------
# Server side
# ---------------------------------------------------------------------------

class _Pending:
    __slots__ = ("done", "reply")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.reply: dict | None = None


class ScanWorker:
    """The server's handle on the worker process.

    `standing` jobs are sent each time a process starts (the delivery index
    runs for as long as its process lives). `on_give_up` runs once if the
    worker is given up on, so the server can take that work back.
    """

    def __init__(self, argv: list[str] | None = None, *, cwd: str | None = None,
                 env: dict | None = None, standing: list[dict] | None = None,
                 on_give_up=None, max_restarts: int = 3,
                 restart_window: float = 600.0,
                 restart_delay=lambda deaths: min(2 ** deaths, 30)) -> None:
        self.argv = argv or worker_argv()
        # From a checkout, `-m backend.scan_worker` needs the repo root as its
        # folder. In the bundle the modules are inside the binary, and this
        # file's parent folders need not exist on disk.
        if cwd is None and not getattr(sys, "frozen", False):
            cwd = str(Path(__file__).resolve().parent.parent)
        self.cwd = cwd
        self.env = env
        self.standing = list(standing or [])
        self.on_give_up = on_give_up
        self.max_restarts = max_restarts
        self.restart_window = restart_window
        self.restart_delay = restart_delay
        self._lock = threading.Lock()        # process, pending, state
        self._write_lock = threading.Lock()  # one request line at a time
        self._proc: subprocess.Popen | None = None
        # id -> (the process the request went to, its pending reply)
        self._pending: dict[int, tuple[subprocess.Popen, _Pending]] = {}
        self._ids = itertools.count(1)
        self._deaths: list[float] = []
        self._stopping = False
        self._gave_up = False

    @property
    def available(self) -> bool:
        with self._lock:
            return not (self._stopping or self._gave_up)

    def pid(self) -> int | None:
        with self._lock:
            return self._proc.pid if self._proc and self._proc.poll() is None else None

    def start(self) -> bool:
        """Start the process if it is not running. False if it cannot run."""
        with self._lock:
            if self._stopping or self._gave_up:
                return False
            if self._proc is not None and self._proc.poll() is None:
                return True
            try:
                proc = subprocess.Popen(
                    self.argv, cwd=self.cwd, env=self.env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
                    text=True, encoding="utf-8", bufsize=1,
                )
            except OSError as exc:
                print(f"[deck] scan worker did not start: {exc}", file=sys.stderr)
                self._give_up_locked()
                return False
            self._proc = proc
        threading.Thread(target=self._read, args=(proc,), daemon=True,
                         name="scan-worker-reader").start()
        for job in self.standing:
            try:
                self._send(proc, {**job, "id": 0})
            except WorkerUnavailable:
                break
        return True

    def _give_up_locked(self) -> None:
        if self._gave_up:
            return
        self._gave_up = True
        callback = self.on_give_up
        if callback is not None:
            threading.Thread(target=callback, daemon=True, name="scan-worker-give-up").start()

    def _send(self, proc: subprocess.Popen, message: dict) -> None:
        line = json.dumps(message, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                assert proc.stdin is not None
                proc.stdin.write(line)
                proc.stdin.flush()
            except (OSError, ValueError, AssertionError) as exc:
                raise WorkerUnavailable(f"scan worker pipe closed: {exc}") from exc

    def _read(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            with self._lock:
                entry = self._pending.pop(reply.get("id"), None)
            if entry is not None:
                entry[1].reply = reply
                entry[1].done.set()
        proc.wait()
        with self._lock:
            if self._proc is proc:
                self._proc = None
            # Only this process's requests: a call may already have started
            # the next process and sent it a job while this one was ending.
            dead = [key for key, (owner, _) in self._pending.items() if owner is proc]
            waiting = [self._pending.pop(key)[1] for key in dead]
            stopping = self._stopping
            restart = False
            deaths = 0
            if not stopping:
                now = time.time()
                self._deaths = [t for t in self._deaths if now - t < self.restart_window] + [now]
                if len(self._deaths) > self.max_restarts:
                    print(f"[deck] scan worker died {len(self._deaths)} times in "
                          f"{self.restart_window:.0f} s; scans run in the server again",
                          file=sys.stderr)
                    self._give_up_locked()
                else:
                    print(f"[deck] scan worker exited with {proc.returncode}; restarting",
                          file=sys.stderr)
                    restart = True
                    deaths = len(self._deaths)
        for pending in waiting:
            pending.done.set()  # reply stays None: the caller sees the death
        if restart:
            time.sleep(self.restart_delay(deaths))
            self.start()

    def call(self, job: str, timeout: float | None = None, **params) -> dict:
        """Run `job` in the worker and return its reply.

        Raises WorkerUnavailable when the worker cannot take it (the caller
        runs the job itself), WorkerLost when the worker died during the job
        or the server is stopping (the caller skips it), TimeoutError when it
        took too long (the job may still finish in the worker), RuntimeError
        when the job failed there.
        """
        if not self.start():
            with self._lock:
                stopping = self._stopping
            if stopping:
                raise WorkerLost("scan worker is stopping")
            raise WorkerUnavailable("scan worker is off")
        pending = _Pending()
        with self._lock:
            proc = self._proc
            if proc is None:
                raise WorkerUnavailable("scan worker is restarting")
            key = next(self._ids)
            self._pending[key] = (proc, pending)
        try:
            self._send(proc, {"id": key, "job": job, **params})
        except WorkerUnavailable:
            with self._lock:
                self._pending.pop(key, None)
            raise
        if not pending.done.wait(timeout):
            with self._lock:
                self._pending.pop(key, None)
            raise TimeoutError(f"scan worker job {job} took over {timeout} s")
        reply = pending.reply
        if reply is None:
            raise WorkerLost(f"scan worker died during {job}")
        if not reply.get("ok"):
            raise RuntimeError(f"scan worker job {job} failed: {reply.get('error')}")
        return reply

    def stop(self, timeout: float = 2.0) -> None:
        """End the process: close its stdin, then terminate, then kill."""
        with self._lock:
            self._stopping = True
            proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                proc.kill()


# ---------------------------------------------------------------------------
# Worker side
# ---------------------------------------------------------------------------

def _write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _job_projects(req: dict) -> dict:
    """The projects payload, written to req["out"].

    The scan code stays in api.py, where the server falls back to it; it reads
    SESSIONS_DIR and PROJECTS_COUNTS_FILE from that module, so the job points
    them at the server's paths first. The counts stay warm in this process
    between jobs, as they did in the server.
    """
    from backend import api
    api.SESSIONS_DIR = Path(req["sessions_dir"])
    api.PROJECTS_COUNTS_FILE = Path(req["counts_file"])
    started = time.time()
    payload = api._compute_projects()
    _write_json_atomic(Path(req["out"]), {"started": started, "payload": payload})
    return {"out": req["out"], "started": started, "seconds": round(time.time() - started, 3)}


def _job_search(req: dict) -> dict:
    from backend import search
    search._DB_PATH = Path(req["db"])
    started = time.time()
    search.refresh_stale(Path(req["sessions_dir"]))
    return {"seconds": round(time.time() - started, 3)}


_delivery = None


def _job_delivery(req: dict) -> dict:
    """Start the delivery index on req["root"]; it runs while this process
    lives and writes index.json, which the server reads."""
    global _delivery
    from backend.delivery_index import DeliveryIndex
    root = Path(req["root"])
    if _delivery is not None and _delivery.root == root and _delivery.thread.is_alive():
        return {"running": True}
    if _delivery is not None:
        _delivery.stop.set()
    _delivery = DeliveryIndex(root)
    _delivery.start()
    return {"running": True}


def _job_ping(_req: dict) -> dict:
    # The real priority, read the same way main() set it.
    return {"pid": os.getpid(), "nice": os.getpriority(os.PRIO_PROCESS, 0)}


JOBS = {
    "projects": _job_projects,
    "search": _job_search,
    "delivery": _job_delivery,
    "ping": _job_ping,
}


def main() -> None:
    try:
        # setpriority, not os.nice: on the python.org CPython build (the one
        # actions/setup-python installs) os.nice(10) returns 0 and leaves the
        # priority at 0, without an error. Never lower an inherited nice value.
        os.setpriority(os.PRIO_PROCESS, 0,
                       max(NICE, os.getpriority(os.PRIO_PROCESS, 0)))
    except OSError as exc:
        print(f"scan worker: could not lower priority: {exc}", file=sys.stderr)
    # Replies own the real stdout. Anything else printed (the backend modules
    # print diagnostics) goes to stderr, which is the server's log.
    reply_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    out = os.fdopen(reply_fd, "w", encoding="utf-8", buffering=1)
    out_lock = threading.Lock()

    def reply(message: dict) -> None:
        line = json.dumps(message, separators=(",", ":")) + "\n"
        with out_lock:
            out.write(line)
            out.flush()

    def run(req: dict) -> None:
        key = req.get("id")
        try:
            job = JOBS[str(req.get("job"))]
            result = job(req)
            reply({"id": key, "ok": True, **result})
        except Exception as exc:
            reply({"id": key, "ok": False, "error": f"{type(exc).__name__}: {exc}"})

    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        threading.Thread(target=run, args=(req,), daemon=True,
                         name=f"job-{req.get('job')}").start()
    # stdin closed: the server stopped or died. Jobs in flight are abandoned;
    # every result is written atomically, so none is left half done.
    if _delivery is not None:
        _delivery.stop.set()
    os._exit(0)


if __name__ == "__main__":
    main()
