"""Credit totals from V1 session json and V3 messages.jsonl."""
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import usage


def _utc_noon(days_ago: int) -> str:
    # Noon local time, written as UTC, so the local day is unambiguous.
    d = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)
    return d.astimezone().isoformat()


def _v1(path: Path, turns):
    path.write_text(json.dumps({"session_state": {"conversation_metadata": {"user_turn_metadatas": [
        {"end_timestamp": ts, "metering_usage": [{"value": c, "unit": "credit"}]} for ts, c in turns
    ]}}}))


def _v3(path: Path, turns):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"timestamp": "x", "payload": {"type": "message"}})]
    for ts, c in turns:
        lines.append(json.dumps({"timestamp": ts, "payload": {
            "type": "usage_summary",
            "promptTurnSummaries": [{"unit": "credit", "usage": c}]}}))
    path.write_text("\n".join(lines) + "\n")


def setup_function():
    usage._cache.clear()
    usage._cwds.clear()
    usage._models.clear()
    usage._loaded = True  # no saved cache in these tests


def test_sums_both_formats_per_day(tmp_path):
    cli = tmp_path / "cli"
    cli.mkdir()
    _v1(cli / "a.json", [(_utc_noon(0), 1.5), (_utc_noon(0), 0.5), (_utc_noon(1), 2.0)])
    sess = tmp_path / "ws" / "sess_1"
    _v3(sess / "messages.jsonl", [(_utc_noon(0), 3.0)])
    days = usage.per_day(cli, [sess])
    today = datetime.now().date().isoformat()
    yesterday = (datetime.now().date() - timedelta(days=1)).isoformat()
    assert days[today] == 5.0
    assert days[yesterday] == 2.0
    s = usage.summary(days)
    assert s["today"] == 5.0
    assert s["week"] == 7.0
    assert len(s["days"]) == 14 and s["days"][-1] == {"day": today, "credits": 5.0}


def test_files_untouched_inside_the_window_are_skipped(tmp_path):
    cli = tmp_path / "cli"
    cli.mkdir()
    _v1(cli / "old.json", [(_utc_noon(0), 9.0)])
    old = time.time() - (usage.WINDOW_DAYS + 1) * 86400
    os.utime(cli / "old.json", (old, old))
    assert usage.per_day(cli, []) == {}


def test_changed_file_is_read_again(tmp_path):
    cli = tmp_path / "cli"
    cli.mkdir()
    f = cli / "a.json"
    _v1(f, [(_utc_noon(0), 1.0)])
    assert sum(usage.per_day(cli, []).values()) == 1.0
    _v1(f, [(_utc_noon(0), 1.0), (_utc_noon(0), 2.0)])
    later = time.time() + 5
    os.utime(f, (later, later))
    assert sum(usage.per_day(cli, []).values()) == 3.0


def test_broken_files_count_as_nothing(tmp_path):
    cli = tmp_path / "cli"
    cli.mkdir()
    (cli / "bad.json").write_text("{not json")
    sess = tmp_path / "ws" / "sess_2"
    sess.mkdir(parents=True)
    (sess / "messages.jsonl").write_text('{"payload": {"type": "usage_summary"\n')
    assert usage.per_day(cli, [sess]) == {}


def test_a_deleted_session_keeps_its_credits(tmp_path):
    usage.CACHE_FILE = tmp_path / "usage-days.json"
    usage._loaded = False
    try:
        cli = tmp_path / "cli"
        cli.mkdir()
        _v1(cli / "a.json", [(_utc_noon(0), 4.0)])
        _v1(cli / "b.json", [(_utc_noon(0), 1.0)])
        assert sum(usage.per_day(cli, []).values()) == 5.0
        (cli / "a.json").unlink()
        assert sum(usage.per_day(cli, []).values()) == 5.0
        # And after a restart, from the saved cache.
        usage._cache.clear()
        usage._loaded = False
        assert sum(usage.per_day(cli, []).values()) == 5.0
    finally:
        usage.CACHE_FILE = None
        usage._loaded = False


