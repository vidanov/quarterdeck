<h1 align="center">Quarterdeck</h1>

<p align="center">
  <b>A Mac app for running many Kiro CLI agents at once.</b><br/>
  See which session needs you, answer it, gate risky tool calls, and track what it all costs.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-13%2B-000?logo=apple&logoColor=white" alt="macOS 13+"/>
  <img src="https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white" alt="Python 3.14"/>
  <img src="https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black" alt="React 19"/>
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license"/>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> &middot;
  <a href="#what-you-get">What you get</a> &middot;
  <a href="#how-it-works">How it works</a> &middot;
  <a href="#phone-access-over-tailscale">Phone access</a> &middot;
  <a href="#hooks-and-approval-gating">Approval gates</a> &middot;
  <a href="#security">Security</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screens/session-dark.png"/>
    <img src="docs/assets/screens/session-light.png" alt="Quarterdeck: sessions in the sidebar, grouped into Working and Finished, with the transcript of one session open on the right" width="900"/>
  </picture>
</p>

<p align="center">
  <a href="docs/assets/quarterdeck-promo.mp4">
    <img src="docs/assets/quarterdeck-promo-poster.png" alt="Play the 90-second tour of Quarterdeck" width="640"/>
  </a><br/>
  <sub><a href="docs/assets/quarterdeck-promo.mp4">Watch the 90-second tour</a> (MP4, 10 MB, narrated, with subtitles)</sub>
</p>

## Why this exists

Kiro CLI runs one agent per terminal. Once you have a dozen of them across several projects, three things go wrong:

- **You lose track of who needs you.** A session that stopped at an approval prompt, hit an error or finished its work looks the same as one that is still busy. Quarterdeck reads every session's log and groups the sessions by state: working, waiting for approval, ready for review, finished.
- **You can only answer at the Mac.** The agent waits in a tmux pane. Quarterdeck serves the same UI over your tailnet, so you can read the transcript and answer from a phone.
- **A rule in a prompt is a suggestion.** A `preToolUse` hook is an exit code. With gating on, Quarterdeck holds each tool call until you allow or deny it, and the agent cannot continue past it.

## What you get

<table>
<tr>
<td width="50%" valign="top">

**Sessions and transcripts**

A sidebar of every session, live ones first, sortable by recency, folder or status. The transcript renders Markdown and code, folds tool calls into one line each, and keeps your draft when you switch sessions. Arrow-up recalls what you sent.

</td>
<td width="50%" valign="top">

**A model per folder**

Pick the model and effort for a folder once; new sessions there and in its subfolders start with it. A running session shows its model in the composer and switches with one click.

</td>
</tr>
<tr>
<td valign="top">
<img src="docs/assets/screens/home-model-light.png" alt="Starting a session: the composer with a menu that sets the model for this folder"/>
</td>
<td valign="top">
<img src="docs/assets/screens/stats-credits-light.png" alt="Stats: credits today, this week, this month and last 30 days, a daily bar chart with values, and credits per project and per model"/>
</td>
</tr>
<tr>
<td valign="top">

**Credits you can read**

Kiro records what every turn cost. Stats adds it up per day, per project and per model for the last 30 days, and keeps the totals of sessions you have since deleted. The sidebar shows today and this month at a glance.

</td>
<td valign="top">

**Approval gates and deny patterns**

Hold tool calls until you decide, from the Mac or the phone. Deny patterns block known dangerous commands before you see them, with packs for AWS and for KiroCrew.

</td>
</tr>
</table>

More of it:

