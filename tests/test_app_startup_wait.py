"""The launcher waits long enough for a slow first start, and no longer for a dead one."""
import importlib.util
import threading
import time
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "quarterdeck_app", Path(__file__).parent.parent / "app.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


def test_default_limit_covers_a_slow_first_launch():
    assert launcher.wait_for_backend.__defaults__[0] >= 30


def test_a_dead_backend_thread_ends_the_wait_at_once():
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    start = time.time()
    assert launcher.wait_for_backend(1, timeout=30, thread=dead) is False
    assert time.time() - start < 2


def test_failure_dialog_names_the_cause_and_the_log(tmp_path):
    log = tmp_path / "runtime.log"
    slow = launcher.backend_failure_message(19418, True, log)
    dead = launcher.backend_failure_message(19418, False, log)
    assert "did not answer on port 19418" in slow
    assert "stopped while starting" in dead
    for text in (slow, dead):
        assert str(log) in text


def test_launcher_shows_a_dialog_when_the_backend_never_answers():
    source = (Path(__file__).parent.parent / "app.py").read_text()
    after_wait = source.split("if not wait_for_backend(port, thread=backend_thread):", 1)[1]
    before_exit = after_wait.split("sys.exit(1)", 1)[0]
    assert "show_alert(" in before_exit
