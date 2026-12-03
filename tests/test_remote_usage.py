"""Credits from Kiro sessions mirrored from other machines."""
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import remote_usage, usage
from tests.test_usage import _utc_noon, _v1, _v3


def setup_function():
    usage._cache.clear()
    usage._cwds.clear()
    usage._models.clear()
    usage._loaded = True


def test_host_names_cannot_become_ssh_options():
    assert remote_usage.valid_host("openclaw")
    assert remote_usage.valid_host("ubuntu@10.0.0.5")
    assert not remote_usage.valid_host("-oProxyCommand=evil")
    assert not remote_usage.valid_host("host name")
    assert not remote_usage.valid_host("a;b")
    assert not remote_usage.valid_host("")
    assert remote_usage.hosts_from({"remote-kiro-hosts": [
        {"host": "openclaw", "label": " Lightsail "}, {"host": "-x"}, "junk"]}) == [
        {"host": "openclaw", "label": "Lightsail"}]


def test_mirrored_sessions_count_per_machine(tmp_path):
    local = tmp_path / "local" / "cli"
    local.mkdir(parents=True)
    _v1(local / "a.json", [(_utc_noon(0), 1.0)])
    remote_usage.ROOT = tmp_path / "remote"
    hosts = [{"host": "openclaw", "label": ""}]
    mirror = remote_usage.sessions_dir("openclaw")
    (mirror / "cli").mkdir(parents=True)
    _v1(mirror / "cli" / "b.json", [(_utc_noon(0), 2.5)])
    _v3(mirror / "abc" / "sess_1" / "messages.jsonl", [(_utc_noon(1), 0.5)])
    (mirror / "abc" / "sess_1" / "session.json").write_text(json.dumps({"cwd": "/home/ubuntu/crew"}))

    mirrors = remote_usage.mirrored(hosts)
    days = usage.per_day(local, [d for _, _, v3 in mirrors for d in v3],
                         cwd_of=lambda p, f: remote_usage.cwd_of(p, f) if remote_usage.host_of(str(p)) else "/mac",
                         extra_v1_dirs=[v1 for _, v1, _ in mirrors])
    today = datetime.now().date().isoformat()
    assert days[today] == 3.5
    since = "0000-00-00"
    assert usage.per_source(since, remote_usage.host_of) == {None: 1.0, "openclaw": 3.0}
    assert usage.per_cwd(since)["openclaw:/home/ubuntu/crew"] == 0.5

    # Removing the machine takes its credits out of the totals.
    usage.forget(str(remote_usage.host_dir("openclaw")) + "/")
    assert usage.per_source(since, remote_usage.host_of) == {None: 1.0}


def test_remote_script_lists_only_session_files(tmp_path, monkeypatch):
    base = tmp_path / ".kiro" / "sessions"
    (base / "cli").mkdir(parents=True)
    (base / "cli" / "a.json").write_text("{}")
    (base / "cli" / "a.jsonl").write_text("x")
    (base / "cli" / "empty.json").write_text("")
    s = base / "h1" / "sess_1"
    s.mkdir(parents=True)
    (s / "messages.jsonl").write_text("{}\n")
    (s / "session.json").write_text("{}")
    (s / "publish.cursor").write_text("1")
    monkeypatch.setenv("HOME", str(tmp_path))
    import subprocess
    out = subprocess.run([sys.executable, "-"], input=remote_usage.REMOTE_SCRIPT % {"days": 35},
                         capture_output=True, text=True, timeout=60, env={"HOME": str(tmp_path), "PATH": ""})
    info = json.loads(out.stdout.strip().splitlines()[-1])
    assert sorted(info["files"]) == ["cli/a.json", "h1/sess_1/messages.jsonl", "h1/sess_1/session.json"]
    assert info["newest"] > 0
