"""Credits spent across all Kiro sessions, per local day.

kiro-cli records what each turn cost:

- V1 sessions (``~/.kiro/sessions/cli/<id>.json``): every entry of
  ``session_state.conversation_metadata.user_turn_metadatas`` has
  ``end_timestamp`` and ``metering_usage`` (a list of ``{value, unit}``).
- V3 sessions (``~/.kiro/sessions/<hash>/sess_*/messages.jsonl``): lines with
  ``payload.type == "usage_summary"`` carry ``timestamp`` and
  ``payload.promptTurnSummaries[].usage`` in credits.

Session files only grow, so a file last modified before the window cannot hold
a turn inside it: only files touched in the last WINDOW_DAYS are read. Each
file's per-day totals are cached by mtime, so a refresh re-reads only the
sessions that changed since the last one.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

WINDOW_DAYS = 35

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, float]]] = {}


def _local_day(ts: str) -> str | None:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return dt.astimezone().date().isoformat()


def _credits(items) -> float:
    total = 0.0
    for m in items or []:
        if isinstance(m, dict) and m.get("unit") == "credit":
            try:
                total += float(m.get("value", m.get("usage", 0)) or 0)
            except (TypeError, ValueError):
                pass
    return total


def days_v1(path: Path) -> dict[str, float]:
    """Credits per local day in one V1 session json."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    turns = (((data.get("session_state") or {}).get("conversation_metadata") or {})
             .get("user_turn_metadatas") or [])
    out: dict[str, float] = {}
    for t in turns:
        if not isinstance(t, dict):
            continue
        day = _local_day(t.get("end_timestamp") or "")
        c = _credits(t.get("metering_usage"))
        if day and c:
            out[day] = out.get(day, 0.0) + c
    return out


def days_v3(path: Path) -> dict[str, float]:
    """Credits per local day in one V3 messages.jsonl."""
    out: dict[str, float] = {}
    try:
        with path.open("rb") as f:
            for raw in f:
                if b'"usage_summary"' not in raw:
                    continue
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                payload = line.get("payload") or {}
                if payload.get("type") != "usage_summary":
                    continue
                day = _local_day(line.get("timestamp") or "")
                c = sum(_credits([{"unit": s.get("unit"), "value": s.get("usage")}])
                        for s in payload.get("promptTurnSummaries") or [] if isinstance(s, dict))
                if day and c:
                    out[day] = out.get(day, 0.0) + c
    except OSError:
        return {}
    return out


def _files(sessions_dir: Path, v3_session_dirs: list[Path]) -> list[tuple[Path, str]]:
    files = [(p, "v1") for p in sessions_dir.glob("*.json")] if sessions_dir.exists() else []
    files += [(d / "messages.jsonl", "v3") for d in v3_session_dirs]
    return files


def per_day(sessions_dir: Path, v3_session_dirs: list[Path], now: float | None = None) -> dict[str, float]:
    """Credits per local day over the last WINDOW_DAYS, all sessions summed."""
    now = time.time() if now is None else now
    cutoff = now - WINDOW_DAYS * 86400
    totals: dict[str, float] = {}
    with _lock:
        seen: set[str] = set()
        for path, fmt in _files(sessions_dir, v3_session_dirs):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                continue
            key = str(path)
            seen.add(key)
            hit = _cache.get(key)
            if not hit or hit[0] != mtime:
                hit = (mtime, days_v1(path) if fmt == "v1" else days_v3(path))
                _cache[key] = hit
            for day, c in hit[1].items():
                totals[day] = totals.get(day, 0.0) + c
        for key in [k for k in _cache if k not in seen]:
            del _cache[key]
    return totals


def summary(days: dict[str, float], now: float | None = None) -> dict:
    """Today, last 7 days, this calendar month, and the last 14 days for a sparkline."""
    today = datetime.fromtimestamp(time.time() if now is None else now).date()
    month_start = today.replace(day=1)
    week_start = today - timedelta(days=6)

    def total(since) -> float:
        return round(sum(c for d, c in days.items() if since.isoformat() <= d <= today.isoformat()), 2)

    last14 = [(today - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
    return {
        "unit": "credits",
        "today": total(today),
        "week": total(week_start),
        "month": total(month_start),
        "month_label": today.strftime("%B"),
        "days": [{"day": d, "credits": round(days.get(d, 0.0), 2)} for d in last14],
    }
