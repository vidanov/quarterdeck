# Quarterdeck — Roadmap

Open work only. Completed items live in [CHANGELOG.md](CHANGELOG.md).
Ordering within a section is deliberate — top item first.

State of record: [HANDOVER-pty-api.md](HANDOVER-pty-api.md).
Design rationale: [ARCHITECTURE-pty-api.md](ARCHITECTURE-pty-api.md).

---

## 1. Performance and stability

Measured 2026-12-04 from `~/.osa-kiro/logs/runtime.log` (18 Nov to 4 Dec, 16
days, 89 app starts). 9,706 requests took 2 s or more to send headers, about
600 a day. 158 stall dumps fired (a request waiting over 15 s), about 10 a day.
Trivial routes stall together with heavy ones (`/api/badge`: p50 3.5 s among
its slow requests), so the whole process freezes at once. 143 of 158 dumps
caught a thread blocked in file I/O.

| Slow route | Count | p50 | Max |
|---|---|---|---|
| `/api/sessions/{id}/pane` | 2,491 | 3.7 s | 117 s |
| `/api/sessions/{id}` | 1,025 | 4.2 s | 389 s |
| `/api/badge` | 977 | 3.5 s | 401 s |
| `/api/sessions` | 758 | 3.4 s | 105 s |
| `/api/projects` | 30 | 41 s | 197 s |
| `/api/stats` | 24 | 26 s | 69 s |

Measured and fine, so not on this list: Markdown rendering of a whole
transcript (0.3 to 6 ms for 25 to 124 messages, React tree included), the
session scan primitives (about 100 ms per scan with 4 live sessions), and
`read_transcript` on live sessions (0.2 to 8 ms).

Re-measure after each batch: count `HTTP <status> <route> headers=<s>s` lines
and `backend stalled` lines per day in the same log. For steady load in dev,
`scripts/perf/`: `dev-measure.sh` runs start.sh with every tmux call and
request timestamped, `probe.py` holds the page in a real WKWebView (visible or
minimised), `count.py` gives requests and tmux forks a second, and
`gilbench.py` the GIL waits a scan causes.

### 1a. Stop the stalls: shipped 2026-12-05

All eight items are on main (b919e81, 5e20b0d, 2961bf7, 072fd6a); root causes
are in [CHANGELOG.md](CHANGELOG.md) under 2026-12-04. In the first 5 minutes of
log after the new app started: 0 stalls, 0 server errors, 1 request over 2 s.

- [x] **Check the forecast on 2026-12-07.** Written before the fix: slow
      requests drop from about 600 a day to under 20, stall dumps from about
      10 a day to near 0. Baseline: 647 slow requests and 46 stall dumps on
      2026-12-03, 766 and 25 on 2026-11-30. Counted in `runtime.log`
      (requests whose headers took 2 s or more, and "backend stalled" lines):
      2026-12-05 from the 06:47 restart, 14 slow and 0 stalls; 2026-12-06,
      18 and 2; 2026-12-07 to 08:58, 7 and 1. Slow requests met the
      forecast. Of the 18 on 2026-12-06, 8 were `/app/` probes from
      profiling, and 3 plus both stalls were the cold credits and Stats reads
      fixed in 83027db and ccbb415. The 2026-12-07 ones came between 08:51
      and 08:55, after a reboot, at a load average of 83 (a Teams call,
      endpoint security scans, Spotlight). Its stall was the weekly review
      waiting 23 s on `git log` (next item).
- [x] **Git inside two requests.** `/api/usage/review` ran every `git
      rev-parse`, `git config` and `git log --all --shortstat` of the weekly
      review in the request once its 10-minute cache ran out: 22 calls, 6.3
      s at load 83, 23 s with the stall on 2026-12-07. `/api/health/build`
      took 12.5 s on its git checks at the same moment. Both now answer from
      the last result and refresh it in the background (CHANGELOG
      2026-12-07). The first review after a launch still waits for git: 10.8
      s at load 90.
- [x] **First launch of the next rebuild.** The freeze of 2026-12-05 (the
      screenshots watcher blocked in `open()` inside `FSEventStreamCreate`
      while holding the GIL) is fixed: the first launches of 69271c7 and
      6ca3fb1 on 2026-12-06 answered after 7 s, with no stall dump.
