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

Deleting a session in Quarterdeck removes its files, and the credits it spent
went with them (seen 2026-12-02: today's total fell from 5.69 to 2.30 while
sessions were deleted). Spent is spent, so a file that disappears keeps its
last totals. The cache is saved to CACHE_FILE so that history survives a
restart; entries whose days have all left the window are dropped.

Each file also remembers the folder its session ran in (``cwd``), so Stats can
show credits per project, deleted sessions included, and its credits per
model. V1 records the model of every turn; V3 records none per turn, so a V3
session counts under the model in its session.json (the one it ended on).
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

# Nine weeks: the weekly review in Stats shows this week and the eight before
# it (backend/review.py). It was 35 days while Stats showed daily totals only.
WINDOW_DAYS = 63

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, float]]] = {}
_cwds: dict[str, str] = {}  # file key -> session folder, "" when unknown
_models: dict[str, dict[str, dict[str, float]]] = {}  # file key -> model -> day -> credits
_loaded = False
CACHE_FILE: Path | None = None  # set by the app; None keeps the cache in memory only


def _load() -> None:
    global _loaded
    _loaded = True
    if not CACHE_FILE:
        return
    try:
        raw = json.loads(CACHE_FILE.read_text())
    except (OSError, ValueError):
        return
    for key, (mtime, days) in (raw.get("files") or {}).items():
        _cache.setdefault(key, (float(mtime), {d: float(c) for d, c in days.items()}))
    for key, cwd in (raw.get("cwds") or {}).items():
        if isinstance(cwd, str):
            _cwds.setdefault(key, cwd)
    for key, models in (raw.get("models") or {}).items():
        if isinstance(models, dict):
            _models.setdefault(key, {m: {d: float(c) for d, c in days.items()}
                                     for m, days in models.items() if isinstance(days, dict)})


def _save() -> None:
    if not CACHE_FILE:
        return
    try:
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "files": {k: [m, d] for k, (m, d) in _cache.items()},
            "cwds": {k: v for k, v in _cwds.items() if k in _cache},
            "models": {k: v for k, v in _models.items() if k in _cache},
        }))
        tmp.replace(CACHE_FILE)
    except OSError:
        pass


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


