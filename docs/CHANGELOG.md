# Quarterdeck — Changelog

Completed work, extracted from the roadmap on 2026-07-28. Organized by area.

---

## 2026-12-09

### Resume no longer kills a live V3 session

**Why**: the V3 session "Atena meeting protocol" (`sess_91781672`) looked stuck, and Resume did not bring it back. It was running, waiting on an `fs_write` approval for `minutes.md`. `read_lock` looked for `<id>.lock` in `~/.kiro/sessions/cli/`, but V3 keeps its lock at `~/.kiro/sessions/<workspace-hash>/<id>/.lock`. Every live V3 session therefore had no lock, so `resume_session`'s "already running" guard passed. Because the tmux window existed, `_kill_and_resume` then killed the session and started it again with its title as a new prompt. `messages.jsonl` shows it twice: approval pending 12:55:02Z, `interaction_resolved: cancelled` 12:55:52Z, a new "Atena meeting protocol" prompt 12:55:58Z. The same blind spot hit the other 24 `read_lock` callers, including the bulk-delete "still active" guard.

**Fix** (`backend/api.py`): `lock_path(session_id)` returns the V3 folder's `.lock` for `sess_*` ids and the V1 path otherwise. `read_lock` and `_kill_and_resume`'s wait for the lock to go both use it.

### V3 sessions in the lock scans: dispatch, archive, Resume

