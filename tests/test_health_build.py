"""/api/health/build describes the build that is running, not the last build made.

Every checkout that ran build-app.sh used to overwrite ~/.osa-kiro/build-stamp.json,
and the endpoint read that file before the stamp bundled in the app. The check then
reported the last build made anywhere. These tests pin the stamp next to the module
as the only source, and a home stamp as one that is never read.
"""
import json
import re
import subprocess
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


def _head_is(monkeypatch, sha):
    def fake_git(cmd, **kwargs):
        if "--show-toplevel" in cmd:
            raise subprocess.CalledProcessError(128, cmd)
        if cmd[:3] == ["git", "rev-parse", "HEAD"]:
            return sha + "\n"
        raise AssertionError(f"unexpected git call: {cmd}")

    monkeypatch.setattr(api.subprocess, "check_output", fake_git)


def test_reports_the_stamp_bundled_with_the_app_not_the_home_stamp(stamps, monkeypatch):
    stamps.write_text(json.dumps(_stamp(BUNDLED_SHA, "branch-of-this-app")))
    _head_is(monkeypatch, BUNDLED_SHA)

    result = api.health_build()

    assert result["git_sha"] == BUNDLED_SHA
    assert result["git_branch"] == "branch-of-this-app"
    assert result["stale"] is False


def test_app_is_stale_when_head_moved_past_its_own_build(stamps, monkeypatch):
    stamps.write_text(json.dumps(_stamp(BUNDLED_SHA, "branch-of-this-app")))
    # HEAD equals the foreign home stamp: the old code would have called this fresh.
    _head_is(monkeypatch, HOME_SHA)

    result = api.health_build()

    assert result["stale"] is True
    assert result["stale_reason"].startswith(f"git HEAD moved: built at {BUNDLED_SHA[:7]}")


def test_a_home_stamp_alone_is_not_used(stamps, monkeypatch):
    # No stamp next to the module: a checkout that never ran build-app.sh. The
    # home stamp belongs to some other build, so the answer is "no stamp".
    monkeypatch.setenv("DECK_DEV", "1")
    _head_is(monkeypatch, HOME_SHA)

    result = api.health_build()

    assert result["stamp_missing"] is True
    assert result["stale"] is False
    assert result["dev_mode"] is True
    assert "git_sha" not in result


@pytest.mark.parametrize("content", ["not json", "[1, 2]", ""])
def test_an_unreadable_bundled_stamp_counts_as_missing(stamps, monkeypatch, content):
    stamps.write_text(content)
    _head_is(monkeypatch, HOME_SHA)

    result = api.health_build()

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
