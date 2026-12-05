"""The scan worker process: heavy scans out of the server's GIL (roadmap 1b)."""
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from backend import api, scan_worker
from backend.delivery_index import DeliveryIndex


@pytest.fixture
def worker_env(tmp_path):
    """A real worker whose home is a temp folder, so nothing it imports can
    reach the developer's ~/.osa-kiro."""
    home = tmp_path / "home"
    home.mkdir()
    return {**os.environ, "HOME": str(home), "QUARTERDECK_SCAN_WORKER": "1"}


def _transcript(path: Path, prompts: list[str]) -> None:
    lines = []
    for text in prompts:
        lines.append(json.dumps({"version": "v1", "kind": "Prompt",
                                 "data": {"content": [{"kind": "text", "data": text}]}}))
        lines.append(json.dumps({"version": "v1", "kind": "AssistantMessage", "data": {}}))
    path.write_text("\n".join(lines) + "\n")


def _session(folder: Path, sid: str, cwd: str, prompts: list[str]) -> None:
    (folder / f"{sid}.json").write_text(json.dumps({
        "title": f"title {sid}", "cwd": cwd,
        "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-05T10:00:00Z",
    }))
    _transcript(folder / f"{sid}.jsonl", prompts)


def test_jobs_run_in_a_low_priority_process(tmp_path, worker_env):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    _session(sessions, "aaaa1111", "/Users/x/PROJECTS/PERSONAL/alpha", ["find the walrus", "two"])
    _session(sessions, "bbbb2222", "/Users/x/PROJECTS/PERSONAL/beta", ["only one"])
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    (delivery / "2026-12-05.jsonl").write_text(json.dumps(
        {"session_id": "aaaa1111", "method": "static_inference", "ts": 1, "agent": "a"}) + "\n")

    worker = scan_worker.ScanWorker(env=worker_env,
                                    standing=[{"job": "delivery", "root": str(delivery)}])
    try:
        ping = worker.call("ping", timeout=30)
        assert ping["pid"] != os.getpid()
        assert ping["nice"] >= scan_worker.NICE

        db = tmp_path / "search.db"
        worker.call("search", timeout=60, sessions_dir=str(sessions), db=str(db))
        with sqlite3.connect(db) as con:
            rows = con.execute("SELECT session_id FROM session_content "
                               "WHERE session_content MATCH 'walrus'").fetchall()
        assert rows == [("aaaa1111",)]

        out = tmp_path / "state" / "projects.json"
        reply = worker.call("projects", timeout=60, sessions_dir=str(sessions),
                            counts_file=str(tmp_path / "counts.json"), out=str(out))
        assert reply["out"] == str(out)
        payload = json.loads(out.read_text())["payload"]
        turns = {p["name"]: p["total_turns"] for p in payload["projects"]}
        assert turns == {"alpha": 2, "beta": 1}

        deadline = time.time() + 20
        index = delivery / "index.json"
        while time.time() < deadline and not (index.exists() and json.loads(index.read_text()).get("complete")):
            time.sleep(0.1)
        saved = json.loads(index.read_text())
        assert saved["complete"] is True
        assert saved["records"]["aaaa1111"]["static"]["agent"] == "a"
    finally:
        worker.stop()
    assert worker.pid() is None


def test_a_failed_job_is_an_error_not_a_death(worker_env):
    worker = scan_worker.ScanWorker(env=worker_env)
    try:
        with pytest.raises(RuntimeError, match="no-such-job|KeyError"):
            worker.call("no-such-job", timeout=30)
        assert worker.call("ping", timeout=30)["ok"]
    finally:
        worker.stop()


def test_a_dead_worker_is_started_again(worker_env):
    worker = scan_worker.ScanWorker(env=worker_env, restart_delay=lambda n: 0)
    try:
        first = worker.call("ping", timeout=30)["pid"]
        os.kill(first, 9)
        deadline = time.time() + 20
        second = None
        while time.time() < deadline:
            try:
                second = worker.call("ping", timeout=30)["pid"]
                if second != first:
                    break
            except (scan_worker.WorkerUnavailable, scan_worker.WorkerLost):
                time.sleep(0.05)
        assert second and second != first
    finally:
        worker.stop()


