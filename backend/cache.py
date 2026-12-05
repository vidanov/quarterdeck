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
