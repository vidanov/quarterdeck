"""Experiment briefs: decide before the run, review after it (roadmap 2b).

A brief has four one-line fields, set when the session is started:
hypothesis, budget in credits, stop rule, and what to show at the end. The
session shows no credits while it runs, so nobody watches a meter during the
work. When the user finishes the experiment, Quarterdeck shows the credits it
used against the budget and keeps a one-line result. A failed run with a clear
lesson is a valid result.

Briefs live in one JSON file keyed by session id. Session records read it on
every poll, so the parsed file is kept in memory and re-read only when its
mtime changes.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

FILE: Path | None = None  # set by the app; None keeps briefs in memory only
MAX_LEN = 300
TEXT_FIELDS = ("hypothesis", "stop_rule", "show")

_lock = threading.Lock()
_data: dict[str, dict] = {}
_mtime: float | None = None
_checked = 0.0  # monotonic time of the last stat
STAT_EVERY = 1.0  # a session list reads this once per session; stat once a second


def _read() -> dict[str, dict]:
    """The whole file, parsed once per mtime. Caller holds _lock. Writes from
    this process update the copy in memory, so the throttle only delays edits
    made outside the app."""
    global _data, _mtime, _checked
    if not FILE:
        return _data
    now = time.monotonic()
    if _mtime is not None and now - _checked < STAT_EVERY:
        return _data
    _checked = now
    try:
        mtime = FILE.stat().st_mtime
    except OSError:
        # No file: no briefs (it was never written, or someone removed it).
        # Still throttled, and loaded once it appears.
        _data, _mtime = {}, -1.0
        return _data
    if mtime != _mtime:
        try:
            raw = json.loads(FILE.read_text())
            _data = {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            _data = {}
        _mtime = mtime
    return _data


def _write(data: dict[str, dict]) -> None:
    """Caller holds _lock."""
    global _data, _mtime
    _data = data
    if not FILE:
        return
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(FILE)
    try:
        _mtime = FILE.stat().st_mtime
    except OSError:
        _mtime = None


def _line(value) -> str:
    """One line of text, trimmed to MAX_LEN."""
    return " ".join(str(value or "").split())[:MAX_LEN]


def clean_brief(raw) -> dict | None:
    """The four fields from user input, or None when there is no hypothesis.
    A budget that is not a positive number is dropped, not rejected."""
    if not isinstance(raw, dict):
        return None
    brief: dict = {f: _line(raw.get(f)) for f in TEXT_FIELDS}
    if not brief["hypothesis"]:
        return None
    try:
        budget = float(raw.get("budget") or 0)
    except (TypeError, ValueError):
        budget = 0.0
    brief["budget"] = round(budget, 2) if budget > 0 else None
    return brief


def all_briefs() -> dict[str, dict]:
    with _lock:
        return {k: dict(v) for k, v in _read().items()}


def get(sid: str) -> dict | None:
    with _lock:
        e = _read().get(sid)
        return dict(e) if e else None


def save_brief(sid: str, raw, cwd: str = "") -> dict | None:
    """Create or update the brief of *sid*. Keeps created_at and any result."""
    brief = clean_brief(raw)
    if not sid or brief is None:
        return None
    with _lock:
        data = dict(_read())
        old = data.get(sid) or {}
        entry = {**old, **brief, "created_at": old.get("created_at") or time.time()}
        if cwd and not entry.get("cwd"):
            entry["cwd"] = cwd
        data[sid] = entry
        _write(data)
        return dict(entry)


def save_result(sid: str, text) -> dict | None:
    """Record the one-line result and finish the experiment. None when *sid*
    has no brief."""
    with _lock:
        data = dict(_read())
        if sid not in data:
            return None
        entry = {**data[sid], "result": _line(text), "finished_at": time.time()}
        data[sid] = entry
        _write(data)
        return dict(entry)


def public(sid: str) -> dict | None:
    """What a session record carries while the session runs: the brief and
    whether it is finished, never the credits."""
    e = get(sid)
    if not e:
        return None
    return {
        "hypothesis": e.get("hypothesis", ""),
        "stop_rule": e.get("stop_rule", ""),
        "show": e.get("show", ""),
        "budget": e.get("budget"),
        "finished": bool(e.get("finished_at")),
        "result": e.get("result", ""),
    }
