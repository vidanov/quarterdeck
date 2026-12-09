"""Tests for the tmux session manager's pure logic.

Process-tree walking, correlation, and state persistence are covered here
without touching tmux. Real spawn/send/capture behaviour is verified against a
live kiro-cli session instead — see docs/ARCHITECTURE-pty-api.md.
"""
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import config
from backend import tmux_manager as tm


class TestProcessTree:
    def test_direct_child_is_descendant(self):
        tree = {200: 100, 100: 1}
        assert tm._is_descendant(200, 100, tree)

    def test_grandchild_is_descendant(self):
        tree = {300: 200, 200: 100, 100: 1}
        assert tm._is_descendant(300, 100, tree)

    def test_pid_is_its_own_ancestor(self):
        assert tm._is_descendant(100, 100, {100: 1})

    def test_sibling_is_not_descendant(self):
        tree = {200: 1, 100: 1}
        assert not tm._is_descendant(200, 100, tree)

    def test_cycle_does_not_hang(self):
        # Defensive: a malformed ps snapshot must not spin forever.
        assert not tm._is_descendant(200, 999, {200: 100, 100: 200})

    def test_unknown_pid_is_not_descendant(self):
        assert not tm._is_descendant(0, 100, {})

    def test_real_tree_has_launchd(self):
        tree = tm._process_tree()
        assert tree, "ps returned nothing"
        assert tm._is_descendant(os.getpid(), 1, tree)


class TestCorrelate:
    @pytest.fixture(autouse=True)
    def _no_real_v3_locks(self):
        # The V1 cases below must not see the V3 sessions on this Mac.
        with patch.object(tm._v3, "lock_files", return_value=[]):
            yield

    def _write_lock(self, tmp: Path, session_id: str, pid: int, started_at: str):
        (tmp / f"{session_id}.lock").write_text(
            json.dumps({"pid": pid, "started_at": started_at})
        )

    def test_finds_descendant_lock(self, tmp_path):
        self._write_lock(tmp_path, "aaa", 500, "2026-01-01T00:00:00Z")
        with patch.object(tm, "SESSIONS_DIR", tmp_path), \
             patch.object(tm, "_process_tree", return_value={500: 400, 400: 1}):
            assert tm._correlate(400, set()) == "aaa"

    def test_ignores_unrelated_lock(self, tmp_path):
        self._write_lock(tmp_path, "bbb", 500, "2026-01-01T00:00:00Z")
        with patch.object(tm, "SESSIONS_DIR", tmp_path), \
             patch.object(tm, "_process_tree", return_value={500: 1}):
            assert tm._correlate(400, set()) is None

    def test_prefers_earliest_started_lock(self, tmp_path):
        # Both descend from the pane pid; the main session locks first, the
        # subagent later. Earliest wins.
        self._write_lock(tmp_path, "main", 500, "2026-01-01T00:00:01Z")
        self._write_lock(tmp_path, "subagent", 600, "2026-01-01T00:00:09Z")
        with patch.object(tm, "SESSIONS_DIR", tmp_path), \
             patch.object(tm, "_process_tree",
                          return_value={500: 400, 600: 500, 400: 1}):
            assert tm._correlate(400, set()) == "main"

    def test_skips_claimed_ids(self, tmp_path):
        self._write_lock(tmp_path, "taken", 500, "2026-01-01T00:00:01Z")
        self._write_lock(tmp_path, "free", 600, "2026-01-01T00:00:09Z")
        with patch.object(tm, "SESSIONS_DIR", tmp_path), \
             patch.object(tm, "_process_tree",
                          return_value={500: 400, 600: 400, 400: 1}):
            assert tm._correlate(400, {"taken"}) == "free"

    def test_tolerates_half_written_lock(self, tmp_path):
        (tmp_path / "partial.lock").write_text('{"pid":')
        self._write_lock(tmp_path, "good", 500, "2026-01-01T00:00:00Z")
        with patch.object(tm, "SESSIONS_DIR", tmp_path), \
             patch.object(tm, "_process_tree", return_value={500: 400, 400: 1}):
            assert tm._correlate(400, set()) == "good"

    def test_no_locks_at_all(self, tmp_path):
        with patch.object(tm, "SESSIONS_DIR", tmp_path), \
             patch.object(tm, "_process_tree", return_value={}):
            assert tm._correlate(400, set()) is None

    def test_finds_a_v3_session_lock_in_its_own_folder(self, tmp_path):
        # A chat dispatched on the V3 engine writes <hash>/sess_*/.lock, never
        # SESSIONS_DIR/<id>.lock. Missing it left the card "Starting…" for good.
        v1 = tmp_path / "cli"
        v1.mkdir()
        lock = tmp_path / "0123456789abcdef" / "sess_new" / ".lock"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"pid": 700, "started_at": "2026-01-01T00:00:00Z"}))
        with patch.object(tm, "SESSIONS_DIR", v1), \
             patch.object(tm._v3, "lock_files", return_value=[("sess_new", lock)]), \
             patch.object(tm._v3, "lock_path", return_value=lock), \
             patch.object(tm, "_process_tree", return_value={700: 650, 650: 400, 400: 1}):
            assert tm._correlate(400, set()) == "sess_new"


class TestV3Locks:
    def test_lock_files_lists_only_sessions_holding_a_lock(self, tmp_path):
        from backend import v3
        ws = tmp_path / "0123456789abcdef"
        (ws / "sess_live").mkdir(parents=True)
        (ws / "sess_live" / ".lock").write_text("{}")
        (ws / "sess_done").mkdir()
        with patch.object(v3, "KIRO_SESSIONS_ROOT", tmp_path):
            assert v3.lock_files() == [("sess_live", ws / "sess_live" / ".lock")]


