"""Weekly review: weeks, flags, commit counting and the project order."""
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import review, usage


TODAY = date(2026, 12, 5)  # a Saturday


def _noon(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, 12).timestamp())


def test_week_starts_are_mondays_oldest_first():
    starts = review.week_starts(TODAY)
    assert len(starts) == review.WEEKS
    assert starts[-1] == date(2026, 11, 30)
    assert all(s.weekday() == 0 for s in starts)
    assert starts == sorted(starts)


def test_flags_need_history_and_skip_empty_weeks():
    # Four active weeks of 10, a holiday, then a week of 35: 3.5 times the median.
    assert review.flags([10, 10, 10, 10, 0, 35]) == [None, None, None, None, None, 3.5]
    # Three times exactly is not above the factor.
    assert review.flags([10, 10, 10, 10, 30])[-1] is None
    # Too little history: never flagged.
    assert review.flags([1, 50]) == [None, None]


def test_parse_log_reads_hashes_times_and_files():
    text = "\x00aaa 100\n\n 3 files changed, 10 insertions(+)\n\x00bbb 200\n\n 1 file changed, 1 deletion(-)\n\x00ccc 300\n"
    assert review.parse_log(text) == [("aaa", 100, 3), ("bbb", 200, 1), ("ccc", 300, 0)]


def test_build_puts_credits_next_to_outcomes():
    this, last = date(2026, 11, 30), date(2026, 11, 23)
    files = [
        ("s1", "/p/alpha", {this.isoformat(): 2.0, last.isoformat(): 1.0}),
        ("s2", "/p/beta", {this.isoformat(): 5.0}),
        ("old", "/p/beta", {(this - timedelta(weeks=20)).isoformat(): 99.0}),
    ]
    commits = {"/p/alpha": [(_noon(this), 4), (_noon(this), 1)], "/p/beta": []}
    exps = [{"created_at": _noon(this), "result": "worked"}, {"created_at": _noon(this)}]
    out = review.build(files, TODAY, lambda cwd: (Path(cwd).name, cwd), commits, exps)
    week = out["weeks"][-1]
    assert week["start"] == this.isoformat()
    assert week["credits"] == 7.0 and week["sessions"] == 2
    assert week["commits"] == 2 and week["files"] == 5
    assert week["experiments"] == 2 and week["results"] == 1
    assert out["weeks"][-2]["credits"] == 1.0
    assert sum(w["credits"] for w in out["weeks"]) == 8.0  # the 20-week-old day is outside
    # Projects come in order of what came out, not of what they spent.
    assert [p["name"] for p in out["projects"]] == ["alpha", "beta"]
    assert out["projects"][1]["credits"] == 5.0


def test_flagged_week_names_the_projects_that_spent_most():
    starts = review.week_starts(TODAY)
    files = [("s", "/p/alpha", {s.isoformat(): 1.0}) for s in starts[:-1]]
    files.append(("big", "/p/beta", {starts[-1].isoformat(): 9.0}))
    files.append(("small", "/p/alpha", {starts[-1].isoformat(): 1.0}))
    out = review.build(files, TODAY, lambda cwd: (Path(cwd).name, cwd), {}, [])
    flag = out["weeks"][-1]["flag"]
    assert flag["ratio"] == 10.0
    assert flag["top"][0] == {"name": "beta", "credits": 9.0}


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def test_commits_count_only_the_users_own_once_per_repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "me@example.com")
    _git(repo, "config", "user.name", "Me")
    (repo / "a.txt").write_text("1")
    (repo / "b.txt").write_text("1")
    _git(repo, "add", "a.txt", "b.txt")
    _git(repo, "commit", "-q", "-m", "mine")
    (repo / "a.txt").write_text("2")
    _git(repo, "-c", "user.email=other@example.com", "commit", "-q", "-am", "theirs")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "side")
    sub = repo / "sub"
    sub.mkdir()
    review._repo_of.clear()
    review._repo_log.clear()
    since = date.today() - timedelta(days=7)
    out = review.commits_for([str(repo), str(sub), str(tmp_path / "wt"), str(tmp_path / "none")], since)
    assert list(out) == [str(repo)]
    assert [n for _, n in out[str(repo)]] == [2]


def test_usage_files_since_and_per_session(tmp_path):
    usage._cache.clear()
    usage._cwds.clear()
    usage._cache[str(tmp_path / "cli" / "abc.json")] = (1.0, {"2026-11-30": 1.5, "2026-10-01": 4.0})
    usage._cache[str(tmp_path / "v3" / "sess_x" / "messages.jsonl")] = (1.0, {"2026-12-01": 2.0})
    usage._cwds[str(tmp_path / "cli" / "abc.json")] = "/p/alpha"
    assert usage.per_session() == {"abc": 5.5, "sess_x": 2.0}
    got = sorted(usage.files_since("2026-11-01"))
    assert got == [("abc", "/p/alpha", {"2026-11-30": 1.5}), ("sess_x", "", {"2026-12-01": 2.0})]
    usage._cache.clear()
    usage._cwds.clear()