**Why**: three more places only looked at `SESSIONS_DIR/*.lock`.
- `tmux_manager._correlate` matches a new pane to its session by lock pid. A chat dispatched on the V3 engine was never matched, so its card stayed "Starting…" and its pending entry lingered (the Atena chat's dispatch `ea355404e50e` of 13:40 was still pending at 13:52).
- `/api/archive` hides live sessions by their lock, and only for `format == "v1"`. A live V3 session was listed with Restore, and Restore resumed it.
- `tmux_manager.kill` waits for the lock to go after a graceful `/quit`. For V3 it never waited.

**Fix**: `v3.lock_files()` lists `<hash>/sess_*/.lock` (15 ms for 44 workspace folders, 760 sessions). `tmux_manager._lock_path` / `_lock_files` and `api.all_lock_files` combine V1 and V3; `_correlate`, `_read_lock`, `kill` and the archive use them. The archive hides every live session, V1 or V3. Resume of a live session that Quarterdeck runs in tmux now answers `already_running`, which the UI already handles by opening the session; before, it killed the session and started it again. A live session started elsewhere still gets "already running, use takeover". The session grid's first pass still scans V1 locks only, because V3 sessions are listed by pass 1.5 (managed) and pass 3 (files).

**Tests**: `test_v3_lock_is_read_from_the_session_folder`, `test_resume_refuses_a_live_v3_session`, `test_resume_opens_a_live_managed_session_without_restarting_it`, `test_finds_a_v3_session_lock_in_its_own_folder`, `TestV3Locks`, `test_a_live_v3_session_is_not_offered_for_restore`. Full suite: 877 passed; `test_a_reused_pid_is_never_signalled` fails only in a full run, on the old code too, and the Vite build test needs `frontend/node_modules`. Checked on the real session: `read_lock` returns pid 30261, alive. Two tmux canaries (`kiro-*` and plain) survive every test file and the full suite.

### CI green again: gzip responder lost the start message under Starlette 1.10

**Why**: the `verify` job had been red on main since at least 2026-12-03, with 145 to 147 failures of `AssertionError: Received "http.response.body" without "http.response.start".` from Starlette's TestClient (run 47779288026 on fc56397). Every PR showed the same failures, which hid its own. `requirements.txt` pins `fastapi==0.139.2` but lets starlette, httpx and anyio float. CI installed starlette 1.10.0; the local venv has 1.3.1, where the suite passes.

**Root cause** (`backend/api.py` `_WholeBodyGZipResponder`): to pass streaming and small bodies through uncompressed, the responder set Starlette's `content_type_is_excluded = True` after the parent `GZipResponder` had already seen `http.response.start`. In Starlette 1.3.1 the parent holds the start message and sends it with the first excluded body, so the late flag worked. In 1.10.0 the parent sends the start message at start time only when the type is already excluded, and an excluded body is just forwarded. With the flag set late, the start message was never sent. Every response under 1000 bytes, and every response without a Content-Length, lost it; that is most of the API.

**Fix**: the responder decides at `http.response.start` and sends a pass-through response itself (start and bodies, untouched). Only a response it will compress reaches the parent, so it no longer depends on a private Starlette flag. Starlette is not pinned: the code works on both versions.

**Also fixed**:
- `tests/test_compression.py`: Starlette 1.10's CORS middleware adds `Vary: Origin` to every response, so the hashed-asset test checks that `Vary` contains `Accept-Encoding` instead of being equal to it.
- `tests/test_scan_worker.py::test_jobs_run_in_a_low_priority_process` failed on the runner with `assert 0 >= 10`: the scan worker really ran at priority 0 there. A probe step on the runner showed why. On the python.org CPython build that `actions/setup-python` installs, `os.nice(10)` returns 0 and leaves the priority at 0, without an error; `os.setpriority(PRIO_PROCESS, 0, 15)` works. Homebrew's and Apple's Python, which the dev setup and the app use, lower it with either call, so this was not reproducible here. `main()` now calls `os.setpriority` (never below an inherited nice value) and logs when that fails; the ping reports `os.getpriority`.

**Verified**: `make verify` (875 passed, Vite build) with starlette 1.3.1 / httpx 0.28.1 / anyio 4.14.2 and with starlette 1.10.0 / httpx 0.29.0 / anyio 4.16.0, the versions CI installs. On the PR's CI the Starlette fix alone left one failure, the scan-worker test (868 passed).

### Python dependencies held to exact versions (`constraints.txt`)

**Why**: the red week above came from packages nobody chose: `requirements.txt` names what we use, and pip resolved starlette, httpx and anyio to whatever was newest that day.

**Change**:
- `constraints.txt` (new) holds the exact version of all 39 packages a fresh install resolves to, frozen from the starlette 1.10.0 venv that passed `make verify`. Resolved on macOS arm64 and Python 3.14, as CI and the app run.
- `make venv`, `make bootstrap`, the CI install step and the README install line use `-c constraints.txt`. CI's tests run in the `venv/` that `make verify` creates, so the Makefile is what holds CI to it. The pip cache key now includes the file.
- `make constraints` re-resolves `requirements.txt` to the newest releases in a fresh venv and rewrites the file, keeping its header.
- The Makefile takes `PYTHON` (default `python3.14` when present), because a bare `python3` on macOS is Apple's 3.9.
- A weekly CI job, `latest` (Mondays 05:17 UTC), runs `make verify CONSTRAINTS=` on the newest releases and prints what it installed. An upstream break shows up there first, while `verify` stays green.

**Verified**: a fresh `make venv` installs exactly the versions in `constraints.txt`; `make verify` on it: 875 passed, Vite build. `make constraints` regenerates an identical file today. The `latest` job has not run yet; its first run is the next Monday schedule.

## 2026-12-07

### Weekly review and build check answer without waiting for git (roadmap 1a)

**Why**: the forecast check of 2026-12-07 found one stall dump: `/api/usage/review` waited 23 s on `git log` at a load average of 83, and `/api/health/build` took 12.5 s on its git checks at the same moment. The review ran a `git rev-parse` per project folder and a `git config` and `git log --all --shortstat` per repository inside the request each time its 10-minute git cache ran out (22 calls, 6.3 s at that load). The build check ran five git calls plus `git status` in the source checkout on each banner poll, every 30 s.

**Fix** (`backend/cache.py` `LastResult`, `backend/api.py`): a route gets the last result at once. When that result is older than its maximum age, one background thread computes a new one for the next caller. Only a caller that finds no result yet waits, and two such callers share one run. `clear()` drops the result of a run that started before it, so a brief saved a moment ago always shows in the next review. The review keeps `REVIEW_MAX_AGE` (120 s) and its git cache. The build check gets `BUILD_HEALTH_MAX_AGE` (20 s, against the banner's 30 s poll) and reports the current uptime with an older result. `?fresh=1` checks now; `scripts/verify-build-fresh.sh` and the curl lines in `.kiro/steering/deployment.md` use it, because they ask right after a commit or an install. The URLs there are quoted: zsh reads an unquoted `?` as a glob.

**Measured** on the real sessions at load 90: review cold 10.8 s, then 0.00 s, and 0.00 s with an old result while the refresh ran 0.06 s behind it. Build check cold 0.07 s here, then 0.00 s. The first review after a launch still waits for git.

**Tests**: `tests/test_last_result.py` (6: the first caller computes, an old value is answered at once with one refresh, `fresh`, `clear` during a refresh, two cold callers, a failed refresh keeps the old value); `test_an_old_review_is_answered_while_git_runs_in_the_background`; `test_the_banner_gets_the_last_check_and_fresh_checks_now`. The existing build-check tests call `health_build(fresh=True)`.

## 2026-12-06

### Archive index saved to disk, so a launch only stats the session files (roadmap 1a)

**Why**: the archive index (title, folder and dates of every session, for archive search and Stats) lived in memory only. Every launch parsed all 5760 session files again, and a cold `/api/stats` waited for that. Measured on the real sessions on a loaded Mac (load average 25 to 76, endpoint security scanning every `open`): 15.6 to 42 s in `gilbench.py archive`, 20.5 s in `gilbench.py warmup`. A profile of one pass: 10.4 s in `open()`, 5.6 s copying each parse in `cached_json`, 4.0 s in `json.loads`.

**Fix** (`backend/archive_index.py`, new): the index moved out of `api.py` into its own module, which saves it to `~/.osa-kiro/archive-index.json` (`CACHE_FILE`, set by `api.py`, as `usage-days.json` is for `backend/usage.py`). The file is loaded once per process, entries stay keyed by mtime and size, and a save writes a temp file and renames it. Each row is `[mtime, size, format, title, cwd, created_at, updated_at]` under a `version`; a file of another version, or a malformed row, is ignored and rebuilt. Titles stay the session's own; renames from `names.json` are still applied per request. A save writes the whole file (2.5 MB, 56 ms), so after the first save a pass that re-read fewer than 20 files saves at most once a minute; what is unsaved at quit is re-read at the next launch. The V1 builder now reads with `_read_metadata_view` (no copy, not stored in the metadata pool), which removes the 5.6 s of copying from a pass without a file. `api._archive_index` is the module's dict, so existing callers and tests keep working.

**Measured** (forecast written before, in the session notes: launch pass 0.2 to 0.6 s, file 1 to 2 MB, cold stats unchanged at 1 to 3 s):

| | Before (83027db) | After, no saved file (first launch) | After, saved file |
|---|---|---|---|
| `gilbench archive` / `archive-saved` | 15.6 to 42 s, max GIL wait 60 to 327 ms | 16.6 s, max 97 ms | 0.10 to 0.11 s, max 13 ms |
| `gilbench warmup`: archive, usage, stats | 20.5 s, 0.4 s, 1.2 s | not run | 0.12 s, 0.13 s, 0.62 s, max 19 ms |
| Dev launch, cold `/api/stats` | not run (24.8 s in the app on 6ca3fb1) | 31.4 s | 1.5 s |
| Dev launch, `/api/sessions` every 0.5 s for 60 s | not run | p50 165 ms, max 2.7 s, 11 over 1 s | p50 35 ms, max 433 ms, 0 over 1 s |

The dev launches ran through Vite with the page open in the browser pane, at load average 71 to 76; the first-launch column does the same work as the code before.

The saved file is 2.47 MB for 5760 sessions, all of them valid on load.

**Left as they are, by measurement**: the 100 newest transcripts that `_compute_stats` reads cold cost 0.34 s (7.3 MB) of a 0.9 to 1.6 s cold `/api/stats`, so their counts are not saved. The archive pass did not move to the scan worker: with the saved file it takes 0.1 s with no GIL wait over 13 ms, and the full parse now happens only on a launch without the file (the first one after this change, or after a `VERSION` bump).

**Measuring**: `gilbench.py archive` builds the index from empty into `<tmp>/quarterdeck-gilbench/archive-index.json`; the new `archive-saved` mode and `warmup` load it in a fresh process. Tests: `tests/test_archive_index.py` (12), and `backend.archive_index` joined the state-isolation lists in `tests/conftest.py` and `tests/test_isolation.py`.

### Stale-build banner compares with main, and says why Rebuild would refuse (roadmap 1c)

**Why**: `/api/health/build` called the build stale whenever the source checkout's HEAD differed from the build's commit. A session that switched the shared checkout to its own branch raised the banner, though main had not moved. That is how the bad install of 2026-12-06 started (entry below). Since that fix, Rebuild refuses such a checkout, so the banner offered a button that could only fail.

**Fix** (`backend/api.py` `health_build`, `frontend/src/App.jsx` banner):
- The reference is `refs/heads/main`. The build is stale when main has commits the build lacks (`git merge-base --is-ancestor main <built>` fails). A build made from main, or from a branch ahead of main, is not stale. A build commit git does not know counts as stale. `stale_reason` says how many commits on main the build lacks; `changed_files` lists the files main changed since the build's base (`built...main`).
- The response adds `main_sha`, `checkout_branch` and `rebuild_blocker`. `running_sha` stays the checkout's HEAD. In the packaged app `rebuild_blocker` is one line such as "Rebuild needs a clean main checkout; it has branch feat/x and 1 uncommitted change." (empty when Rebuild would build). The banner shows that line in place of the Rebuild button.
- The checkout is `_REPO_ROOT`, the folder Rebuild builds, instead of a second lookup of its own that ended at the same path in the app.
- `scripts/verify-build-fresh.sh` says "lacks commits on main" instead of "does not match the source tree".

**Tests** (`tests/test_health_build.py`, 13, now against temporary git repositories instead of a mocked `git`; `test_build_check_cannot_block_other_requests` mocks `subprocess.run` now; full suite 852 passed): main moved past the build (stale, one file listed); a branch switch with a new commit in the checkout (not stale, the 2026-12-06 trigger); a build ahead of main (not stale); an unknown build commit (stale); the blocker for a branch with an uncommitted change, none for a clean main and none outside the packaged app. Vite build passes with the main checkout's `node_modules` linked in. The banner itself was not looked at in a running app.

### In-app rebuild built the wrong code, installed nothing and never reopened the app (roadmap 1c)

**Why**: on 2026-12-06 the stale-build banner's Rebuild was clicked twice. The first try quit the app and installed nothing. The second installed 6cf01ab (`feat/reanimate-stalled-sessions`, 2 Oct) plus another session's uncommitted files over a build of 6ca3fb1. Neither reopened the app, though the page said it would.

**Root causes**:
1. `POST /api/build/rebuild` ran `build-app.sh --install` in the main checkout as it stood: any branch, any uncommitted files. Another session had switched that checkout to its branch.
2. The route read the script's output through a pipe, and the script quits the app to install. Quitting closed the pipe, and the script's next `echo` died of SIGPIPE before `rm` and `ditto`. Ignoring SIGPIPE alone does not help: `echo` then fails with EPIPE and `set -e` ends the script the same way.
3. Nothing opened the app after an install.

**Fix** (`backend/api.py` `build_rebuild`, `build-app.sh`, new `scripts/install-app.sh`):
- The route refuses unless the checkout is on `main` with no uncommitted or untracked changes. It streams the reason (the branch, up to 10 changed files) and `__ERROR__`. Chosen over building a temporary worktree of main for two reasons. The build uses the checkout's `venv` and `frontend/node_modules`, which belong to whatever branch the checkout holds, so a worktree build would mix main's code with another branch's dependencies. And the banner compares with the checkout's HEAD, so a build of main would leave the banner up while the checkout sits on another branch.
- The route passes the commit it checked as `QUARTERDECK_REBUILD_SHA`. After the build, `build-app.sh` checks branch, commit and changes again and does not install when another session changed the checkout during the build.
- One rebuild at a time: a second click (another window, the phone) while a build runs gets a refusal with the running build's pid.
- No pipe connects the script to the app. The route starts `build-app.sh --install` in its own session with stdout on `~/.osa-kiro/logs/rebuild-<time>.log` and streams that file to the page. When the script prints `__QUITTING__`, the route sends `__DONE__` and ends the response at once, because the app's shutdown waits up to 3 s for open responses.
- The install moved from `build-app.sh` to `scripts/install-app.sh`. It copies the new build next to the installed one with `ditto` while the old app still runs, so a failed copy leaves the old app alone. Run from the app (`QUARTERDECK_REBUILD_FROM_APP=1`), it checks that the log can be written, then sends its output there before the quit. It quits the app and waits up to 30 s until LaunchServices no longer lists it (when osascript cannot answer, until no process runs the bundle's executable without arguments). An app still running after that is not replaced, because swapping would leave it running from a deleted bundle. It swaps the bundles by rename, puts the old bundle back if the swap fails and clears the WKWebView cache. Run from the app, it then opens the app, also after a failed swap, so the user gets an app back. Run from a terminal, it prints the `open` command instead.

**Tests** (`tests/test_build_rebuild.py`, 19): the bundle-mode route against a temporary git repository: another branch, uncommitted and untracked files, a detached HEAD and a folder without git are refused without starting the build. A clean main runs a fake `build-app.sh` into the log; the stream ends at the quit line while the script keeps writing to the file for 3 s more. A second rebuild during the first is refused; a script that exits 0 without installing is reported as an error. `install-app.sh` against fake bundles, with a stand-in for osascript and open and a temporary HOME: the test closes the pipe the script prints to at the moment of the quit, as the app does, and the install still completes and opens the app. The same run without the redirect dies of SIGPIPE with the old bundle in place, which is the failure of 2026-12-06. A failing `ditto`, a failing swap and an app that does not quit each leave the old bundle in place. The real `build-app.sh` with fake `npm` and `pyinstaller` on PATH installs when the checkout did not change and refuses after a branch switch or an edit during the build. A fresh subagent reviewed the diff; its findings (osascript failure read as "quit", no guard against two builds, untested failure paths) are fixed above.

**Not verified**: a real rebuild and install. Not run here: the app was in use. The installed app still has the old route until it is installed from a terminal once (roadmap 1c).

### Credits scan read about 6000 files on every refresh (roadmap 1a)

**Why**: the first minutes after a launch with the Stats page open had page requests of 2 to 5 s, `/api/usage/review` at 43 to 50 s and `/api/stats` at 25 s. A `sample` of the app showed the archive warmup waiting for the GIL in 85% of its samples, the session scan in 50% and the event loop in 35%.

**Root cause** (`backend/usage.py` `per_day`): the end of each call dropped every cached file without credits inside the window, so the next call read it again. Credits start on 17 Nov 2026 and the window grew to 63 days with the weekly review, so 5344 V1 files and 649 V3 files were parsed with `json.loads` on every refresh after the 60 s result cache ran out. That took 0.8 s on an idle machine and 43 to 50 s in the app, where it shared the GIL with the archive warmup, the session scan and the requests.

**Fix**: a file stays cached while its mtime is inside the window, credits or not. Its stored mtime follows the file once it leaves the window, and it is dropped then unless it holds credits inside the window. The day totals count only days inside the window. Measured on the real sessions: the first call after the upgrade reads all 5991 files once (7.1 s) and saves them; later calls read 0 files in 0.17 s. Test: `test_files_without_credits_are_read_once`.

**Measuring**: `scripts/perf/gilbench.py` gained `archive`, `usage`, `stats` and `warmup` modes (the archive warmup without its 45 s sleep, one line per step). On the real sessions, alone: archive 6.9 s, usage 3.1 s, stats 0.5 s, no GIL wait over 24 ms. The app is slower because these threads compete; the archive index is the part left (roadmap 1a).

## 2026-12-05

### Push instead of poll, and heavy scans in a worker process (roadmap 1b)

**Why**: after the first 1b batch a minimised window still asked for the session list and approvals every 10 s each, and a visible one every 2 to 8 s plus a badge re-post every 5 s, mostly to learn that nothing changed. The projects scan, the search index refresh and the delivery index ran on threads in the API process and shared its GIL; one C call holds the GIL until it returns, and json.loads of one 48 MB transcript line held it about 700 ms.

**Event stream** (`backend/events.py`, `GET /api/events`, `frontend/src/state/eventStream.js`): one server-sent event stream per page with three topics: `sessions` (the body of `/api/sessions`; `sessions_all` with `show_hidden=true`), `approvals` (the body of `/api/approvals`) and `badge` (the label on the Dock tile, or `{"native": false}` without a native Dock). One producer thread reads the sources every 0.5 s while a stream is open and keeps the last encoded value per topic; a stream sends a topic when it opens and when it changes, and a comment every 15 s. Sources return the same object while nothing moved, so an idle tick encodes nothing. The approvals source stats the folder and reads it again only on a change and every 5 s; that read still applies deny patterns and trust windows to new requests, which used to ride on each `/api/approvals` poll. The sessions source never scans on the producer thread: a cold or invalidated cache asks the background refresh. The producer stops with the last stream and drops its values, so a later stream never gets an old snapshot.

**Page** (`SessionsContext.jsx`, `ApprovalsContext.jsx`, `App.jsx`): the stream is read with fetch, so it carries the same auth as every other call (the patched fetch's `X-Local-Token` in the app and in dev, the login cookie on the phone); EventSource would have put the token in the URL. Both providers read once at mount, then poll only while the stream is down, and resume their old timers when it drops (checked in dev: a backend reload closed the stream, one poll each of `/api/sessions` and `/api/approvals` followed, the stream was back after about a second and the polls stopped). The badge heartbeat runs only while the stream is down; while it is live the page compares the first tile label after each `hello` with its own count and posts the count when they differ, which covers a backend restart (the new process clears the tile). Once per connection, because two pages whose counts differ (the app window and the phone) would otherwise set the tile back and forth on every label the other caused; a change in the page's own count still posts at once. The stream says whether the page is visible and reopens when that changes, which also hands a page that is shown again fresh snapshots.

**Scan pace** (`backend/api.py` `_sessions_scan_interval`): an open stream keeps the session scan running. While every open stream's page is hidden and no client polled for 30 s, the scan runs every 10 s instead of 2.5 s; a stream opening or closing wakes it at once. A first version still scanned every 5 s: the stream's source asked for a refresh whenever the cache passed the 5 s poll TTL. It now asks only for a cold cache and leaves the pace to the background loop.

**Shutdown**: uvicorn waits for every open response before it shuts down, and a stream never ends by itself, so a `--reload` restart hung on "Waiting for connections to close". uvicorn binds its signal handlers before it imports the app, so patching `Server.handle_exit` came too late; the hub instead wraps the SIGINT and SIGTERM handlers in place and closes from a thread (the handler runs on the event loop's thread, which may hold the hub's lock). The app bundle runs uvicorn on a thread without signal handlers; `app.py` `stop_backend` closes the hub before it sets `should_exit`. Checked in dev: a reload with an open stream completed and the client saw the stream end.

**Scan worker** (`backend/scan_worker.py`): the server keeps one worker process at nice 10, started as `python -m backend.scan_worker` from a checkout and as the app binary with `--scan-worker` in the bundle (dispatched in `app.py` like `--pty-exec`; the working folder is set only from a checkout, because the bundle's module folders need not exist on disk). Jobs go as JSON lines on stdin with every path in the job; replies come on stdout; each job runs on its own thread there, so a long search rebuild does not hold up a projects scan. Prints from backend modules go to stderr, the server's log. A dead worker is started again, up to 3 times in 10 minutes; after that, or when it cannot start, the server runs the jobs on threads as before. A job whose worker died under it, or that comes in while the server stops, raises `WorkerLost`: the search refresh then logs and skips (an 85 s rebuild in the server is the stall the worker removes), and the projects scan, which a request waits for, still runs in the server. `QUARTERDECK_SCAN_WORKER=0` turns it off. The worker ends when its stdin closes, so it goes with the server however the server ends.

- Projects (`_compute_projects_offloaded`): the worker runs `_compute_projects` and writes `{"started", "payload"}` to `~/.osa-kiro/state/projects.json`; the server reads it with `cached_json` and keeps its `_projects_cache` and TTL logic. The transcript counts stay warm in the worker.
- Search: the startup `refresh_stale` runs in the worker against the same SQLite file. `index_session` for a new session stays in the server (one small transcript).
- Delivery index (`DeliveryIndex.follow`): the worker owns the scan and `index.json`; the server re-reads `index.json` only when it changes (19 ms for 4.8 MB) and keeps the records it appended itself until the file has them. `index.json` gained `"complete"`, written once a full pass has finished, which the reader reports as ready.

**Measured** (dev, real WKWebView via `scripts/perf/probe.py`, no working session; forecasts written before building):

| | Before | After | Forecast |
|---|---|---|---|
| requests a second, minimised | 0.20 | 0 | under 0.02 |
| tmux forks a second, minimised | 0.40 | 0.13 (0.10 after the first 30 s) | about 0.10 |
| requests a second, visible grid | 0.55 | 0.10 (profiles and build health) | about 0.08 |
| tmux forks a second, visible grid | 0.38 | 0.37 | unchanged, about 0.4 |
| a held tool call reaches the page | 2 to 8 s (poll) | 0.16 s (cleared in 0.20 s) | about 1 s |
| worst GIL wait, full search rebuild | 459 ms (52 over 50 ms) | 5 ms (0) | under 30 ms |
| worst GIL wait, projects without counts | 89 ms | 6 ms | under 30 ms |

The worker costs about 120 MB RSS and imports `backend.api` (0.5 s) on its first projects job. In the browser pane, 30 s with the stream live had no list, approvals or badge request; the remaining traffic came from the open session's detail panel.

**Review fixes** (a fresh reviewer read the diff before the last commit): a stream woken by a topic it does not carry restarted its 15 s keepalive wait each time, so a quiet stream could go 40 s without a byte and the page dropped it; the keepalive now counts from the last write. The sessions source keyed its cached filter on `id()` of the cache object, which the next object can reuse once the old one is freed; it now holds the object and compares identity. A worker restarted by a call while the dead process's reader was still ending had its new request failed with the old ones; pending requests now carry their process. A restarted delivery writer wrote `"complete": false` in the checkpoints of its first pass, so the reader reported the index not ready for that pass; it keeps the flag it loaded. The delivery reader swapped in the reloaded records before it re-applied its own, so a `get()` in between missed them; they now go into the new dict before the swap, and `add()` appends to the overlay under the same lock.

**Tests**: `tests/test_events.py` (topics on open and on change only, equal objects not resent, SKIP, a failing source, close, visibility demand, producer stop, the sources, the scan pace, the route without gzip and behind the local token), `tests/test_scan_worker.py` (a real worker under a temp HOME runs search, projects and the delivery index at nice 10; a failed job; restart after a kill; giving up; the switch; the server's fallbacks; a job lost to a death or to stop; only the dead process's requests failed; the delivery reader and a restarted writer), `frontend/src/state/eventStream.test.js` (block parsing and the badge label). 828 backend tests, 22 node tests and `vite build` pass.

**Not verified**: the `--scan-worker` path and the hub close in a packaged build (the installed app was not rebuilt); the badge correction against a native Dock (dev has none).

### Leftovers of 1a, 1b and 2a

**First launch after a rebuild froze** (`backend/screenshots.py` `_open_parents`, `app.py`): on 2026-12-05 the first launch of build 1a2a7df never answered, and the launcher quit with "backend did not come up on port 19418" on stderr only, so from Finder the app just vanished. A thread sample showed the screenshots watcher thread in `open()` inside `FSEventStreamCreate` (`watch_all_parents`) while every other thread waited for the GIL. FSEvents opens the watched folder and each of its parents; watchdog calls it from its C extension without releasing the GIL, and a new code signature makes macOS check folder access again, so that `open()` waited with the whole process stopped. The `os.listdir` guard from 1a covered the watched folder only. `start()` now opens the folder and every parent with `os.O_RDONLY | os.O_EVTONLY` and closes each before `Observer.schedule`; `os.open` releases the GIL, so a wait happens there and the later opens inside FSEvents find the answer known. A refused parent returns the same "No access" error as the folder. When the backend does not come up, the launcher now shows a dialog that says whether it stopped or did not answer within `BACKEND_WAIT_S` (60 s) and where the log is. Tests: `tests/test_screenshots.py` records every `os.open` before `schedule` (each parent opened with `O_EVTONLY` and closed; both tests fail on the old code), `tests/test_app_startup_wait.py` checks the dialog text and that `main()` shows it before exiting. Not tested on a new signed build: the installed app was not rebuilt. The dev backend started its watcher on `~/Documents/Monosnap` with the new code.

**Settings reads that hid a failure** (`SettingsPanel.jsx` `useSettingsRead`, `ReadGate`): nine sections read `/api/settings` on mount with `.catch(() => {})` and showed their defaults when the read failed: new session defaults, background-task profile, Concierge switches, starting folder, screenshots folder, poll intervals, retention, and the pinned folders in Scripts and Secrets. The screenshots one could do harm: a failed read left the field empty, and leaving the field saved the empty value, which stopped the watcher. Each section now shows its controls only after a read succeeded, and `LoadError` with Retry when it failed, the pattern 2a used for hidden prefixes and composer chips. The remote access, hook and Concierge status reads also said nothing on failure (an empty section, or "…" for ever) and now show the same error. Checked in dev by rejecting those four GETs in the page: every section showed its error, and Retry filled in the stored values.

**Phone layout** (`shell.css`): at 375 px the new-session bar held the folder, the clock, the prompt, the model and Send on one row, so the prompt read "What" and the model "Default mo…". The prompt now takes the first row and the controls the second, with Send at its end. In an open session's composer the model shared its row with the chips toggle, Queue and Send and had about 50 px ("cla…"); below 640 px it gets a row of its own under the message (`:has(> .session-model)`, so composers without a model keep three rows). Checked at 375 × 812: "What should the agent do?" and "claude-sonnet-5.5 high" read in full.

**Dashes in Settings text** (`SettingsPanel.jsx`): 46 user-facing strings used em or en dashes ("Tailscale-only — never 0.0.0.0", "On battery — lid-close will disconnect", "0–1 turns"). They now use a colon, a full stop, a comma or a middle dot as a separator. Code comments keep theirs.

**Dev token port** (`frontend/src/main.jsx`): the dev bootstrap fetched `http://127.0.0.1:19419/api/dev/token`, a cross-origin request that failed with CORS when dev ran on any other port. It fetches `/api/dev/token` from the page's own origin: Vite proxies `/api` to `DECK_PORT`, and a dev backend serving `/app/` answers it directly. In the installed app the injected token returns early, as before.

**Three polls that ran while hidden** (`App.jsx`, `RightPane.jsx`): the Dock badge re-sent its count every 5 s, the build-health check ran every 30 s and the right pane's workspace info every 30 s, whether or not the window could be seen. All three now use `usePageVisible`. The badge still pushes whenever the count changes (the session list and approvals keep their 10 s hidden poll) and on show; build health and workspace fetch once on show. Counted in dev with the page made hidden for 35 s (Session info open): badge 7, build health 1, workspace 1 while visible; badge 1 (the push on hiding), build health 0, workspace 0 while hidden; each fetched once within 3 s of showing again. The browser pane is Chromium, not WKWebView; a long hide in the app is still open in the roadmap.

**Checks**: `pytest` (795 pass), `node --test frontend/src/state/*.test.js` (16 pass) and `vite build` pass. Dev backend 19419 and Vite 5173 ran from this branch.

### Credits as a weekly review instead of a running meter (roadmap 2b)

**Why**: the article "The meter in the head" (https://labs.p.awsnavigator.com/u/mdycyv/token-budgets/) argues that a cost meter on screen during the work takes attention: people pick the short prompt and skip the risky run. Quarterdeck had exactly that meter. The sidebar showed this month's credits, today, the last 7 days and 14 daily bars at all times, and Stats sized every project, machine and model bar against the top spender.

**Sidebar** (`Sidebar.jsx`, `App.jsx`, `SettingsPanel.jsx`): the meter is off by default and a plain "Weekly review" link takes its place. Settings, General, Appearance has the switch "Credits in the sidebar" (`show-credits`, kept in settings like `show-working`). While the meter is off it is not mounted, so nothing polls `/api/usage`.

**Stats** (`StatsCredits.jsx`, `backend/review.py`, `GET /api/usage/review`): the weekly review is the first section of Stats and loads on its own, so it no longer waits for the session statistics. It shows cards for this week, then one table row per week for this week and the eight before it: credits, sessions that spent credits, commits, files changed in them, and experiments with a result. Commits are counted with `git log --all --no-merges --author=<user.email>` once per repository (worktrees share the common git dir and are read once; a repository without `user.email` counts none), cached for 10 minutes. A week above 3 times the median of the active weeks before it (at least 4) gets a note naming the projects that spent most; weeks without credits do not count as history, because a holiday would pull the median to zero. The project table covers the last 4 weeks and is ordered by commits, then files, then sessions, with credits as a column; it shows 10 rows and a "Show all" button. Machines and models are plain tables with a share column. The sums match `/api/usage/detail` to the cent (week of 16 Nov: 166.81 both ways).

**Window** (`backend/usage.py`): `WINDOW_DAYS` went from 35 to 63, so nine weeks of per-day totals are kept. The first review after the change read the older session files once (between 4 and 12 s on this Mac); later answers come from the cache in 0.03 s. Remote machines now mirror files changed in the last 68 days instead of 40 (one sync took 26.8 s for 2,182 files, limit 600 s). New helpers: `session_id_of`, `per_session`, `files_since`.

**Experiment briefs** (`backend/experiments.py`, `Launcher.jsx`, `ExperimentStrip.jsx`): New session has an "experiment" switch with four one-line fields: hypothesis (required to launch), budget in credits, stop rule, what to show. `/api/dispatch` stores the brief once the session has its kiro id, matched by the dispatch nonce that the resolver keeps on the managed entry, so two sessions started together cannot swap briefs. Session records carry the brief without credits. Above the composer the session shows the hypothesis and a Finish button; Finish shows the credits used against the budget once and asks for a one-line result. Stats lists every experiment with budget, credits used, a flag when it went over, and the result. Briefs live in `~/.osa-kiro/experiments.json`; the file is checked at most once a second because session lists read it once per session. Routes: `GET/POST /api/experiments/{id}`, `POST /api/experiments/{id}/result`.

**Context chip** (`DetailPanel.jsx` `ContextPct`): it turned amber at 25 % and red at 50 %, so it showed on almost every session. It now appears at 70 % with the `/compact` offer and turns red at 85 %. `kiro-cli settings list` offers no compaction threshold to follow (only `chat.enableContextUsageIndicator`). The right pane still shows the exact figure.

**Tests**: `tests/test_review.py` (weeks, flags, log parsing, commits per repository with worktrees and another author, project order) and `tests/test_experiments.py` (cleaning, storage, no credits in the public view, routes, nonce matching, a removed file). `backend.usage` and `backend.experiments` joined the state isolation lists in `tests/conftest.py` and `tests/test_isolation.py`; `usage.CACHE_FILE` had been written to the real `~/.osa-kiro` by tests that reached `/api/usage`. 791 backend tests, 16 node tests and `vite build` pass. Checked in dev (backend 19419, Vite 5173) with real data; the test brief was removed afterwards. `.claude/launch.json` gained a `deck-dev` entry that runs `start.sh`, because the 19421 entry has no dev token and loads no data.

**Not done**: a session that passes its budget while it runs is not flagged live, only at Finish and in Stats. The 4-week measurement is open in the roadmap.

### Audit hook records on a Mac whose `python3` is 3.9

**Why**: the `postToolUse` audit hook runs `python3 ~/.osa-kiro/audit-hook.py`, and `python3` is whatever PATH finds first. On this Mac that is `/usr/bin/python3` 3.9.6 (Command Line Tools; the Homebrew 3.14 has no unversioned `python3` link). The script imports `backend.audit`, which imports `backend/config.py`, which annotates `TMUX_CONF: Path | None` and fails at import on 3.9 with `TypeError: unsupported operand type(s) for |`. The script swallows every error by design, so no tool call was ever recorded and nothing said so. `tests/test_audit.py::TestPostToolUseHook::test_the_hook_records_a_tool_call` and `test_a_failed_tool_call_is_recorded_as_failed` failed for exactly this reason.

**Fix** (`backend/audit.py`): the written hook script starts with a block that parses on old Pythons. If `sys.version_info` is below `HOOK_MIN_PYTHON` (3.10) it re-executes itself with `hook_python()`, the interpreter that wrote the script (`sys.executable`; in the packaged app the `python3.14` next to the binary, as `_uvicorn_cmd` does). stdin and the environment carry over. The re-run sets `DECK_AUDIT_HOOK_HANDOVER` and is skipped when it is already set or when the interpreter is the same, so it cannot loop. A new enough `python3` runs the hook directly, with no second start. Not exercised inside the packaged app: the installed app was not touched.

### Profile preflight tests no longer expire with the calendar

**Why**: `tests/test_profile_preflight.py` fixed `NOW` at 2026-10-01 and gave each fixture login a 60-day client registration, which ran out on 2026-11-30. `switch_profile` and `check_profiles` read the real clock, so `kiro_oidc.check` returned "expired" for the registration before it called the refresh endpoint, and three tests that expect a refresh failed (`test_switch_installs_refreshed_tokens_and_saves_them`, `test_unknown_health_switches_with_a_warning`, `test_check_skips_the_live_login`). `kiro_oidc` is correct; the tests were wrong. `NOW` is now the clock of the run, so every expiry stays relative to it.

### Build self-check describes the running build

**Why**: `/api/health/build` read `~/.osa-kiro/build-stamp.json` before the stamp bundled in the app. Every checkout that ran `build-app.sh` overwrote the home file, so the check described the last build made anywhere. On 2026-12-05 08:14 the installed bundle's stamp said `ee25ebd` (branch `claude/right-sidebar-always-opens-beef48`) while the home stamp said `6cf01ab` (branch `feat/reanimate-stalled-sessions`, dirty), and the endpoint reported the second.

**Fix** (`backend/api.py` `_build_stamp_path`): the endpoint reads only `backend/build-stamp.json` next to `api.py`. PyInstaller copies the `backend` folder, so inside the app that is the stamp of the build the app was made from; in a source checkout it is the stamp of the last `build-app.sh` run in that checkout. No stamp, or an unreadable one, returns `stamp_missing`, now with `dev_mode` and `bundle_mode` as well. The home stamp is not a fallback: with the home file as the only stamp, a checkout that never built would report someone else's build.

**`build-app.sh`** no longer writes `~/.osa-kiro/build-stamp.json`, neither before PyInstaller nor in the closing refresh. Nothing else read it, and a file that every build overwrites is the same bug waiting for a new reader. An existing home file is left alone and ignored.
### Cut steady load (roadmap 1b, first four items)

**Why**: after 1a the backend no longer stalled, but one open working session still cost about 7.8 requests a second (measured: pane 2.5/s, transcript 2/s, live text 1.4/s, then detail, list, badge, screenshots, CLI status, approvals), and nothing slowed down when the window was hidden. Each `/pane` and `/live` request and each scan forked tmux on its own. The phone loaded 1 MB of uncompressed JS and CSS on every visit.

**Hidden window** (`frontend/src/hooks/usePageVisible.js` and the polls): no poll read `document.hidden`. A probe window on the app's pywebview 5.3.2 showed WKWebView sets `document.hidden` and fires `visibilitychange` on minimise, on full cover by another window and on hide; WebKit only throttles hidden timers, to about one tick a second each. While hidden, the pane, transcript, live text, screenshot, CLI status, side chat, shell pane and credits polls stop and session detail skips its ticks. The session list and approvals poll every 10 s, because the Dock badge is computed from them. Profiles (30 s) and credits (5 min) reload on show only when due; every other poll fetches once on show. With auto-approve on, the pane poll goes on every 2 s while hidden: auto-approve answers prompts from that poll only, and a covered window is the usual state while an agent works.

**Idle scan** (`backend/api.py` `_sessions_bg_refresh`): the 2.5 s scan (a tmux capture per managed session, lock-file stats, sweeps) ran for the life of the process. It now waits once no client has read `/api/sessions` for 30 s; the next poll wakes it. Polls still never wait on a scan: the first poll after a pause gets the old snapshot, the next one a fresh list.

**One capture per session per tick** (`backend/tmux_manager.py` `capture`, `pane_geometry`): the 0.4 s cache answered only a caller whose depth it already held. The scan asks 30 lines, `/live` 40 and `/pane` `max(rows × 6, 400)`, so a shallow caller first in a tick forked tmux and the deep one forked again, and `/pane` forked a third time for the window size. Each session now remembers the deepest request of the last 5 s, every capture takes that depth, and shallower callers get the text cut to their depth. Capture and pane size come from one tmux invocation (`capture-pane ; display-message`); the cut equals tmux's own shallower capture byte for byte (checked against a private tmux server in the tests). `resize()` drops the cached capture. The stale-on-timeout answer from 1a is kept.

**gzip and caching** (`backend/api.py` `_WholeBodyGZip`, `serve_frontend`): hashed files under `dist/assets/` go out with `public, max-age=31536000, immutable`; `index.html` and the unhashed icon keep `no-store`, which is still how a rebuild reaches WKWebView, through the new hashed names. `serve_frontend` gzips each file once per build at level 9 in the thread pool (the bundle takes 15 to 23 ms, which on every load would have run on the event loop). API bodies of 1,000 bytes and up are gzipped at level 6 (`/api/sessions` 14 KB to 3 KB in 0.1 ms). Only bodies with a known Content-Length are compressed: Starlette skips `text/event-stream` by itself, but the rebuild and update logs are `text/plain` streams read line by line, and plain `GZipMiddleware` held their first line until the stream ended (shown by a test). The size floor is checked on Content-Length because auth and audit (`BaseHTTPMiddleware`) re-send every body as a stream, which bypassed Starlette's `minimum_size`. WebSockets (PTY) pass through.

**Path traversal** (`serve_frontend`): `/app/..%2F..%2Fbackend%2Fconfig.py` resolved outside `dist` and was returned, and `/app/*` skips the local-token check, so any local process could read any file the user can. With remote autostart on, the Tailscale TCP proxy reaches the backend as loopback too (it is off on this Mac). Only files inside `dist` are served now; anything else gets `index.html`.

**Rare views on demand** (`App.jsx`, `DetailPanel.jsx`, `components/composerChips.js`): Settings, Collections, the Stats credits table and the xterm shell load through `React.lazy` when first opened. The composer-chip definitions moved out of `SettingsPanel.jsx`, which DetailPanel imported and which would have kept Settings in the first chunk.

**Measured** in dev (backend 19429, Vite 5183), one idle managed session shown as running by rewriting its status in the page (no Kiro call), requests counted from the backend access log over 60 s:

| | Before | After |
|---|---|---|
| Requests/s, window visible (browser) | 7.78 | 7.22 |
| Requests/s, real WKWebView window minimised | 4.62 | 0.40 |
| Same, auto-approve on (30 s) | | 0.80 (pane every ~2.7 s) |
| tmux forks/s for one working session (harness, private tmux server, real route functions) | 6.20 | 3.60 |
| First load of `/app/` (bytes on the wire) | 1,051,784 | 172,570 |
| Repeat load | 1,051,784 | 403 (assets from cache) |
| `vite build` main JS | 838.34 kB (gzip 234.59) | 453.31 kB (gzip 137.89) |
| `vite build` main CSS | 214.31 kB (gzip 36.60) | 210.34 kB (gzip 35.01) |

On demand after: XtermPane 287.33 kB JS plus 3.97 kB CSS, SettingsPanel 75.26 kB, CollectionsPanel 18.12 kB, StatsCredits 5.45 kB. While hidden the rest is the badge heartbeat (every 5 s), approvals and the list (10 s) and the build-health check (30 s).

**Tests**: `test_tmux_manager.py` (meta parsing, cut equals tmux's capture on a real private server, one fork for deep then shallow, deep request raises the next shallow capture and expires, `/pane` forks once, resize drops the capture), `test_backend_availability.py` (scan pauses without polls and wakes on one; a poll after a pause answers at once), `test_compression.py` (large JSON gzipped, small not, streams untouched and not held back, SSE route uncompressed, immutable hashed assets, gzip once per build, index never cached, nothing outside `dist`). `test_json_response_paths.py` pinned the `JSONResponse` import to line 20 and now looks for the line. The same five tests fail before and after (two audit hook, three profile preflight).

**Not verified**: the installed app is not rebuilt, so the live numbers above come from dev and a probe WKWebView window, not from `/Applications/Quarterdeck.app`. WebKit may throttle a page hidden for many minutes harder than the 60 s measured; the list and approvals would then poll less often than every 10 s and the Dock badge would lag by as much.
### Readable, honest screens (roadmap 2a)

**One word per state.** *Why*: one finished session read "Done" in the pill and the row, "Review" as the home section head and "Finished" as the sidebar group. The home chip said "Waiting" and counted approvals only, while the rows called approvals and errors "Blocked". Filters said Managed and Foreign while the right pane said Started here and Started elsewhere. *Fix*, with the words the user chose: "Done", "Blocked" (the chip now counts the same set as the rows; its stored key stays `awaiting-approval`), "Started here", "Started elsewhere", "Crew". The words live in `utils.js` (`STATUS_CONFIG`, `CONTROL_NAMES`, `isBlocked`, `matchesStatusFilter`) and `labels.test.js` pins them. DESIGN.md has a Words section.

**Tool calls show what they did.** *Why*: the transcript cluster listed tool names only ("shell, read, grep"), so a reader could not tell which file or command ran. The V3 transcript sent each call's whole arguments to the browser. *Fix*: `backend/tool_summary.py` builds one line per call: the command, path, pattern or query, capped at 120 characters, with the home folder shown as `~`. `_block_tools`, `get_session_detail` and the V3 entry use it, and the V3 entry no longer carries `tool_input`. `DetailPanel` shows name and summary per call. `tests/test_tool_summary.py` (14 tests) includes an endpoint test that a written file's content never reaches the response.

**Failures are reported.** *Why*: most actions ended in `.catch(() => {})`. A send that failed on the network cleared the composer, so the typed text was lost. Three reads fell back to an empty or default value on failure, and the next save wrote that value over the stored one: the snapshot list, hidden prefixes and composer chips. *Fix*: actions the user starts report through a toast with one wording (`state/failure.js`, "Send failed: backend unreachable"); bulk actions say "failed for 2 of 5". The composer and the wall send give the text back. Reads whose failure leaves a view empty show "Could not load ..." with Retry (`LoadError.jsx`): device tokens, audit trail, remote machines, scripts, secrets, deny patterns, hidden prefixes, chips, stats, templates, collections. A failed read no longer unlocks a save. Polls that retry on their own stay silent.

**Phone parity.** *Why*: `.detail-switch` was hidden on the phone, which took away Side chat, Take over and Resume; the Foreign and Crew filters, card folders, band counts and the slash queue were hidden too. `maximum-scale=1.0` blocked pinch zoom. *Fix*: those controls are back. Twelve dead rules are removed; the rules kept each give their reason in place. `index.html` allows zoom, and phone text fields are 16 px so iOS does not zoom on focus. The model picker shrinks instead of pushing Send off the card. Tool lines wrap to two lines. To keep room for the session title, Side is icon-only and the favourite star moves into More actions. Settings buttons size to their label; "Start remote" was cut off.

**Type scale.** *Why*: the stylesheets held 21 distinct font sizes from 7 to 32 px; 258 of 751 declarations were under 12 px. *Fix*: six steps as custom properties in `App.css` (`--fs-meta` 12, `--fs-small` 13, `--fs-ui` 14, `--fs-body` 15, `--fs-title` 18, `--fs-heading` 22), with the four small steps 1 px larger on the phone. Every font-size in `App.css` and `shell.css` and the inline sizes in JSX use them. Outside the scale: chat text (S/M/L/XL setting), glyph-only marks, phone text fields and the terminal. At 12 px the 30 per-day credit numbers overlap below a 680 px chart, so there they show on hover; day numbers thin out below 480 px. `state/typescale.test.js` fails on any new px size. DESIGN.md lists the scale.

### Right pane starts closed

**Why**: the right pane (Session info, Files, Shell) saved its open state in `localStorage` (`rpane-open`) and restored it on every mount of `DetailPanel`. After opening it once, every session opened with the pane, including after a reload or app restart.

**Fix** (`DetailPanel.jsx`): `rpOpen` starts `false` and is no longer stored; the pane opens only from its header icons. The last tool (`rpane-tool`) and the width (`rpane-width`) are still kept per device.

## 2026-12-04

### Stop the stalls (roadmap 1a)

**Why**: `~/.osa-kiro/logs/runtime.log` from 18 Nov to 4 Dec holds 9,706 requests that took 2 s or more to send headers (about 600 a day) and 158 stall dumps, each a request waiting over 15 s (about 10 a day). Trivial routes stalled together with heavy ones (`/api/badge` p50 3.5 s among its slow requests), so the whole process froze at once. The thread dumps point at the causes below. Forecast, written before the fix: slow requests drop to under 20 a day, stall dumps to near 0.

**Delivery index** (`backend/delivery_index.py`): `run()` rewrote the 4.8 MB `delivery/index.json` every 5 s whether or not anything had changed, about 80 GB of writes a day; the indexing thread was inside `checkpoint()` in 56 of 158 dumps. The delivery records it indexes are appended a few times a day (today's file last changed at 13:34, `index.json` at 21:18). A dirty flag is now set by `add()` when a record changes what is held and whenever offsets move; `checkpoint()` writes only when it is set. It is cleared with the snapshot, under the lock that serializes records and offsets together, and set again if the write fails, so a record added during a write is kept for the next pass. Measured with the class against the real delivery folder and a scratch copy of the index: 12 rewrites a minute before, 0 after.

**Projects view** (`backend/api.py` `get_projects`): every call after the 60 s TTL ran `json.loads` on every line of every transcript, 1.3 GB in 5,049 files, on a request thread. A 48 MB line holds the GIL for 700 ms. Measured 17.3 s cold and 16.4 s warm here; logged p50 41 s, max 197 s. Now:
- Turn and message counts are cached per transcript by `st_mtime_ns` and size in `~/.osa-kiro/projects-counts.json` (`PROJECTS_COUNTS_FILE`, 415 KB, keyed by `SESSIONS_DIR`), so only changed transcripts are read.
- Lines are not parsed. kiro-cli writes each line as `{"version":"v1","kind":"<Kind>",...}`, so the kind is read off the prefix. Lines without that prefix are parsed only if under 1 MB and they mention `"Prompt"` or `"AssistantMessage"`, as `_stats_jsonl_counts` does. Long lines are read in 1 MB chunks. A plain "skip lines over 1 MB" would have changed the counts: 107 Prompt lines in the 200 largest transcripts are over 1 MB, because they carry the steering context.
- Past the TTL the last result is served while exactly one background refresh runs. The first call, a call after an invalidation, and `refresh=true` still wait, for one scan at a time; a refresh that an invalidation overtook publishes nothing.
- Metadata is read through a no-copy path, and deck names through `cached_json`: 5,050 reads of `names.json` cost 0.4 s a pass.

Response shape and values are unchanged: old and new code run back to back give byte-identical payloads (40 projects, 12,254 turns, 34,100 messages). Timings: 3.7 s with no counts file, 0.69 s from the saved counts, 0.63 s warm, 0 ms from memory. `/api/badge` polled every 200 ms during an explicit refresh: old code p50 50 ms, p90 147 ms, max 779 ms during its 17.4 s scan; new code p50 28 ms, max 31 ms during its 1.7 s scan.

**State files** (`backend/cache.py` `cached_json`): `_load_settings` (27 call sites, one global lock), `_load_names`, `tmux_manager.load_state`, `read_lock`, the V1 path of `read_metadata` and `config.read_settings` (the screenshot poll) opened and parsed their file on every call; 143 of 158 dumps caught a thread blocked in file I/O. `cached_json(path, default)` stats the file and reuses the parse while inode, `st_mtime_ns` and size match, and returns a deep copy, because callers update the settings dict before `_save_settings`. Unparsable files are remembered with their signature and re-read once they change. Two bounded pools of 256 entries, so a pass over the archive can only evict session metadata, never settings. `st_mtime_ns` has nanosecond resolution on this APFS volume: 2,000 back-to-back writes gave 2,000 distinct values, so in-place writers such as `_save_names` are seen.

**tmux.conf** (`backend/config.py` `tmux_base_argv`): every tmux call read and compared the file, several times a second per session on the poll path. It is now checked once per process per (path, managed) pair, so tests that point `TMUX_CONF` elsewhere still get their own check. A failed write is not remembered.

**Subagent count** (`_find_subagent_count`): globbed `*.lock` across the 10,967-entry sessions folder for every managed session on every scan, and its descendant walk scanned the whole process table once per visited pid. `_do_sessions_scan` now globs once, builds the `{session: pid}` map and the `{ppid: children}` map once, on first need, and passes both in.

**Screenshot scan** (`backend/screenshots.py` `recent_files`): stat'ed all 4,183 files in the watched folder every 5 s and was on CPU in 51 of 158 dumps. It now rescans when the folder's `st_mtime_ns` moves (a new screenshot adds an entry), with a safety rescan every 60 s for files overwritten in place. The mtime is taken before the scan, so a file that lands during a scan triggers the next one.

**Pane timeouts** (`backend/tmux_manager.py`): `capture` let a tmux timeout escape as `TmuxError`: 144 `/pane`, 94 `/sessions/{id}` and 75 `/live` responses were HTTP 500 for that. A timeout now raises `TmuxTimeout` (a `TmuxError`), and `capture` answers with the last good capture for the session ("" if there is none) and does not fork again for 2 s. `/pane` adds `"stale": true` while that is so. `geometry` keeps the last size the same way, with a 4 s timeout instead of 10 s. `capture_fresh`, which drives the `/rewind` picker, still raises: picking a row from an old frame would pick the wrong one.

**Session list** (`frontend/src/state/SessionsContext.jsx`): the bail-out kept the previous array when id, status, control, title and `updated_at` matched, so a poll that changed only `stalled`, `summary`, `context_pct`, `gated`, `sq_depth`, `last_message`, `jsonl_mtime` or other fields was dropped. `stalled` is set on the backend by time alone, so a lone stall never reached the card. Reproduced in the dev UI by rewriting `/api/sessions` responses: with every session forced to `thinking`, flipping only `stalled` left "Nothing needs you" on screen for 3 polls. The list now compares each session field by field (nested JSON by content) and reuses the previous object for every unchanged session, and the previous array when all are unchanged, so `DetailPanel` keeps stable identities. Same check after the fix: 20 "No output for a while" notes on the next poll.

**Tests**: `test_delivery_index.py` (idle passes write once, add and offsets mark dirty, failed write stays dirty, record added during a write survives), `test_projects.py` (prefix counting with lines over 1 MB, torn last line, fallback parsing, counts cache by mtime and size and folder, saved across restarts, stale-while-refresh with one refresh, invalidation), `test_cache.py` (`cached_json` and the readers moved to it), `test_tmux_manager.py` (tmux.conf read once, capture and geometry fallbacks, `/pane` stale flag), `test_subagents.py`, `test_screenshots.py`. Five tests fail before and after this change and are unrelated: two audit hook tests (the hook writes no record in this environment) and three profile preflight tests (the fixture's saved login reads as expired today).

**Not verified yet**: the forecast. It needs the installed app rebuilt from this branch and a few days of `runtime.log`. Until then the installed app (old code) still rewrites `index.json` 11 times a minute, which is what a 60 s watch of the real file showed with this branch running in dev beside it.

## 2026-12-03

### Credits from Kiro on other machines

**Why**: Kiro bills the account, so credits spent by kiro-cli on a server never showed in this Mac's session files. The Lightsail server (KiroCrew Telegram bot) spent about 131 credits in April to June unseen, and on 2026-12-03 it had been offline for weeks (its Tailscale exit node was a Raspberry Pi that had gone offline) without any sign in Quarterdeck.

**What**: Settings > Remote > "Kiro on other machines" takes SSH host aliases from `~/.ssh/config`. Every 10 minutes (and on "Sync now") `backend/remote_usage.py` runs a small Python script on the host over SSH (`BatchMode`, `ClearAllForwardings`, 10 s connect timeout). It lists the session files changed in the last 35 days and reports the kiro-cli version, whether DNS resolves, and the newest session time. `rsync --files-from` then copies those files into `~/.osa-kiro/remote/<host>/sessions/`, keeping modification times, so `usage.per_day` reads and caches the mirror like local sessions. Nothing is deleted from the mirror, so spent credits stay counted; files older than the window are pruned. Removing a machine deletes its mirror and drops its cache entries (`usage.forget`).

Stats shows "By machine, last 30 days" with a health line per machine (synced, sync failed with the SSH error, or no internet on the machine). Remote projects show as `host: folder`. The sidebar total includes every machine. Host names are checked against `^[A-Za-z0-9_][A-Za-z0-9_.@-]*$`, so a host cannot start with a dash and become an ssh option. First sync of the Lightsail server: 485 files, 2.4 MB, 3.8 s.

### Current models in the defaults

**Repo** (`backend/config.py`, `.kiro/agents/kiro_default.json`): the fallback model list, used only when `kiro-cli chat --list-models` cannot be reached, still offered `claude-sonnet-4.6`, `claude-opus-4.5`, `claude-sonnet-4.5`, `claude-sonnet-4` and `claude-haiku-4.5`. It now matches what kiro-cli listed on 2026-12-03 (Opus, Sonnet and Haiku 5.5, GPT 5.6, MiniMax, Qwen). The project agent runs `claude-sonnet-5.5` (was `claude-sonnet-4.6`, same 1.3x rate).

**Outside the repo** (done by hand, backups in `~/.kiro/backups/model-update-2026-12-03`): 45 model ids in 39 settings files moved to the 5.5 models (Sonnet 4.6 and 5 to Sonnet 5.5, Opus 5, 4.8 and 4.7 to Opus 5.5, Haiku 4.5 to Haiku 5.5): Kiro `chat.defaultModel` and `chat.modelDefaults`, global and KiroCrew agents, KiroCrew config, Quarterdeck `dispatch-model` and `concierge_model`, Captain per-project files. `claude-haiku-4.5`, the Kiro default model, is no longer offered by kiro-cli. Left alone: history and snapshots, `captain/model-catalog.json` (an observed list per profile), the KiroCrew PR-review profile (mirrors a CI workflow), code and Bedrock model ids.

### README with current screenshots; demo sessions for screenshots and videos

**README**: rewritten around what the app does, with screenshots of the current UI: the session view (light and dark through `<picture>`), starting a session with the folder's model, credits in Stats, and a phone. The old hero and demo images showed the card grid that the sidebar layout replaced; they stay in `docs/assets` but the README no longer uses them.

**Promo video** (`docs/assets/quarterdeck-promo.mp4`, sources in `docs/video/`): 90 s at 1920x1080 with subtitles, made on its own synthetic demo; the README links it under the hero screenshot through its poster.

**Demo** (`scripts/demo/`): `seed.py` writes eight made-up V1 sessions in five projects with 30 days of credits per model; `run_demo.py` runs the backend against them under a separate HOME, with its own tmux server (`TMUX_TMPDIR`), no adoption, an in-memory keychain, no local token and no summary worker, so it reads and spends nothing of the user's. `seed.py` refuses a non-empty folder it did not create, because it clears sessions and state there. `shoot.mjs` drives headless Chrome over the DevTools protocol (no packages) and writes the README screenshots at 2x.

### Daily credit bars with values; one-line chat footer; sort buttons in a narrow sidebar

**Credits chart** (`StatsCredits.jsx`, `shell.css`): each day with credits shows its value above the bar (whole numbers from 10, one decimal below), and a row of day numbers sits under the bars, Mondays and today in bold. Bars scale within the space under the labels. Below 700 px the values hide and only Mondays and today keep a day number. Rows in "By project" and "By model" share one padding, so "Unknown folder", which opens nothing, lines up with the rest.

**Chat footer** (`DetailPanel.jsx`, `shell.css`): the folder path, the agent and the profile, duration and Auto line were three rows. They are one line now, separated by dots; the path opens the folder and truncates with an ellipsis. A session that is not running shows its last model there.

**Sidebar sort header** (`shell.css`): the sidebar is a size container. Below 250 px the Recent/Folder/Status buttons shrink, below 210 px the count hides, so the header stays on one line.

**Model menu in the composer** (`FolderModel.jsx`, `shell.css`): the composer footer scrolls, which cut the upward menu off at its top edge. The menu is now fixed to the viewport above the button, as tall as the space there allows.

### Model of the session, visible and switchable in the chat

**Why**: the model and effort selects sat at the end of the composer's hidden command strip (behind the ⌃ toggle), so the model of a chat was not visible.

**What** (`FolderModel.jsx` `SessionModelPicker`, `DetailPanel.jsx`, `shell.css`): a running session's composer shows its model (and effort) next to the controls toggle. The menu lists the models and an effort select; a choice sends `/model` or `/effort` as before (queued while the session is busy) and shows "…" until kiro-cli records the switch. The menu says that a switch drops the prompt cache. A session that is not running shows its last model after the folder path. The two selects left the command strip.

### Summary worker sessions hidden

**Why**: every one-line summary showed up in the sidebar as a chat titled "Summarise what this agent session accomplished…". The summary worker (`acp_worker`) runs one kiro-cli ACP session and sends each summary prompt to it; kiro-cli writes that session to disk like any other, in the home folder.

**Fix** (`backend/config.py`, `backend/acp_worker.py`, `backend/api.py`): the worker now starts its session in `~/.osa-kiro/worker`, and `is_hidden_session(cwd, title)` hides that folder, the KiroCrew folders as before, and older summary sessions by the start of their prompt. Used by the four session lists, the archive and the "machine-owned" check. Tests: `TestHiddenSessions`.

**Script and scheduled runs** (`backend/v3.py`, `backend/config.py`, `backend/api.py`): `kiro-cli chat --no-interactive` marks its V3 sessions with `_meta.kiro.nonInteractive`. Nobody can reply to them, so the session lists skip them (33 of 667 V3 sessions on this Mac); archive search still finds them. Older scheduled runs, from before that marker, are hidden by their prompt ("You are running as a scheduled"). Of 618 V3 sessions with no marker either way, some are the user's own chats, so the absence of `executionTarget` is not used. A one-off V1 "ping" session of unknown origin stays visible.

**Not changed**: the daily gap check (`~/.local/bin/daily-gap-check.sh`, launchd 07:00) failed every run since 2026-12-02 with `InvalidModelError` for `claude-haiku-4.5`: it ran without `--model`, and that model was retired. Fixed outside the repo by adding `--model claude-haiku-5.5` (backup `daily-gap-check.sh.bak-20261203`); the 2026-12-03 note was written on the first run. `exchange-triage.sh`, `inbox-triage.sh`, `hot-refresh.sh`, `quarterly-assessment.sh`, `vault-index.sh` and `generate-italian-content.sh` also call kiro-cli without `--model`.

### Model per folder; credits per model

**Why**: most credits go to a few expensive turns (Opus 5.5 averaged 8.1 credits per turn over 30 days, auto 0.44) and to Sonnet 4.6 in two folders. A model per folder, chosen once, is the cheapest lever; a per-step router would lose the prompt cache on every switch. OpenCode (studied at `1a8580d7`) has the same idea as `opencode.json` found walking up from the project, and no task router.

**Folder rules** (`backend/api.py`, `FolderModel.jsx`, `Launcher.jsx`, `api/settings.js`, `shell.css`): settings key `folder-models` maps a folder to `{model, effort}`. A rule covers the folder and its subfolders; the deepest one wins. `_spawn_kwargs` applies it to new sessions only (dispatch and intake), between an explicit choice and the global `dispatch-model`/`dispatch-effort`. A chosen agent whose config names a model keeps it. Resumes keep the session's model. `GET/POST /api/folder-models`. The composer has a model chip next to the send button: it shows the folder's model and sets it; the full launcher's "default model" reads "folder: X" when a rule applies. Tests: `TestFolderModels`.

**Credits per model** (`backend/usage.py`, `StatsCredits.jsx`): the usage cache keeps each file's credits per model and day. V1 records the model of every turn; V3 records none per turn, so a V3 session counts under `modelId` in its `session.json`. Stats shows "By model, last 30 days" with each model's share. Files deleted before this change count under "unknown". Tests: `test_credits_per_model`.

## 2026-12-02

### Credits in Stats

**What** (`StatsCredits.jsx`, `App.jsx`, `shell.css`): Stats opens with a Credits section: today, the last 7 days, this calendar month and the last 30 days; a bar per day for the last 30 days (hover for the figure, today in solid green); and the 30-day credits of the top 10 projects (a click opens the folder). It covers fixed windows and does not follow the period buttons, because the backend keeps only 35 days of credit history.

**Backend** (`backend/usage.py`, `GET /api/usage/detail`): the usage cache now also stores each session file's folder, taken from the archive index (or the session metadata) when a file with credits is read, and saved in `usage-days.json`. A deleted session keeps its folder with its credits, so the per-project figures include it; credits of files cached before this change, whose file is already gone, count under "Unknown folder". Projects are grouped by the same rule as Top Projects (`_project_of`, lifted out of the stats route). Measured: 339 credits over 30 days, 222 of them in one project. Tests: `test_credits_per_folder_keep_deleted_sessions`.

### Stats opens at once; bigger text

**Stats** (`backend/api.py`): `/api/stats` parsed all 5199 V1 session json files (65 MB) and the 100 newest transcripts on every request: 11-12 s per call, while it held the GIL. It now reads session metadata from the archive index (re-read only when a file's mtime or size changes) and caches per-transcript message and tool counts the same way: about 1 s warm in isolation, 2-5 s inside the running server. The route answers from the last result for the same period; a result older than 60 s is refreshed in a background thread, so the next visit shows it. A cache hit takes about 0.2 s. The 45 s launch warm-up computes the All Time figures, so a cold start (about 25 s) does not land on the user. Tests: `TestStats`.

**Text size** (`App.jsx`, `App.css`, `shell.css`): chat presets S/M/L/XL are 14/16/17.5/19 px (were 12/13/15/17); Claude uses about 16 px for chat. Sidebar rows and nav items 14.5 px (were 13.5), group headings 12.5 px, body 15 px.

### Recent sessions in the chosen folder, back; credits survive deleted sessions

**Recent in folder** (`Launcher.jsx`, `api/collections.js`, `App.jsx`, `App.css`, `shell.css`, `backend/api.py`): ported from `2f990d3` on `claude/recent-sessions-folder-search-5e50a8`, which never reached this branch or main. A clock button beside the folder chip in the composer (and "Recent" in the full launcher) lists the sessions under that folder and its subfolders: running ones from the live list, then ended ones from the archive, with a filter over title, path and content. A row opens the session; an ended row has ▶ to resume it. `/api/archive` takes `cwd`; the filter matches the folder itself or a path below it, never a sibling that shares the prefix. The index is now keyed by mtime and size. Tests: `TestArchiveFolderFilter` (from that commit). The same branch also has a mic dictation button (`0f93508`, `34d2a87`), not ported.

**Credits of deleted sessions** (`backend/usage.py`): deleting a session removes its files, and its credits left the totals with them; today's figure fell from 5.69 to 2.30 while sessions were deleted. A session whose file is gone now keeps its last day totals, saved in `~/.osa-kiro/usage-days.json` across restarts; entries older than the 35-day window are dropped. Credits of sessions deleted before this change are lost.

### Credit usage in the sidebar

**Why**: the user wanted an overall usage indicator.

**Data** (`backend/usage.py`, `GET /api/usage`): kiro-cli records the credits of every turn. V1 session json has `metering_usage` and `end_timestamp` per entry of `user_turn_metadatas`; V3 `messages.jsonl` has `usage_summary` lines with `timestamp` and `promptTurnSummaries[].usage`. The backend sums them per local day across all sessions. Only files modified in the last 35 days are read (session files only grow), and each file's day totals are cached by mtime. Measured on this Mac: 3.5 s cold, 0.15 s warm; the route caches its result for 60 s and is warmed 45 s after launch. Tests: `tests/test_usage.py`.

**UI** (`Sidebar.jsx`, `shell.css`): a card above the footer shows credits this month, today and the last 7 days, with a 14-day bar strip (today in solid green). It refreshes every 5 minutes and opens Stats on click. Kiro does not store the plan's limit locally, so the card shows spend, not what is left. Totals come from the session files on disk: a session deleted or trimmed by kiro-cli drops out of them.

### Honest resume, tmux fallback, white chat ground

**"Session resumed" when it was not** (`App.jsx`): after the resume call the toast said "Session resumed" at once. In the installed app the session did start (tmux had it), but `/api/sessions` was failing, so it never showed up and the claim read as false. The toast now says "Starting session…" and switches to "Session resumed" only when the session is in the list, then opens it. After 60 s without it, it says so. An HTTP error from resume shows its message instead of "backend unreachable".

**500s for minutes after launch** (`backend/tmux_manager.py`): in the first 2.5 minutes after a launch, `tmux list-sessions` missed its 3 s limit again and again, while tmux answered a shell in 0.05 s. Every poll, pane and resume request then failed with 500 and the home view showed "Sessions are refreshing. Retrying…" with 0 sessions. A timeout now returns the last list; with no list yet it retries once with 10 s. Tests: `TestSessionListTimeout`. The archive index warm-up waits 45 s after launch so it does not add to the startup load. The exact cause of the slow calls is not pinned down: plain busy threads and the archive scan did not reproduce it in dev.

**Chat contrast** (`App.css`, `shell.css`): light theme ground is white (`#ffffff`), text `#16181b` (17.8:1), dim text `#4b4f56` (8.2:1 on white). Quotes in the transcript use the full text colour instead of dim text at 0.92 opacity.

### Archive search in a third of a second; lighter ground; quieter sidebar

**Slow app, search not working** (`backend/api.py`): `/api/archive` parsed every session file on each request, 5345 V1 json files (1.6 GB) plus the V3 sessions, and read `names.json` once per file. Requests took 18 to 34 seconds. Nine ran at once, held the GIL and starved the tmux polls: 899 "tmux list-sessions timed out" lines and 500s on `/api/sessions`, while tmux itself answered in 0.05 s. An index now keeps title, cwd and dates per file, keyed by mtime. A search stats the files and re-reads only changed ones, under one lock, so concurrent searches share one refresh. Renames from `names.json` are applied per request. The index is built at startup next to the projects cache. Measured: 7.7 s cold once, then 0.27 to 0.35 s per search.

**Resume opens the session** (`App.jsx`): Resume, Restore and favourite launch share `resumeAndOpen`. It says "Resuming…", reports the result or the error, and opens the session as soon as it shows up in the list (up to 20 s).

**Contrast** (`App.css`): light theme ground `#fcfcfa` (was `#f7f7f4`), sidebar `#f3f3ef`, text `#1f2226`, dim text `#575b62`. Dim text on the ground goes from 4.9:1 to 6.6:1. Collections lists use 12 to 14px type (`shell.css`).

**Needs you** (`Sidebar.jsx`): the group shows only when something waits; the "Nothing is waiting on you." line is gone.

**Blank window after every install** (`backend/screenshots.py`, `backend/api.py`): the screenshots watcher folder (`~/Documents/Monosnap`) is privacy-protected. Each build has a new code signature, so macOS asks for Documents access again, and `open()` waits for the answer. watchdog's FSEvents emitter makes that call while holding the GIL, so every backend thread stopped inside startup: the port never opened and the window stayed blank. A sample of the stuck process showed `watchdog_add_watch > FSEventStreamCreate > watch_all_parents > open` with all other threads in `take_gil`. The watcher now starts in its own thread and first lists the folder with `os.listdir`, which waits with the GIL released; it reports missing access instead of hanging.

**No logo or name in the sidebar** (`Sidebar.jsx`, `shell.css`): they took a row and repeated the window title. The top row is now a 48px spacer under the toolbar; on phones it holds the close button.

### Right pane: Session info, Files, Shell

**Why**: the user wanted the Claude app's right pane for the open session. Of two mockups (stacked sections, or one tool at a time) they chose one tool at a time, with Session info first.

**Header icons** (`DetailPanel.jsx`, `Icons.jsx`): three icons at the right end of the session header, before ×: Session info, Files, Shell. Each opens the pane on its tool; the lit one closes it. Open state, tool and width are kept per device in `localStorage` (`rpane-open`, `rpane-tool`, `rpane-width`). The "⌨ shell" buttons in the compact bar are gone; the Shell icon replaces them.

**Layout** (`shell.css`): the pane hangs inside the detail panel. The panel gets `padding-right: var(--rp-w)`, the header stretches over the pane with a negative margin and gains a hairline, and the pane sits below it (`--dh-h`, measured by a ResizeObserver, because the header grows when it wraps). Works the same in fullscreen (F).

**Width**: drag the pane's left edge, 280 to 720px; double-click resets to 360px; with the edge focused, ←/→ move it 10px (Shift: 40px), Home/End jump to the limits. The shown width gives way so the transcript keeps at least 380px; the stored width stays and comes back on a wider window.

**Session info** (`RightPane.jsx`): folder and path (open in Finder), git branch with the changed-file count (or "Not a git folder"), the current profile with a drift warning, model and effort, agent; context use as a meter with Compact (runs `/compact`) when the session takes input; how the session runs (started here, elsewhere, ACP, ended), its id with copy, started and updated times. The profile is the login new sessions use; the backend does not record a per-session profile.

**Files** (`RightPane.jsx`, `backend/workspace.py`, `api.py`): one folder level at a time, folders first, with a breadcrumb, a dotfile toggle (`rpane-hidden-files`) and refresh. Clicking a folder opens it; clicking a file adds its relative path to the composer. Row actions: add to message, copy path, show in Finder. Each session remembers its last folder while the app runs. New read-only routes: `GET /api/sessions/{id}/workspace` (folder, git) and `GET /api/sessions/{id}/files?path=&hidden=` (one level, capped at 500 entries). `path` is resolved and must stay inside the session folder, so `..` and symlinks out of it are refused. Tests in `tests/test_workspace.py`.

**Git cost**: each git spawn takes about a second on this Mac (endpoint security). `git_info` makes one call, `git status --porcelain=v2 --branch`, which gives both branch and changed files, and caches the answer per folder for 10 s. The pane asks every 30 s. Four separate calls measured 3 s.

**Shell**: the panel's existing shell (per-folder tabs, xterm, input bar) moved into the pane at full height, so chat and shell sit side by side and the composer stays. The shell polls only while its tool is shown.

**Phone** (max-width 768px): the pane is a bottom sheet (78% of the screen) over a scrim, with its own Session / Files / Shell tabs and a close button; the header shows only the Session info icon. It never reopens on its own on a phone. Esc or a tap on the scrim closes it.

**Dev**: `vite.config.js` proxies websockets (`ws: true`, token injected on `proxyReqWs`). Before, the xterm shell never connected under `npm run dev`.

Checked in dev (backend 19443, Vite 5193) with a live managed session: info, files (open folder, breadcrumb, dotfiles, `..` refused), add to message, shell running `pwd; ls`, drag resize with xterm refit, reload restores the pane, narrow window clamp, fullscreen, dark, phone sheet. Branch row checked through the unit test and a direct call on this worktree; no dev session sat in a git folder.

### Resizable sidebar

**App.jsx, shell.css**: drag the sidebar's right edge to set its width, 200 to 420px. Double-click the edge to go back to 264px. With the edge focused, ←/→ move it 10px (Shift: 40px) and Home/End jump to the limits. The width is kept per device in `localStorage` (`sidebar-width`) and drives the grid through `--sb-w`. The edge shows an accent line while hovered or dragged. Phones keep the fixed-width drawer.

### Fixes from using the installed build

**"Backend not reachable" flashed on blips** (`state/SessionsContext.jsx`): one failed session poll raised the banner at once, so a backend reload, a slow tmux call or the Mac waking up showed it for a moment. The banner now waits until polls have failed for 8 seconds (a timer raises it on schedule, since polls back off while failing) and clears on the next good poll.

**Resume failed with "duplicate session"** (`backend/tmux_manager.py`): `spawn` checks for an existing tmux session through a list cached for one second. A second resume of the same id inside that second (a double click, a retry) saw no session and ran `tmux new-session` again, which tmux refuses. That error on a resume now means the session is already running and returns success, and the cache is invalidated after every `new-session`. Tests in `tests/test_tmux_manager.py` (`TestResumeRace`).

**"Search failed: Fetch is aborted"** (`api/client.js`, `api/collections.js`, `App.jsx`, `CollectionsPanel.jsx`): every GET has a 20s deadline, and archive search on a cold cache takes longer, so WebKit aborted it and the raw message showed. Archive search now gets 60s; a timeout keeps the current results and says "Search took too long. Try again, or narrow it down."

**Profile menu clipped** (`shell.css`): the menu opened below the pill, which now sits in the sidebar footer, so it fell off the window. It opens upward, left-aligned, inside the sidebar.

**Brand row** (`shell.css`): the wordmark sat squeezed beside the back/forward arrows. The toolbar keeps the top row; logo and name have their own row below, aligned with the nav icons.

### Sidebar toggle, back and forward; no moving status icons

**Why**: the user asked for the Claude app's top-left controls and found the moving icons distracting.

**Toolbar** (`App.jsx`, `Icons.jsx`, `shell.css`): a fixed group at the top-left holds Hide/Show sidebar (⌘\\), Back (⌘[) and Forward (⌘]). It stays in the same spot whether the sidebar is shown or hidden; the wordmark shares its row. A history step is a view or a session open in it (up to 50). Ghost and pending ids of a starting chat are skipped, and steps whose session is gone are skipped on the way back. The hidden state is kept in `localStorage` (`sidebar-hidden`). Phones keep the menu bar and do not show the toolbar.

**Motion** (`App.jsx`, `shell.css`): Working and Review rows used `.working-spinner` for their glyphs (⟳, ✓, ◉), so even the Review ticks rotated. They are now static dots, the same as the sidebar's. The sidebar's breathing dot, the card pulse/breathe, the attention dot flash and the wall tile pulses are off. Animations stay only for something the user just started: the chat thinking line, the command bar spinner, the mic and cursors.

**Approval prompt** (`DetailPanel.jsx`, `shell.css`): the inline Permission required card sat above the transcript and squeezed it to a thin strip. It now sits between the transcript and the composer, its pane excerpt is capped at 168px with leading blank lines trimmed, and Allow once is the green primary button. Checked with a real session in dev and a mocked permission menu: the default agent has no preToolUse hook and trusts shell, so a live prompt could not be forced without changing the user's agent config.

**Attention**: sessions with `status: 'error'` (a V3 turn that failed while the session is alive, `acp_observer`) are listed again and land in Needs you; `attention.test.js` "idle sessions…" now matches the rule from 360f094 (idle goes to Review as Done) and passes.

**Also**: the home prompt shows one focus ring on the card instead of a green box inside it. Favourite and fullscreen buttons have aria-labels. Checked in the real pywebview (WebKit) window built from this branch: layout, the New York wordmark and the toolbar render as in the browser.

### Needs you first: stalled sessions surface, sidebar sorts

**Why**: the user's review of the new layout: Claude's own sidebar has no place that shows what waits on you and no way to order by recency. Quarterdeck keeps its Needs you / Working / Finished grouping and puts Needs you where the eye lands first.

**Stalled sessions were invisible** (`App.jsx`): the active filter accepted only `thinking`, `running`, `awaiting-approval`, `idle` and `starting`. A session whose agent link dropped reports `status: 'stalled'` (`pane_status` in `backend/api.py`), so it vanished from every view, and the ⚡ reanimate button on its card was unreachable. `stalled` is now in the filter.

**Attention** (`state/attention.js`): `status: 'stalled'` needs you ("Link lost", rank 3). A thinking or running session with the backend's `stalled` flag (no transcript growth past `stall-minutes`) needs you too ("No output", rank 4). Neither badges the Dock; that stays for approvals and errors. Tests in `attention.test.js`.

**Sidebar** (`Sidebar.jsx`, `shell.css`): Needs you is always the first group, an amber block when something waits and a quiet "Nothing is waiting on you." when not. Each row shows the action (Blocked, Link lost, No output) instead of a time. Finished sorts by Recent (default), Folder or Status from the group header, shared with the home list (`review-sort`); sorted by folder, rows get folder subheads.

**Home** (`App.jsx`, `shell.css`, `SessionGrid.jsx`): Needs you cards sit above the prompt box. Their action label is amber. The "⚠ stalled" badge shared the `.card-stalled` class with the stalled card, so it picked up a dashed border; it is now `.card-stalled-note` ("No output for a while"). Card titles use the UI sans instead of monospace. The Working chevron is an SVG icon. With a session maximised, the attention bar floats bottom-left so waiting sessions stay in view.

### New Claude-style interface: sidebar, centred transcript, floating composer

**Why**: the old layout was a dashboard: a header of stat pills and Snapshot/+/gear buttons, view tabs, a wide session grid and a narrow detail panel on the right. Reading a transcript meant a 480px column, and the user asked for a look closer to the Claude apps. Three mockups were shown; the user chose "Quarterdeck green" (Claude layout, cool stone neutrals, the app's green accent).

**Layout** (`App.jsx`, new `components/Sidebar.jsx`): the header and view tabs are replaced by a left sidebar with New session, the four views, and every live session grouped as Needs you, Working and Recent. The open session fills the main column; with none open, the column shows the current view. Profile, Snapshot and Settings moved to the sidebar footer. On phones the sidebar is a drawer behind a sticky top bar whose menu button carries the waiting count.

**Detail panel** (`DetailPanel.jsx`, `shell.css`): the transcript is one centred column (max 760px), user messages sit in a soft bubble and replies run as plain text. The composer is a floating card with Send and Queue inside it. The per-session tab strip is hidden because the sidebar lists the same sessions; its New chat button and the transcript/raw/shell toggle stay, and the × close is always shown. Header glyphs (☆ ⤢ ⋯ ✕) are drawn SVG icons (`components/Icons.jsx`).

**Colour** (`App.css`, `utils.js`): new tokens for light and dark (stone neutrals, green accent, amber for waiting). About 750 hard-coded slate, blue and white values in `App.css` now read tokens, so dark mode no longer shows white boxes, and `STATUS_CONFIG` colours are token references. Rules and values are in `DESIGN.md`; product context in `PRODUCT.md`.

**Also**: Stats shows "Loading stats…" and loads itself when the app reopens on that view (it was blank). Settings is one centred column with tabs that scroll sideways on a phone instead of widening the page.

## 2026-12-01

### One sessions view instead of Card and List

**Why**: Card view showed finished sessions as plain rows under Review, so with nothing running it looked the same as List view and the ⊞/☰ toggle did nothing visible.

**App.jsx**: the toggle and `ListView` are gone. Needs-you sessions stay cards, Working and Review stay rows. Review rows sort by Recent (default, newest first), Folder or Status, with starred sessions on top; the choice is kept in `localStorage` (`review-sort`). j/k move the selection and Enter opens it, as List view did. A saved "list" mode opens the merged view. **SessionGrid.jsx**: `ListView`/`ListRow` replaced by `sortRows` and `useRowKeys`. **SettingsPanel.jsx**: "List" removed from the default-view choices. **App.css**: the row × shows on hover.

### Resume works for V3 sessions

**Root cause fixed**: `tmux.spawn` passed the dispatch default `--agent-engine v2` to every spawn, resumes included. kiro-cli 3.8 refuses to continue a V3 (`sess_*`) conversation under v2 ("ensure-session: KAS source -> V2 target not supported"), so the pane died after five seconds and the session stayed "Done".

**backend/tmux_manager.py**: a resume of a `sess_*` id always runs `--agent-engine v3`. The dispatch default still applies to new chats and to V1 resumes.

### A slow first launch no longer quits the app

**Root cause fixed**: `app.py` waited 10 s for the backend and then exited with "backend did not come up". The first launch after an install took longer on a loaded machine, so the app quit and had to be opened again.

**app.py**: `wait_for_backend` waits up to 60 s, ends at once when the backend thread has died, and gives each probe a 2 s timeout.

### Text typed into a new "+" tab no longer disappears

**Root cause fixed**: a chat opened from the "+" tab changes id twice (ghost, `pending:<nonce>`, real session). The starting composer kept its text in its own state, so the text was lost when the full composer replaced it. On each id change the panel reset the draft from `localStorage` for the new id, which was empty. App cleared `newChat` as soon as the real session was idle, in the same render that moved the view onto it, so the panel saw the id change without the chat key. A large paste became an attachment, and the early send passed on text only, so pressing Send did nothing. The result was an empty chat with the typed text gone.

**DetailPanel.jsx**: `EarlyComposer` edits the panel's own draft and accepts pastes. A `chatKey` prop keeps the draft across the id changes of one new chat. The async prefs load no longer overwrites text typed while it ran, and a stale load for a previous session is ignored. The caret moves into the full composer when it takes over. **App.jsx**: outbox items are `{text, attachments}` and are sent with their attachments. `newChat` is cleared only once the view is on the real session.

### Organize sessions no longer hangs on "Archiving…"

**Root cause fixed**: `OrganizePanel.doArchive` waited `i * 150` ms before each kill on top of the sequential chain, so the delay grew with every session: 35 sessions waited about 90 s with no progress shown. The proposal also listed sessions already ended (V1 `done`), and V3 sessions with no process to end failed with "Session not active", so they stayed in the Active list.

**backend/api.py**: `/api/organize/preview` skips `done` sessions. Ending a V3 session with no process records it in `~/.osa-kiro/archived-sessions.json`; the list reports it as `done` until its `messages.jsonl` is written again. **Launcher.jsx**: fixed 100 ms gap, "Archiving n/N…" progress, and a count of failures in the toast.

### Delete, end and new-chat no longer flicker or come back

**Root cause fixed**: `kill_session`, `dismiss_session` and `delete_session` never called `_invalidate_sessions_cache()`, so `/api/sessions` served the removed session for up to 5 s and the next poll put the card back. The UI cleared its `killing` hide flag as soon as a poll showed the session archived, and the stale cache then listed it again. Ending an ACP-observed V3 session fell through to the V1 lock lookup and failed with "Session not active", so archiving it looked broken. Deleting a V3 session removed its folder under a live kiro-cli.

**backend/api.py**: kill, dismiss and delete invalidate the sessions cache (the clean `/quit` also does when its background thread finishes). An ACP-observed V3 session ends by detaching the observer. V3 delete detaches and kills a managed tmux session before removing the folder.

**frontend/src/state/SessionsContext.jsx**: `removeSession` / `restoreSession` remove a row at once and keep it filtered from polls until the server stops listing it (60 s cap); a refusal restores it. A resolving new-chat ghost is dropped only when its own spawn is listed with a title. It used to drop when any session in the same folder had a title, which is almost always, so the new card vanished and came back.

**frontend/src/App.jsx**, **DetailPanel.jsx**: delete and dismiss are optimistic, also in the Collections archive list. The detail panel offers Delete for running sessions too (it stops them first). The ⚡ Auto toggle is in the detail footer for every managed session, so auto-approve is visible when no prompt is open. Settings pins the header and view tabs. Tests in `tests/test_session_remove_cache.py`.

### A saved profile can be logged in again at a new start URL

**Root cause fixed**: a saved profile's start URL came only from its token snapshot. Logging in again to an expired profile launched `kiro-cli login` with that URL at once, and the Login form, though editable, saved nothing back into the profile. When an Identity Center moved (stormde → stormmobility), the profile kept the old URL, and the saved subscription ARN belonged to the old instance, so sessions failed with "not authorized".

**backend/api.py**: `/api/kiro/login` with `profile` takes `identity_provider` and `region` overrides. A changed URL runs `kiro-cli login … && kiro-cli profile && touch ~/.osa-kiro/relogin-<name>.done`; `_adopt_moved_login` waits for that marker, then saves the live login and the picked subscription as the profile (`save_profile`). The marker, not a change in the state table, signals the pick: the new start URL can offer the same ARN as before. An unchanged URL keeps the old path (saved subscription re-applied). Every login from Quarterdeck now runs `kiro-cli logout` first, because `kiro-cli login` refuses with "Already logged in" otherwise; the live login's newest tokens are saved into their profile before that (`_save_live_into_snapshot`). URLs compare without trailing slash and case; Builder ID matches Builder ID. `_ensure_selected_profile` (runs before every spawn) no longer re-applies the selected profile over a live login whose start URL no saved profile has: that is a hand-made new login, not drift. It clears the selection instead. Seen live: a terminal login at stormmobility was replaced by the old Storm_FREE snapshot seconds later.

**frontend/src/App.jsx**: clicking an expired profile, or Login… with a profile active, opens the form prefilled with that profile's URL and region and says it saves into that profile; "new login instead" detaches it. Tests in `tests/test_profile_relogin.py`.

---

## 2026-09-30

### Active profile no longer lost after token refresh

**Root cause fixed**: `_active_profile_name` identified the live login by a hash of the OIDC `refresh_token`. kiro-cli rotates that token on refresh (roughly hourly), so the live fingerprint stopped matching the saved snapshot and the pill fell back to the bare email. Confirmed on real data: `_previous.jsonl` held MAN tokens whose fingerprint matched no saved profile. A second path to the same symptom: a 0.5s SQLite lock timeout returned `""`, which was cached for 60s and returned directly by `/api/profiles/current`.

**backend/api.py**: matching is now (1) ARN + exact tokens, (2) exact tokens under any profile, (3) ARN + same SSO `start_url` — rotated tokens of the same login. Case 3 re-saves the snapshot (`_resave_rotated_tokens`) so switching back later restores current tokens, not the rotated-out ones. `_fresh_active_profile()` keeps the last known name on DB errors; used by `/api/profiles/current` and dispatch tagging. Tests in `tests/test_profile_active_detection.py`.

---

## 2026-08-15

### Paste-as-document across all inputs

**Root cause fixed**: `api.py:send_input` collapsed every newline with `" ".join(text.split())`, destroying markdown, YAML, and code structure in any pasted document. The fix moves newline preservation upstream: large pastes are written to a file and delivered as a one-line file reference; the agent reads the file via `fs_read`. Gated sessions receive the content inline with newlines preserved via the existing bracketed-paste route in `tmux_manager.py`.

**backend/pastes.py** (new): `save`, `read`, `delete`, `sweep`, `storage_bytes`, `reference_line`, `should_collapse`. Files at `~/.osa-kiro/pastes/<session_id>/<YYYYMMDD-HHMMSS>-<slug>.md`. Traversal guard in `_resolve()`. 16 tests.

**backend/api.py**: `POST/GET/DELETE /api/pastes`; `_can_read_files()` checks `GATES_DIR`; `send_input` builds reference lines or inline content from `attachments[]`; `dispatch_task` prepends attachment references; `paste_store.sweep()` registered in cleanup; cleanup preview includes `paste_bytes`/`paste_size_display`.

**Frontend**: `usePasteAttachments.js` hook intercepts pastes above threshold, POSTs to `/api/pastes`, persists to `localStorage['paste-attachments:<sid>']`. `PasteAttachments.jsx` renders clipped tile with PASTED badge, expand modal, and ×. `DocCard.jsx` renders pasted documents in the transcript as collapsible `<details>` cards (lazy-fetch for ref markers, inline for heuristic long-text). Wired into: main composer, side chat, wall tile reply, card fast reply, quick-create, NewSessionLauncher. Cleanup settings panel shows paste storage size.

---

## 2026-08-14 (evening)

### ACP control surface — Tasks 4, 5, 6 (section 13)

**Task 4 — V3 status via ACP events** (`backend/api.py`, `backend/acp_observer.py`):
`detect_status()` now checks `acp_observer.detect_status()` first for sessions
with a live observer. Maps `session/update.sessionUpdate` → standard status
strings (thinking/running/idle/awaiting-approval/error). Falls through to V3
messages.jsonl and pane-scraping for unobserved sessions. More responsive
than file-polling — event arrives within milliseconds of state change.

**Task 5 — Slash command / prompt dispatch via ACP** (`backend/api.py`):
`send_input()` routes user prompts through `acp_observer.send_prompt()` for
observed sessions. `_sq_send_delayed()` routes slash commands through
`acp_observer.execute_command()`, skipping the 3.5s timing delay that tmux
send-keys requires. Both fall back to tmux on any error.

**Task 6 — Capability probe on spawn** (`backend/acp_observer.py`):
`attach()` registers a one-shot callback for `_kiro.dev/commands/available`.
Capabilities stored per entry and exposed via `get_capabilities()` and
`GET /api/sessions/{id}/acp-events` (now returns `{attached, events,
capabilities, status}`). `execute_command()` gates on the capability list
when known, preventing blind sends to unsupported commands.

### Bug fix — Collections: no way to add sessions from Projects or Archive

`frontend/src/components/CollectionsPanel.jsx`:
Added `AddToCollectionBtn` component — a 📁+ button that appears on every
session row in the Projects tab and Archive tab. On first click it fetches
all `manual`-source collections and shows an inline picker. Selecting a
collection calls `POST /api/collections/{id}/members`. Previously the only
way to add members was via the ★ (Favourites) button, which only wrote to
the Favourites collection, not user-created ones.

### Earlier fixes from 2026-08-14

- `fix: stale-build banner` (2128923) — real rebuild endpoint, dev-mode
  suppression, dismiss-by-hash, CSS for banner and progress modal.
- `fix: remote stop kills the app` (e9d4864) — set `_stop_proxy` flag on
  proxy thread before releasing reference; exclude own PID from lsof kill.
- `test: isolate suite from real state` (1127edb) — session-scoped fixture
  redirects all backend Path constants to tmp dir, stubs all three keychain
  functions. Guard test in `tests/test_isolation.py`.
- `fix: rebuild button honest, token verify-after-write, remote stop
  LaunchAgent` (006e8e8) — rebuild streams real output; write_token
  verifies readback; remote_stop persists intent before killing and
  unloads LaunchAgent; _remote_running no longer treats loaded LaunchAgent
  as a running listener.

---

## 2026-08-14

### Test isolation — stop suite from writing to real state (no production changes)

**Root cause:** `auth.write_token()` calls `_keychain_write()` first and only
falls back to `TOKEN_FILE` if the keychain is unavailable. Tests were patching
`auth.TOKEN_FILE` — which only redirected the branch that never ran. The
keychain write always succeeded, so every `write_token("c" * 64)` in
`test_api.py` was landing in the real `com.vidanov.quarterdeck / remote-token`
keychain item. One test run was enough to replace the live token with
`cccc…cccc`, which rotated it out of sync with phone sessions.

The same missing boundary left `audit-test-key` and `audit-body-probe` in
`~/.osa-kiro/settings.json`, a test-UUID stack file in `~/.osa-kiro/stacks/`,
and live exchange codes in `~/.osa-kiro/codes/`.

**Fix (tests only):**
- `tests/conftest.py`: session-scoped `isolate_state` autouse fixture redirects
  every Path constant in `backend.{config,auth,tmux_manager,audit,devices,api}`
  to a `tmp_path_factory` temp directory, and replaces `auth._keychain_read` /
  `auth._keychain_write` with in-memory dict stubs. No production module touched.
- `tests/test_isolation.py`: guard test that fails immediately if any backend
  Path still resolves under `~/.osa-kiro` while tests run, or if the keychain
  stubs are not in place. Acts as a tripwire for new constants.
- `tests/test_api.py`: four `TestQRLogin` tests now assert `auth.read_token()`
  returns the written value (via the stub), and `auth.TOKEN_FILE` does not exist
  (keychain path succeeded). Removed the now-misleading `TOKEN_FILE` patches.
- Live state cleaned: token rotated to a random hex value, `audit-test-key` and
  `audit-body-probe` removed from `settings.json`, test stack file deleted.

**Proof:** SHA-256 of `~/.osa-kiro/settings.json` and the keychain item are
identical before and after `pytest tests/ -q` (361 passed, 1 skipped).

---

## 2026-07-28 → 2026-08-14

### Features shipped

**Collections (section 6)**
One concept replacing snapshots, favourites, and project groups. A collection
is an ordered set of session ids with a name and a source (`snapshot`, `cwd`,
`manual`). Members carry `{session_id?, cwd, agent?, model?, prompt?}` — a live
session id when running, a recipe to spawn when not. `POST
/api/collections/{id}/start` spawns members that aren't running. Snapshots and
favourites migrated automatically on first start. Sessions can belong to
multiple collections.

**Branch at turn (section 4)**
`POST /api/sessions/{id}/branch-at` creates a truncated copy of a session's
JSONL up to `after_seq`, setting parent/branch metadata. kiro-cli loads the
truncated file without error via `--resume-id`. Lineage shown in the detail
panel header (parent name, cut point). Transcript turns are individually
addressable and carry a branch affordance.

**Focus, export, session summaries, deny patterns, stall detection, trust TTL**
- **Focus view** — one session full width, thin attention strip alongside.
- **Session export** — `GET /api/sessions/{id}/export` renders a Markdown
  transcript; written to `~/Downloads` and opened by macOS (WKWebView cannot
  download directly).
- **Waiting-session summaries** — when a session goes idle, a background
  concierge session reads its tail and writes a one-line annotation. Cached by
  JSONL line count; only regenerated on new content.
- **Deny patterns** — configurable blocklist for `preToolUse execute_bash`.
  Default entries cover `rm -rf /`, force-push, `DROP TABLE`. Settings UI for
  view / add / disable per pattern.
- **Stall detection** — if a session hasn't written to its JSONL in N minutes
  while showing as active, the card annotates it. Threshold in Settings.
- **Trust TTL** — per-session "trust for N minutes" shortcut. Countdown shown
  on card and in detail panel. Auto-expires back to gated.

**Side chat (section 10g)**
`/side` command opens a lightweight kiro-cli session against a frozen snapshot
of the parent's tail. Messages never enter the parent's log. Tools available via
`fs_read` so it can answer questions about files. Tab in detail panel.

**Self-update (section 2)**
`GET /api/update/check` compares running commit against latest remote. `POST
/api/update/apply` runs `git pull`, `pip install -r requirements.txt`, and
the frontend build, streaming progress. Restart via `os.execv`. Settings UI
with current commit, check button, and "Update now" action.

**Per-device tokens (section 3)**
Named device tokens (`phone`, `laptop`), each revocable, each recorded on use.
Lost-phone revocation without rotating the Mac token. Settings UI in
Remote access tab.

**Concierge (⌘K)**
Natural-language command bar. Type a question or request; it queries the API,
synthesizes a structured JSON response, and the UI renders results, reports, or
action buttons. Sessions with `name + messages` render as horizontal bar charts.
Can dispatch new sessions, resume archived ones, search, and generate weekly
reports.

**Wall view**
Read-only ambient display — full-screen status cards, no controls. For a second
monitor. All sessions on one surface, color-coded by status.

**Per-session slash command queue**
Text or slash commands queued per session, drained one per turn after the
current turn ends. No opt-in: any managed idle session drains its queue on stop.
Slash commands run before the task stack so `/compact` finishes before the next
task fires. Queue input and cancel list in detail panel. `⏎ N queued` badge on
the card. `~/.osa-kiro/slash-queues/`.

**Starting folder setting**
Three modes for the default cwd of new sessions:
- **Auto** — frontmost Finder window (previous behaviour)
- **Last** — cwd of the most recently modified session with a real directory
- **Fixed** — user-specified path with folder picker

Stored in backend settings. Respected by `/api/cwd-suggestion` and
`/api/dispatch`. Settings → General → Starting folder.

**Verification infrastructure (Phase 2, tasks 2–6)**
- `build-app.sh` writes a stamp (`git sha`, source hashes, build time) to
  `~/.osa-kiro/build-stamp.json` and `backend/build-stamp.json`.
- `GET /api/health/build` recomputes source hashes from disk and compares
  against the stamp. Returns `stale`, `stale_reason`, `changed_files`,
  `uptime_s`.
- Amber **STALE BUILD** banner in the app header fires within 30 s of a source
  edit. Hard stop — do not present results from a stale UI.
- `scripts/verify-claim.sh` — stop hook that reads the JSONL tail, detects
  claim keywords without an observation tool call, and POSTs an unverified-claim
  record + fires a macOS notification.
- Corrections panel gains a `kind` field (`correction` | `unverified_claim`).
  Unverified claims render with an amber ⚠ auto-detected badge and a "False
  positive" button.
- `profile_verified` field on sessions: hollow ○ dot when the active profile
  changed after session spawn, solid ◉ when the session started under the
  currently active profile.

**Model/effort selectors show live values**
Model and effort dropdowns in the detail panel now initialise to the session's
current active values (read from `session_state.rts_model_state` in the JSONL),
not placeholders.

**Helpers menu persistence**
The esc/ctrl-c/ctrl-x/del/model/effort chips strip state survives WKWebView
restarts. Backed by `POST /api/settings` (`detail-chips-open`), restored on
mount. The `localStorage` copy handles the initial render frame; the backend is
the authoritative store.

---

### Bugs fixed (2026-07-28 → 2026-08-14)

**Remote access in packaged app**
- Tailscale not detected: PATH in a PyInstaller bundle excluded `/usr/local/bin`.
  Fixed by explicit path probe.
- Remote serving failed: `uvicorn` CLI unavailable inside the bundle. Switched
  to `uvicorn.run()` in a thread.
- Remote serving persistence: LaunchAgent restart path assumed dev layout. Now
  resolves correctly in both dev and packaged environments.

**Profile detection**
Profiles were matched by token fingerprint, not ARN — two profiles sharing a
token prefix collided. Matching is now by full ARN. Model list refresh happens
synchronously (~1.4s) on switch to avoid the race where the frontend receives a
stale list for the new profile.

**Context percentage**
`context_pct` regex matched the wrong Unicode character (`◔` U+25D4) instead
of the actual kiro-cli character `◉` (U+25C9). Now matches `◑◐◕` family.

**Draft and history persistence**
- Large input (> 1 KB) used `send-keys` and got silently truncated. Now uses
  `load-buffer` + `paste-buffer` with bracketed paste.
- History was stored in WKWebView `localStorage` only — lost on window close.
  Now backed by backend file `~/.osa-kiro/client-prefs.json`.
- Draft content survived arrow-key recall but not app restart. Backend restore
  now runs before any null write, preventing the null from overwriting the
  restored value.

**Session export path**
FastAPI cannot route paths with dots. `/export.md` → `/export` with
`Content-Disposition: attachment; filename=...` header.

**Stale build banner after commit-during-build**
`build-app.sh` wrote the stamp before PyInstaller ran, then a commit bumped the
SHA while packaging was in progress. The stamp now writes a second time at the
very end of `--install` (after `ditto`), capturing the actual HEAD at
completion time. Banner no longer appears immediately after a clean install.

**Startup**
- Summary threads fired for all 35 existing sessions at boot, causing a ~35-way
  concierge spawn. Pre-populated `last_seen` with existing turn files so only
  new stop events trigger summary generation.
- Stalled spawn showed no useful message. Now names the process holding the port
  and offers to kill it.
- `kiro-cli login` had no shell to run in. Settings now provides a login shell
  pane (tmux session) for auth flows.

**WKWebView cache**
Build/install now sends `Cache-Control: no-store` for frontend assets and
clears the WKWebView JS cache on `--install`. Stale JS no longer survives a
rebuild.

---

### Doc updates

- README: Tailscale listed as a requirement in Quick start for phone/remote use.
- README: Phone access section GIF recorded and added (2026-08-13).
- README: Contributing section — demo GIF entry removed (done).
- ROADMAP: Phase 2 section added with task readiness table, action plan,
  cross-links, and open questions. Tasks 2–6 marked shipped.
- ROADMAP: Starting folder setting, helpers persistence, and ACP probe results
  updated.

---

## Bugs fixed

### Snapshots and favourites were stored inside the app bundle (2026-07-28)

The same fault as the settings one below, unfixed for these two long after
`settings.json` was moved. `SNAPSHOTS_FILE` and `FAVOURITES_FILE` were built from
`Path(__file__).parent.parent` — the repo root in a checkout, and
`Quarterdeck.app/Contents/Frameworks` once packaged. So they were user data kept
inside the application: replacing the bundle deleted them, and a signed or
read-only bundle would refuse the write outright.

Found from the other side. After an install, the only file differing between the
installed bundle and a fresh build was a leftover `Contents/Frameworks/
snapshots.json` from an older layout — a fossil of exactly this bug, and proof
that a reinstall both destroys the current file and resurrects nothing.

Both now live in `~/.osa-kiro/`, and `migrate_settings()` carries all three
files across on first start, reporting which moved rather than a bare boolean. It
copies rather than moves, so a wrong call leaves the original in place. Verified
on real data: two favourites and a snapshot carried over, second run a no-op.
Tests pin the location for all three, assert `api` does not rebuild the path from
`__file__`, and cover the migration of the two files that had real data in them.

### Settings did not survive an app restart (2026-07-27)

Two faults wearing one symptom. `SETTINGS_FILE` pointed inside the app bundle,
so reinstalling overwrote it. It now lives at `~/.osa-kiro/settings.json` with
migration on first start. Separately, `private_mode=False` was set in source but
not in the installed app — WKWebView discarded `localStorage` on quit.

### App "did not start" after a rebuild

macOS relaunched a second copy, `claim_port` found 19418 taken, and it exited
silently. A clash now brings the running instance to the front and exits 0.
Only a non-Quarterdeck process on the port is treated as an error, shown via
`NSAlert`.

### Finished session stayed "thinking" forever

`pane_status` matched "Kiro is working" in the tip text above the composer.
Status is now read from the last dozen lines only, matched at start of line,
with the idle prompt winning when both appear.

### Queue items were not editable or reorderable

Drag started text selection in WebKit. Only the ⠿ handle is draggable now.
Added ↑ ↓ and ✎ buttons for phone use. Both gestures round-trip to the server
and survive a reload.

### Answering an approval looked like it had not worked

Two Allow buttons, two faults. The banner's Allow: the next poll put the row
back because the hook hadn't consumed the answer yet. Deck now retires the
request file immediately. The detail panel's Allow once: no optimism, 1200ms
pane poll. It now hides on click and re-captures after kiro-cli redraws.

---

## Release blockers cleared

### Correctness

- **`POST /api/projects/delete` raised on every call.** `list_sessions()`
  returned `{"sessions": [...]}`, iterating the dict yielded the string
  `"sessions"`. Fixed with contract test. Also added `delete-preview` endpoint
  that reports the true set including subdirectories, and refuses the `$HOME`
  project.

- **`POST /api/sessions/{id}/delete` deleted running sessions.** Backend guard
  and frontend `deleteOneSession` helper added. Batch delete leaves refused ids
  selected.

- **"Open in Finder" failed for `~/Documents/PROJECTS`.** `shorten_path`
  produced `…` prefixes that `open_folder` couldn't reverse. Paths now cross
  the API as `cwd` (real) plus `cwd_display` (abbreviated) at all 14 emission
  sites.

- **State writes neither atomic nor serialised.** Settings, favourites, and
  snapshots now use temp-file + `Path.replace()` with serialised
  read-modify-write.

### Packaging

- **`LICENSE` added.** MIT.
- **`README.md` rewritten.** Hooks, structural approvals, audit trail, remote
  access, LaunchAgent, QR exchange, tailnet boundary, and rate limits described
  as shipped.
- **Runtime state untracked.** `settings.json`, `snapshots.json`,
  `favourites.json` removed from git and gitignored.
- **`scan-helper.sh` deleted.** Dead since de-Warping.
- **Renamed to Quarterdeck.** Window title, login page, README, package
  metadata, spec file, bundle name, FastAPI title and icon. Bundle id:
  `com.vidanov.quarterdeck`. Internal identifiers (`~/.osa-kiro/`, `DECK_*`,
  `com.osa-kiro.remote`, `deck-*` markers) deliberately unchanged.

---

## Settings and remote access

### Settings page

- `SettingsPanel` in `App.jsx` with real controls.
- **Remote access** — start/stop, token display, rotate, QR, LaunchAgent.
- **Dispatch defaults** — default agent, model, effort for new sessions.
- **Hooks** — install/remove across agent configs with live coverage count.
- **Shell** — login shell in its own tmux session for `kiro-cli login` etc.
- **Appearance** — pane theme lifted to settings, view/filters persist to
  `localStorage`.

### Remote access

- Launch remote serving from the app via `/api/remote/start` and `/stop`.
- Token shown with copy button and QR code (single-use exchange code, 2-min
  expiry, not the token itself).
- Rotate token from UI.
- LaunchAgent install/uninstall for surviving reboots.

---

## Security

- **QR login no longer puts the token in a query string.** Uses a single-use
  `?c=<code>` with 2-min expiry. `?t=` rejected entirely.
- **Non-Tailscale source addresses refused.** Auth rejects non-loopback peers
  outside `100.64.0.0/10` (IPv4) and `fd7a:115c:a1e0::/48` (IPv6). Forwarding
  headers ignored.
- **Audit log built.** `backend/audit.py`, `~/.osa-kiro/audit/<date>.jsonl`,
  90-day retention. Records requests (in middleware, including refused ones),
  approval decisions, and tool outcomes. Redacts sensitive keys at write time.
- **Rate limits on `/dispatch` and `/input`.** 10 dispatches and 60 inputs per
  minute per remote device. Loopback unlimited. HTTP 429 with `Retry-After`.
- **Security warning in README.** States protections and limitations plainly.

---

## Kiro CLI hooks

- **`agentSpawn` correlation.** `DECK_NONCE` injected via tmux env, hook writes
  `KIRO_SESSION_ID` to `~/.osa-kiro/spawns/$DECK_NONCE`. Acts as a check on the
  process-lineage guess. `correlated_via` records which route was used.
- **`preToolUse` approval gating.** Per-session opt-in. Hook is a no-op unless
  `~/.osa-kiro/gates/<session id>` exists. Supports nonce-keyed pre-correlation
  gates. Timeout, default-deny, UI toggle with "no hook" warning.
- **`stop` signal.** Real end-of-turn, replacing 10s jsonl freshness heuristic.
  Not nonce-guarded so foreign sessions with the hook also benefit.
- **`postToolUse` audit.** Fourth hook, feeds the audit trail.
- **Auto-advance trigger.** `stop` fires the task stack's next item. One stop =
  one send, refuses to send into thinking/awaiting-approval.
- **Hook installer.** Merges marker-scoped entries into agent configs,
  preserves existing hooks, keeps backup. Reports stale vs missing vs current.

---

## Task stack (section 6)

- Per-session JSON storage under `~/.osa-kiro/stacks/`.
- Endpoints: list, add, reorder, edit, delete, send-next, auto-advance flag.
- Composer UI: "+ Queue" button, ↑ ↓ ✎ buttons, ⠿ drag handle.
- Auto-advance on turn end (off by default), driven by `stop` hook.
- Refuses to auto-send into a prompt (thinking or awaiting-approval blocked).

---

## Views and layout (section 7)

- **Attention-first grid.** "Needs you" as cards (action-first labels), "Working"
  as collapsed lines. Ordering by how stuck the session is.
- **Card reply.** Right control on the card when something is waiting (held tool
  call, permission menu, text input). No need to open detail panel.
- **Card excerpts.** Last assistant message shown in card (3-line clamp), full on
  hover. Bounded JSONL tail read, cached by mtime+size.
- **Transcript endpoint.** `GET /api/sessions/{id}/messages?after=<seq>` —
  line-addressed, paginated, with stable `seq` per entry.
- **QuickCreate and launcher merged.** Opening `+` replaces the quick line with
  detailed options.
- **Six view tabs collapsed to four.** Active, Collections, Stats, Settings.
- **Control filter deduplicated.** Managed badge removed from header.
- **Status-filter clear link removed.** Badge click toggles filter.
- **Pane theme moved to settings.** Appearance preference, not per-session.
- **View and filters persisted.** `localStorage` per device.
- **Phone treated as a breakpoint.** Media-query layout for Grid and detail.

---

## Messages API

`GET /api/sessions/{id}/messages?after=<seq>` — bounded, line-addressed
transcript. Each entry carries stable JSONL `seq`, spoken text, role, message
id, and lightweight tool metadata. Oversized tool-result lines become
addressable placeholders.

---

## Doc hygiene

Handover reconciled: no longer claims fixed test count, missing mobile layout,
missing pane resize, missing audit/hooks, or missing LaunchAgent. Rules set for
going forward (no test counts in prose, update handover with behavior changes,
checked items describe current behavior).