- [ ] **Slow first minutes with the Stats page open.** Measured 2026-12-06
      on 6ca3fb1: the page opened on Stats, `/api/stats` took 24.8 s and
      `/api/usage/review` 49.9 s, and page requests took 2 to 5 s meanwhile.
      Both parsed thousands of session files with `json.loads` on pool
      threads, which holds the GIL. Fixed the same day, both in CHANGELOG
      2026-12-06: the credits scan read about 6000 files again on every call,
      and the archive index lived in memory only, so every launch parsed
      every session file (16 to 42 s in `gilbench.py archive` on a loaded
      Mac) and a cold `/api/stats` waited for it. The index is now saved to
      `~/.osa-kiro/archive-index.json`; a launch with the file loads it and
      stats the files in 0.1 s, and a cold `/api/stats` took 1.5 s in dev
      (31.4 s without the file). Left: the check after the next rebuild (its
      first launch builds the file once, so check the second): launch with
      Stats open and count requests over 1 s in the first 3 minutes of
      `runtime.log`.

### 1b. Cut steady load

Shipped 2026-12-05 (CHANGELOG 2026-12-05): polls pause while the window is
hidden, one pane capture per session per tick, gzip and immutable caching for
hashed assets, Settings, Collections, Stats credits and the xterm shell loaded
on demand (merge f7bc694); the badge heartbeat, build-health and workspace
polls paused while hidden; then the session list, approvals and Dock badge
pushed over one event stream (`/api/events`), and the search refresh, projects
scan and delivery index moved to a nice 10 worker process. Measured in dev:
4.62 to 0.40 requests a second minimised after the first batch, 0.20 to 0 after
the stream (tmux forks 0.40 to 0.13 a second, no working session); visible
grid 0.55 to 0.10 requests a second (profiles and build health left, tmux forks
unchanged at 0.37 a second); 6.2 to 3.6 tmux forks a second per working
session; first load 1.05 MB to 173 KB; worst GIL wait during a full search
index rebuild 459 ms to 5 ms.

- [ ] **Push the open session over the stream.** The detail panel still polls
      the open session's pane, transcript, live text, detail and CLI status:
      1.80 requests a second with one session open, against 0.55 on the grid.
      Add per-session topics to `/api/events`. Same work as 19b.
- [ ] **Stats, usage and the archive warm-up in the worker.** They still run
      on server threads (`_warm_archive_index`, `get_stats`, `get_usage`).
      Measure their GIL waits with `scripts/perf/gilbench.py` first, then move
      the ones that wait over 50 ms as jobs in `backend/scan_worker.py`.
- [ ] **Measure a long hide in WKWebView.** A window that is never shown stops
      the page's timers soon after load (0 requests in 60 s, measured
      2026-12-05), and a long minimise may do the same. The Dock badge is
      computed by the page from the pushed list, so it would freeze with it.
      Minimise the app for 10 minutes, then change a session's state and
      check the badge; if it froze, compute the badge count in the backend.
- [ ] **One tmux client instead of a fork per capture.** A persistent
      `tmux -C` control-mode client per server.

### 1c. Later

- [ ] **Per-route latency.** Log p50 and p95 per route every hour. Today only
      requests over 2 s are logged, so gains below 2 s are invisible.
- [ ] **Split `DetailPanel.jsx`** (3,702 lines, 76 `useState`, 44
      `useEffect`) into header, transcript, pane and composer components. For
      maintainability; its render cost measured fine.
- [ ] **In-app rebuild on a real install.** Fixed in code (CHANGELOG
      2026-12-06): Rebuild refuses unless the main checkout is a clean main,
      the script logs to `~/.osa-kiro/logs/rebuild-<time>.log` instead of the
      app's pipe, and the new app opens at the end. Tested only against a
      temporary repository and fake app bundles. The installed app gets the
      fix with the next install from a terminal. After that, the next time
      the banner shows a Rebuild button (it shows only when main has moved
      past the build and the checkout is a clean main): click it, check that
      the app quits, comes back on the new commit, and that the log ends
      with "Opening".
- [ ] **Delivery history retention.** `~/.osa-kiro/delivery` holds 6.6 GB,
      mostly daily files from August and September of up to 697 MB each.
      Decide retention with the owner before deleting anything, then add a
      sweep like `PASTE_RETENTION_DAYS`.

