"""One-line summaries of tool calls in the transcript (ROADMAP 2a).

The transcript endpoint returns, per tool call, a short line saying what the
call did: the command it ran, the file it touched, the pattern it searched for.
It must never return the arguments themselves, because a write's arguments
hold the whole file.
"""
import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import api
from backend.api import app

# TestClient reports a client host of "testclient", which the auth middleware
# treats as remote; these tests exercise the local path.
client = TestClient(app, client=("127.0.0.1", 45678))

CAP = api.TOOL_SUMMARY_MAX


def summary(name, inp):
    return api._tool_summary(name, inp)


class TestToolSummary:
    def test_shell_shows_the_command_on_one_line(self):
        assert summary("shell", {"command": "ls -la\n  | head -5",
                                 "__tool_use_purpose": "look around"}) == "ls -la | head -5"

    def test_long_values_are_capped(self):
        out = summary("execute_bash", {"command": "echo " + "x" * 500})
        assert len(out) == CAP
        assert out.endswith("…")

    def test_write_shows_verb_and_path_not_content(self):
        out = summary("write", {"command": "create", "path": "/repo/notes.md",
                                "content": "SECRET BODY " * 1000})
        assert out == "create /repo/notes.md"

    def test_str_replace_shows_path(self):
        out = summary("fs_write", {"command": "strReplace", "path": "/repo/a.py",
                                   "oldStr": "a", "newStr": "b"})
        assert out == "strReplace /repo/a.py"

    def test_read_lists_the_paths_of_its_operations(self):
        out = summary("read", {"operations": [
            {"mode": "Line", "path": "/a/one.md"},
            {"mode": "Line", "path": "/a/two.md"},
        ]})
        assert out == "/a/one.md, /a/two.md"

    def test_read_with_a_single_path(self):
        assert summary("fs_read", {"path": "/a/hot.md"}) == "/a/hot.md"

    def test_grep_shows_pattern_and_where(self):
        out = summary("grep", {"pattern": "TODO|FIXME", "path": "/repo", "include": "*.py"})
        assert out == "TODO|FIXME in /repo"

    def test_glob_with_only_a_pattern(self):
        assert summary("glob", {"pattern": "**/*.md"}) == "**/*.md"

    def test_search_and_fetch(self):
        assert summary("web_search", {"query": "kiro cli acp"}) == "kiro cli acp"
        assert summary("web_fetch", {"url": "https://example.com/a", "mode": "truncated"}) \
            == "https://example.com/a"

    def test_aws_shows_service_and_operation(self):
        out = summary("use_aws", {"service_name": "ec2", "operation_name": "describe-instances",
                                  "region": "eu-west-1", "label": "Check status",
                                  "parameters": {"Filters": []}})
        assert out == "ec2 describe-instances (eu-west-1)"

    def test_unknown_tool_falls_back_to_its_stated_purpose(self):
        assert summary("mystery", {"__tool_use_purpose": "Find the config",
                                   "blob": "x" * 9000}) == "Find the config"

    def test_home_folder_reads_as_tilde(self):
        import os
        home = os.path.expanduser("~")
        assert summary("read", {"path": f"{home}/notes/a.md"}) == "~/notes/a.md"
        assert summary("shell", {"command": f"ls {home}/x {home}/y"}) == "ls ~/x ~/y"

    def test_bad_input_gives_an_empty_summary(self):
        assert summary("shell", None) == ""
        assert summary("shell", "ls") == ""
        assert summary("shell", {"command": 42}) == "42"
        assert summary("read", {"operations": "not a list"}) == ""


class TestBlockToolsCarrySummaries:
    SID = "tool-summary-session"

    def _write(self, root: Path, entries):
        (root / f"{self.SID}.json").write_text(json.dumps({
            "session_id": self.SID, "title": "Tool summary test", "cwd": "/tmp",
        }))
        (root / f"{self.SID}.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries))

    @staticmethod
    def _assistant(*tool_uses):
        return {
            "kind": "AssistantMessage",
            "data": {
                "content": [{"kind": "toolUse", "data": t} for t in tool_uses],
                "message_id": "m1",
                "meta": {"timestamp": "2026-12-05T10:00:00Z"},
            },
        }

    def test_endpoint_returns_one_summary_per_call_and_no_arguments(self, tmp_path):
        body = "FULL FILE CONTENT " * 2000
        self._write(tmp_path, [self._assistant(
            {"toolUseId": "t1", "name": "shell", "input": {"command": "git status"}},
            {"toolUseId": "t2", "name": "write",
             "input": {"command": "create", "path": "/repo/big.md", "content": body}},
        )])
        with patch.object(api, "SESSIONS_DIR", tmp_path):
            res = client.get(f"/api/sessions/{self.SID}/messages")
        assert res.status_code == 200
        tools = res.json()["messages"][0]["tools"]
        assert tools == [
            {"id": "t1", "name": "shell", "summary": "git status"},
            {"id": "t2", "name": "write", "summary": "create /repo/big.md"},
        ]
        assert "FULL FILE CONTENT" not in res.text
