"""A size-capped cache, for the several places that were plain dicts.

Every hot path in Quarterdeck memoises per session id: the 64KB tail of a
`.jsonl`, the last assistant message, a pane capture. Written as bare dicts
they are correct and they never shrink — one entry per session the process has
ever looked at, held for the life of the process. With 558 sessions in the
archive and 64KB of decoded text per tail, browsing the archive alone is
hundreds of megabytes that nothing will ever free.

A cap turns that into a bounded working set. The access pattern is the reason a
plain "clear it when it gets big" would not do: the UI polls the same handful of
live sessions over and over while the archive is read once, so least-recently-
used keeps exactly the entries that are being hit and drops the drive-by reads.

Thread-safe because these are read from request threads and written from the
background refresh thread at the same time.
"""
import json
import os
import threading
import time
from collections import OrderedDict
from typing import Any


class LruCache:
    """Mapping that evicts the least recently used key past `maxsize`.

    Supports the dict operations the call sites already use: `get`, `pop`,
    `[key] = value`, `key in cache`, `len(cache)`. Reads count as uses.
    """

    def __init__(self, maxsize: int = 64) -> None:
        if maxsize < 1:
            raise ValueError("maxsize must be at least 1")
        self.maxsize = maxsize
        self._data: OrderedDict[str, Any] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            if key not in self._data:
                return default
            self._data.move_to_end(key)
            return self._data[key]

    def __getitem__(self, key: str) -> Any:
        with self._lock:
            self._data.move_to_end(key)
            return self._data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def pop(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.pop(key, default)

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self._data

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


# --- parsed JSON files, re-read only when they change ---
#
# The hot paths re-read and re-parsed the same small state files on every call:
# settings.json from 27 call sites (behind one global lock), names.json once per
# session per scan, managed.json, each session's .lock and .json. The thread
# dumps behind the stalls caught a request blocked in that file I/O in 143 of
# 158 cases. A stat is far cheaper than an open and a read, and it is the only
# file system call left on a hit.
#
# Two pools, so a bulk pass over the archive (the projects view reads all 5,000
# session .json files) can only evict other session metadata, never settings.

_MISSING = object()
_state_json = LruCache(maxsize=256)
metadata_json = LruCache(maxsize=256)


def _json_copy(value):
    """Deep copy of a parsed JSON value: only dicts and lists are mutable.

    About 40% faster than copy.deepcopy on these files, which matters because
    every hit pays for one.
    """
    if isinstance(value, dict):
        return {k: _json_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_copy(v) for v in value]
    return value


def cached_json(path, default=None, cache: LruCache | None = None,
                copy: bool = True, store: bool = True):
    """The parsed JSON at `path`, or a copy of `default` if missing or invalid.

    Reuses the last parse while the file's inode, st_mtime_ns and size are
    unchanged, so an atomic replace (new inode) or any write is seen at once.
    Returns a deep copy every time: callers mutate what they get back, the
    settings dict above all, before writing it out again.

    For a caller that only reads: `copy=False` returns the shared parse, which
    must not be modified, and `store=False` uses a hit but does not add a miss
    to the pool, so a pass over thousands of files leaves it as it was.
    """
    pool = _state_json if cache is None else cache
    key = os.fspath(path)
    try:
        st = os.stat(key)
    except OSError:
        pool.pop(key, None)
        return _json_copy(default)
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    hit = pool.get(key)
    if hit is not None and hit[0] == sig:
        value = hit[1]
    else:
        try:
            with open(key, "rb") as f:
                value = json.loads(f.read())
        except (OSError, ValueError):
            # Remembered too: a file caught half-written gets a new size or
            # mtime when the writer finishes, and that is re-read.
            value = _MISSING
        if store:
            pool[key] = (sig, value)
    if value is _MISSING:
        return _json_copy(default)
    return _json_copy(value) if copy else value


class LastResult:
    """The last value of a slow `compute`, refreshed off the request.

    A caller gets the last value at once. When it is older than `max_age`, one
    background thread computes a new one for the next caller. Only a caller
    that finds no value yet, or asks with `fresh=True`, waits for `compute`,
    and two such callers share one run.

    For routes whose work waits on something outside the process: git, other
    files. On 2026-12-07 the weekly review ran 22 git calls inside the request
    whenever its cache ran out, and waited 23 s at a load average of 83.

    `clear()` makes the next caller compute again and drops the result of a
    run that started before it, so a change the caller just made (a new
    experiment brief) is never covered by an older value.
    """

    def __init__(self, compute, max_age: float, name: str = "last-result",
                 clock=time.monotonic):
        self._compute, self.max_age, self.name, self._clock = compute, max_age, name, clock
        self._lock = threading.Lock()      # guards the fields below
        self._run_lock = threading.Lock()  # one compute at a time
        self._value: Any = None
        self._ts = 0.0
        self._has = False
        self._generation = 0
        self._refreshing = False

    def get(self, fresh: bool = False):
        with self._lock:
            has, value, age = self._has, self._value, self._clock() - self._ts
            start = has and not fresh and age > self.max_age and not self._refreshing
            if start:
                self._refreshing = True
        if fresh or not has:
            return self._run(wait_for_newer=not fresh)
        if start:
            try:
                threading.Thread(target=self._background, daemon=True, name=self.name).start()
            except BaseException:
                with self._lock:
                    self._refreshing = False
                raise
        return value

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._has, self._value = False, None

    def _run(self, wait_for_newer: bool):
        asked = self._clock()
        with self._run_lock:
            with self._lock:
                # Another caller computed while this one waited for the lock.
                if wait_for_newer and self._has and self._ts >= asked:
                    return self._value
                generation = self._generation
            value = self._compute()
            with self._lock:
                if generation == self._generation:
                    self._value, self._ts, self._has = value, self._clock(), True
            return value

    def _background(self) -> None:
        try:
            self._run(wait_for_newer=False)
        except Exception as exc:  # the old value stays; the next stale read tries again
            print(f"[deck] {self.name} refresh failed: {type(exc).__name__}: {exc}", flush=True)
        finally:
            with self._lock:
                self._refreshing = False
