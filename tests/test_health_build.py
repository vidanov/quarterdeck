"""/api/health/build describes the build that is running, not the last build made.

Every checkout that ran build-app.sh used to overwrite ~/.osa-kiro/build-stamp.json,
and the endpoint read that file before the stamp bundled in the app. The check then
reported the last build made anywhere. These tests pin the stamp next to the module
as the only source, and a home stamp as one that is never read.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from backend import api

REPO = Path(__file__).resolve().parent.parent
BUNDLED_SHA = "a" * 40
HOME_SHA = "b" * 40


def _stamp(sha, branch):
    return {"built_at": "2026-12-05T05:41:13+00:00", "git_sha": sha, "git_short": sha[:7],
            "git_branch": branch, "dirty": False}


@pytest.fixture
def stamps(tmp_path, monkeypatch):
    """A fake home with a foreign stamp, and a bundled-stamp path the test controls."""
    home = tmp_path / "home"
    (home / ".osa-kiro").mkdir(parents=True)
    (home / ".osa-kiro" / "build-stamp.json").write_text(
        json.dumps(_stamp(HOME_SHA, "branch-built-elsewhere")))
    bundled = tmp_path / "bundle" / "backend" / "build-stamp.json"
    bundled.parent.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(api, "_build_stamp_path", lambda: bundled)
    monkeypatch.delenv("DECK_DEV", raising=False)
    return bundled


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, path, text):
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", f"edit {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """The source checkout the app compares itself with, with one commit on main."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "backend/x.py", "x = 1\n")
    monkeypatch.setattr(api, "_REPO_ROOT", repo)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    return repo


def _built_from(stamps, sha, branch="main"):
    stamps.write_text(json.dumps(_stamp(sha, branch)))


def test_reports_the_stamp_bundled_with_the_app_not_the_home_stamp(stamps, checkout):
    main = _git(checkout, "rev-parse", "main")
    _built_from(stamps, main, "branch-of-this-app")

    result = api.health_build(fresh=True)

    assert result["git_sha"] == main
    assert result["git_branch"] == "branch-of-this-app"
    assert result["stale"] is False


def test_app_is_stale_when_main_moved_past_its_build(stamps, checkout):
    built = _git(checkout, "rev-parse", "main")
    _built_from(stamps, built)
    main = _commit(checkout, "frontend/src/App.jsx", "x\n")

    result = api.health_build(fresh=True)

    assert result["stale"] is True
    assert result["stale_reason"] == (
        f"build lacks 1 commit on main: built at {built[:7]}, main now at {main[:7]}")
    assert result["changed_files"] == ["frontend/src/App.jsx"]
    assert result["main_sha"] == main


def test_a_branch_switch_in_the_checkout_does_not_make_the_build_stale(stamps, checkout):
    """How 2026-12-06 started: a session switched the shared checkout to its own
    branch, HEAD moved, the banner said stale, and Rebuild built that branch."""
    main = _git(checkout, "rev-parse", "main")
    _built_from(stamps, main)
    _git(checkout, "checkout", "-q", "-b", "feat/reanimate-stalled-sessions")
    head = _commit(checkout, "backend/y.py", "y = 1\n")

    result = api.health_build(fresh=True)

    assert result["stale"] is False
    assert result["running_sha"] == head
    assert result["main_sha"] == main


def test_a_build_ahead_of_main_is_not_stale(stamps, checkout):
    _git(checkout, "checkout", "-q", "-b", "feature")
    ahead = _commit(checkout, "backend/y.py", "y = 1\n")
    _git(checkout, "checkout", "-q", "main")
    _built_from(stamps, ahead, "feature")

    assert api.health_build(fresh=True)["stale"] is False


def test_a_build_from_a_commit_git_does_not_know_is_stale(stamps, checkout):
    _built_from(stamps, BUNDLED_SHA)

    result = api.health_build(fresh=True)

    assert result["stale"] is True
    assert "main now at" in result["stale_reason"]


def test_rebuild_blocker_names_the_branch_and_the_changes(stamps, checkout, monkeypatch):
    _built_from(stamps, _git(checkout, "rev-parse", "main"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert api.health_build(fresh=True)["rebuild_blocker"] == ""

    _git(checkout, "checkout", "-q", "-b", "feat/x")
    (checkout / "backend" / "x.py").write_text("x = 2\n")
    result = api.health_build(fresh=True)

    assert result["checkout_branch"] == "feat/x"
    assert result["rebuild_blocker"] == (
        "Rebuild needs a clean main checkout; it has branch feat/x and 1 uncommitted change.")


def test_no_rebuild_blocker_outside_the_packaged_app(stamps, checkout):
    _built_from(stamps, _git(checkout, "rev-parse", "main"))
    _git(checkout, "checkout", "-q", "-b", "feat/x")

    # In a source checkout Rebuild runs npm run build in place.
    assert api.health_build(fresh=True)["rebuild_blocker"] == ""


def test_a_home_stamp_alone_is_not_used(stamps, checkout, monkeypatch):
    # No stamp next to the module: a checkout that never ran build-app.sh. The
    # home stamp belongs to some other build, so the answer is "no stamp".
    monkeypatch.setenv("DECK_DEV", "1")

    result = api.health_build(fresh=True)

    assert result["stamp_missing"] is True
    assert result["stale"] is False
    assert result["dev_mode"] is True
    assert "git_sha" not in result


@pytest.mark.parametrize("content", ["not json", "[1, 2]", ""])
def test_an_unreadable_bundled_stamp_counts_as_missing(stamps, checkout, content):
    stamps.write_text(content)

    result = api.health_build(fresh=True)

    assert result["stamp_missing"] is True
    assert result["stale"] is False


def test_the_stamp_sits_next_to_the_module_so_the_bundle_carries_it():
    # Quarterdeck.spec copies the whole backend folder into the .app.
    assert api._build_stamp_path() == Path(api.__file__).parent / "build-stamp.json"


def test_build_script_writes_the_stamp_only_into_the_source_tree():
    lines = [ln for ln in (REPO / "build-app.sh").read_text().splitlines()
             if re.search(r"build-stamp\.json", ln)]
    assert lines, "build-app.sh no longer writes a build stamp"
    assert all("backend" in ln for ln in lines), lines


def test_the_banner_gets_the_last_check_and_fresh_checks_now(monkeypatch):
    """The check runs git in the source checkout; on 2026-12-07 it took 12.5 s
    inside the request. The banner now gets the last answer, with the uptime
    of now; ?fresh=1 checks again."""
    calls = []
    monkeypatch.setattr(api, "_compute_build_health",
                        lambda: calls.append(1) or {"stale": False, "n": len(calls), "uptime_s": -1})
    api._build_health.clear()
    try:
        assert api.health_build()["n"] == 1
        second = api.health_build()
        assert second["n"] == 1 and len(calls) == 1
        assert second["uptime_s"] >= 0
        assert api.health_build(fresh=True)["n"] == 2
    finally:
        api._build_health.clear()