def _collapse(models: dict[str, dict[str, float]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for days in models.values():
        for d, c in days.items():
            out[d] = out.get(d, 0.0) + c
    return out


def _add(out: dict, model: str, day: str, c: float) -> None:
    days = out.setdefault(model or "unknown", {})
    days[day] = days.get(day, 0.0) + c


def models_v1(path: Path) -> dict[str, dict[str, float]]:
    """Credits per model and local day in one V1 session json."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    state = data.get("session_state") or {}
    fallback = (((state.get("rts_model_state") or {}).get("model_info") or {})
                .get("model_id") or "")
    turns = ((state.get("conversation_metadata") or {}).get("user_turn_metadatas") or [])
    out: dict[str, dict[str, float]] = {}
    for t in turns:
        if not isinstance(t, dict):
            continue
        day = _local_day(t.get("end_timestamp") or "")
        c = _credits(t.get("metering_usage"))
        if day and c:
            model = t.get("model") if isinstance(t.get("model"), str) else ""
            _add(out, model or fallback, day, c)
    return out


def days_v1(path: Path) -> dict[str, float]:
    """Credits per local day in one V1 session json."""
    return _collapse(models_v1(path))


def models_v3(path: Path) -> dict[str, dict[str, float]]:
    """Credits per model and local day in one V3 messages.jsonl."""
    try:
        meta = json.loads((path.parent / "session.json").read_text())
        model = meta.get("modelId") if isinstance(meta.get("modelId"), str) else ""
    except (OSError, ValueError, AttributeError):
        model = ""
    days = days_v3(path)
    return {(model or "unknown"): days} if days else {}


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


def _files(sessions_dirs: list[Path], v3_session_dirs: list[Path]) -> list[tuple[Path, str]]:
    files = [(p, "v1") for d in sessions_dirs if d.exists() for p in d.glob("*.json")]
    files += [(d / "messages.jsonl", "v3") for d in v3_session_dirs]
    return files


def per_day(sessions_dir: Path, v3_session_dirs: list[Path], now: float | None = None,
            cwd_of: Callable[[Path, str], str] | None = None,
            extra_v1_dirs: list[Path] = ()) -> dict[str, float]:
    """Credits per local day over the last WINDOW_DAYS, all sessions summed.

    *cwd_of(path, fmt)* names the folder of a session file; it is called when
    a file with credits is read, and for files cached before folders were kept.
    *extra_v1_dirs* are more folders of V1 session files (mirrors of other
    machines, see remote_usage.py); their V3 folders go in *v3_session_dirs*.
    """
    now = time.time() if now is None else now
    cutoff = now - WINDOW_DAYS * 86400
    first_day = datetime.fromtimestamp(cutoff).date().isoformat()
    totals: dict[str, float] = {}
    with _lock:
        if not _loaded:
            _load()
        changed = False
        for path, fmt in _files([sessions_dir, *extra_v1_dirs], v3_session_dirs):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            key = str(path)
            hit = _cache.get(key)
            if mtime < cutoff:
                if hit and hit[0] != mtime:
                    # Follow the file, so the prune below sees it left the window.
                    _cache[key] = (mtime, hit[1])
                    changed = True
                continue
            if not hit or hit[0] != mtime or key not in _models:
                models = models_v1(path) if fmt == "v1" else models_v3(path)
                _models[key] = models
                _cache[key] = (mtime, _collapse(models))
                changed = True
            if cwd_of and key not in _cwds and _cache[key][1]:
                try:
                    _cwds[key] = cwd_of(path, fmt) or ""
                except Exception:
                    _cwds[key] = ""
                changed = True
        # Files that are gone keep their totals; only history older than the
        # window is forgotten. A file still inside the window stays cached
        # when it has no credits there: credits start on 17 Nov 2026, and
        # pruning those files read about 6000 of them again on every call.
        for key in [k for k, (mtime, days) in _cache.items()
                    if mtime < cutoff and not any(d >= first_day for d in days)]:
            del _cache[key]
            _cwds.pop(key, None)
            _models.pop(key, None)
            changed = True
        for _, days in _cache.values():
            for day, c in days.items():
                if day >= first_day:
                    totals[day] = totals.get(day, 0.0) + c
        if changed:
            _save()
    return totals


def per_cwd(since_day: str) -> dict[str, float]:
    """Credits per session folder from *since_day* (ISO date) on, from the
    cache that the last per_day call left. Unknown folders count under ""."""
    out: dict[str, float] = {}
    with _lock:
        for key, (_, days) in _cache.items():
            c = sum(v for d, v in days.items() if d >= since_day)
            if c:
                cwd = _cwds.get(key, "")
                out[cwd] = out.get(cwd, 0.0) + c
    return out


def session_id_of(key: str) -> str:
    """Session id of a cached file: a V1 json's stem, or a V3 session's folder."""
    p = Path(key)
    return p.parent.name if p.name == "messages.jsonl" else p.stem


def per_session() -> dict[str, float]:
    """Credits per session id over the whole window, from the cache that the
    last per_day call left."""
    out: dict[str, float] = {}
    with _lock:
        for key, (_, days) in _cache.items():
            c = sum(days.values())
            if c:
                sid = session_id_of(key)
                out[sid] = out.get(sid, 0.0) + c
    return out


def files_since(since_day: str) -> list[tuple[str, str, dict[str, float]]]:
    """(session id, folder, {day: credits}) for every cached file with credits
    from *since_day* on, from the cache that the last per_day call left."""
    out = []
    with _lock:
        for key, (_, days) in _cache.items():
            d = {k: v for k, v in days.items() if k >= since_day and v}
            if d:
                out.append((session_id_of(key), _cwds.get(key, ""), d))
    return out


def forget(prefix: str) -> None:
    """Drop every cached file whose key starts with *prefix* (a removed
    machine's mirror), so its credits leave the totals."""
    with _lock:
        if not _loaded:
            _load()
        gone = [k for k in _cache if k.startswith(prefix)]
        for k in gone:
            _cache.pop(k, None)
            _cwds.pop(k, None)
            _models.pop(k, None)
        if gone:
            _save()


def per_source(since_day: str, source_of: Callable[[str], str | None]) -> dict[str | None, float]:
    """Credits per machine from *since_day* on. *source_of(file key)* names the
    machine of a cached file, None for this one."""
    out: dict[str | None, float] = {}
    with _lock:
        for key, (_, days) in _cache.items():
            c = sum(v for d, v in days.items() if d >= since_day)
            if c:
                src = source_of(key)
                out[src] = out.get(src, 0.0) + c
    return out


def per_model(since_day: str) -> dict[str, float]:
    """Credits per model from *since_day* on. Files cached before models were
    kept, and deleted since, count under "unknown"."""
    out: dict[str, float] = {}
    with _lock:
        for key, (_, days) in _cache.items():
            models = _models.get(key)
            if models is None:
                models = {"unknown": days}
            for m, md in models.items():
                c = sum(v for d, v in md.items() if d >= since_day)
                if c:
                    out[m] = out.get(m, 0.0) + c
    return out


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
