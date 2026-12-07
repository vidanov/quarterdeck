"""Regressions for the September 11 request pile-up and deletion failures."""
import asyncio
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from backend import api


@pytest.fixture
def cache(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(api, "_sessions_cache", {"data": None, "ts": 0, "dir": None})
    monkeypatch.setattr(api, "_sessions_scan_lock", threading.Lock())
    monkeypatch.setattr(api, "_load_settings", lambda: {})
    return api._sessions_cache


def test_slow_refresh_does_not_multiply_scans(cache, monkeypatch):
    old = {"sessions": [{"id": "old"}]}
    new = {"sessions": [{"id": "new"}]}
    cache.update(data=old, dir=str(api.SESSIONS_DIR))
    entered, release = threading.Event(), threading.Event()

    def slow_scan():
        entered.set()
        assert release.wait(5)
        return new

    scan = Mock(side_effect=slow_scan)
    monkeypatch.setattr(api, "_do_sessions_scan", scan)
    try:
        assert api.list_sessions(True) == old
        assert entered.wait(2)
        with ThreadPoolExecutor(max_workers=12) as pool:
            polls = [pool.submit(api.list_sessions, True) for _ in range(60)]
            assert all(f.result(timeout=2) == old for f in polls)
        # The scheduled refresher must share the same reservation as HTTP polls.
        assert api._refresh_sessions_cache() is None
        assert scan.call_count == 1
    finally:
        release.set()
        assert api._sessions_scan_lock.acquire(timeout=3)
        api._sessions_scan_lock.release()
    assert api.list_sessions(True) == new


def test_cold_polls_do_not_wait_or_return_an_empty_grid(cache, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow_scan():
        entered.set()
        assert release.wait(5)
        return {"sessions": [{"id": "first"}]}

    scan = Mock(side_effect=slow_scan)
    monkeypatch.setattr(api, "_do_sessions_scan", scan)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(api.list_sessions, True)
        try:
            assert entered.wait(2)
            for _ in range(20):
                response = api.list_sessions(True)
                assert response.status_code == 503
                assert response.headers["Retry-After"] == "2"
            assert scan.call_count == 1
        finally:
            release.set()
        assert first.result(timeout=3)["sessions"][0]["id"] == "first"


def test_failed_scan_releases_reservation_and_keeps_snapshot(cache, monkeypatch):
    old = {"sessions": [{"id": "old"}]}
    cache.update(data=old, dir=str(api.SESSIONS_DIR))
    monkeypatch.setattr(api, "_do_sessions_scan", Mock(side_effect=RuntimeError("tmux timeout")))
    with pytest.raises(RuntimeError):
        api._refresh_sessions_cache()
    assert cache["data"] == old
    monkeypatch.setattr(api, "_do_sessions_scan", lambda: {"sessions": []})
    assert api._refresh_sessions_cache() == {"sessions": []}


def test_invalidation_during_scan_discards_result(cache, monkeypatch):
    def scan():
        api._invalidate_sessions_cache()
        return {"sessions": [{"id": "deleted"}]}

    monkeypatch.setattr(api, "_do_sessions_scan", scan)
    assert api._refresh_sessions_cache() is None
    assert cache["data"] is None


def test_cache_never_serves_a_different_directory(cache, monkeypatch):
    cache.update(data={"sessions": [{"id": "wrong"}]}, dir="/elsewhere")
    monkeypatch.setattr(api, "_do_sessions_scan", lambda: {"sessions": [{"id": "right"}]})
    assert api.list_sessions(True)["sessions"][0]["id"] == "right"


def test_file_deleted_during_listing_is_skipped(cache, monkeypatch):
    vanished = Mock()
    vanished.stat.side_effect = FileNotFoundError()
    kept = Mock()
    kept.stat.return_value = SimpleNamespace(st_mtime=3)
    monkeypatch.setattr(Path, "glob", lambda *_: [vanished, kept])
    monkeypatch.setattr(api, "_json_files_cache", {"files": [], "ts": 0, "dir": None})
    assert api._sorted_json_files() == [kept]


def test_build_check_cannot_block_other_requests(tmp_path, monkeypatch):
    stamp = tmp_path / "build-stamp.json"
    stamp.write_text('{"git_sha": "abc"}')
    monkeypatch.setattr(api, "_build_stamp_path", lambda: stamp)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("DECK_DEV", "1")
    entered, release = threading.Event(), threading.Event()

    def slow_git(cmd, *args, **kwargs):
        assert kwargs["timeout"] == 3
        entered.set()
        release.wait(3)
        return subprocess.CompletedProcess(cmd, 0, "abc", "")

    monkeypatch.setattr(api.subprocess, "run", slow_git)

    async def scenario():
        transport = httpx.ASGITransport(app=api.app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            build = asyncio.create_task(client.get("/api/health/build?fresh=1"))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                response = await asyncio.wait_for(client.get("/api/dev/token"), 1)
                assert response.status_code == 200
                assert not build.done(), "Git blocked the event loop until completion"
            finally:
                release.set()
                await build

    asyncio.run(scenario())


def test_background_scan_pauses_without_polls_and_resumes_on_one(cache, monkeypatch):
    """The 2.5 s scan stops once nobody has read the list for a while.

    It forks tmux per managed session and stats every lock file, and it ran for
    the life of the process whether or not any window was open.
    """
    import time as _time
    scans = []
    monkeypatch.setattr(api, "_refresh_sessions_cache", lambda: scans.append(_time.time()))
    monkeypatch.setattr(api, "_SESSIONS_BG_INTERVAL", 0.02)
    monkeypatch.setattr(api, "_SESSIONS_IDLE_AFTER", 0.3)
    monkeypatch.setattr(api, "_sessions_scanning", threading.Event())
    api._sessions_scanning.set()
    api._note_sessions_poll()
    stop = threading.Event()
    worker = threading.Thread(target=api._sessions_bg_refresh, args=(0, stop), daemon=True)
    worker.start()
    try:
        _time.sleep(0.15)
        assert scans, "scans while polls arrive"
        _time.sleep(0.4)  # past the idle limit
        assert not api._sessions_scanning.is_set()
        paused_at = len(scans)
        _time.sleep(0.2)
        assert len(scans) == paused_at, "no scans while nobody polls"

        api.list_sessions(True)  # a client comes back
        _time.sleep(0.1)
        assert len(scans) > paused_at, "the next poll wakes the scan"
        assert api._sessions_scanning.is_set()
    finally:
        stop.set()
        api._sessions_scanning.set()
        worker.join(timeout=2)
    assert not worker.is_alive()


def test_poll_after_a_pause_answers_at_once(cache, monkeypatch):
    """A woken scan never makes the poll wait: the old snapshot goes back now."""
    old = {"sessions": [{"id": "old"}]}
    cache.update(data=old, ts=0, dir=str(api.SESSIONS_DIR))
    scheduled = []
    monkeypatch.setattr(api, "_refresh_sessions_cache",
                        lambda background=False: scheduled.append(background))
    assert api.list_sessions(True) == old
    assert scheduled == [True]
