"""Weekly review for Stats: credits next to what came out of them (roadmap 2b).

A meter that is visible during work takes attention, so credits are shown per
week, next to the work of the same week:

- sessions that spent credits,
- commits by the repository's own ``user.email`` in the folders those sessions
  ran in, with the files they changed,
- experiment briefs started, and how many have a written result.

A week is flagged when it spent more than FLAG_FACTOR times the median of the
active weeks before it. A flag is a note with the projects that took most of
the credits; nothing is ever blocked.

Commit counts come from ``git log`` once per repository, cached for GIT_TTL.
Worktrees of one repository share its common git dir and are read once.
"""
from __future__ import annotations

import statistics
import subprocess
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

WEEKS = 9          # this week and the eight before it
PROJECT_WEEKS = 4  # the project table covers this week and the three before
FLAG_FACTOR = 3.0
MIN_HISTORY = 4    # active weeks needed before a week can be flagged
GIT_TTL = 600

Files = list[tuple[str, str, dict[str, float]]]  # (session id, folder, {day: credits})


def week_start(d: date) -> date:
    """Monday of the week that holds *d*."""
    return d - timedelta(days=d.weekday())


def week_starts(today: date, weeks: int = WEEKS) -> list[date]:
    """Mondays of the last *weeks* weeks, oldest first, this week last."""
    this = week_start(today)
    return [this - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]


def flags(credits: list[float], factor: float = FLAG_FACTOR,
          history: int = WEEKS - 1, min_history: int = MIN_HISTORY) -> list[float | None]:
    """For each week, its ratio to the median of the active weeks before it
    (up to *history* of them), when that ratio is above *factor*; else None.
    Weeks without credits do not count as history: a holiday would pull the
    median to zero and flag every normal week after it."""
    out: list[float | None] = []
    for i, c in enumerate(credits):
        prev = [x for x in credits[max(0, i - history):i] if x > 0]
        if len(prev) < min_history:
            out.append(None)
            continue
        ratio = c / statistics.median(prev)
        out.append(round(ratio, 1) if ratio > factor else None)
    return out


# --- git ---

_git_lock = threading.Lock()
_repo_of: dict[str, tuple[float, tuple[str, str] | None]] = {}
_repo_log: dict[tuple[str, str], tuple[float, list[tuple[int, int]]]] = {}


def _git(args: list[str], cwd: str, timeout: float = 5.0) -> str | None:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                           timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def repo_of(folder: str, now: float | None = None) -> tuple[str, str] | None:
    """(common git dir, main folder) of the repository that holds *folder*, or
    None when it is not in one. Worktrees answer with their main repository."""
    now = time.time() if now is None else now
    with _git_lock:
        hit = _repo_of.get(folder)
        if hit and now - hit[0] < GIT_TTL:
            return hit[1]
    result = None
    if folder and Path(folder).is_dir():
        out = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], folder)
        if out and out.strip():
            common = out.strip()
            main = str(Path(common).parent) if Path(common).name == ".git" else common
            result = (common, main)
    with _git_lock:
        _repo_of[folder] = (now, result)
    return result


def parse_log(text: str) -> list[tuple[str, int, int]]:
    """(hash, commit time, files changed) from ``git log --format=%x00%H %ct
    --shortstat`` output."""
    out: list[tuple[str, int, int]] = []
    for line in text.splitlines():
        if line.startswith("\x00"):
            parts = line[1:].split()
            if len(parts) == 2 and parts[1].isdigit():
                out.append((parts[0], int(parts[1]), 0))
        elif out and "file" in line and "changed" in line:
            n = line.strip().split(" ", 1)[0]
            if n.isdigit():
                h, t, _ = out[-1]
                out[-1] = (h, t, int(n))
    return out


def repo_commits(main: str, common: str, since: date,
                 now: float | None = None) -> list[tuple[int, int]]:
    """(commit time, files changed) for every commit since *since* on any branch
    of the repository, by its configured ``user.email``. Empty when no email
    is configured: then there is no way to tell whose commits they are."""
    now = time.time() if now is None else now
    key = (common, since.isoformat())
    with _git_lock:
        hit = _repo_log.get(key)
        if hit and now - hit[0] < GIT_TTL:
            return hit[1]
    commits: list[tuple[int, int]] = []
    email = (_git(["config", "user.email"], main) or "").strip()
    if email:
        out = _git(["log", "--all", "--no-merges", f"--since={since.isoformat()}T00:00:00",
                    f"--author={email}", "--format=%x00%H %ct", "--shortstat"], main, timeout=15)
        seen: set[str] = set()
        for h, t, n in parse_log(out or ""):
            if h not in seen:
                seen.add(h)
                commits.append((t, n))
    with _git_lock:
        _repo_log[key] = (now, commits)
    return commits