class TestState:
    def test_missing_file_gives_empty_state(self, tmp_path):
        with patch.object(tm, "MANAGED_FILE", tmp_path / "nope.json"):
            assert tm.load_state() == {"managed": {}, "pending": {}, "unclaimed": {}}

    def test_corrupt_file_gives_empty_state(self, tmp_path):
        path = tmp_path / "managed.json"
        path.write_text("{not json")
        with patch.object(tm, "MANAGED_FILE", path):
            assert tm.load_state() == {"managed": {}, "pending": {}, "unclaimed": {}}

    def test_partial_state_is_filled_in(self, tmp_path):
        path = tmp_path / "managed.json"
        path.write_text(json.dumps({"managed": {"x": {"tmux": "kiro-x"}}}))
        with patch.object(tm, "MANAGED_FILE", path):
            state = tm.load_state()
        assert state["managed"] == {"x": {"tmux": "kiro-x"}}
        assert state["pending"] == {}

    def test_roundtrip(self, tmp_path):
        path = tmp_path / "sub" / "managed.json"
        state = {"managed": {"abc": {"tmux": "kiro-abc"}}, "pending": {},
                 "unclaimed": {}}
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "STATE_DIR", path.parent):
            tm.save_state(state)
            assert tm.load_state() == state

    def test_save_leaves_no_temp_file(self, tmp_path):
        path = tmp_path / "managed.json"
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "STATE_DIR", tmp_path):
            tm.save_state({"managed": {}, "pending": {}})
        assert [p.name for p in tmp_path.iterdir()] == ["managed.json"]


class TestNaming:
    def test_tmux_name(self):
        assert tm.tmux_name("abc-123") == "kiro-abc-123"

    def test_attach_command(self):
        assert tm.attach_command("abc") == "tmux attach -t kiro-abc"

    def test_real_resolves_home(self):
        assert tm._real("~").startswith("/")


class TestGuards:
    def test_send_text_without_session(self):
        with patch.object(tm, "list_tmux_sessions", return_value=[]):
            r = tm.send_text("ghost", "hi")
        assert not r["ok"]
        assert "No tmux session" in r["error"]

    def test_send_key_without_session(self):
        with patch.object(tm, "list_tmux_sessions", return_value=[]):
            assert not tm.send_key("ghost", "y")["ok"]

    def test_send_text_on_dead_pane(self):
        with patch.object(tm, "list_tmux_sessions", return_value=["kiro-x"]), \
             patch.object(tm, "pane_dead", return_value=True):
            r = tm.send_text("x", "hi")
        assert not r["ok"]
        assert "exited" in r["error"]

    def test_capture_without_session_is_empty(self):
        with patch.object(tm, "list_tmux_sessions", return_value=[]):
            assert tm.capture("ghost") == ""

    def test_spawn_rejects_missing_dir(self, tmp_path):
        r = tm.spawn(str(tmp_path / "does-not-exist"))
        assert not r["ok"]
        assert "not found" in r["error"]

    def test_kill_unmanaged(self, tmp_path):
        with patch.object(tm, "MANAGED_FILE", tmp_path / "m.json"), \
             patch.object(tm, "list_tmux_sessions", return_value=[]):
            assert not tm.kill("ghost")["ok"]

    def test_resume_refuses_already_managed(self, tmp_path):
        with patch.object(tm, "MANAGED_FILE", tmp_path / "m.json"), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-abc"]):
            r = tm.spawn(str(tmp_path), resume_id="abc")
        assert not r["ok"]
        assert "already managed" in r["error"]


class TestPendingOwners:
    """A pending spawn whose session already exists on disk must be recognised.

    Otherwise the listing shows the same agent twice — a `starting` placeholder
    and a `foreign` session it does not know it owns.
    """

    def _state(self, tmp_path, pending, managed=None):
        path = tmp_path / "managed.json"
        path.write_text(json.dumps({"managed": managed or {}, "pending": pending}))
        return path

    def _lock(self, dir_, session_id, pid, started_at):
        (dir_ / f"{session_id}.lock").write_text(
            json.dumps({"pid": pid, "started_at": started_at}))

    def test_no_pendings_is_empty(self, tmp_path):
        path = self._state(tmp_path, {})
        with patch.object(tm, "MANAGED_FILE", path):
            assert tm.pending_owners() == {}

    def test_matches_pending_to_its_session(self, tmp_path):
        locks = tmp_path / "locks"
        locks.mkdir()
        self._lock(locks, "sess-a", 500, "2026-01-01T00:00:00Z")
        path = self._state(tmp_path, {"n1": {"tmux": "osa-pending-n1", "root_pid": 100}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "SESSIONS_DIR", locks), \
             patch.object(tm, "_process_tree", return_value={500: 100, 100: 1}):
            assert tm.pending_owners() == {"n1": "sess-a"}

    def test_unrelated_session_is_not_claimed(self, tmp_path):
        locks = tmp_path / "locks"
        locks.mkdir()
        self._lock(locks, "someone-else", 500, "2026-01-01T00:00:00Z")
        path = self._state(tmp_path, {"n1": {"tmux": "osa-pending-n1", "root_pid": 100}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "SESSIONS_DIR", locks), \
             patch.object(tm, "_process_tree", return_value={500: 999, 999: 1, 100: 1}):
            assert tm.pending_owners() == {}

    def test_two_pendings_do_not_claim_one_session(self, tmp_path):
        """The bug this guards: both nonces resolving to the same id would let
        one agent be hidden twice and another not at all."""
        locks = tmp_path / "locks"
        locks.mkdir()
        self._lock(locks, "shared", 500, "2026-01-01T00:00:00Z")
        path = self._state(tmp_path, {
            "n1": {"tmux": "osa-pending-n1", "root_pid": 100},
            "n2": {"tmux": "osa-pending-n2", "root_pid": 100},
        })
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "SESSIONS_DIR", locks), \
             patch.object(tm, "_process_tree", return_value={500: 100, 100: 1}):
            owners = tm.pending_owners()
        assert list(owners) == ["n1"]
        assert owners["n1"] == "shared"

    def test_already_managed_session_is_not_reclaimed(self, tmp_path):
        locks = tmp_path / "locks"
        locks.mkdir()
        self._lock(locks, "sess-a", 500, "2026-01-01T00:00:00Z")
        path = self._state(
            tmp_path,
            {"n1": {"tmux": "osa-pending-n1", "root_pid": 100}},
            managed={"sess-a": {"tmux": "kiro-sess-a"}},
        )
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "SESSIONS_DIR", locks), \
             patch.object(tm, "_process_tree", return_value={500: 100, 100: 1}):
            assert tm.pending_owners() == {}


