"""Recent screenshots: the folder is rescanned only when it changes.

The bug: recent_files stat'ed all 4,183 files in the watched folder every 5 s,
and the scan was on CPU in 51 of 158 stall dumps.
"""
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
