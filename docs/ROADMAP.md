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
and `backend stalled` lines per day in the same log.

### 1a. Stop the stalls: shipped 2026-12-05

All eight items are on main (b919e81, 5e20b0d, 2961bf7, 072fd6a); root causes
are in [CHANGELOG.md](CHANGELOG.md) under 2026-12-04. In the first 5 minutes of
log after the new app started: 0 stalls, 0 server errors, 1 request over 2 s.

- [ ] **Check the forecast on 2026-12-07.** Written before the fix: slow
      requests drop from about 600 a day to under 20, stall dumps from about
      10 a day to near 0. Count both in `runtime.log` for the two days since
      the 2026-12-05 restart, and reopen this section if either misses.
      Baseline: 659 to 766 slow requests on full days before the fix. From
      the 06:47 restart to 13:34 on 2026-12-05: 4 slow requests (three
      `/api/usage` at 5 to 7.6 s, one `/api/sessions` at 8.8 s).
- [ ] **First launch after a rebuild can still freeze.** On 2026-12-05 the
      1a2a7df build froze on its first launch and the launcher quit with
      "backend did not come up on port 19418"; the second launch came up in
      about 1 s. A thread sample showed the screenshots watcher thread blocked
      in `open()` inside `FSEventStreamCreate` (`watch_all_parents`) while
      every other thread waited for the GIL. The `os.listdir` guard in
      `backend/screenshots.py` covers the watched folder only; FSEvents also
      opens each parent folder, and watchdog's C extension holds the GIL
      during that call. Fix: open every parent with `os.O_EVTONLY` before
      `Observer.schedule`, or start the watcher only after the server answers
      its first request. The launcher should also show an error instead of
      quitting silently.

### 1b. Cut steady load

Four of six items shipped 2026-12-05 (merge f7bc694; CHANGELOG 2026-12-05):
polls pause while the window is hidden, one pane capture per session per tick,
gzip and immutable caching for hashed assets, and Settings, Collections, Stats
credits and the xterm shell loaded on demand. Measured in dev: 4.62 to 0.40
requests a second with the window minimised, 6.2 to 3.6 tmux forks a second
per working session, first load 1.05 MB to 173 KB.

- [ ] **Push instead of poll.** One SSE stream (`/api/events`) for the
      session list, approvals and the open session's pane, replacing the
      per-view timers. Same work as 19b.
- [ ] **Heavy scans in a worker process.** Projects, stats, usage, the archive
      warm-up and the search index run on threads inside the API process and
      compete for its GIL. Move them to one low-priority subprocess that
      writes results under `~/.osa-kiro/state/` (19b's collector/display
      split).
- [ ] **Three polls still run while hidden.** The badge re-send every 5 s, the
      build-health check and the right-pane workspace poll. WebKit may also
      throttle a page hidden for longer than the 60 s measured, which would
      delay the dock badge by the same amount: measure a longer hide.
- [ ] **Dev token port is hard-coded.** `frontend/src/main.jsx` calls
      `127.0.0.1:19419/api/dev/token`, so dev on any other port gets no token.
      Use the page's own origin, which Vite proxies.
- [ ] **One tmux client instead of a fork per capture.** A persistent
      `tmux -C` control-mode client per server.

### 1c. Later

- [ ] **Per-route latency.** Log p50 and p95 per route every hour. Today only
      requests over 2 s are logged, so gains below 2 s are invisible.
- [ ] **Split `DetailPanel.jsx`** (3,702 lines, 76 `useState`, 44
      `useEffect`) into header, transcript, pane and composer components. For
      maintainability; its render cost measured fine.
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
floor (13 px on the phone). Left over:

- [ ] **Settings toggles hide a failed read.** When reading settings fails at
      startup, some toggles show their defaults instead of an error.
- [ ] **Phone: new-session prompt clipped.** The prompt text is cut off, and
      the model name in the message box shows as "cla…".
- [ ] **Em dashes in Settings text.** Replace with plain punctuation.

### 2b. Next

**Credits: a weekly review, not a running meter.** Source: "The meter in the
head" (https://labs.p.awsnavigator.com/u/mdycyv/token-budgets/). A meter that
is visible during work takes attention: people pick the short prompt and skip
the risky run. Spend belongs in a weekly review, next to what came out of it.
Today Quarterdeck shows credits in two places. The sidebar `UsageMeter` is
always on screen: month total, today, last 7 days and 14 daily bars, polled
every 5 minutes. The Stats credits section (`StatsCredits.jsx`) has cards for
today, 7 days, the month and 30 days, then bars by project, machine and model,
each sized against the top spender. The session header also shows context use
(`ContextPct`), amber from 25 % and red from 50 %.

- [ ] **Take the meter off the work surface.** Remove `UsageMeter` from the
      default sidebar and put a plain "Weekly review" link in its place that
      opens Stats. A Settings toggle "Show credits in the sidebar" brings the
      meter back; it is off by default. The `/api/usage` poll stops while the
      meter is hidden.
- [ ] **Stats: weekly review first.** The credits section opens on "This
      week" and shows credits next to what came out in the same week:
      sessions finished (Done), sessions blocked, files written (from tool
      calls, as Top Tools counts them) and commits in the session folders.
      Drop the "Today" card. Daily bars become weekly bars for the last 8
      weeks.
- [ ] **No spend ranking.** "By project" lists projects by results (sessions
      finished, then files written) with credits as a column. The bar sized
      against the top spender goes. Machine and model become plain tables.
- [ ] **Experiment brief at dispatch.** An optional "Experiment" switch in the
      new-session form adds four one-line fields: hypothesis, budget in
      credits, stop rule, what to show at the end. The session shows no
      credits while it runs. When it ends or passes the budget, the detail
      panel shows credits against the budget and asks for the result in one
      line; a failed run with a clear lesson counts as a result. Needs a
      per-session credit total: `backend/usage.py` already keeps totals per
      session file, so this is a new read, not a new scan.
- [ ] **Flag, do not block.** The weekly review marks a week above 3 times
      the median of the previous 8 weeks, and any session that passed its
      experiment budget. A flag is a note with links to the sessions. Nothing
      is ever blocked.
- [ ] **Context chip only when it needs action.** `ContextPct` turns amber at
      25 %, so it reads like a fuel gauge on every session. Show it from 70 %
      with the compact button. Check kiro-cli's own compaction threshold
      first.
- [ ] **Measure after 4 weeks.** Forecast, written before the change:
      experiment briefs go from 0 to at least 2 a week; the share of weekly
      credits spent in sessions with a written result goes up; weekly credits
      rise by less than 30 %.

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
      via SSE/WebSocket. Frontend subscribes once.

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