class TestReapPendings:
    """A pending entry outlives the thread that would resolve it if the backend
    dies first, leaving a `starting` card no UI action can remove."""

    def _state(self, tmp_path, pending):
        path = tmp_path / "managed.json"
        path.write_text(json.dumps({"managed": {}, "pending": pending}))
        return path

    def test_drops_pending_whose_tmux_is_gone(self, tmp_path):
        path = self._state(tmp_path, {"n1": {"tmux": "osa-pending-n1"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "STATE_DIR", tmp_path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-other"]):
            assert tm.reap_pendings() == ["n1"]
            assert tm.load_state()["pending"] == {}

    def test_keeps_pending_whose_tmux_is_alive(self, tmp_path):
        path = self._state(tmp_path, {"n1": {"tmux": "osa-pending-n1"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "STATE_DIR", tmp_path), \
             patch.object(tm, "list_tmux_sessions", return_value=["osa-pending-n1"]):
            assert tm.reap_pendings() == []
            assert "n1" in tm.load_state()["pending"]

    def test_no_pendings_does_not_call_tmux(self, tmp_path):
        path = self._state(tmp_path, {})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions") as listed:
            assert tm.reap_pendings() == []
            listed.assert_not_called()


class TestCancelPending:
    def _state(self, tmp_path, pending):
        path = tmp_path / "managed.json"
        path.write_text(json.dumps({"managed": {}, "pending": pending}))
        return path

    def test_unknown_nonce_is_reported(self, tmp_path):
        path = self._state(tmp_path, {})
        with patch.object(tm, "MANAGED_FILE", path):
            result = tm.cancel_pending("nope")
        assert result["ok"] is False

    def test_kills_live_tmux_and_drops_entry(self, tmp_path):
        path = self._state(tmp_path, {"n1": {"tmux": "osa-pending-n1"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "STATE_DIR", tmp_path), \
             patch.object(tm, "list_tmux_sessions", return_value=["osa-pending-n1"]), \
             patch.object(tm, "_tmux") as run:
            result = tm.cancel_pending("n1")
        assert result["killed_tmux"] is True
        assert run.call_args[0][:2] == ("kill-session", "-t")
        with patch.object(tm, "MANAGED_FILE", path):
            assert tm.load_state()["pending"] == {}

    def test_dead_tmux_still_drops_entry(self, tmp_path):
        path = self._state(tmp_path, {"n1": {"tmux": "osa-pending-n1"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "STATE_DIR", tmp_path), \
             patch.object(tm, "list_tmux_sessions", return_value=[]), \
             patch.object(tm, "_tmux") as run:
            result = tm.cancel_pending("n1")
        assert result["killed_tmux"] is False
        run.assert_not_called()
        with patch.object(tm, "MANAGED_FILE", path):
            assert tm.load_state()["pending"] == {}


class TestResize:
    """Geometry is clamped before it reaches tmux, which accepts absurd sizes."""

    def test_unmanaged_session_is_refused(self):
        with patch.object(tm, "session_exists", return_value=False):
            assert tm.resize("abc", 100, 30)["ok"] is False

    def test_clamps_out_of_range_geometry(self):
        with patch.object(tm, "session_exists", return_value=True), \
             patch.object(tm, "geometry", return_value=(1, 1)), \
             patch.object(tm, "_tmux") as run:
            result = tm.resize("abc", 99999, 1)
        assert result["cols"] == tm.MAX_COLS
        assert result["rows"] == tm.MIN_ROWS
        assert "-x" in run.call_args[0] and "-y" in run.call_args[0]

    def test_unchanged_geometry_skips_the_tmux_call(self):
        """A redraw per poll would flicker the TUI for no reason."""
        with patch.object(tm, "session_exists", return_value=True), \
             patch.object(tm, "geometry", return_value=(100, 30)), \
             patch.object(tm, "_tmux") as run:
            result = tm.resize("abc", 100, 30)
        assert result["changed"] is False
        run.assert_not_called()

    def test_geometry_parses_tmux_output(self):
        with patch.object(tm, "session_exists", return_value=True), \
             patch.object(tm, "_tmux", return_value="180x50\n"):
            assert tm.geometry("abc") == (180, 50)

    def test_geometry_tolerates_junk(self):
        with patch.object(tm, "session_exists", return_value=True), \
             patch.object(tm, "_tmux", return_value="not-a-size"):
            assert tm.geometry("abc") is None


class TestServerConfig:
    """Quarterdeck must not cold-start a tmux server under the user's config.

    ~/.tmux.conf ending in tpm with `@continuum-restore 'on'` turns a cold
    start into a fleet resurrection: one dispatch brought back 38 sessions from
    an eight-day-old tmux-resurrect snapshot and re-ran every saved pane
    command. Passing our own `-f` is what stops it, so the flag itself is the
    thing worth asserting.
    """

    def test_every_call_carries_our_server_config(self):
        argv = config.tmux_base_argv()
        assert argv[0] == "tmux"
        assert argv[1] == "-f"
        assert argv[2] == str(config.TMUX_CONF)

    def test_tmux_prepends_the_config_flag(self):
        with patch.object(tm.subprocess, "run") as run, \
             patch.object(tm, "_note_cold_start"):
            run.return_value = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            tm._tmux("list-sessions")
        sent = run.call_args[0][0]
        assert sent[:2] == ["tmux", "-f"]
        assert sent[-1] == "list-sessions"

    def test_config_loads_no_plugins(self):
        """tpm is the whole mechanism — the file must never grow a plugin line."""
        directives = [ln.strip() for ln in config.TMUX_CONF_BODY.splitlines()
                      if ln.strip() and not ln.lstrip().startswith("#")]
        assert not [d for d in directives if "tpm" in d or "@plugin" in d
                    or d.startswith("run") or "source-file" in d]
        assert "set -g @continuum-restore 'off'" in directives

    def test_written_config_is_refreshed_when_stale(self, tmp_path, monkeypatch):
        conf = tmp_path / "tmux.conf"
        conf.write_text("set -g @continuum-restore 'on'\n")  # a stale copy
        monkeypatch.setattr(config, "TMUX_CONF", conf)
        monkeypatch.setattr(config, "TMUX_CONF_MANAGED", True)
        assert config.tmux_base_argv() == ["tmux", "-f", str(conf)]
        assert conf.read_text() == config.TMUX_CONF_BODY

    def test_user_supplied_config_is_never_rewritten(self, tmp_path, monkeypatch):
        conf = tmp_path / "mine.conf"
        conf.write_text("set -g mouse off\n")
        monkeypatch.setattr(config, "TMUX_CONF", conf)
        monkeypatch.setattr(config, "TMUX_CONF_MANAGED", False)
        assert config.tmux_base_argv() == ["tmux", "-f", str(conf)]
        assert conf.read_text() == "set -g mouse off\n"

    def test_config_is_read_once_per_process(self, tmp_path, monkeypatch):
        # Every tmux call used to open, read and compare the file. Checked once,
        # it is not touched again, even if it changes on disk.
        conf = tmp_path / "tmux.conf"
        monkeypatch.setattr(config, "TMUX_CONF", conf)
        monkeypatch.setattr(config, "TMUX_CONF_MANAGED", True)
        assert config.tmux_base_argv() == ["tmux", "-f", str(conf)]
        assert conf.read_text() == config.TMUX_CONF_BODY
        with patch.object(Path, "read_text", side_effect=AssertionError("read again")), \
             patch.object(Path, "exists", side_effect=AssertionError("checked again")):
            for _ in range(5):
                argv = config.tmux_base_argv()
                assert argv == ["tmux", "-f", str(conf)]
        argv.append("mutated")
        assert config.tmux_base_argv() == ["tmux", "-f", str(conf)]

    def test_failed_write_is_retried(self, tmp_path, monkeypatch):
        conf = tmp_path / "ro" / "tmux.conf"
        monkeypatch.setattr(config, "TMUX_CONF", conf)
        monkeypatch.setattr(config, "TMUX_CONF_MANAGED", True)
        with patch.object(Path, "write_text", side_effect=OSError("read-only")):
            assert config.tmux_base_argv() == ["tmux"]
        assert config.tmux_base_argv() == ["tmux", "-f", str(conf)]

    def test_opting_out_passes_no_config(self, monkeypatch):
        monkeypatch.setattr(config, "TMUX_CONF", None)
        assert config.tmux_base_argv() == ["tmux"]

    def test_missing_user_config_is_not_invented(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "TMUX_CONF", tmp_path / "absent.conf")
        monkeypatch.setattr(config, "TMUX_CONF_MANAGED", False)
        assert config.tmux_base_argv() == ["tmux"]


def _write_state(tmp_path, managed=None, pending=None, unclaimed=None):
    path = tmp_path / "managed.json"
    path.write_text(json.dumps({
        "managed": managed or {}, "pending": pending or {},
        "unclaimed": unclaimed or {},
    }))
    return path


class TestBoundedAdoption:
    """reconcile() adopts stray kiro-* sessions — but not a whole restored fleet.

    tmux-continuum brought back 38 sessions from an old snapshot; reconcile
    adopted every one, so the UI showed them as the user's sessions and the
    summary worker queued a summary per resurrected agent. A handful of strays
    is a restarted backend finding its own work; dozens at once is not.
    """

    def test_a_few_strays_are_adopted(self, tmp_path):
        path = _write_state(tmp_path)
        names = [f"kiro-s{i}" for i in range(3)]
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=names), \
             patch.object(tm, "_read_meta", return_value={"cwd": "/tmp"}):
            result = tm.reconcile()
            assert sorted(result["adopted"]) == ["s0", "s1", "s2"]
            assert result["unclaimed"] == []
            assert sorted(tm.load_state()["managed"]) == ["s0", "s1", "s2"]

    def test_a_burst_is_held_back_not_adopted(self, tmp_path):
        path = _write_state(tmp_path)
        names = [f"kiro-s{i}" for i in range(tm.ADOPT_LIMIT + 1)]
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=names), \
             patch.object(tm, "_read_meta", return_value={"cwd": "/tmp"}):
            result = tm.reconcile()
            state = tm.load_state()
        assert result["adopted"] == []
        assert sorted(result["unclaimed"]) == sorted(names)
        assert state["managed"] == {}
        assert sorted(state["unclaimed"]) == sorted(names)

    def test_a_held_stray_is_not_adopted_on_the_next_pass(self, tmp_path):
        """Otherwise the fleet would be adopted one reconcile later, in twos."""
        path = _write_state(tmp_path, unclaimed={"kiro-s0": {"first_seen": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-s0"]), \
             patch.object(tm, "_read_meta", return_value={"cwd": "/tmp"}):
            result = tm.reconcile()
        assert result["adopted"] == []
        assert list(json.loads(path.read_text())["unclaimed"]) == ["kiro-s0"]

    def test_a_stray_that_is_gone_is_forgotten(self, tmp_path):
        path = _write_state(tmp_path, unclaimed={"kiro-s0": {"first_seen": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=[]):
            tm.reconcile()
        assert tm.load_state()["unclaimed"] == {}

    def test_claiming_moves_a_stray_into_managed(self, tmp_path):
        path = _write_state(tmp_path, unclaimed={"kiro-s0": {"first_seen": 1.0},
                                                 "kiro-s1": {"first_seen": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-s0", "kiro-s1"]), \
             patch.object(tm, "_read_meta", return_value={"cwd": "/tmp"}):
            assert tm.claim_unclaimed(["kiro-s0"])["claimed"] == ["kiro-s0"]
            state = tm.load_state()
        assert "s0" in state["managed"]
        assert list(state["unclaimed"]) == ["kiro-s1"]

    def test_killing_strays_defaults_to_a_dry_run(self, tmp_path):
        path = _write_state(tmp_path, unclaimed={"kiro-s0": {"first_seen": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-s0"]), \
             patch.object(tm, "_tmux") as run:
            result = tm.kill_unclaimed()
        assert result == {"ok": True, "dry_run": True, "would_kill": ["kiro-s0"]}
        run.assert_not_called()
        assert list(json.loads(path.read_text())["unclaimed"]) == ["kiro-s0"]

    def test_killing_strays_touches_only_recorded_strays(self, tmp_path):
        """A managed session's name passed in by mistake must not be killed."""
        path = _write_state(tmp_path,
                            managed={"mine": {"tmux": "kiro-mine"}},
                            unclaimed={"kiro-s0": {"first_seen": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-s0", "kiro-mine"]), \
             patch.object(tm, "_tmux") as run:
            result = tm.kill_unclaimed(["kiro-s0", "kiro-mine"], dry_run=False)
        assert result["killed"] == ["kiro-s0"]
        killed = [c[0][2] for c in run.call_args_list]
        assert killed == ["kiro-s0"]
        assert "mine" in json.loads(path.read_text())["managed"]


class TestDeadPaneReaper:
    """remain-on-exit keeps a crashed pane readable; it also leaks corpses."""

    def test_first_sighting_only_records_the_time_of_death(self, tmp_path):
        path = _write_state(tmp_path, managed={"a": {"tmux": "kiro-a"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=True), \
             patch.object(tm, "_tmux") as run:
            result = tm.reap_dead_panes(ttl=3600)
        assert result["killed"] == [] and result["watching"] == ["a"]
        run.assert_not_called()
        assert json.loads(path.read_text())["managed"]["a"]["dead_since"] > 0

    def test_a_corpse_past_the_ttl_is_killed(self, tmp_path):
        path = _write_state(tmp_path, managed={
            "a": {"tmux": "kiro-a", "dead_since": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=True), \
             patch.object(tm, "_tmux") as run:
            result = tm.reap_dead_panes(ttl=3600)
        assert result["killed"] == ["a"]
        assert run.call_args[0][:3] == ("kill-session", "-t", "kiro-a")
        assert json.loads(path.read_text())["managed"] == {}

    def test_a_live_pane_is_never_killed(self, tmp_path):
        """Including one marked dead earlier — a resumed session must survive."""
        path = _write_state(tmp_path, managed={
            "a": {"tmux": "kiro-a", "dead_since": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=False), \
             patch.object(tm, "_tmux") as run:
            result = tm.reap_dead_panes(ttl=3600)
        assert result["killed"] == [] and result["revived"] == ["a"]
        run.assert_not_called()
        assert "dead_since" not in json.loads(path.read_text())["managed"]["a"]

    def test_dry_run_reports_without_killing(self, tmp_path):
        path = _write_state(tmp_path, managed={
            "a": {"tmux": "kiro-a", "dead_since": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=True), \
             patch.object(tm, "_tmux") as run:
            result = tm.reap_dead_panes(ttl=3600, dry_run=True)
        assert result["killed"] == ["a"]
        run.assert_not_called()
        assert "a" in json.loads(path.read_text())["managed"]

    def test_zero_ttl_disables_the_reaper(self, tmp_path):
        path = _write_state(tmp_path, managed={
            "a": {"tmux": "kiro-a", "dead_since": 1.0}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "pane_dead", return_value=True), \
             patch.object(tm, "_tmux") as run:
            assert tm.reap_dead_panes(ttl=0)["disabled"] is True
        run.assert_not_called()


class TestIdleReaper:
    """Kills live sessions, so what it refuses to touch is the important part."""

    def _managed(self, tmp_path, sessions):
        return _write_state(tmp_path, managed=sessions)

    def test_an_idle_session_is_a_candidate_but_not_killed_on_a_dry_run(self, tmp_path):
        path = self._managed(tmp_path, {"a": {"tmux": "kiro-a"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=False), \
             patch.object(tm, "gated_sessions", return_value=set()), \
             patch.object(tm, "pending_approvals", return_value=[]), \
             patch.object(tm, "stack_get", return_value=[]), \
             patch.object(tm, "last_activity", return_value=1.0), \
             patch.object(tm, "kill") as kill:
            result = tm.reap_idle_sessions(idle=3600)
        assert [c["session_id"] for c in result["would_kill"]] == ["a"]
        kill.assert_not_called()

    def test_a_recently_active_session_is_kept(self, tmp_path):
        import time as _t
        path = self._managed(tmp_path, {"a": {"tmux": "kiro-a"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=False), \
             patch.object(tm, "gated_sessions", return_value=set()), \
             patch.object(tm, "pending_approvals", return_value=[]), \
             patch.object(tm, "stack_get", return_value=[]), \
             patch.object(tm, "last_activity", return_value=_t.time()), \
             patch.object(tm, "kill") as kill:
            result = tm.reap_idle_sessions(idle=3600, dry_run=False)
        assert result["killed"] == []
        kill.assert_not_called()

    def test_a_gated_session_is_never_reaped(self, tmp_path):
        path = self._managed(tmp_path, {"a": {"tmux": "kiro-a"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=False), \
             patch.object(tm, "gated_sessions", return_value={"a"}), \
             patch.object(tm, "pending_approvals", return_value=[]), \
             patch.object(tm, "stack_get", return_value=[]), \
             patch.object(tm, "last_activity", return_value=1.0), \
             patch.object(tm, "kill") as kill:
            result = tm.reap_idle_sessions(idle=3600, dry_run=False)
        assert result["killed"] == []
        assert result["kept"] == [{"session_id": "a", "why": "mid-workflow"}]
        kill.assert_not_called()

    def test_a_queued_stack_item_protects_a_session(self, tmp_path):
        path = self._managed(tmp_path, {"a": {"tmux": "kiro-a"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=False), \
             patch.object(tm, "gated_sessions", return_value=set()), \
             patch.object(tm, "pending_approvals", return_value=[]), \
             patch.object(tm, "stack_get", return_value=[{"id": "1", "text": "next"}]), \
             patch.object(tm, "last_activity", return_value=1.0), \
             patch.object(tm, "kill") as kill:
            assert tm.reap_idle_sessions(idle=3600, dry_run=False)["killed"] == []
        kill.assert_not_called()

    def test_an_unknown_timestamp_is_not_treated_as_idle(self, tmp_path):
        path = self._managed(tmp_path, {"a": {"tmux": "kiro-a"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=False), \
             patch.object(tm, "gated_sessions", return_value=set()), \
             patch.object(tm, "pending_approvals", return_value=[]), \
             patch.object(tm, "stack_get", return_value=[]), \
             patch.object(tm, "last_activity", return_value=0.0), \
             patch.object(tm, "kill") as kill:
            result = tm.reap_idle_sessions(idle=3600, dry_run=False)
        assert result["kept"] == [{"session_id": "a", "why": "no activity timestamp"}]
        kill.assert_not_called()

    def test_killing_is_graceful_so_the_session_stays_resumable(self, tmp_path):
        path = self._managed(tmp_path, {"a": {"tmux": "kiro-a"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "list_tmux_sessions", return_value=["kiro-a"]), \
             patch.object(tm, "pane_dead", return_value=False), \
             patch.object(tm, "gated_sessions", return_value=set()), \
             patch.object(tm, "pending_approvals", return_value=[]), \
             patch.object(tm, "stack_get", return_value=[]), \
             patch.object(tm, "last_activity", return_value=1.0), \
             patch.object(tm, "kill", return_value={"ok": True, "mode": "quit"}) as kill:
            result = tm.reap_idle_sessions(idle=3600, dry_run=False)
        assert result["killed"][0]["session_id"] == "a"
        assert kill.call_args.kwargs["graceful"] is True

    def test_zero_idle_disables_it(self, tmp_path):
        path = self._managed(tmp_path, {"a": {"tmux": "kiro-a"}})
        with patch.object(tm, "MANAGED_FILE", path), \
             patch.object(tm, "kill") as kill:
            assert tm.reap_idle_sessions(idle=0, dry_run=False)["disabled"] is True
        kill.assert_not_called()


class TestResumeEngine:
    """A conversation continues only under the engine that wrote it."""

    def _argv(self, tmp_path, resume_id, engine):
        calls = []
        with patch.object(tm, "MANAGED_FILE", tmp_path / "m.json"), \
             patch.object(tm, "list_tmux_sessions", return_value=[]), \
             patch.object(tm, "tmux_available", return_value=True), \
             patch.object(tm, "PRE_SPAWN_HOOKS", []), \
             patch.object(tm, "pane_pid", return_value=123), \
             patch.object(tm, "_tmux", side_effect=lambda *a, **k: calls.append(a) or ""):
            r = tm.spawn(str(tmp_path), resume_id=resume_id, engine=engine)
        assert r["ok"], r
        return next(a for a in calls if a[0] == "new-session")

    def test_v3_session_resumes_under_v3_despite_a_v2_default(self, tmp_path):
        argv = self._argv(tmp_path, "sess_62d69b6e-e931-4843-a625-6471e9ef3342", "v2")
        i = argv.index("--agent-engine")
        assert argv[i + 1] == "v3"

    def test_v1_session_keeps_the_requested_engine(self, tmp_path):
        argv = self._argv(tmp_path, "1f16cee7-612f-4944-9a31-f664553b5e94", "v2")
        i = argv.index("--agent-engine")
        assert argv[i + 1] == "v2"


class TestResumeRace:
    """Two resumes of one id inside the 1s session-list cache: the second
    used to fail with tmux's "duplicate session" although the session the
    user asked for was running."""

    def _spawn(self, tmp_path, error):
        def fake_tmux(*args, **kwargs):
            if args[0] == "new-session":
                raise tm.TmuxError(error)
            return ""
        with patch.object(tm, "MANAGED_FILE", tmp_path / "m.json"), \
             patch.object(tm, "list_tmux_sessions", return_value=[]), \
             patch.object(tm, "tmux_available", return_value=True), \
             patch.object(tm, "PRE_SPAWN_HOOKS", []), \
             patch.object(tm, "_tmux", side_effect=fake_tmux):
            return tm.spawn(str(tmp_path), resume_id="sess_62d69b6e")

    def test_duplicate_session_on_resume_counts_as_running(self, tmp_path):
        r = self._spawn(tmp_path, "tmux new-session ...: duplicate session: kiro-sess_62d69b6e")
        assert r["ok"] and r["already_running"]
        assert r["tmux"] == "kiro-sess_62d69b6e"

    def test_other_tmux_errors_still_fail(self, tmp_path):
        r = self._spawn(tmp_path, "tmux new-session timed out")
        assert not r["ok"]
        assert "timed out" in r["error"]


class TestSessionListTimeout:
    """A slow list-sessions after launch made every poll and pane request
    fail with 500 for minutes, while the sessions were alive."""

    def setup_method(self):
        tm._list_sessions_cache.clear()

    def teardown_method(self):
        tm._list_sessions_cache.clear()

    def test_timeout_returns_the_last_list(self):
        with patch.object(tm, "_tmux", return_value="kiro-a\nkiro-b\n"):
            assert tm.list_tmux_sessions() == ["kiro-a", "kiro-b"]
        tm.invalidate_session_cache()
        with patch.object(tm, "_tmux", side_effect=tm.TmuxError("timed out")):
            assert tm.list_tmux_sessions() == ["kiro-a", "kiro-b"]

    def test_first_timeout_retries_with_a_longer_limit(self):
        calls = []

        def fake(*args, timeout=10, **kwargs):
            calls.append(timeout)
            if len(calls) == 1:
                raise tm.TmuxError("timed out")
            return "kiro-a\n"
        with patch.object(tm, "_tmux", side_effect=fake):
            assert tm.list_tmux_sessions() == ["kiro-a"]
        assert calls == [3, 10]


class TestCaptureTimeout:
    """A tmux timeout answers with the last good capture, flagged stale.

    It was a TmuxError straight to the route: 144 /pane, 94 /sessions/{id}
    and 75 /live responses were HTTP 500 from it in sixteen days.
    """

    @staticmethod
    def _fresh(monkeypatch):
        from backend.cache import LruCache
        monkeypatch.setattr(tm, "_capture_cache", LruCache(maxsize=64))
        monkeypatch.setattr(tm, "_capture_stale", LruCache(maxsize=64))
        monkeypatch.setattr(tm, "_geometry_cache", LruCache(maxsize=64))
        monkeypatch.setattr(tm, "list_tmux_sessions", lambda: ["kiro-s1"])

    def test_timeout_serves_the_last_capture_and_backs_off(self, monkeypatch):
        self._fresh(monkeypatch)
        calls = []

        def tmux(*args, **kwargs):
            calls.append(args[0])
            if len(calls) > 1:
                raise tm.TmuxTimeout("tmux capture-pane timed out")
            return "screen one"

        monkeypatch.setattr(tm, "_tmux", tmux)
        assert tm.capture("s1") == "screen one"
        assert not tm.capture_is_stale("s1")
        ts, *rest = tm._capture_cache.get("s1")
        tm._capture_cache["s1"] = (ts - 1, *rest)  # past the 0.4 s TTL
        assert tm.capture("s1") == "screen one"
        assert tm.capture_is_stale("s1")
        for _ in range(10):  # within the backoff: no new fork
            assert tm.capture("s1", 200) == "screen one"
        assert len(calls) == 2

        monkeypatch.setattr(tm, "_tmux", lambda *a, **k: "screen two")
        tm._capture_stale["s1"] = tm._capture_stale.get("s1") - tm._CAPTURE_TIMEOUT_BACKOFF - 1
        assert tm.capture("s1") == "screen two"
        assert not tm.capture_is_stale("s1")

    def test_timeout_with_nothing_captured_yet_is_empty(self, monkeypatch):
        self._fresh(monkeypatch)

        def tmux(*args, **kwargs):
            raise tm.TmuxTimeout("timed out")

        monkeypatch.setattr(tm, "_tmux", tmux)
        assert tm.capture("s1") == ""
        assert tm.capture_is_stale("s1")

    def test_capture_fresh_still_raises(self, monkeypatch):
        # Driving the /rewind picker on an old frame would pick the wrong row.
        self._fresh(monkeypatch)

        def tmux(*args, **kwargs):
            raise tm.TmuxTimeout("timed out")

        monkeypatch.setattr(tm, "_tmux", tmux)
        try:
            tm.capture_fresh("s1")
        except tm.TmuxTimeout:
            pass
        else:
            raise AssertionError("capture_fresh must not answer from an old frame")

    def test_other_tmux_errors_still_raise_as_tmux_error(self):
        assert issubclass(tm.TmuxTimeout, tm.TmuxError)

    def test_geometry_falls_back_to_the_last_size(self, monkeypatch):
        self._fresh(monkeypatch)
        monkeypatch.setattr(tm, "_tmux", lambda *a, **k: "120x36\n")
        assert tm.geometry("s1") == (120, 36)

        def tmux(*args, **kwargs):
            raise tm.TmuxTimeout("timed out")

        monkeypatch.setattr(tm, "_tmux", tmux)
        assert tm.geometry("s1") == (120, 36)

    def test_pane_route_flags_a_stale_capture(self, monkeypatch):
        from backend import api
        self._fresh(monkeypatch)
        monkeypatch.setattr(api.tmux, "is_managed", lambda sid: True)
        monkeypatch.setattr(tm, "_tmux", lambda *a, **k: "120x36" if a[0] == "display-message" else "screen")
        fresh = api.get_pane("s1")
        assert fresh["pane"] == "screen" and "stale" not in fresh

        def tmux(*args, **kwargs):
            raise tm.TmuxTimeout("timed out")

        ts, *rest = tm._capture_cache.get("s1")
        tm._capture_cache["s1"] = (ts - 1, *rest)
        monkeypatch.setattr(tm, "_tmux", tmux)
        stale = api.get_pane("s1")
        assert stale["pane"] == "screen"
        assert stale["stale"] is True
        assert (stale["cols"], stale["rows"]) == (120, 36)


def _screen(history: int, height: int, cols: int = 120) -> str:
    """Output of _capture_args: `history` scrollback lines, `height` rows, meta."""
    rows = [f"h{i}" for i in range(history)] + [f"v{i}" for i in range(height - 1)] + [""]
    return "\n".join(rows) + "\n" + f"{height} {cols} {height}\n"


class TestCaptureOncePerTick:
    """One tmux fork per session per tick, whatever depth each caller asks.

    The scan asks 30 lines, /live 40, /pane max(rows × 6, 400). The cache only
    answered a caller whose depth was covered, so a shallow caller first in a
    tick forked and the deep one forked again; /pane forked a third time for
    the window size.
    """

    @staticmethod
    def _fresh(monkeypatch, out, calls):
        from backend.cache import LruCache
        for name in ("_capture_cache", "_capture_stale", "_geometry_cache", "_capture_wanted"):
            monkeypatch.setattr(tm, name, LruCache(maxsize=64))
        monkeypatch.setattr(tm, "list_tmux_sessions", lambda: ["kiro-s1"])

        def tmux(*args, **kwargs):
            calls.append(args)
            return out
        monkeypatch.setattr(tm, "_tmux", tmux)

    def test_split_reads_the_meta_line(self):
        text, meta = tm._split_capture(_screen(history=50, height=10))
        assert meta == (50, 10, 120, 10)
        assert text.count("\n") == 60 and text.startswith("h0\n") and text.endswith("v8\n\n")

    def test_split_without_meta_keeps_the_text_whole(self):
        assert tm._split_capture("just a screen\n") == ("just a screen\n", None)

    def test_cut_matches_a_shallower_capture(self):
        text, meta = tm._split_capture(_screen(history=50, height=10))
        cut = tm._cut_capture(text, meta, 30)
        assert cut.count("\n") == 40 and cut.startswith("h20\n")
        assert tm._cut_capture(text, meta, 50) == text
        assert tm._cut_capture(text, meta, 80) == text   # deeper than the history there is

    def test_cut_never_drops_visible_rows(self):
        text, meta = tm._split_capture(_screen(history=0, height=5))
        assert tm._cut_capture(text, meta, 1) == text

    def test_deep_then_shallow_is_one_fork(self, monkeypatch):
        calls = []
        self._fresh(monkeypatch, _screen(history=400, height=30), calls)
        deep = tm.capture("s1", 400)
        shallow = tm.capture("s1", 30)
        assert len(calls) == 1
        assert deep.count("\n") == 430
        assert shallow.count("\n") == 60 and shallow.startswith("h370\n")

    def test_a_recent_deep_request_raises_the_next_shallow_capture(self, monkeypatch):
        calls = []
        self._fresh(monkeypatch, _screen(history=400, height=30), calls)
        tm.capture("s1", 400)
        ts, *rest = tm._capture_cache.get("s1")
        tm._capture_cache["s1"] = (ts - 1, *rest)       # TTL passed
        tm.capture("s1", 30)                               # the scan, first this tick
        tm.capture("s1", 400)                              # /pane, same tick
        assert len(calls) == 2
        assert calls[1][:6] == ("capture-pane", "-p", "-t", "kiro-s1", "-S", "-400")

    def test_shallow_captures_return_once_nobody_asks_deep(self, monkeypatch):
        calls = []
        self._fresh(monkeypatch, _screen(history=400, height=30), calls)
        tm.capture("s1", 400)
        tm._capture_wanted["s1"] = (tm._capture_wanted.get("s1")[0] - tm._CAPTURE_WANT_WINDOW - 1, 400)
        tm._capture_cache.pop("s1")
        tm.capture("s1", 30)
        assert calls[-1][5] == "-30"

    def test_pane_geometry_comes_from_the_capture(self, monkeypatch):
        calls = []
        self._fresh(monkeypatch, _screen(history=10, height=36, cols=120), calls)
        tm.capture("s1", 400)
        assert tm.pane_geometry("s1") == (120, 36)
        assert len(calls) == 1

    def test_pane_route_forks_once(self, monkeypatch):
        from backend import api
        calls = []
        self._fresh(monkeypatch, _screen(history=10, height=36, cols=120), calls)
        monkeypatch.setattr(api.tmux, "is_managed", lambda sid: True)
        body = api.get_pane("s1", lines=400)
        assert (body["cols"], body["rows"]) == (120, 36)
        assert len(calls) == 1

    def test_resize_drops_the_capture(self, monkeypatch):
        calls = []
        self._fresh(monkeypatch, _screen(history=10, height=36, cols=120), calls)
        monkeypatch.setattr(tm, "session_exists", lambda name: True)
        monkeypatch.setattr(tm, "geometry", lambda sid: (120, 36))
        tm.capture("s1", 400)
        assert tm.resize("s1", 100, 30)["changed"] is True
        assert tm._capture_cache.get("s1") is None     # next /pane captures the new size
        assert tm._geometry_cache.get("s1") == (100, 30)


@pytest.mark.skipif(not __import__("shutil").which("tmux"), reason="tmux not installed")
class TestCaptureCutAgainstRealTmux:
    """A cut of a deep capture is byte-identical to tmux's own shallower capture.

    Runs on a private tmux server (-L), never the one Quarterdeck sessions use.
    """

    def test_cut_equals_capture_pane(self):
        import subprocess
        import time as _time
        sock = f"qd-test-{os.getpid()}"
        base = ["tmux", "-L", sock, "-f", "/dev/null"]
        subprocess.run([*base, "new-session", "-d", "-s", "t", "-x", "80", "-y", "12",
                        "for i in $(seq 1 60); do echo line$i; done; printf 'prompt> '; sleep 30"],
                       check=True)
        try:
            _time.sleep(0.5)
            out = subprocess.run([*base, *tm._capture_args("t", 400)],
                                 capture_output=True, text=True, check=True).stdout
            text, meta = tm._split_capture(out)
            assert meta is not None and meta[1] == 12
            for n in (1, 5, 30, 49, 50, 400):
                direct = subprocess.run([*base, "capture-pane", "-p", "-t", "t", "-S", f"-{n}"],
                                        capture_output=True, text=True, check=True).stdout
                assert tm._cut_capture(text, meta, n) == direct, n
        finally:
            subprocess.run([*base, "kill-server"], capture_output=True)
