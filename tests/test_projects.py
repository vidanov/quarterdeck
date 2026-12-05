"""The projects view: transcript counts without parsing the archive, cached.

The bug: get_projects ran json.loads on every line of every transcript (1.3 GB
here) on a request thread. Warm it took 20 s, logged p50 41 s and max 197 s,
and a single 48 MB line held the GIL for 700 ms, so every other request froze
with it.
"""
import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from backend import api


def line(kind, **data):
    return json.dumps({"version": "v1", "kind": kind, "data": data}) + "\n"


def write_session(folder: Path, sid: str, cwd: Path, transcript: str):
    (folder / f"{sid}.json").write_text(json.dumps({"cwd": str(cwd), "title": sid}))
    (folder / f"{sid}.jsonl").write_text(transcript)


@pytest.fixture
def projects(tmp_path, monkeypatch):
    """A sessions folder, a counts file and cold caches, all under tmp_path."""
    folder = tmp_path / "sessions"
    folder.mkdir()
    monkeypatch.setattr(api, "SESSIONS_DIR", folder)
    monkeypatch.setattr(api, "PROJECTS_COUNTS_FILE", tmp_path / "projects-counts.json")
    monkeypatch.setattr(api, "_projects_counts", None)
    monkeypatch.setattr(api, "_projects_counts_dir", None)
    monkeypatch.setattr(api, "_projects_cache", {"data": None, "ts": 0.0, "gen": 0})
    monkeypatch.setattr(api, "_projects_refreshing", False)
    return folder


class TestTranscriptCounts:
    def test_counts_by_prefix_including_lines_over_a_megabyte(self, tmp_path):
        # Prompt lines carry the steering context and pass 1 MB: 107 of them in
        # the 200 largest transcripts here. Skipping long lines would drop them.
        path = tmp_path / "t.jsonl"
        path.write_text(
            line("Prompt", text="x" * (3 * 1024 * 1024))
            + line("AssistantMessage", text="hi")
            + line("ToolResults", out="y" * (2 * 1024 * 1024))
            + line("Prompt", text="again")
            + line("AssistantMessage", text="Prompt AssistantMessage")
        )
        assert api._transcript_counts(path) == (2, 2)

    def test_does_not_parse_lines_it_can_read_the_kind_of(self, tmp_path):
        path = tmp_path / "t.jsonl"
        # kiro-cli writes compact JSON; the prefix test also takes spaced JSON.
        compact = json.dumps({"version": "v1", "kind": "AssistantMessage"}, separators=(",", ":"))
        path.write_text(line("Prompt") + line("AssistantMessage") * 2 + compact + "\n")
        with patch.object(api.json, "loads", side_effect=AssertionError("parsed")):
            assert api._transcript_counts(path) == (1, 3)

    def test_line_still_being_written_is_not_counted(self, tmp_path):
        path = tmp_path / "t.jsonl"
        path.write_text(line("Prompt") + line("AssistantMessage")[:30])
        assert api._transcript_counts(path) == (1, 0)

    def test_lines_without_the_prefix_fall_back_to_parsing(self, tmp_path):
        path = tmp_path / "t.jsonl"
        path.write_text(
            json.dumps({"kind": "Prompt"}) + "\n"
            + json.dumps({"data": "Prompt", "kind": "AssistantMessage"}) + "\n"
            + json.dumps({"kind": "Other", "note": "AssistantMessage"}) + "\n"
            + "not json but mentions \"Prompt\"\n"
            # Over 1 MB and no prefix: skipped, never parsed.
            + json.dumps({"kind": "Prompt", "pad": "z" * (2 * 1024 * 1024)}) + "\n"
        )
        assert api._transcript_counts(path) == (1, 1)


