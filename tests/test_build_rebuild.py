"""The stale-build banner's Rebuild: POST /api/build/rebuild and scripts/install-app.sh.

On 2026-12-06 the Rebuild button failed twice. The first try quit the app and
installed nothing: build-app.sh printed to a pipe the app read, quitting the
app broke the pipe, and the next echo died of SIGPIPE before the install. The
second installed the main checkout as it stood: another session's
two-month-old branch plus its uncommitted files. Nothing reopened the app.

The route tests run the bundle-mode route against a temporary git repository
with a fake build-app.sh. The install tests run scripts/install-app.sh against
fake app bundles in a temporary folder, with a stand-in for osascript and open,
and with HOME pointed at a temporary folder so the cache sweep touches nothing
real.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import api

REPO = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO / "scripts" / "install-app.sh"

client = TestClient(api.app, client=("127.0.0.1", 45679))


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


FAKE_BUILD = """#!/bin/bash
echo "fake build from_app=$QUARTERDECK_REBUILD_FROM_APP sha=$QUARTERDECK_REBUILD_SHA"
echo "log=$QUARTERDECK_REBUILD_LOG"
if [ -n "${FAKE_BUILD_EXIT:-}" ]; then exit "$FAKE_BUILD_EXIT"; fi
echo "__QUITTING__"
sleep 3
echo "after quit"
"""
FAKE_AFTER_QUIT_S = 3


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A clean main checkout holding a fake build-app.sh, as the bundled route sees it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "build-app.sh").write_text(FAKE_BUILD)
    (repo / "README").write_text("x\n")
    _git(repo, "add", "build-app.sh", "README")
    _git(repo, "commit", "-q", "-m", "init")
    logs = tmp_path / "logs"
    monkeypatch.setattr(api, "_REPO_ROOT", repo)
    monkeypatch.setattr(api, "_REBUILD_LOG_DIR", logs)
    monkeypatch.setattr(api, "_REBUILD_POLL_S", 0.01)
    monkeypatch.setattr(api, "_rebuild_proc", None)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("FAKE_BUILD_EXIT", raising=False)
    return repo


def _no_build(monkeypatch):
    """Fail if the route starts build-app.sh. Other processes (its git calls) run."""
    real_popen = subprocess.Popen

    def guarded(args, *a, **k):
        if any("build-app.sh" in str(x) for x in args):
            raise AssertionError(f"the build must not start: {args}")
        return real_popen(args, *a, **k)
    monkeypatch.setattr(api.subprocess, "Popen", guarded)


def _rebuild():
    r = client.post("/api/build/rebuild")
    assert r.status_code == 200
    return r.text


# --- refusals ---------------------------------------------------------------

def test_refuses_a_checkout_on_another_branch(checkout, monkeypatch):
    _git(checkout, "checkout", "-q", "-b", "feat/reanimate-stalled-sessions")
    _no_build(monkeypatch)

    out = _rebuild()

    assert out.startswith("✗ Rebuild refused")
    assert "branch feat/reanimate-stalled-sessions" in out
    assert out.rstrip().endswith("__ERROR__")


def test_refuses_uncommitted_changes_on_main(checkout, monkeypatch):
    (checkout / "README").write_text("edited by another session\n")
    (checkout / "new.py").write_text("x = 1\n")
    _no_build(monkeypatch)

    out = _rebuild()

    assert out.startswith("✗ Rebuild refused")
    assert "2 uncommitted changes" in out
    assert "M README" in out and "?? new.py" in out
    assert "not main" not in out
    assert out.rstrip().endswith("__ERROR__")


def test_refuses_a_detached_head(checkout, monkeypatch):
    _git(checkout, "checkout", "-q", "--detach")
    _no_build(monkeypatch)

    out = _rebuild()

    assert "detached HEAD" in out
    assert out.rstrip().endswith("__ERROR__")


def test_refuses_when_git_cannot_read_the_checkout(tmp_path, monkeypatch):
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    (not_a_repo / "build-app.sh").write_text(FAKE_BUILD)
    monkeypatch.setattr(api, "_REPO_ROOT", not_a_repo)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    _no_build(monkeypatch)

    out = _rebuild()

    assert "Could not read the git state" in out
    assert out.rstrip().endswith("__ERROR__")


# --- a clean main builds ----------------------------------------------------

def test_clean_main_builds_into_a_log_and_ends_the_stream_at_the_quit(checkout):
    head = _git(checkout, "rev-parse", "HEAD")

    started = time.monotonic()
    out = _rebuild()
    elapsed = time.monotonic() - started

    logs = list((checkout.parent / "logs").glob("rebuild-*.log"))
    assert len(logs) == 1
    log = logs[0]
    assert f"fake build from_app=1 sha={head}" in out
    assert f"log={log}" in out
    assert "✓ Built." in out
    assert out.rstrip().endswith("__DONE__")
    # The marker is for the route, not the page.
    assert "__QUITTING__" not in out
    assert "after quit" not in out
    # The stream ends at the quit line instead of waiting for the script: the
    # app's shutdown waits for open responses.
    assert elapsed < FAKE_AFTER_QUIT_S - 1

    # The script outlives the response and keeps writing to the file.
    deadline = time.monotonic() + 5
    while "after quit" not in log.read_text() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "after quit" in log.read_text()


def test_a_failed_build_ends_in_error_with_the_log_path(checkout, monkeypatch):
    monkeypatch.setenv("FAKE_BUILD_EXIT", "3")

    out = _rebuild()

    assert "fake build from_app=1" in out
    assert "build-app.sh --install failed (exit 3)" in out
    assert "rebuild-" in out and ".log" in out
    assert out.rstrip().endswith("__ERROR__")


def test_exit_0_without_the_quit_line_is_not_reported_as_installed(checkout, monkeypatch):
    monkeypatch.setenv("FAKE_BUILD_EXIT", "0")

    out = _rebuild()

    assert "ended without installing" in out
    assert out.rstrip().endswith("__ERROR__")


def test_a_second_rebuild_while_one_runs_is_refused(checkout):
    first = _rebuild()
    assert first.rstrip().endswith("__DONE__")  # its script still runs

    second = _rebuild()

    assert "A rebuild is already running" in second
    assert second.rstrip().endswith("__ERROR__")
    assert len(list((checkout.parent / "logs").glob("rebuild-*.log"))) == 1


def test_the_script_runs_in_its_own_session_without_a_pipe(checkout, monkeypatch):
    seen = {}
    real_popen = subprocess.Popen

    def spy(args, *a, **kw):
        if any("build-app.sh" in str(x) for x in args):
            seen.update(kw)
        return real_popen(args, *a, **kw)

    monkeypatch.setattr(api.subprocess, "Popen", spy)

    _rebuild()

    assert seen["start_new_session"] is True
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["stdout"] is not subprocess.PIPE
    assert hasattr(seen["stdout"], "fileno")  # the log file


# --- scripts/install-app.sh ---------------------------------------------------

CONTROL = """#!/bin/bash
# Stands in for osascript and open. `quit` returns once the test has closed
# the pipe it reads, which is what quitting the real app does.
echo "$*" >> "$CTL_LOG"
case "$1" in
    quit)
        for i in $(seq 1 100); do [ -f "$READER_CLOSED" ] && exit 0; sleep 0.05; done
        echo "reader never closed" >> "$CTL_LOG"; exit 0 ;;
    wait-gone) exit 0 ;;
    open) exit 0 ;;
