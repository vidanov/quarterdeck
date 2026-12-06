"""The archive index: the few fields search and Stats need per session file.

The archive holds thousands of session files (5050 V1 json files, 1.6 GB, and
738 V3 sessions on the author's Mac). Reading and parsing every one took 7 to
40 s, held the GIL in long stretches, and ran again on every launch because the
index lived in memory only: a cold /api/stats waited 24.8 s for it.

Each entry is keyed by its file's mtime and size, so a pass only stats the
files and re-reads the ones that changed. The index is saved to CACHE_FILE
whenever a pass changed it, so a launch loads it once and then only stats the
files too. Titles are the session's own: renames live in names.json and are
applied per request, so a rename shows without the index changing.

One lock: concurrent passes wait for one refresh instead of each reading the
disk. The builder that parses a file comes from the caller (backend/api.py),
which owns the metadata readers.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

# Bump when an entry's fields or how they are derived change (the title
# cleaning, say): a file of another version is ignored and rebuilt.
VERSION = 1

# The fields a builder returns, in the order a saved row holds them after
# mtime and size.
FIELDS = ("format", "title", "cwd", "created_at", "updated_at")

CACHE_FILE: Path | None = None  # set by the app; None keeps the index in memory only

# A save writes the whole index (2.5 MB for 5760 sessions, 56 ms). A session
# in use changes its file every turn, so after the first save a pass that
# re-read only a few files saves at most once a minute. The ones left unsaved
# at quit are re-read at the next launch.
SAVE_EVERY = 60.0
SAVE_NOW = 20  # re-read files that make a pass save at once

_lock = threading.Lock()
index: dict[str, dict] = {}  # session id -> entry; never rebound, api.py aliases it
_loaded = False
_dirty = False
_saved_at: float | None = None  # time.monotonic() of the last save


def _load() -> None:
    """Merge the saved index into memory. Once per process."""
    global _loaded
    _loaded = True
    if not CACHE_FILE:
        return
    try:
        raw = json.loads(CACHE_FILE.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict) or raw.get("version") != VERSION:
        return
    rows = raw.get("entries")
    if not isinstance(rows, dict):
        return
    for sid, row in rows.items():
        if not (isinstance(row, list) and len(row) == 2 + len(FIELDS)):
            continue
        mtime, size, *fields = row
        if not (isinstance(mtime, (int, float)) and isinstance(size, int)
                and all(isinstance(v, str) for v in fields)):
            continue
        entry: dict = dict(zip(FIELDS, fields))
        entry["id"] = sid
        entry["mtime"] = float(mtime)
        entry["size"] = size
        index.setdefault(sid, entry)


def _save() -> None:
    """Write the index atomically: a reader sees the old file or the new one."""
    global _dirty, _saved_at
    _dirty = False
    _saved_at = time.monotonic()
    if not CACHE_FILE:
        return
    rows = {sid: [e["mtime"], e["size"], *(e.get(k) or "" for k in FIELDS)]
            for sid, e in index.items()}
    tmp = CACHE_FILE.with_name(f".{CACHE_FILE.name}.{os.getpid()}.tmp")
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"version": VERSION, "entries": rows},
                                  separators=(",", ":")), encoding="utf-8")
        tmp.replace(CACHE_FILE)
    except OSError:
        tmp.unlink(missing_ok=True)


def snapshot(files: Iterable[tuple[str, Path, str]],
             build: Callable[[str, str], dict | None]) -> list[dict]:
    """Every session in *files*, newest file first.

    *files* holds (session id, file to stat, format). `build(sid, fmt)` parses
    one session and returns its FIELDS, or None when it cannot be read; it runs
    only for a file that is new or whose mtime or size changed.
    """
    global _dirty
    with _lock:
        if not _loaded:
            _load()
        changed = 0
        live: set[str] = set()
        for sid, path, fmt in files:
            try:
                st = path.stat()
            except OSError:
                continue
            # mtime and size: two writes inside one clock tick keep the mtime.
            mtime, size = st.st_mtime, st.st_size
            live.add(sid)
            hit = index.get(sid)
            if hit and hit["mtime"] == mtime and hit["size"] == size and hit["format"] == fmt:
                continue
            entry = build(sid, fmt)
            if entry is None:
                if index.pop(sid, None) is not None:
                    changed += 1
                continue
            # Strings only, as a saved row holds them: a null date in a session
            # file reads back as "" after a launch, and so it does now.
            for k in FIELDS:
                v = entry.get(k)
                entry[k] = v if isinstance(v, str) else "" if v is None else str(v)
            entry["id"] = sid
            entry["mtime"] = mtime
            entry["size"] = size
            index[sid] = entry
            changed += 1
        gone = [sid for sid in index if sid not in live]
        for sid in gone:
            del index[sid]
        changed += len(gone)
        _dirty = _dirty or changed > 0
        if _dirty and (_saved_at is None or changed >= SAVE_NOW
                       or time.monotonic() - _saved_at >= SAVE_EVERY):
            _save()
        return sorted(index.values(), key=lambda e: e["mtime"], reverse=True)
