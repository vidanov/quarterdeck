"""Recent screenshots: the folder is rescanned only when it changes.

The bug: recent_files stat'ed all 4,183 files in the watched folder every 5 s,
and the scan was on CPU in 51 of 158 stall dumps.
"""
import os
import time

import pytest

from backend import screenshots


def settle():
    for _ in range(300):
        with screenshots._files_lock:
            if not screenshots._files_scanning:
                return
        time.sleep(0.01)
    raise AssertionError("scan did not finish")


@pytest.fixture
def folder(tmp_path, monkeypatch):
    shots = tmp_path / "shots"
    shots.mkdir()
    (shots / "a.png").write_bytes(b"png")
    monkeypatch.setattr(screenshots, "configured_path", lambda: str(shots))
    monkeypatch.setattr(screenshots, "_files_cache",
                        {"folder": "", "at": 0, "mtime": None, "items": []})
    monkeypatch.setattr(screenshots, "_files_scanning", False)
    scans = []
    real = screenshots._scan_recent_files

    def counted(path):
        scans.append(path)
        return real(path)

    monkeypatch.setattr(screenshots, "_scan_recent_files", counted)
    return shots, scans


def test_unchanged_folder_is_not_rescanned(folder):
    shots, scans = folder
    screenshots.recent_files()
    settle()
    assert [i["name"] for i in screenshots.recent_files()] == ["a.png"]
    for _ in range(20):
        screenshots.recent_files()
        settle()
    assert len(scans) == 1


def test_new_file_triggers_a_rescan(folder):
    shots, scans = folder
    screenshots.recent_files()
    settle()
    time.sleep(0.01)
    (shots / "b.png").write_bytes(b"png")
    screenshots.recent_files()  # sees the new mtime, starts the scan
    settle()
    assert {i["name"] for i in screenshots.recent_files()} == {"a.png", "b.png"}
    assert len(scans) == 2


def test_safety_rescan_after_a_minute(folder):
    shots, scans = folder
    screenshots.recent_files()
    settle()
    with screenshots._files_lock:
        screenshots._files_cache["at"] -= screenshots.SAFETY_RESCAN_SECONDS + 1
    screenshots.recent_files()
    settle()
    assert len(scans) == 2


# First launch of a new build froze on 2026-12-05: FSEvents opened a parent of
# the watched folder from C while holding the GIL, and that open() waited.
# start() now opens the folder and every parent itself, GIL released, first.

class FakeObserver:
    def __init__(self, events):
        self.events = events
        self.daemon = False

    def schedule(self, handler, path, recursive=False):
        self.events.append(("schedule", path))

    def start(self):
        self.events.append(("start",))

    def is_alive(self):
        return False


@pytest.fixture
def watched(tmp_path, monkeypatch):
    shots = tmp_path / "deep" / "shots"
    shots.mkdir(parents=True)
    events = []
    real_open, real_close = os.open, os.close

    def recording_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        events.append(("open", str(path), flags, fd))
        return fd

    def recording_close(fd):
        events.append(("close", fd))
        real_close(fd)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "close", recording_close)
    monkeypatch.setattr(screenshots, "Observer", lambda: FakeObserver(events))
    monkeypatch.setattr(screenshots, "_observer", None)
    return shots, events


def test_start_opens_every_parent_before_fsevents(watched):
    shots, events = watched
    assert screenshots.start(str(shots)) == {"ok": True, "watching": str(shots)}

    scheduled_at = events.index(("schedule", str(shots)))
    before = events[:scheduled_at]
    opens = {e[1]: e for e in before if e[0] == "open"}
    real = shots.resolve()
    for folder in (real, *real.parents):
        assert str(folder) in opens, f"{folder} not opened before schedule"
        flags = opens[str(folder)][2]
        assert flags & getattr(os, "O_EVTONLY", 0) == getattr(os, "O_EVTONLY", 0)
        assert ("close", opens[str(folder)][3]) in before, f"{folder} left open"


def test_unreadable_parent_stops_the_watcher_before_fsevents(watched, monkeypatch):
    shots, events = watched

    def refuse(p):
        raise PermissionError(1, "Operation not permitted", str(p))

    monkeypatch.setattr(screenshots, "_open_parents", refuse)
    result = screenshots.start(str(shots))
    assert "No access" in result["error"]
    assert not any(e[0] == "schedule" for e in events)