- **Take over** a session that was started in a terminal, and keep using it from the app.
- **Branch at a turn**: fork a session from any earlier turn; the lineage is kept.
- **Collections**: named groups of sessions with the recipe to start them again.
- **Task stack**: queue work per session; the next task starts when the turn ends, after a `/compact`.
- **Side chat**: ask about a session's output without adding to its context.
- **Paste as document**: a long paste becomes an attachment, delivered as a file, so its structure survives.
- **Per-project secrets**: env vars injected at spawn; their values never reach the transcript.
- **Concierge** (⌘K): find sessions, launch work and get a weekly report in plain language.
- **Housekeeping**: summary worker sessions and `kiro-cli --no-interactive` script runs stay out of the lists.
- **Both session formats**: V1 (`~/.kiro/sessions/cli/`) and V3 (workspace folders with `messages.jsonl`); V3 sessions also stream over ACP.
- **Dock badge** with the number of sessions that wait for you.

<p align="center">
  <img src="docs/assets/screens/phone-session-light.png" alt="The same session on a phone" width="300"/>
</p>

## Quick start

> **Requires:** macOS 13+, Python 3.14, Node.js, [Kiro CLI](https://kiro.dev/docs/cli/quick-start/), [tmux](https://github.com/tmux/tmux)
>
> **For phone access:** [Tailscale](https://tailscale.com/download) on the Mac and on the phone. Remote serving binds to the Mac's Tailscale address only; it does not listen on your LAN or the internet.

```bash
git clone https://github.com/vidanov/quarterdeck.git
cd quarterdeck

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt -c constraints.txt

cd frontend && npm install && npm run build && cd ..

python3 app.py
```

The window opens and talks to the API at `http://127.0.0.1:19418`.

Frontend hot reload during development:

```bash
./start.sh
# Backend: http://127.0.0.1:19419  Frontend: http://localhost:5173
```

Native `.app` bundle:

```bash
./build-app.sh
./build-app.sh --install   # also replaces /Applications/Quarterdeck.app
```

### Try it without your own sessions

`scripts/demo/` runs the app against made-up sessions in a separate HOME, with its own tmux server and no keychain access. The screenshots in this README come from it.

```bash
npm --prefix frontend run build
venv/bin/python scripts/demo/run_demo.py --port 19461 --home /tmp/qd-demo
node scripts/demo/shoot.mjs http://127.0.0.1:19461 docs/assets/screens   # optional: retake the screenshots
```

## How it works

Quarterdeck reads `~/.kiro/sessions/`, where Kiro CLI keeps its sessions, in both layouts at once. It never writes to those files.

```
~/.kiro/sessions/cli/                V1
  {uuid}.json    metadata, per-turn model and credits
  {uuid}.jsonl   conversation log
  {uuid}.lock    live session (pid)

~/.kiro/sessions/{workspace-hash}/   V3
  sess_{uuid}/session.json
  sess_{uuid}/messages.jsonl
```

Status comes from the session itself. The terminal pane wins when it shows something definite (composer, working line, approval prompt). Otherwise the log's last entry decides: a tool result or a prompt means mid-turn, an assistant message means the turn is over, and no live lock means the session ended. V3 sessions report pending approvals in their log, so no screen reading is needed. Four optional hooks make this exact:

| Hook | What it does |
|------|-------------|
| `agentSpawn` | Identifies the session when kiro-cli starts |
| `stop` | Marks the end of a turn |
| `preToolUse` | Holds tool calls until you allow or deny them |
| `postToolUse` | Records tool outcomes in the audit trail |

Install them from **Settings > Kiro hooks**. They are merged into each agent configuration next to the hooks already there. Built-in Kiro agents cannot carry file-backed hooks, and the UI says so.

Sessions run in detached tmux sessions and survive a Quarterdeck restart.

## Phone access over Tailscale

1. **Settings > Remote access**, start remote serving.
2. Reveal the QR code and scan it with the phone.
3. Optionally install the LaunchAgent, so remote serving comes back after login.

The QR code carries a random single-use code that expires after two minutes; the long-lived token is never in the URL. Redeeming the code sets an HttpOnly, `SameSite=strict` cookie for 30 days. Each device gets its own named token, revocable in Settings.

Remote serving binds to the Mac's Tailscale IPv4 address and drops connections from outside the tailnet. WireGuard encrypts the traffic, so there is no separate TLS layer.

**Do not put `tailscale serve` in front of it.** `tailscaled` would proxy from `127.0.0.1`, which this API trusts as a local caller. That removes the token check for everyone on your tailnet, and Funnel would extend it to the internet.

`./remote.sh` remains as a manual alternative.

## Hooks and approval gating

Gating is off by default and is turned on per session in the detail panel. With gating on:

1. The agent reaches the `preToolUse` hook.
2. Quarterdeck holds the call and shows it in the approval queue.
3. You allow or deny, in the app or on the phone.
4. The hook exits 0 (allow) or non-zero (deny), and the agent goes on.

The agent has no way around the gate: it waits on the hook's exit code.

Gating needs a file-backed agent configuration. Sessions of the built-in kiro-cli agents show a warning instead.

## Security

Quarterdeck starts processes and types into an agent that can run shell commands. Anyone who gets past its token can run code as your macOS user.

What protects it:

- Remote mode binds to the Tailscale IPv4 address only.
- Connections from outside the tailnet's ranges are rejected at the socket.
- Session input and dispatch are limited to 10 requests per minute.
- Per-device named tokens in an HttpOnly cookie, each revocable.
- An audit trail of requests, approval decisions and tool outcomes.
- The local API on `127.0.0.1` requires `X-Local-Token`; the app window adds it.

What it does not have: TLS outside WireGuard, and user accounts. Do not run it on a shared Mac.

## Project structure

```
app.py                  macOS app entry point (pywebview + backend thread)
backend/
  api.py                FastAPI: sessions, dispatch, hooks, approvals,
                        audit, remote, collections, stats, credits
  usage.py              Credits per day, project and model
  config.py             Paths and constants (~/.osa-kiro/)
  tmux_manager.py       Session spawn, correlation, gate logic
  acp_observer.py       ACP event stream for V3 sessions
frontend/src/
  App.jsx               Shell, sidebar, views
  components/
    DetailPanel.jsx     Transcript, composer, approval controls
    FolderModel.jsx     Model per folder, model of a session
    StatsCredits.jsx    Credits in Stats
scripts/demo/           Demo sessions, demo backend, screenshots
docs/
  ROADMAP.md            Planned work
  CHANGELOG.md          Finished work with root-cause notes
```

Local state lives in `~/.osa-kiro/`:

```
managed.json      Sessions Quarterdeck started
settings.json     Preferences, models per folder
usage-days.json   Credit totals, kept after sessions are deleted
collections.json  Named session groups and spawn recipes
stacks/           Queued work per session
gates/            Held preToolUse calls
approvals/        Approval decisions
pastes/           Large paste attachments
secrets/          Per-project encrypted env vars
audit/            JSONL records by date
```

## When not to use this

Quarterdeck is built for Kiro CLI on macOS with tmux. It does not drive other coding agents, and it does not run on Linux or Windows. It is a local app, not a hosted control plane.

## Contributing

Most useful right now:

- **Linux port.** pywebview is the main obstacle; its GTK backend exists, but approval gating and the hook installer need testing.
- **Adapters for other agents.** The log format and the hook interface are documented.

Bug reports with steps to reproduce help most. For a feature request, describe the problem first; `docs/SPEC.md` explains why some obvious features are missing.

## Tests

```bash
source venv/bin/activate
python -m pytest tests/ -q
npm --prefix frontend run build
```

GitHub Actions runs both on macOS for every push and pull request.

## License

[MIT](LICENSE)

---

<sub>
  State lives in <code>~/.osa-kiro/</code>. Bundle identifier: <code>com.vidanov.quarterdeck</code>.
  Internal names (<code>DECK_*</code> env vars, the <code>com.osa-kiro.remote</code> LaunchAgent, <code>deck-*</code> hook markers) stayed the same through the rename from Deck.
</sub>
