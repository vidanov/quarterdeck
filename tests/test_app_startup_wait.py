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
