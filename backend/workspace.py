"""Read-only view of a session's working folder for the right pane.

Two things: the git state of the folder (branch, changed-file count) and a
one-level directory listing. Listing is confined to the session's folder: the
requested sub-path is resolved and must stay inside it, so `..` or a symlink
pointing out of the tree is refused rather than followed.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

# One folder can hold tens of thousands of entries (node_modules, a photo
# dump). The pane shows the first ones and says how many it left out.
MAX_ENTRIES = 500


# git_info results per folder. Every git spawn costs about a second on a Mac
# with endpoint-security software, and the pane asks every 30 s per viewer.
_GIT_TTL = 10.0
_git_cache: dict[str, tuple[float, dict]] = {}


def git_info(cwd: str) -> dict:
    """Branch and number of changed files for the folder, or {} outside git.

    One `git status --porcelain=v2 --branch` call gives both: the `# branch.*`
    header lines name the branch, every other line is one changed path.
    """
    if not cwd or not Path(cwd).is_dir():
        return {}
    hit = _git_cache.get(cwd)
    now = time.monotonic()
    if hit and now - hit[0] < _GIT_TTL:
        return hit[1]
    try:
        r = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain=v2", "--branch",
             "--untracked-files=normal"],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if r.returncode != 0:
        info: dict = {}
    else:
        head = oid = ""
        changed = 0
        for ln in r.stdout.splitlines():
            if ln.startswith("# branch.head "):
                head = ln[len("# branch.head "):].strip()
            elif ln.startswith("# branch.oid "):
                oid = ln[len("# branch.oid "):].strip()
            elif ln and not ln.startswith("#"):
                changed += 1
        detached = head == "(detached)"
        info = {
            "branch": (oid[:7] if detached else head),
            "detached": detached,
            "changed": changed,
        }
    _git_cache[cwd] = (now, info)
    return info


def resolve_inside(root: str, rel: str) -> Path | None:
    """`root/rel` resolved, or None when it leaves `root` or does not exist."""
    base = Path(root).expanduser().resolve()
    target = (base / (rel or "").lstrip("/")).resolve()
    if target != base and base not in target.parents:
        return None
    return target if target.exists() else None


def list_dir(root: str, rel: str = "", show_hidden: bool = False) -> dict:
    """Entries of `root/rel`, folders first, then files, each by name."""
    if not root or not Path(root).expanduser().is_dir():
        return {"error": "Folder not found"}
    target = resolve_inside(root, rel)
    if target is None:
        return {"error": "Path is outside the session folder"}
    if not target.is_dir():
        return {"error": "Not a folder"}
    base = Path(root).expanduser().resolve()
    entries = []
    hidden = 0
    try:
        it = list(os.scandir(target))
    except OSError as e:
        return {"error": f"Cannot read folder: {e.strerror or e}"}
    for de in it:
        if de.name.startswith(".") and not show_hidden:
            hidden += 1
            continue
        try:
            is_dir = de.is_dir()
            st = de.stat()
            size = None if is_dir else st.st_size
            mtime = st.st_mtime
        except OSError:
            is_dir, size, mtime = False, None, None
        entries.append({
            "name": de.name,
            "dir": is_dir,
            "link": de.is_symlink(),
            "size": size,
            "mtime": mtime,
        })
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    total = len(entries)
    rel_out = "" if target == base else str(target.relative_to(base))
    return {
        "root": str(base),
        "rel": rel_out,
        "path": str(target),
        "entries": entries[:MAX_ENTRIES],
        "total": total,
        "truncated": total > MAX_ENTRIES,
        "hidden": hidden,
    }
