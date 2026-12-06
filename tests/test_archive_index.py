"""The archive index is saved, so a launch only stats the session files."""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import archive_index  # noqa: E402


def _restart():
    """What a new process sees: nothing in memory, the file on disk."""
    archive_index.index.clear()
    archive_index._loaded = False
    archive_index._dirty = False
    archive_index._saved_at = None


@pytest.fixture
def idx(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_index, "CACHE_FILE", tmp_path / "archive-index.json")
    _restart()
    yield archive_index
    _restart()


def _files(d: Path):
    return [(f.stem, f, "v1") for f in sorted(d.glob("*.json"))]


def _make(d: Path, n: int) -> None:
    d.mkdir(exist_ok=True)
    for i in range(n):
        (d / f"s{i}.json").write_text(json.dumps({"title": f"t{i}"}))


class _Builder:
    def __init__(self, d: Path):
        self.d = d
        self.calls: list[str] = []

    def __call__(self, sid, fmt):
        self.calls.append(sid)
        title = json.loads((self.d / f"{sid}.json").read_text())["title"]
        return {"title": title, "cwd": "/w", "created_at": "2026-01-02T00:00:00Z",
                "updated_at": "", "format": fmt}


def _builder(d: Path) -> _Builder:
    return _Builder(d)


def test_launch_with_saved_index_reads_no_session_file(idx, tmp_path):
    d = tmp_path / "s"
    _make(d, 3)
    first = _builder(d)
    rows = idx.snapshot(_files(d), first)
    assert sorted(first.calls) == ["s0", "s1", "s2"]
    assert idx.CACHE_FILE.exists()

    _restart()
    again = _builder(d)
    rows2 = idx.snapshot(_files(d), again)
    assert again.calls == []
    assert rows2 == rows
    assert {r["title"] for r in rows2} == {"t0", "t1", "t2"}


def test_changed_file_is_read_again_after_launch(idx, tmp_path):
    d = tmp_path / "s"
    _make(d, 2)
    idx.snapshot(_files(d), _builder(d))
    _restart()
    (d / "s1.json").write_text(json.dumps({"title": "renamed by kiro"}))
    b = _builder(d)
    rows = idx.snapshot(_files(d), b)
    assert b.calls == ["s1"]
    assert {r["id"]: r["title"] for r in rows}["s1"] == "renamed by kiro"


def test_deleted_session_leaves_the_index(idx, tmp_path, monkeypatch):
    d = tmp_path / "s"
    _make(d, 2)
    idx.snapshot(_files(d), _builder(d))
    (d / "s0.json").unlink()
    monkeypatch.setattr(archive_index, "SAVE_EVERY", 0)
    rows = idx.snapshot(_files(d), _builder(d))
    assert [r["id"] for r in rows] == ["s1"]
    _restart()
    rows = idx.snapshot(_files(d), _builder(d))
    assert [r["id"] for r in rows] == ["s1"]


def test_few_changes_save_at_most_once_a_minute(idx, tmp_path, monkeypatch):
    d = tmp_path / "s"
    _make(d, 2)
    idx.snapshot(_files(d), _builder(d))
    saved = idx.CACHE_FILE.stat().st_mtime_ns
    (d / "s0.json").write_text(json.dumps({"title": "turn two"}))
    idx.snapshot(_files(d), _builder(d))
    assert idx.CACHE_FILE.stat().st_mtime_ns == saved
    assert idx._dirty
    # A minute later, the next pass saves what was left, changed or not.
    monkeypatch.setattr(archive_index, "SAVE_EVERY", 0)
    idx.snapshot(_files(d), _builder(d))
    assert not idx._dirty
    _restart()
    b = _builder(d)
    rows = idx.snapshot(_files(d), b)
    assert b.calls == []
    assert {r["id"]: r["title"] for r in rows}["s0"] == "turn two"


def test_many_changes_save_at_once(idx, tmp_path, monkeypatch):
    d = tmp_path / "s"
    _make(d, 3)
    idx.snapshot(_files(d), _builder(d))
    monkeypatch.setattr(archive_index, "SAVE_NOW", 2)
    for i in range(3):
        (d / f"s{i}.json").write_text(json.dumps({"title": f"new {i}"}))
    idx.snapshot(_files(d), _builder(d))
    assert not idx._dirty


@pytest.mark.parametrize("content", [
    "not json",
    json.dumps({"version": 0, "entries": {}}),
    json.dumps({"version": archive_index.VERSION, "entries": {"s0": [1.0, "big", "v1"]}}),
])
def test_unusable_saved_index_is_rebuilt(idx, tmp_path, content):
    d = tmp_path / "s"
    _make(d, 2)
    idx.CACHE_FILE.write_text(content)
    b = _builder(d)
    rows = idx.snapshot(_files(d), b)
    assert sorted(b.calls) == ["s0", "s1"]
    assert len(rows) == 2


def test_unreadable_session_is_not_saved(idx, tmp_path):
    d = tmp_path / "s"
    _make(d, 2)
    rows = idx.snapshot(_files(d), lambda sid, fmt: None if sid == "s0" else _builder(d)(sid, fmt))
    assert [r["id"] for r in rows] == ["s1"]
    saved = json.loads(idx.CACHE_FILE.read_text())
    assert list(saved["entries"]) == ["s1"]


def test_fields_are_strings_before_and_after_a_launch(idx, tmp_path):
    d = tmp_path / "s"
    _make(d, 1)
    build = lambda sid, fmt: {"title": "t", "cwd": None, "created_at": 20260102,
                              "updated_at": "", "format": fmt}
    rows = idx.snapshot(_files(d), build)
    assert (rows[0]["cwd"], rows[0]["created_at"]) == ("", "20260102")
    _restart()
    assert idx.snapshot(_files(d), lambda sid, fmt: pytest.fail("parsed")) == rows


def test_no_cache_file_keeps_it_in_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_index, "CACHE_FILE", None)
    _restart()
    d = tmp_path / "s"
    _make(d, 1)
    assert [r["id"] for r in archive_index.snapshot(_files(d), _builder(d))] == ["s0"]
    assert list(tmp_path.iterdir()) == [d]
    _restart()


def test_api_launch_reads_only_the_saved_index(idx, tmp_path):
    """Through api._archive_snapshot: the second launch parses no session file."""
    from backend import api
    d = tmp_path / "sessions"
    d.mkdir()
    sid = "d1000000-0000-0000-0000-000000000001"
    (d / f"{sid}.json").write_text(json.dumps({
        "session_id": sid, "title": "saved one", "cwd": "/work/x",
        "created_at": "2026-01-02T10:00:00Z", "updated_at": "2026-01-02T10:30:00Z"}))
    with patch.object(api, "SESSIONS_DIR", d), \
         patch.object(api.v3mod, "all_v3_sessions", return_value=[]):
        rows = api._archive_snapshot()
        assert [(r["id"], r["title"], r["cwd"]) for r in rows] == [(sid, "saved one", "/work/x")]
        _restart()
        with patch.object(api, "_read_metadata_view", side_effect=AssertionError("parsed")):
            rows2 = api._archive_snapshot()
    assert rows2 == rows
    assert api._archive_index is archive_index.index