class TestProjectsCountsCache:
    def test_unchanged_transcripts_are_not_read_again(self, projects, tmp_path):
        cwd = tmp_path / "PROJECTS" / "widget"
        write_session(projects, "one", cwd, line("Prompt") + line("AssistantMessage"))
        first = api._compute_projects()
        assert first["projects"][0]["total_turns"] == 1
        with patch.object(api, "_transcript_counts", side_effect=AssertionError("re-read")):
            again = api._compute_projects()
        assert again == first

    def test_a_grown_transcript_is_counted_again(self, projects, tmp_path):
        cwd = tmp_path / "PROJECTS" / "widget"
        write_session(projects, "one", cwd, line("Prompt"))
        assert api._compute_projects()["projects"][0]["total_turns"] == 1
        with (projects / "one.jsonl").open("a") as f:
            f.write(line("Prompt") + line("AssistantMessage"))
        project = api._compute_projects()["projects"][0]
        assert (project["total_turns"], project["total_messages"]) == (2, 1)

    def test_counts_survive_a_restart(self, projects, tmp_path, monkeypatch):
        cwd = tmp_path / "PROJECTS" / "widget"
        write_session(projects, "one", cwd, line("Prompt") * 4)
        api._compute_projects()
        saved = json.loads(api.PROJECTS_COUNTS_FILE.read_text())
        assert saved["dir"] == str(projects)
        assert saved["files"]["one.jsonl"][2:] == [4, 0]
        monkeypatch.setattr(api, "_projects_counts", None)  # a fresh process
        with patch.object(api, "_transcript_counts", side_effect=AssertionError("re-read")):
            assert api._compute_projects()["projects"][0]["total_turns"] == 4

    def test_another_folder_does_not_reuse_the_counts(self, projects, tmp_path, monkeypatch):
        cwd = tmp_path / "PROJECTS" / "widget"
        write_session(projects, "one", cwd, line("Prompt"))
        api._compute_projects()
        other = tmp_path / "other"
        other.mkdir()
        write_session(other, "one", cwd, line("Prompt") * 3)
        # Same name, same size class: only the folder tells them apart.
        monkeypatch.setattr(api, "SESSIONS_DIR", other)
        assert api._compute_projects()["projects"][0]["total_turns"] == 3

    def test_deleted_transcripts_leave_the_cache(self, projects, tmp_path):
        cwd = tmp_path / "PROJECTS" / "widget"
        write_session(projects, "one", cwd, line("Prompt"))
        write_session(projects, "two", cwd, line("Prompt"))
        api._compute_projects()
        (projects / "two.json").unlink()
        (projects / "two.jsonl").unlink()
        api._compute_projects()
        assert set(json.loads(api.PROJECTS_COUNTS_FILE.read_text())["files"]) == {"one.jsonl"}


class TestProjectsEndpoint:
    def test_response_shape(self, projects, tmp_path):
        write_session(projects, "one", tmp_path / "PROJECTS" / "widget", line("Prompt"))
        first = api.get_projects()
        assert set(first) == {"projects", "hot", "abandoned", "cached", "age_seconds"}
        assert first["cached"] is False and first["age_seconds"] == 0
        session = first["projects"][0]["sessions"][0]
        assert set(session) == {"id", "title", "cwd", "cwd_display", "created_at", "updated_at",
                                "turns", "messages", "status", "is_active"}
        second = api.get_projects()
        assert second["cached"] is True
        assert {k: v for k, v in second.items() if k not in ("cached", "age_seconds")} == \
            {k: v for k, v in first.items() if k not in ("cached", "age_seconds")}

    def test_stale_result_is_served_while_one_refresh_runs(self, projects, tmp_path, monkeypatch):
        write_session(projects, "one", tmp_path / "PROJECTS" / "widget", line("Prompt"))
        api.get_projects()
        api._projects_cache["ts"] -= api.PROJECTS_TTL + 1  # make it stale

        entered, release = threading.Event(), threading.Event()
        calls = []
        real = api._compute_projects

        def slow():
            calls.append(1)
            entered.set()
            assert release.wait(5)
            return real()

        monkeypatch.setattr(api, "_compute_projects", slow)
        try:
            started = time.monotonic()
            answers = [api.get_projects() for _ in range(20)]
            assert time.monotonic() - started < 1, "polls must not wait for the scan"
            assert entered.wait(2)
            assert all(a["cached"] is True for a in answers)
            assert answers[0]["projects"][0]["total_turns"] == 1
            assert len(calls) == 1, "exactly one background refresh"
        finally:
            release.set()
        for _ in range(200):
            if not api._projects_refreshing:
                break
            time.sleep(0.01)
        assert not api._projects_refreshing
        assert api._projects_cache["ts"] > time.time() - 5

    def test_invalidation_waits_for_a_fresh_scan(self, projects, tmp_path):
        write_session(projects, "one", tmp_path / "PROJECTS" / "widget", line("Prompt"))
        api.get_projects()
        write_session(projects, "two", tmp_path / "PROJECTS" / "gadget", line("Prompt"))
        api._invalidate_projects_cache()
        names = {p["name"] for p in api.get_projects()["projects"]}
        assert names == {"widget", "gadget"}

    def test_refresh_started_before_an_invalidation_is_not_published(self, projects, tmp_path, monkeypatch):
        write_session(projects, "one", tmp_path / "PROJECTS" / "widget", line("Prompt"))
        real = api._compute_projects

        def invalidated_midway():
            result = real()
            api._invalidate_projects_cache()  # a delete lands during the scan
            return result

        monkeypatch.setattr(api, "_compute_projects", invalidated_midway)
        api.get_projects(refresh=True)
        assert api._projects_cache["data"] is None

    def test_concurrent_first_calls_share_one_scan(self, projects, tmp_path, monkeypatch):
        write_session(projects, "one", tmp_path / "PROJECTS" / "widget", line("Prompt"))
        calls = []
        real = api._compute_projects

        def counted():
            calls.append(1)
            time.sleep(0.2)
            return real()

        monkeypatch.setattr(api, "_compute_projects", counted)
        threads = [threading.Thread(target=api.get_projects) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        assert len(calls) == 1