def test_credits_per_folder_keep_deleted_sessions(tmp_path):
    usage.CACHE_FILE = tmp_path / "usage-days.json"
    usage._loaded = False
    try:
        cli = tmp_path / "cli"
        cli.mkdir()
        _v1(cli / "a.json", [(_utc_noon(0), 4.0)])
        _v1(cli / "b.json", [(_utc_noon(1), 1.0)])
        _v1(cli / "c.json", [(_utc_noon(0), 2.0)])
        folders = {"a": "/work/one", "b": "/work/two", "c": "/work/one"}
        cwd_of = lambda path, fmt: folders[path.stem]
        usage.per_day(cli, [], cwd_of=cwd_of)
        week_ago = (datetime.now().date() - timedelta(days=6)).isoformat()
        assert usage.per_cwd(week_ago) == {"/work/one": 6.0, "/work/two": 1.0}
        today = datetime.now().date().isoformat()
        assert usage.per_cwd(today) == {"/work/one": 6.0}
        (cli / "a.json").unlink()
        usage._cache.clear()
        usage._cwds.clear()
        usage._loaded = False
        usage.per_day(cli, [], cwd_of=cwd_of)
        assert usage.per_cwd(week_ago) == {"/work/one": 6.0, "/work/two": 1.0}
    finally:
        usage.CACHE_FILE = None
        usage._loaded = False


def test_credits_per_model(tmp_path):
    cli = tmp_path / "cli"
    cli.mkdir()
    (cli / "a.json").write_text(json.dumps({"session_state": {
        "rts_model_state": {"model_info": {"model_id": "claude-opus-5.5"}},
        "conversation_metadata": {"user_turn_metadatas": [
            {"end_timestamp": _utc_noon(0), "model": "auto", "metering_usage": [{"value": 1.0, "unit": "credit"}]},
            {"end_timestamp": _utc_noon(0), "metering_usage": [{"value": 8.0, "unit": "credit"}]},
        ]}}}))
    sess = tmp_path / "ws" / "sess_3"
    _v3(sess / "messages.jsonl", [(_utc_noon(1), 2.0)])
    (sess / "session.json").write_text(json.dumps({"modelId": "claude-sonnet-5.5"}))
    days = usage.per_day(cli, [sess])
    assert sum(days.values()) == 11.0
    week_ago = (datetime.now().date() - timedelta(days=6)).isoformat()
    # A turn without its own model counts under the session's model.
    assert usage.per_model(week_ago) == {"auto": 1.0, "claude-opus-5.5": 8.0, "claude-sonnet-5.5": 2.0}


def test_files_without_credits_are_read_once(tmp_path, monkeypatch):
    """A session file inside the window that has no credits, or only credits
    older than the window, stays cached. It used to be pruned on every call
    and read again: about 6000 files on each credits refresh."""
    usage.CACHE_FILE = tmp_path / "usage-days.json"
    usage._loaded = False
    try:
        cli = tmp_path / "cli"
        cli.mkdir()
        (cli / "none.json").write_text(json.dumps({"session_state": {}}))
        _v1(cli / "old.json", [(_utc_noon(usage.WINDOW_DAYS + 5), 3.0)])
        _v1(cli / "new.json", [(_utc_noon(0), 1.0)])
        sess = tmp_path / "ws" / "sess_4"
        _v3(sess / "messages.jsonl", [])
        read = []
        real_v1, real_v3 = usage.models_v1, usage.models_v3
        monkeypatch.setattr(usage, "models_v1", lambda p: (read.append(p.name), real_v1(p))[1])
        monkeypatch.setattr(usage, "models_v3", lambda p: (read.append(p.name), real_v3(p))[1])
        # Days before the window are not in the totals.
        assert sum(usage.per_day(cli, [sess]).values()) == 1.0
        assert sorted(read) == ["messages.jsonl", "new.json", "none.json", "old.json"]
        read.clear()
        today = datetime.now().date().isoformat()
        assert usage.per_day(cli, [sess]).get(today) == 1.0
        assert read == []
        # After a restart, from the saved cache.
        usage._cache.clear()
        usage._models.clear()
        usage._loaded = False
        usage.per_day(cli, [sess])
        assert read == []
        # A file that leaves the window is forgotten once it holds no credits
        # inside the window.
        gone = time.time() - (usage.WINDOW_DAYS + 1) * 86400
        os.utime(cli / "none.json", (gone, gone))
        usage.per_day(cli, [sess])
        assert str(cli / "none.json") not in usage._cache
        assert str(cli / "new.json") in usage._cache
    finally:
        usage.CACHE_FILE = None
        usage._loaded = False