def test_gives_up_after_repeated_deaths_and_hands_the_work_back():
    gave_up = threading.Event()
    worker = scan_worker.ScanWorker([sys.executable, "-c", "pass"], max_restarts=2,
                                    restart_delay=lambda n: 0, on_give_up=gave_up.set)
    worker.start()
    assert gave_up.wait(20)
    assert not worker.available
    with pytest.raises(scan_worker.WorkerUnavailable):
        worker.call("ping", timeout=5)


def test_a_job_whose_worker_dies_is_lost_not_handed_back():
    # Reads one request, then exits without a reply.
    argv = [sys.executable, "-c", "import sys; sys.stdin.readline(); sys.exit(3)"]
    worker = scan_worker.ScanWorker(argv, restart_delay=lambda n: 30)
    try:
        with pytest.raises(scan_worker.WorkerLost, match="died during ping"):
            worker.call("ping", timeout=20)
    finally:
        worker.stop()


def test_a_call_while_stopping_is_lost(worker_env):
    worker = scan_worker.ScanWorker(env=worker_env)
    worker.call("ping", timeout=30)
    worker.stop()
    with pytest.raises(scan_worker.WorkerLost, match="stopping"):
        worker.call("search", timeout=5)


class _EndedProc:
    stdout = ()
    returncode = 0

    def wait(self):
        return 0


def test_an_ending_process_fails_only_its_own_requests():
    worker = scan_worker.ScanWorker([sys.executable, "-c", "pass"])
    worker._stopping = True  # no restart from the reader below
    old, new = _EndedProc(), object()
    old_call, new_call = scan_worker._Pending(), scan_worker._Pending()
    worker._pending = {1: (old, old_call), 2: (new, new_call)}
    worker._read(old)
    assert old_call.done.is_set() and old_call.reply is None
    assert not new_call.done.is_set(), "a request to the next process waits for it"
    assert list(worker._pending) == [2]


def test_cannot_start_means_unavailable():
    gave_up = threading.Event()
    worker = scan_worker.ScanWorker(["/no/such/binary"], on_give_up=gave_up.set)
    assert worker.start() is False
    assert gave_up.wait(5)
    with pytest.raises(scan_worker.WorkerUnavailable):
        worker.call("ping", timeout=5)


def test_switch_turns_it_off(monkeypatch):
    monkeypatch.setenv("QUARTERDECK_SCAN_WORKER", "0")
    assert not scan_worker.enabled()
    assert api._start_scan_worker() is None
    monkeypatch.setenv("QUARTERDECK_SCAN_WORKER", "1")
    assert scan_worker.enabled()


# --- the server's side ---

class _FakeWorker:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    def call(self, job, timeout=None, **params):
        self.calls.append((job, params))
        return self.behaviour(params)


def test_projects_come_from_the_worker_file(monkeypatch, tmp_path):
    out = tmp_path / "projects.json"
    monkeypatch.setattr(api, "PROJECTS_SCAN_FILE", out)
    monkeypatch.setattr(api, "_compute_projects", lambda: pytest.fail("scanned in the server"))

    def write(params):
        Path(params["out"]).write_text(json.dumps({"started": 1, "payload": {"projects": ["w"]}}))
        return {"ok": True}
    fake = _FakeWorker(write)
    monkeypatch.setattr(api, "_scan_worker", fake)
    assert api._compute_projects_offloaded() == {"projects": ["w"]}
    assert fake.calls[0][1]["sessions_dir"] == str(api.SESSIONS_DIR)


@pytest.mark.parametrize("error", [scan_worker.WorkerUnavailable("gone"),
                                   scan_worker.WorkerLost("died"),
                                   TimeoutError("slow"), RuntimeError("failed")])
