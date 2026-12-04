"""Subagent counts: one lock listing and one process map per sessions scan.

The bug: _find_subagent_count globbed *.lock across the 10,967-entry sessions
folder for every managed session on every scan, and walked the whole process
table once per visited pid to find descendants.
"""
import json
from pathlib import Path
from unittest.mock import patch

from backend import api

# bun 50 runs the parent session (lock pid 100). Its descendants: 150, which
# runs the subagent with lock pid 200, and 210 below that. 300 is unrelated.
TREE = {
    1: {"ppid": 0, "cmd": "launchd"},
    50: {"ppid": 1, "cmd": "bun tui.js"},
    100: {"ppid": 50, "cmd": "kiro-cli chat"},
    150: {"ppid": 50, "cmd": "sh -c kiro-cli"},
    200: {"ppid": 150, "cmd": "kiro-cli chat"},
    210: {"ppid": 200, "cmd": "node mcp"},
    300: {"ppid": 1, "cmd": "kiro-cli chat"},
}


def locks(folder: Path, **pids):
    for sid, pid in pids.items():
        (folder / f"{sid}.lock").write_text(json.dumps({"pid": pid}))


def test_counts_live_descendant_locks_only(tmp_path):
    locks(tmp_path, parent=100, sub=200, other=300, dead=210)
    alive = {100, 200, 300}
    with patch.object(api, "SESSIONS_DIR", tmp_path), \
         patch.object(api, "_proc_tree", return_value=TREE), \
         patch.object(api, "is_process_alive", side_effect=lambda pid: pid in alive):
        assert api._find_subagent_count("parent", {"pid": 100}) == 1


def test_shared_inputs_skip_the_glob_and_the_table_walk(tmp_path):
    locks(tmp_path, parent=100, sub=200, other=300)
    with patch.object(api, "SESSIONS_DIR", tmp_path), \
         patch.object(api, "_proc_tree", return_value=TREE), \
         patch.object(api, "is_process_alive", return_value=True):
        lock_pids = api._lock_pids(tmp_path.glob("*.lock"))
        children = api._proc_children(TREE)
        assert lock_pids == {"parent": 100, "sub": 200, "other": 300}
        assert sorted(children[50]) == [100, 150]
        with patch.object(Path, "glob", side_effect=AssertionError("globbed again")), \
             patch.object(api, "_proc_children", side_effect=AssertionError("rebuilt")):
            for _ in range(5):
                assert api._find_subagent_count("parent", {"pid": 100}, lock_pids, children) == 1


def test_no_bun_ancestor_means_no_subagents(tmp_path):
    locks(tmp_path, other=300)
    with patch.object(api, "SESSIONS_DIR", tmp_path), \
         patch.object(api, "_proc_tree", return_value=TREE):
        assert api._find_subagent_count("other", {"pid": 300}) == 0
        assert api._find_subagent_count("none", None) == 0
