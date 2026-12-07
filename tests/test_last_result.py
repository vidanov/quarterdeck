"""LastResult: the last value at once, a new one computed off the request."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.cache import LastResult


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def wait_for(pred, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def counter():
    n = [0]

    def compute():
        n[0] += 1
        return n[0]
    return n, compute


def test_first_caller_computes_and_later_callers_get_that_value():
    clock = Clock()
    n, compute = counter()
    r = LastResult(compute, max_age=10, clock=clock)
    assert r.get() == 1
    clock.t += 5
    assert r.get() == 1
    assert n[0] == 1


def test_an_old_value_is_answered_at_once_and_refreshed_in_the_background():
    clock = Clock()
    started, release = threading.Event(), threading.Event()
    n = [0]

    def compute():
        n[0] += 1
        if n[0] > 1:
            started.set()
            release.wait(2)
        return n[0]
    r = LastResult(compute, max_age=10, clock=clock)
    assert r.get() == 1
    clock.t += 11
    t0 = time.perf_counter()
    assert r.get() == 1
    assert time.perf_counter() - t0 < 0.5
    assert started.wait(2)
    assert r.get() == 1  # one refresh at a time
    release.set()
    assert wait_for(lambda: r.get() == 2)
    assert n[0] == 2


def test_fresh_computes_now():
    n, compute = counter()
    r = LastResult(compute, max_age=10, clock=Clock())
    assert r.get() == 1
    assert r.get(fresh=True) == 2
    assert r.get() == 2


def test_clear_drops_a_refresh_that_started_before_it():
    clock = Clock()
    started, release = threading.Event(), threading.Event()
    n = [0]

    def compute():
        n[0] += 1
        if n[0] == 2:
            started.set()
            release.wait(2)
            return "from before the clear"
        return f"v{n[0]}"
    r = LastResult(compute, max_age=10, clock=clock)
    assert r.get() == "v1"
    clock.t += 11
    assert r.get() == "v1"
    assert started.wait(2)
    r.clear()
    release.set()
    assert r.get() == "v3"


def test_two_cold_callers_share_one_run():
    started, release = threading.Event(), threading.Event()
    n = [0]

    def compute():
        n[0] += 1
        started.set()
        release.wait(2)
        return n[0]
    r = LastResult(compute, max_age=10)
    got = []
    a = threading.Thread(target=lambda: got.append(r.get()))
    a.start()
    assert started.wait(2)
    b = threading.Thread(target=lambda: got.append(r.get()))
    b.start()
    time.sleep(0.05)
    release.set()
    a.join(2)
    b.join(2)
    assert got == [1, 1]
    assert n[0] == 1


def test_a_failed_refresh_keeps_the_old_value():
    clock = Clock()
    n = [0]

    def compute():
        n[0] += 1
        if n[0] == 2:
            raise RuntimeError("git timed out")
        return n[0]
    r = LastResult(compute, max_age=10, clock=clock)
    assert r.get() == 1
    clock.t += 11
    assert r.get() == 1
    assert wait_for(lambda: not r._refreshing)
    assert r.get() == 1  # still old, so this read starts another refresh
    assert wait_for(lambda: r.get() == 3)
