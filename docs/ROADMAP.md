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

### 1a. Stop the stalls

Forecast, written before any fix: slow requests drop from about 600 a day to
under 20, stall dumps from about 10 a day to near 0.

- [ ] **Delivery index: checkpoint only on change.** `DeliveryIndex.run()`
      rewrites the 4.8 MB `delivery/index.json` every 5 s whether or not
      anything changed: about 80 GB of SSD writes a day. Set a dirty flag in
      `add()` and when offsets move; checkpoint only when it is set. The thread
      was inside `checkpoint()` in 56 of 158 dumps.
- [ ] **Projects: stop parsing the whole archive in the API process.**
      `get_projects` runs `json.loads` on every line of every transcript
      (1.3 GB; one 48 MB line holds the GIL for 700 ms). Measured 20 s warm,
      logged p50 41 s. Cache per-file counts keyed by mtime and size, skip
      lines over 1 MB (tool results, as `read_transcript` already does), test
      for `"Prompt"` or `"AssistantMessage"` before parsing (as
      `_stats_jsonl_counts` already does), persist the cache under
      `~/.osa-kiro/`, and serve the last result while one background refresh
      runs. Replaces the old section 8 note about a 37 s first call.
- [ ] **One cached JSON reader for hot-path state files.** `_load_settings`
      (27 call sites, one global lock), `_load_names`, `tmux.load_state`,
      `read_lock` and `read_metadata` re-read and re-parse on every call. Add a
      `cached_json(path)` helper that stats the file and reuses the parsed
      value while mtime and size match. Return a copy: callers mutate the
      settings dict before saving it.
- [ ] **Read `tmux.conf` once.** `config.tmux_base_argv` reads and compares
      the file on every tmux call. Check it once per process.
- [ ] **Subagent count: glob once per scan.** `_find_subagent_count` globs
      `*.lock` across the 10,967-entry sessions folder for every managed
      session on every scan, and its descendant walk rescans the whole process
      table per visited pid. Glob once, build a ppid-to-children map once, pass
      both down.
- [ ] **Screenshot scan: rescan on change only.** `_scan_recent_files` stats
      all 4,183 files in the watched folder every 5 s; it was on CPU in 51 of
      158 dumps. Rescan when the folder mtime changes, or feed the list from
      the fsevents watcher that already runs.
- [ ] **Pane errors: serve the last capture.** 144 `/pane`, 94
      `/sessions/{id}` and 75 `/live` responses were 500 from a tmux timeout.
      Return the last good capture with a `stale` flag, as
      `list_tmux_sessions` already does for its own timeout.
- [ ] **Session list drops field changes (suspected, not reproduced).**
      `SessionsContext.refresh` keeps the previous array when id, status,
      control, title and `updated_at` match. Changes to `stalled`, `summary`,
      `context_pct`, `gated`, `sq_depth` and `last_message` are then dropped
      until one of those five moves. A lone stalled session moves none of
      them, so its badge may never appear. Reproduce first; then compare per
      session and reuse the unchanged objects.

### 1b. Cut steady load

One open working session makes about 7 requests a second: pane every 400 ms,
transcript every 500 ms, live text every 700 ms, plus detail, list, approvals,
screenshots, CLI status and badge.

- [ ] **Slow down while the window is hidden.** No poll checks
      `document.hidden`. Stop pane, transcript, live, screenshot and usage
      polls while hidden; slow the session list and approvals to 10 s, since
      the dock badge depends on them; refresh once on `visibilitychange`. Stop
      the 2.5 s background scan when no client has polled for 30 s.
- [ ] **One pane capture per session per tick.** The 0.4 s capture cache
      misses when callers ask for different line counts (the scan asks 30,
      `/pane` asks `max(rows × 6, PANE_SCROLLBACK)`), so one tick forks tmux
      more than once per session. Capture the largest size once and slice.
      Later: one persistent `tmux -C` control-mode client instead of a fork
      per capture.
- [ ] **Push instead of poll.** One SSE stream (`/api/events`) for the
      session list, approvals and the open session's pane, replacing the
      per-view timers. Same work as 19b; do it after the two items above.
- [ ] **Heavy scans in a worker process.** Projects, stats, usage, the archive
      warm-up and the search index run on threads inside the API process and
      compete for its GIL. Move them to one low-priority subprocess that
      writes results under `~/.osa-kiro/state/` (19b's collector/display
      split).
- [ ] **Compress and cache the frontend.** `/app/*` serves 798 KB of JS and
      167 KB of CSS uncompressed with `no-store`; gzip makes them 222 KB and
      29 KB. Add Starlette's `GZipMiddleware` (no new dependency), excluding
      the SSE and PTY routes. Give hashed `assets/` files an immutable cache
      header; keep `no-store` on `index.html`. Matters most on the phone over
      Tailscale.
- [ ] **Load rare views on demand.** `React.lazy` for Settings (2,909 lines),
      Collections, Stats and the xterm shell (280 KB). Cuts first-load parse
      time on the phone.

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

- [ ] **One word per session state.** A finished session reads "Done" in the
      detail pill, "Finished" in the sidebar and "Review" in the grid. The
      filters read "Managed / Foreign / Crew". Pick one term per state and
      plain filter labels, for example "Started here" and "Started elsewhere".
- [ ] **Show what a tool call did.** Expanding "2 tool calls: grep, read"
      lists only names, because `_block_tools` strips the arguments. Return a
      short summary per call (command, path or pattern, capped at 120
      characters, as `get_session_detail` already builds) and render one line
      per call.
- [ ] **Report failures.** 119 of 253 `.catch` handlers in the frontend are
      empty, so a failed action looks like nothing happened. Mutations report
      to a toast; reads show an inline retry.
- [ ] **Phone parity.** 30 `display: none` rules sit under the mobile
      breakpoints; Queue and the Managed filter (Pending UX below) are two of
      them. Audit the other 28. Remove `maximum-scale=1.0` from `index.html`:
      it blocks pinch zoom.
- [ ] **Readable type.** 11 px is used 200 times and 10 px 38 times, down to
      7 px; 25 distinct sizes in all. Set a 12 px floor (13 px on the phone)
      and a six-step scale.

### 2b. Next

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
