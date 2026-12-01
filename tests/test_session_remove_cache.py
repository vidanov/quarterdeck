"""Ending, dismissing or deleting a session clears the sessions cache.

/api/sessions serves a cached scan for seconds. Without invalidation the next
UI poll still listed the removed session, so its card came back.
"""
import json

import pytest
from backend import api


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(api, "_invalidate_sessions_cache", lambda: seen.append("inv"))
    monkeypatch.setattr(api.acp_observer, "detach", lambda sid: seen.append(("detach", sid)))
    return seen


def test_ending_an_acp_observed_v3_session_succeeds(calls, monkeypatch):
    monkeypatch.setattr(api.acp_observer, "is_attached", lambda sid: True)
    monkeypatch.setattr(api.tmux, "is_managed", lambda sid: False)
    r = api.kill_session("sess_abc")
    assert r == {"ok": True, "mode": "detach"}
    assert ("detach", "sess_abc") in calls and "inv" in calls


def test_force_kill_of_managed_session_invalidates(calls, monkeypatch):
    monkeypatch.setattr(api.acp_observer, "is_attached", lambda sid: False)
    monkeypatch.setattr(api.tmux, "is_managed", lambda sid: True)
    monkeypatch.setattr(api.tmux, "kill", lambda sid, graceful=True: {"ok": True, "mode": "kill"})
    assert api.kill_session("abc", force=True)["ok"]
    assert calls.count("inv") >= 2


def test_deleting_a_running_v3_session_ends_it_first(calls, monkeypatch, tmp_path):
    d = tmp_path / "sess_abc"
    d.mkdir()
    (d / "session.json").write_text(json.dumps({}))
    killed = []
    monkeypatch.setattr(api.tmux, "is_managed", lambda sid: True)
    monkeypatch.setattr(api.tmux, "kill", lambda sid, graceful=True: killed.append((sid, graceful)) or {"ok": True})
    monkeypatch.setattr(api.tmux, "clear_gate", lambda sid: None)
    monkeypatch.setattr(api.v3mod, "session_dir", lambda sid: d)
    monkeypatch.setattr(api, "_remove_favourites", lambda ids: None)
    monkeypatch.setattr(api, "_invalidate_projects_cache", lambda: None)
    r = api.delete_session("sess_abc", {})
    assert r["ok"] and not d.exists()
    assert killed == [("sess_abc", False)]
    assert ("detach", "sess_abc") in calls and "inv" in calls


def test_archiving_a_v3_session_without_a_process_marks_it(calls, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_ARCHIVED_SESSIONS_FILE", tmp_path / "archived.json")
    monkeypatch.setattr(api.acp_observer, "is_attached", lambda sid: False)
    monkeypatch.setattr(api.tmux, "is_managed", lambda sid: False)
    monkeypatch.setattr(api.v3mod, "session_dir", lambda sid: tmp_path)
    r = api.kill_session("sess_done")
    assert r == {"ok": True, "mode": "archive"}
    marks = api._archived_sessions()
    assert "sess_done" in marks and "inv" in calls
    # Listed as done while untouched; shown again once written to after that.
    assert api._is_marked_archived("sess_done", marks, marks["sess_done"] - 10)
    assert not api._is_marked_archived("sess_done", marks, marks["sess_done"] + 10)


def test_archiving_an_unknown_v3_session_fails(calls, monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_ARCHIVED_SESSIONS_FILE", tmp_path / "archived.json")
    monkeypatch.setattr(api.acp_observer, "is_attached", lambda sid: False)
    monkeypatch.setattr(api.tmux, "is_managed", lambda sid: False)
    monkeypatch.setattr(api.v3mod, "session_dir", lambda sid: None)
    assert "error" in api.kill_session("sess_gone")
    assert api._archived_sessions() == {}