def commits_for(folders: Iterable[str], since: date) -> dict[str, list[tuple[int, int]]]:
    """Commits per main repository folder for every repository that holds one
    of *folders*. Each repository is read once, whatever the worktree."""
    repos: dict[str, str] = {}
    for folder in folders:
        r = repo_of(folder)
        if r:
            repos.setdefault(r[0], r[1])
    return {main: repo_commits(main, common, since) for common, main in repos.items()}


# --- the review ---

def build(files: Files, today: date,
          project_of: Callable[[str], tuple[str | None, str | None]],
          commits: dict[str, list[tuple[int, int]]],
          experiments: Iterable[dict], weeks: int = WEEKS) -> dict:
    """The weekly table, the flags and the project table.

    *files* holds every session file with credits in the window; *project_of*
    names the project of a folder (name, project folder); *commits* maps a
    repository folder to its commits; *experiments* are the stored briefs."""
    starts = week_starts(today, weeks)
    first, last = starts[0], today
    rows = [{"start": s.isoformat(), "credits": 0.0, "sessions": set(), "commits": 0,
             "files": 0, "experiments": 0, "results": 0, "by_project": {}} for s in starts]

    def row(d: date):
        return rows[(d - first).days // 7] if first <= d <= last else None

    names: dict[str, tuple[str, str]] = {}

    def project(cwd: str) -> tuple[str, str]:
        if cwd not in names:
            name, folder = project_of(cwd) if cwd else (None, None)
            names[cwd] = (name or "Unknown folder", folder or "")
        return names[cwd]

    for sid, cwd, days in files:
        name = project(cwd)[0]
        for day, c in days.items():
            r = row(date.fromisoformat(day))
            if r is not None:
                r["credits"] += c
                r["sessions"].add(sid)
                r["by_project"][name] = r["by_project"].get(name, 0.0) + c
    for repo, cs in commits.items():
        for t, n in cs:
            r = row(datetime.fromtimestamp(t).date())
            if r is not None:
                r["commits"] += 1
                r["files"] += n
    for e in experiments:
        r = row(datetime.fromtimestamp(e.get("created_at") or 0).date())
        if r is not None:
            r["experiments"] += 1
            if e.get("result"):
                r["results"] += 1

    ratios = flags([r["credits"] for r in rows])
    out_weeks = []
    for r, ratio in zip(rows, ratios):
        flag = None
        if ratio:
            top = sorted(r["by_project"].items(), key=lambda kv: kv[1], reverse=True)[:3]
            flag = {"ratio": ratio, "top": [{"name": n, "credits": round(c, 2)} for n, c in top]}
        out_weeks.append({
            "start": r["start"], "credits": round(r["credits"], 2),
            "sessions": len(r["sessions"]), "commits": r["commits"], "files": r["files"],
            "experiments": r["experiments"], "results": r["results"], "flag": flag,
        })

    # Projects over the last PROJECT_WEEKS weeks, ordered by what came out.
    since = starts[-min(PROJECT_WEEKS, weeks)]
    projects: dict[str, dict] = {}

    def proj(name: str, folder: str) -> dict:
        return projects.setdefault(name, {"name": name, "cwd": folder, "credits": 0.0,
                                          "sessions": set(), "commits": 0, "files": 0})

    for sid, cwd, days in files:
        c = sum(v for d, v in days.items() if since.isoformat() <= d <= last.isoformat())
        if c:
            p = proj(*project(cwd))
            p["credits"] += c
            p["sessions"].add(sid)
    for repo, cs in commits.items():
        recent = [(t, n) for t, n in cs if since <= datetime.fromtimestamp(t).date() <= last]
        if recent:
            p = proj(*project(repo))
            p["commits"] += len(recent)
            p["files"] += sum(n for _, n in recent)
    rows_p = [{**p, "credits": round(p["credits"], 2), "sessions": len(p["sessions"])}
              for p in projects.values()]
    rows_p.sort(key=lambda p: (-p["commits"], -p["files"], -p["sessions"], p["name"].lower()))
    return {"weeks": out_weeks, "projects": rows_p, "projects_since": since.isoformat()}