esac
"""
CONTROL = CONTROL.replace("wait-gone) exit 0 ;;",
                          'wait-gone) [ -n "${CTL_STILL_RUNNING:-}" ] && exit 1; exit 0 ;;')


@pytest.fixture
def apps(tmp_path):
    src = tmp_path / "dist" / "Quarterdeck.app" / "Contents"
    src.mkdir(parents=True)
    (src / "new-build.txt").write_text("new\n")
    dest_dir = tmp_path / "Applications"
    dest = dest_dir / "Quarterdeck.app"
    (dest / "Contents").mkdir(parents=True)
    (dest / "Contents" / "snapshots.json").write_text("left over from an older layout\n")
    home = tmp_path / "home"
    cache = home / "Library" / "Caches" / "com.vidanov.quarterdeck"
    cache.mkdir(parents=True)
    (cache / "old.js").write_text("cached\n")
    ctl = tmp_path / "ctl.sh"
    ctl.write_text(CONTROL)
    ctl.chmod(0o755)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "QUARTERDECK_APP_CONTROL": str(ctl),
        "CTL_LOG": str(tmp_path / "ctl.log"),
        "READER_CLOSED": str(tmp_path / "reader-closed"),
    }
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    return {"src": src.parent, "dest": dest, "dest_dir": dest_dir, "tmp": tmp_path,
            "env": env, "cache": cache, "bin": bin_dir}


def _shim(apps, name, body):
    """A command of this name first on PATH."""
    f = apps["bin"] / name
    f.write_text("#!/bin/bash\n" + body)
    f.chmod(0o755)
    return {**apps["env"], "PATH": f"{apps['bin']}:{apps['env']['PATH']}"}


def _from_app(apps, env=None):
    return {**(env or apps["env"]), "QUARTERDECK_REBUILD_FROM_APP": "1",
            "QUARTERDECK_REBUILD_LOG": str(apps["tmp"] / "rebuild.log")}


def _install(apps, env):
    (apps["tmp"] / "reader-closed").touch()  # no pipe to wait for
    return subprocess.run(["bash", str(INSTALL_SH), str(apps["src"]), str(apps["dest"])],
                          env=env, capture_output=True, text=True, timeout=30)


def _calls(apps):
    log = apps["tmp"] / "ctl.log"
    return log.read_text().splitlines() if log.exists() else []


def _old_app_in_place(apps):
    contents = apps["dest"] / "Contents"
    return (contents / "snapshots.json").exists() and not (contents / "new-build.txt").exists()


def _install_reading_until(apps, env, marker):
    """Run install-app.sh with its output on a pipe; close the pipe at `marker`,
    as the app does when it quits."""
    proc = subprocess.Popen(
        ["bash", str(INSTALL_SH), str(apps["src"]), str(apps["dest"])],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        env=env, text=True)
    seen = []
    for line in proc.stdout:
        seen.append(line)
        if marker in line:
            break
    proc.stdout.close()
    (apps["tmp"] / "reader-closed").touch()
    proc.wait(timeout=30)
    return proc.returncode, "".join(seen)


def test_install_from_the_app_survives_the_pipe_closing_and_reopens(apps):
    log = apps["tmp"] / "logs" / "rebuild.log"
    env = {**apps["env"], "QUARTERDECK_REBUILD_FROM_APP": "1",
           "QUARTERDECK_REBUILD_LOG": str(log)}

    code, seen = _install_reading_until(apps, env, "__QUITTING__")

    assert code == 0, log.read_text() if log.exists() else seen
    dest = apps["dest"]
    assert (dest / "Contents" / "new-build.txt").exists()
    assert not (dest / "Contents" / "snapshots.json").exists()
    assert not (apps["dest_dir"] / ".Quarterdeck-installing").exists()
    assert not (apps["dest_dir"] / ".Quarterdeck-previous").exists()
    assert not (apps["cache"] / "old.js").exists()
    text = log.read_text()
    assert "✅ Installed." in text
    assert "Opening" in text
    calls = (apps["tmp"] / "ctl.log").read_text().splitlines()
    assert calls[0] == "quit"
    assert calls[-1] == f"open {dest}"
    assert "reader never closed" not in calls


def test_without_the_redirect_the_closed_pipe_kills_the_install(apps):
    """The failure of 2026-12-06, reproduced: run with output on the app's pipe
    and no redirect, the script dies at its first echo after the quit."""
    code, _ = _install_reading_until(apps, apps["env"], "Quitting a running")

    assert code in (-13, 141)  # SIGPIPE
    assert (apps["dest"] / "Contents" / "snapshots.json").exists()
    assert not (apps["dest"] / "Contents" / "new-build.txt").exists()


def test_a_source_that_is_not_an_app_leaves_the_running_app_alone(apps):
    env = {**apps["env"], "QUARTERDECK_REBUILD_FROM_APP": "1",
           "QUARTERDECK_REBUILD_LOG": str(apps["tmp"] / "rebuild.log")}
    broken = apps["tmp"] / "not-an-app"
    broken.mkdir()

    r = subprocess.run(["bash", str(INSTALL_SH), str(broken), str(apps["dest"])],
                       env=env, capture_output=True, text=True, timeout=30)

    assert r.returncode == 1
    assert "is not an app bundle" in r.stdout
    assert (apps["dest"] / "Contents" / "snapshots.json").exists()
    assert not (apps["tmp"] / "ctl.log").exists()  # never quit, never opened


def test_a_failed_ditto_leaves_the_running_app_alone(apps):
    env = _from_app(apps, _shim(apps, "ditto", 'mkdir -p "$2"; exit 1\n'))

    r = _install(apps, env)

    assert r.returncode == 1
    assert "Could not copy" in r.stdout
    assert _old_app_in_place(apps)
    assert not (apps["dest_dir"] / ".Quarterdeck-installing").exists()
    assert _calls(apps) == []


def test_a_failed_swap_puts_the_old_app_back_and_reopens_it(apps):
    env = _from_app(apps, _shim(apps, "mv",
        'case "$1" in *-installing) exit 1 ;; esac\nexec /bin/mv "$@"\n'))

    r = _install(apps, env)

    assert r.returncode == 1
    log = (apps["tmp"] / "rebuild.log").read_text()
    assert "putting the old one back" in log
    assert _old_app_in_place(apps)
    assert _calls(apps) == ["quit", f"wait-gone {apps['dest']}", f"open {apps['dest']}"]


def test_an_app_that_does_not_quit_is_not_replaced(apps):
    env = _from_app(apps, {**apps["env"], "CTL_STILL_RUNNING": "1"})

    r = _install(apps, env)

    assert r.returncode == 1
    log = (apps["tmp"] / "rebuild.log").read_text()
    assert "still runs" in log and "Not installing" in log
    assert _old_app_in_place(apps)
    assert not (apps["dest_dir"] / ".Quarterdeck-installing").exists()
    # The open only brings the old app, still running, to the front.
    assert _calls(apps)[-1] == f"open {apps['dest']}"


def test_install_from_a_terminal_does_not_open_the_app(apps):
    r = _install(apps, apps["env"])

    assert r.returncode == 0, r.stdout + r.stderr
    assert "Open it: open" in r.stdout
    assert (apps["dest"] / "Contents" / "new-build.txt").exists()
    calls = (apps["tmp"] / "ctl.log").read_text().splitlines()
    assert "quit" in calls
    assert not any(c.startswith("open") for c in calls)


# --- build-app.sh: the re-check before the install ---------------------------

FAKE_PYINSTALLER = """mkdir -p dist/Quarterdeck.app/Contents
# Another session at work in the checkout while the build runs.
if [ -n "${DURING_BUILD:-}" ]; then bash -c "$DURING_BUILD"; fi
"""


@pytest.fixture
def build_repo(tmp_path):
    """A checkout with the real build-app.sh, fake npm and pyinstaller on PATH,
    and a fake install script that only records that it ran."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "frontend").mkdir()
    (repo / "backend").mkdir()
    (repo / "build-app.sh").write_text((REPO / "build-app.sh").read_text())
    mark = tmp_path / "installed"
    (repo / "scripts" / "install-app.sh").write_text(
        f'#!/bin/bash\necho "fake install $1"\ntouch {mark}\n')
    (repo / "scripts" / "install-app.sh").chmod(0o755)
    (repo / "backend" / "x.py").write_text("x = 1\n")
    (repo / "icon.icns").write_text("icon\n")
    (repo / ".gitignore").write_text("venv/\ndist/\nbuild/\nbackend/build-stamp.json\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    (repo / "venv" / "bin").mkdir(parents=True)
    (repo / "venv" / "bin" / "activate").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("npm", "exit 0\n"), ("pyinstaller", FAKE_PYINSTALLER)):
        (bin_dir / name).write_text("#!/bin/bash\n" + body)
        (bin_dir / name).chmod(0o755)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path / "home"),
           "QUARTERDECK_REBUILD_SHA": _git(repo, "rev-parse", "HEAD")}
    return {"repo": repo, "env": env, "mark": mark}


def _build(b, **extra):
    return subprocess.run(["bash", str(b["repo"] / "build-app.sh"), "--install"],
                          env={**b["env"], **extra}, capture_output=True, text=True,
                          timeout=60)


def test_build_installs_when_the_checkout_did_not_change(build_repo):
    r = _build(build_repo)

    assert r.returncode == 0, r.stdout + r.stderr
    assert "fake install dist/Quarterdeck.app" in r.stdout
    assert build_repo["mark"].exists()


def test_build_does_not_install_after_a_branch_switch_during_the_build(build_repo):
    r = _build(build_repo, DURING_BUILD="git checkout -q -b feat/other")

    assert r.returncode == 1
    assert "The checkout changed during the build" in r.stdout
    assert "now feat/other" in r.stdout
    assert not build_repo["mark"].exists()


def test_build_does_not_install_after_an_edit_during_the_build(build_repo):
    r = _build(build_repo, DURING_BUILD="echo y = 2 >> backend/x.py")

    assert r.returncode == 1
    assert "Uncommitted changes" in r.stdout
    assert "M backend/x.py" in r.stdout
    assert not build_repo["mark"].exists()
