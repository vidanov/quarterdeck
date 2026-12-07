"""Experiment briefs: stored per session, no credits while running, result at the end."""
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import experiments


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(experiments, "FILE", tmp_path / "experiments.json")
    monkeypatch.setattr(experiments, "_data", {})
    monkeypatch.setattr(experiments, "_mtime", None)
    monkeypatch.setattr(experiments, "_checked", 0.0)
    return tmp_path / "experiments.json"


def test_brief_needs_a_hypothesis_and_cleans_input(store):
    assert experiments.clean_brief({"budget": 5}) is None
    assert experiments.clean_brief("nope") is None
    b = experiments.clean_brief({"hypothesis": "  two\nlines ", "budget": "abc", "show": "x" * 400})
    assert b["hypothesis"] == "two lines"
    assert b["budget"] is None
    assert len(b["show"]) == experiments.MAX_LEN
    assert experiments.clean_brief({"hypothesis": "h", "budget": -3})["budget"] is None
    assert experiments.clean_brief({"hypothesis": "h", "budget": "12.345"})["budget"] == 12.35


def test_save_brief_keeps_created_at_and_result(store):
    first = experiments.save_brief("s1", {"hypothesis": "h1", "budget": 10}, cwd="/p/a")
    assert first["cwd"] == "/p/a" and first["created_at"]
    experiments.save_result("s1", "it worked")
    again = experiments.save_brief("s1", {"hypothesis": "h2"})
    assert again["created_at"] == first["created_at"]
    assert again["result"] == "it worked"
    assert again["hypothesis"] == "h2"
    assert store.exists()


def test_public_view_has_no_credits(store):
    experiments.save_brief("s1", {"hypothesis": "h", "budget": 20, "stop_rule": "stop at 20"})
    view = experiments.public("s1")
    assert view == {"hypothesis": "h", "stop_rule": "stop at 20", "show": "", "budget": 20.0,
                    "finished": False, "result": ""}
    assert experiments.public("other") is None


def test_result_needs_a_brief(store):
    assert experiments.save_result("missing", "x") is None
    experiments.save_brief("s1", {"hypothesis": "h"})
    done = experiments.save_result("s1", "failed, but we learned the API rate limit")
    assert done["finished_at"] <= time.time()
    assert experiments.public("s1")["finished"] is True


def test_file_is_reread_after_an_outside_edit(store):
    experiments.save_brief("s1", {"hypothesis": "h"})
    store.write_text('{"s2": {"hypothesis": "edited"}}')
    experiments._checked = 0.0
    import os
    os.utime(store, (time.time() + 5, time.time() + 5))
    assert set(experiments.all_briefs()) == {"s2"}


def test_routes_attach_finish_and_review(store, monkeypatch):
    from fastapi.testclient import TestClient
    from backend import api, usage
    monkeypatch.setattr(api, "_usage_days", lambda: {})
    monkeypatch.setattr(usage, "per_session", lambda: {"s1": 12.5})
    monkeypatch.setattr(usage, "files_since", lambda since: [])
    api._review.clear()
    c = TestClient(api.app, client=('127.0.0.1', 1234))
    assert c.post("/api/experiments/s1", json={"budget": 3}).json().get("error")
    r = c.post("/api/experiments/s1", json={"hypothesis": "h", "budget": 10}).json()
    assert r["hypothesis"] == "h" and "credits" not in r
    done = c.post("/api/experiments/s1/result", json={"result": "worked"}).json()
    assert done["credits"] == 12.5 and done["over_budget"] is True and done["result"] == "worked"
    rev = c.get("/api/usage/review").json()
    assert len(rev["weeks"]) == 9
    assert rev["experiments"][0]["session_id"] == "s1"
    assert rev["weeks"][-1]["experiments"] == 1 and rev["weeks"][-1]["results"] == 1
    api._review.clear()


def test_brief_attaches_once_the_dispatch_nonce_resolves(monkeypatch):
    from backend import api
    states = iter([{"managed": {"other": {"nonce": "n0"}}}] * 2
                  + [{"managed": {"other": {"nonce": "n0"}, "sid9": {"nonce": "n1"}}}] * 20)
    monkeypatch.setattr(api.tmux, "load_state", lambda: next(states))
    got = []
    api._when_session_known("", "n1", got.append, timeout=5)
    deadline = time.time() + 4
    while not got and time.time() < deadline:
        time.sleep(0.05)
    assert got == ["sid9"]
    known = []
    api._when_session_known("sid1", "n2", known.append)
    assert known == ["sid1"]


def test_removed_file_means_no_briefs(store):
    experiments.save_brief("s1", {"hypothesis": "h"})
    store.unlink()
    experiments._checked = 0.0
    assert experiments.all_briefs() == {}
    assert experiments.public("s1") is None


def test_an_old_review_is_answered_while_git_runs_in_the_background(store, monkeypatch):
    """On 2026-12-07 the review waited 23 s on git log inside the request."""
    from fastapi.testclient import TestClient
    from backend import api, usage, review
    monkeypatch.setattr(api, "_usage_days", lambda: {})
    monkeypatch.setattr(usage, "per_session", lambda: {})
    monkeypatch.setattr(usage, "files_since", lambda since: [])
    api._review.clear()
    c = TestClient(api.app, client=('127.0.0.1', 1234))
    started, release = threading.Event(), threading.Event()
    try:
        first = c.get("/api/usage/review").json()

        def slow_git(folders, since):
            started.set()
            release.wait(5)
            return {}
        monkeypatch.setattr(review, "commits_for", slow_git)
        monkeypatch.setattr(api._review, "max_age", 0)
        t0 = time.perf_counter()
        again = c.get("/api/usage/review").json()
        assert time.perf_counter() - t0 < 1
        assert again["weeks"] == first["weeks"]
        assert started.wait(2), "an old review starts a refresh"
    finally:
        release.set()
        api._review.clear()