def test_projects_fall_back_to_the_server(monkeypatch, error):
    def fail(params):
        raise error
    monkeypatch.setattr(api, "_scan_worker", _FakeWorker(fail))
    monkeypatch.setattr(api, "_compute_projects", lambda: {"projects": ["here"]})
    assert api._compute_projects_offloaded() == {"projects": ["here"]}


def test_projects_without_a_worker_scan_here(monkeypatch):
    monkeypatch.setattr(api, "_scan_worker", None)
    monkeypatch.setattr(api, "_compute_projects", lambda: {"projects": ["here"]})
    assert api._compute_projects_offloaded() == {"projects": ["here"]}


# --- delivery index: writer in the worker, reader in the server ---

def _rec(sid, ts, **extra):
    return {"session_id": sid, "method": "static_inference", "ts": ts, **extra}


def test_reader_follows_the_file_and_keeps_its_own_records(tmp_path):
    day = tmp_path / "2026-12-05.jsonl"
    day.write_text(json.dumps(_rec("s1", 1, agent="a")) + "\n")
    writer = DeliveryIndex(tmp_path)
    reader = DeliveryIndex(tmp_path)
    reader.follow()
    assert reader.get("s1") == ({}, [], False), "no file yet"

    writer.scan_file(day)
    writer.ready = True
    writer.checkpoint(force=True)
    static, probes, ready = reader.get("s1")
    assert static["agent"] == "a" and ready

    # The server appends a record; the worker has not scanned it yet.
    local = _rec("s2", 5, agent="mine")
    with day.open("a") as f:
        f.write(json.dumps(local) + "\n")
    reader.add(local)
    assert reader.get("s2")[0]["agent"] == "mine"
    time.sleep(0.01)
    writer.add(_rec("s1", 2, agent="b"))
    writer.checkpoint()  # a reload that does not have s2 yet
    assert reader.get("s1")[0]["agent"] == "b"
    assert reader.get("s2")[0]["agent"] == "mine", "kept until the writer has it"


def test_a_restarted_writer_keeps_the_file_complete_during_its_pass(tmp_path):
    (tmp_path / "d.jsonl").write_text(json.dumps(_rec("s1", 1)) + "\n")
    first = DeliveryIndex(tmp_path)
    first.scan_file(tmp_path / "d.jsonl")
    first.ready = True
    first.checkpoint(force=True)

    again = DeliveryIndex(tmp_path)  # the worker started again
    again.load()
    assert not again.ready
    again.add(_rec("s2", 2))
    again.checkpoint()  # a mid-pass checkpoint
    saved = json.loads(again.cache.read_text())
    assert saved["complete"] is True and "s2" in saved["records"]


def test_reader_never_shows_its_own_record_missing_across_a_reload(tmp_path):
    writer, reader = DeliveryIndex(tmp_path), DeliveryIndex(tmp_path)
    reader.follow()
    writer.ready = True
    writer.checkpoint(force=True)
    reader.get("x")
    reader.add(_rec("mine", 5, agent="m"))
    seen = []
    real_merge = DeliveryIndex._merge

    def watch(records, record):
        # Called while the reload builds the new dict: the live one must
        # still hold the record.
        seen.append("mine" in reader.records)
        return real_merge(records, record)

    time.sleep(0.01)
    writer.add(_rec("other", 6))
    writer.checkpoint()
    reader._merge = watch
    assert reader.get("mine")[0]["agent"] == "m"
    assert seen and all(seen)


def test_writer_marks_the_file_complete_after_the_first_pass(tmp_path):
    (tmp_path / "d.jsonl").write_text(json.dumps(_rec("s1", 1)) + "\n")
    index = DeliveryIndex(tmp_path)
    index.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            if index.cache.exists() and json.loads(index.cache.read_text()).get("complete"):
                break
            time.sleep(0.05)
        assert json.loads(index.cache.read_text())["complete"] is True
    finally:
        index.stop.set()