---

## 2. UI and UX

Reviewed 2026-12-04 from code and three screenshots in `docs/assets/screens`.
No live session was clicked through.

### 2a. First

Shipped 2026-12-05 (merge ab99231; CHANGELOG 2026-12-05): one word per state
(Done, Blocked, Started here, Started elsewhere, Crew), one-line tool-call
summaries, failures reported in toasts with inline retry for empty views,
phone parity with pinch zoom back, and a six-step type scale with a 12 px
floor (13 px on the phone). The three leftovers (Settings reads that hid a
failure, the clipped phone prompt and model name, dashes in Settings text)
were fixed the same day.

### 2b. Next

**Credits: a weekly review, not a running meter: shipped 2026-12-05.** Source:
"The meter in the head" (https://labs.p.awsnavigator.com/u/mdycyv/token-budgets/).
The sidebar meter is off by default (Settings, Appearance brings it back),
Stats opens on a weekly review with credits next to sessions, commits and
experiments, projects are ordered by what came out, a week above 3 times the
median gets a note, New session takes an optional experiment brief, and the
context chip appears from 70 %. Details in [CHANGELOG.md](CHANGELOG.md) under
2026-12-05. Two things changed from the plan: outcomes are sessions, your
commits and experiment results ("Done" is the idle state of every session, so
it counts nothing, and tool counts cover only the 100 newest V1 transcripts),
and the weeks are a table, not bars.

- [ ] **Measure on 2027-01-02.** Forecast, written before the change:
      experiment briefs go from 0 to at least 2 a week; the share of weekly
      credits spent in sessions with a written result goes up; weekly credits
      rise by less than 30 % against the weeks before the change (166.81 in
      the week of 16 November, 73.99 in the week of 23 November, 316.66 from
      30 November to 5 December; no credits are recorded before 17 November).
- [ ] **Flag an experiment that passes its budget while it runs.** Today the
      credits show only at Finish and in Stats. A live flag needs per-session
      credits on the session poll without refreshing the usage cache there.

- [ ] **One list per view.** The Sessions view shows the same sessions twice:
      in the sidebar and in the grid. Decide which one owns the list there.
- [ ] **Settings: search and placement.** 28 sections in one panel. Add a
      filter box; move secrets, chips, scripts and deny patterns next to the
      folder they apply to (19c).
- [ ] **Accessibility pass.** 280 `title=` against 49 `aria-label`; 51 buttons
      labelled only by an emoji; 45 clickable `div` or `span` elements against
      6 `tabIndex`; 28 `outline: none` against 18 `:focus-visible` rules.
- [ ] **Reduced motion.** 21 animations, and `App.css` has no
      `prefers-reduced-motion` rule.
- [ ] **Move "Delete session" away from the composer.** Put it in the overflow
      menu, with undo.
- [ ] **Copy button per code block** in the transcript. Copy works per message
      today.

### 2c. Later

- [ ] **Design tokens.** 108 distinct hex colors against 36 custom properties,
      21 z-index values, one 8,115-line `App.css`. Move colors, sizes and
      layers to tokens, then split the stylesheet by component.

---

## 3. Security

- [ ] **Reconsider the loopback bypass.** Gate non-GUI endpoints behind the token
      even on loopback, with pywebview holding a token of its own. Required
      before `tailscale serve` can be safe. (Partially done 2026-08-15 — loopback
      now requires X-Local-Token; verify all edge cases are covered.)

---

## 7. Views and layout

### 7a. New views

- [ ] **Board by collection** — columns per collection.

### 7b. Structural work

- [ ] **Shared attention path.** Approval interrupts must be identical across
      views, not reimplemented per view.

### 7d. Agent-generated summaries

- [ ] Bound the input (tail + pane, not whole conversation).
- [ ] Show the cost and provide an off switch.
- [ ] Distinguish description from recommendation.

---

## 8. Carried over from handover

- [ ] Handoff for **iTerm2 and Ghostty** untested.
- [ ] `foreign` session status for agents without Deck's hooks — still on 10s
      freshness heuristic.
- [ ] `/api/upload` never implemented. Screenshot pickup may remove the need.
- [ ] Unused frontend leftovers: `handleRestore`, `showRecent`, `lastFocusTime`.
- [ ] **Screenshot pickup:** watched folder offering new files as paths to
      insert into the composer.

---

## 9. Beyond kiro-cli — multi-agent adapters

Stay Kiro-first. The adapter interface keeps depth portable later.

What an adapter abstracts:

- [ ] Session discovery (directory and history format).
- [ ] Spawn and resume (argv, id-correlation strategy).
- [ ] Status detection (per-tool TUI signatures).
- [ ] Prompt answering (key sequences for allow/deny).
- [ ] Capabilities (what a given adapter cannot do).

Sequencing: after sections 7b's data-layer extraction. Claude Code is the obvious second adapter.

---

## 10. Ideas from KiroCrew

### 10a. Time-limited safety override

- [ ] Per-session trust TTL with expiry re-enabling gating.
- [ ] Settings default for trust duration.
- [ ] Visual countdown on card/detail.
- [ ] Audit: trust-grant, trust-expire, trust-renew.

### 10b. Deny patterns

- [x] Default deny-pattern set covering `rm -rf /`, force-push, destructive SQL,
      fork bomb. (`deny.py` DEFAULT_PATTERNS) — shipped.
- [x] AWS Safety Pack — blocks dangerous AWS CLI operations (account/org deletion,
      public S3 exposure, IAM escalation, CloudTrail disabling). (`deny.py` PACKS)
      — shipped.
- [x] Crew Safety Pack — protects against the most dangerous kirocrew autonomous
      operations. (`deny.py` PACKS) — shipped.
- [x] Settings UI — view, add, enable/disable, delete patterns; install/remove
      named packs in one click. (`SettingsPanel.jsx` via `denyApi`) — shipped.

### 10c. Session resource protection

- [ ] Stall detection (no jsonl write for N minutes while "working").
- [ ] Auto-advance loop guard (N items without human interaction → pause).
- [ ] Turn limit per auto-advanced session.
- [ ] Resource monitoring (RSS, CPU in stats view).

### 10d. Scheduled dispatch (cron)

- [ ] Cron store (`~/.osa-kiro/cron.json`).
- [ ] Background evaluation and dispatch on schedule.
- [ ] Guard rails: timeout, no concurrent same-job.
- [ ] Settings UI.
- [ ] Phone notification on failure.

### 10e. Persistent memory across sessions

- [ ] Session summaries on archive (concierge-generated, one paragraph).
- [ ] Project context injection (last N summaries from same cwd).
- [ ] Learned preferences file, injected as context.
- [ ] Searchable history via FTS5.

### 10f. Sub-agent visibility

- [ ] Timeout awareness for stuck sub-agents.

### 10g. Side chat

- [x] `/side` command opens a lightweight kiro-cli session against a frozen
      snapshot of the parent session's tail. (`SideChat.jsx` component) — shipped.
- [x] Side-chat messages never enter the parent's log; tools available via
      `fs_read` for file questions. (backend side-chat routes) — shipped.
- [x] Side-chat tab in detail panel. (`SideChat.jsx` component) — shipped.

### 10h. Team sharing — skills, agents, sessions

**Skills:**

- [ ] **Skill browser in Quarterdeck.** List installed skills with description,
      trigger, last-modified.
- [ ] **Shared skill repo convention.** Git repo per team, drift detection.
- [ ] **Install/update from shared.** Pull a skill from the team repo into local.
- [ ] **Publish local → shared.** Branch + PR flow.

**Agents:**

- [ ] **Agent config browser.** Show installed agents, hooks, model/effort defaults.
- [ ] **Exportable agent bundles.** Agent config + associated skills as a portable directory.
- [ ] **Team agent repo.** Same shape as skills.

**Sessions:**

- [ ] **Session export as markdown.** Readable transcript with metadata header.
      Shareable, not resumable.
- [ ] **Explore repo-local session storage.** Feasibility study: `--session-dir` flag.

---

## 12. kiro-cli V3 / ACP message format support

### 12g. Hooks

- [ ] V3's `pending_interaction` / `interaction_resolved` entries are the ACP
      equivalent of the `preToolUse` hook. Evaluate whether the existing
      file-based approval gate can be replaced or supplemented by reading these
      entries directly.

---

## 13. Folder scripts — mechanical procedures without an LLM

Shell commands bound to a folder, run in a tmux pane without involving kiro-cli.

- [ ] **Script store.** `GET/POST/DELETE /api/scripts?cwd=...`. Backed by `~/.osa-kiro/scripts/`.
- [ ] **Run endpoint.** `POST /api/scripts/{id}/run`. Streams output via `/api/scripts/{id}/output`.
- [ ] **Kill endpoint.** `DELETE /api/scripts/{id}/run`.
- [ ] **Script editor in Settings.** Add/edit/delete scripts per folder.
- [ ] **Script buttons in toolbar.** Chips for the selected session's cwd scripts.
- [ ] **Script output panel.** Reuse pane-view component. Exit status badge.
- [ ] **Import from Makefile / package.json.** Auto-detect and offer to import.
- [ ] **Phone support.** Always confirm before run on mobile.

---

## 14. Per-project secrets injection

Named secrets bound to a folder, injected as env vars into sessions. Agent-written
code can use them; values never appear in context or transcript.

Partially shipped: backend CRUD (`backend/secrets.py`), API endpoints, inject-at-spawn,
auto-deny patterns.

- [ ] **Settings UI** — per-project secrets panel: list (masked), add, delete.
      Accessible from detail panel and Settings.
- [ ] **Audit** — log which secret names (not values) were injected per session.
- [ ] **Rotation hint** — flag secrets older than 90 days in the UI.

---

## 15. kiro-cli 2.19.2 — improvements to adopt

### 15a. stream-json event source for session status

`--output-format stream-json` emits real events: tool-start, tool-end,
awaiting-approval, turn-complete. Candidate replacement for JSONL tail heuristics.

- [ ] **Prototype:** spawn one session with `--output-format stream-json`, map
      event types to Quarterdeck status values.
- [ ] **Adapter hook:** optional `stdout_events` path in `tmux_manager.py`.
- [ ] **Status accuracy check:** compare latency and correctness before/after.
- [ ] **Section 9 connection:** document as first step toward the adapter interface.

### 15b. Trust-all inheritance for subagents

- [ ] **Document in gating UI:** note that subagents inherit trust state.
- [ ] **Test:** gated parent spawns subagent; confirm Quarterdeck queue receives
      tool calls from both.

### 15c. Hook matcher warnings

- [ ] **Surface in Quarterdeck:** when pane output contains a hook matcher warning,
      show an amber banner in the detail panel.

### 15d. Interrupted tool call explanations

- [ ] **Verify DetailPanel renders it.** If blank: add "interrupted" fallback label
      in the tool cluster when result content is empty.

---

## 16. Patterns from turbo-spec

### 16a. Named quality gates with retry/reroute logic

- [ ] **Gate types per session rule file.** Each rule entry carries an `action`
      field: `auto_allow`, `auto_deny`, `human_required`, `timed_out`.
- [ ] **Retry/reroute on gate outcome.** Deny → reroute to fallback task.
- [ ] **Gate verdict in audit trail.** Record rule name, not just tool name.

### 16b. Blueprint YAML for multi-stage dispatch

- [ ] **Blueprint format.** YAML: `stages: [{task, cwd, depends_on, gate}]`.
      Stored in `~/.osa-kiro/blueprints/`.
- [ ] **Blueprint picker in launcher.**
- [ ] **Stage handoff.** Auto-dispatch next stage with previous output as context.

### 16c. Waterfall deny chain

- [ ] **Waterfall deny chain.** Replace flat pattern list in `deny.py` with a
      chain of policy handlers (~20 lines). Cordis-style semantics.
- [ ] **Script gates.** Allow a deny pattern entry to specify a shell script
      instead of a regex. Receives tool input on stdin, exits 0 (allow) / non-zero (deny).

### 16d. Local knowledge MCP server

- [ ] **Local knowledge MCP server.** SQLite-backed MCP server built at dispatch
      from `~/.kiro/steering/` and project docs.
- [ ] **Per-session knowledge scope.** Project docs override global steering.
- [ ] **Settings UI.** Configure watched directories per project.

### 16e. ADR discipline

- [ ] **Lightweight spec convention.** For auth/approval/storage changes: a spec
      entry in `docs/specs/` before implementation.
- [ ] **ADR discipline.** One file per architectural decision in `docs/adr/`.

---

## 17. Semantic checkout

### 17a. Content-aware archive search (Phase 1)

- [ ] **Session content index.** `backend/session_index.py` — SQLite FTS5 over
      first 5 user turns. Incremental rebuild on mtime check.
- [ ] **Extend archive search.** `GET /api/archive?q=...&content=true` falls
      through to FTS5 when title+cwd returns zero results.
- [ ] **Concierge intent-aware dispatch.** Zero title matches → auto-retry
      against content index, show top 3 with excerpt.
- [ ] **V1/V2/V3 reader parity.** Index must cover all three session formats.

### 17b. Chapter segmentation and semantic checkout (Phase 2)

Depends on 17a.

- [ ] **Chapter segmenter.** Segment sessions into chapters on user-turn topic
      shift. Index in `~/.osa-kiro/chapter-index.db`.
- [ ] **Chapter index is a read model.** Rebuildable from JSONL by replay.
- [ ] **Hybrid retrieval.** BM25 + vector over chapter titles and first user turn.
- [ ] **Restore action.** `POST /api/sessions/{id}/restore-chapter` — assembled
      context dispatched as a new session.
- [ ] **Provenance envelope in audit trail.**
- [ ] **Chapter browser in detail panel.** Lists chapter titles (verbatim user
      questions), date, turn range. Click to restore.

---

## 18. Library tab (replaces Collections)

Two-pane view: folder tree (left), sessions + templates (right). Replaces the
Collections tab. Design is settled; build not started.

- [ ] **Library tab skeleton** — two-pane layout, folders in localStorage.
- [ ] **Folder persistence backend** — `GET/POST/PATCH/DELETE /api/library/folders`.
- [ ] **Templates** — `GET/POST/DELETE /api/templates`, capture from session,
      spawn via launcher.
- [ ] **Duplicate** — `POST /api/sessions/{id}/duplicate`, surface in card and
      detail panel.
- [ ] **Migration** — convert collections/snapshots on first Library open.

Open questions before build:
- Sessions movable between folders, or only addable to multiple?
- Auto-add to folder when session starts in a pinned cwd?
- Template versioning: update in place or new capture each time?

---

## 19. UX patterns from Omarchy

### 19a. Unified ⌘K surface

- [ ] **Unified ⌘K surface.** One box: find sessions, search archive, dispatch,
      run Concierge queries, open Library folders.
- [ ] **Intent detection.** Query matches session → show it. No match → offer
      dispatch. No mode switching.
- [ ] **Mobile ⌘K.** Single tap-target in header; session cards as result list.

### 19b. Collector/display split convention

- [ ] **Collector/display split convention.** Any live-data widget reads from
      `~/.osa-kiro/state/`. A background collector writes that file.
- [ ] **File-watching for live updates.** Backend watches own state files, pushes
      via SSE/WebSocket. Frontend subscribes once. Started in 1b: one stream
      (`/api/events`, `frontend/src/state/eventStream.js`) carries the list,
      approvals and the Dock label, and the scan worker writes
      `~/.osa-kiro/state/projects.json`.

### 19c. Direct manipulation

- [ ] **Drag-to-assign folders in Library.**
- [ ] **Drag-to-reorder chips** in composer strip and chips editor.
- [ ] **Settings panel audit.** After Library and 19a: move deny patterns, chips,
      and per-project secrets closer to where they're used.

---

## Pending UX

- [ ] **Project automation — Procedures panel.** Per-project named shell commands
      runnable without a chat session. `.quarterdeck/procedures.json`. Confirm
      step for destructive commands. `GET/POST /api/projects/{cwd}/procedures/run`.

- [ ] **Restore + Queue button on mobile.** `.queue-btn` hidden on ≤700 px
      (App.css ~line 3636). Restore with icon-only, 44 px tap target.

- [ ] **Managed filter on mobile.** `.control-filter-btn` hidden on ≤700 px
      (~line 3624). Restore at minimum a compact All | Managed strip.

- [ ] **Obsidian file browser.** New tab: tree + read/edit markdown.
      `GET /api/obsidian/tree`, `GET/PUT /api/obsidian/file`. Two-pane layout,
      Edit toggle swaps in a textarea. Path validated against vault root.
