"""Made-up Kiro CLI sessions for the demo backend (see run_demo.py).

Writes V1 sessions (`~/.kiro/sessions/cli/<id>.json` + `.jsonl`) under a demo
HOME: five projects, transcripts with tool calls, and 30 days of credits per
model so Stats has something to show. Nothing here is real user data.
"""
import json
import os
import random
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECTS = {
    "payments-api": "work/payments-api",
    "mobile-app": "work/mobile-app",
    "infra": "work/infra",
    "docs-site": "work/docs-site",
    "data-pipeline": "work/data-pipeline",
}

MODELS = {
    "claude-opus-5.5": 2.0,
    "claude-sonnet-5.5": 1.3,
    "auto": 1.0,
    "claude-haiku-5.5": 0.06,
}

# (project, title, model, hours ago, live, transcript). live: True = kiro-cli
# still holds the session (lock file), "working" = also mid tool call.
# A transcript is a list of turns: (prompt, [steps]); a step is ("text", s)
# or ("tool", name, purpose, input, output).
SESSIONS = [
    ("payments-api", "Add idempotency keys to the refund endpoint", "claude-opus-5.5", 0.2, True, [
        ("Refunds get created twice when the client retries after a timeout. Add idempotency keys to POST /refunds.", [
            ("tool", "grep", "Find the refund handler", {"pattern": "def create_refund"}, "src/refunds/handlers.py:41: def create_refund(request):"),
            ("tool", "read", "Read the handler", {"path": "src/refunds/handlers.py"}, "41 lines"),
            ("text", "The handler inserts a refund row on every call, so a retry after a timeout creates a second refund.\n\n"
                     "Plan:\n\n1. Accept an `Idempotency-Key` header (UUID, required for POST).\n"
                     "2. Store key, request hash and response in `idempotency_keys` with a 24 h TTL.\n"
                     "3. Same key and same body: return the stored response. Same key, different body: `422`.\n\n"
                     "I'll start with the migration."),
            ("tool", "write", "Create the migration", {"path": "migrations/0042_idempotency_keys.sql"}, "Created migrations/0042_idempotency_keys.sql"),
            ("tool", "shell", "Run the refund tests", {"command": "pytest tests/refunds -q"}, "18 passed, 2 failed"),
            ("text", "Two tests fail because they post without a key. I'll give the fixtures a key and add a test for a replayed request:\n\n"
                     "```python\ndef test_replay_returns_first_refund(client, order):\n    key = str(uuid4())\n"
                     "    first = client.post('/refunds', json=body(order), headers={'Idempotency-Key': key})\n"
                     "    again = client.post('/refunds', json=body(order), headers={'Idempotency-Key': key})\n"
                     "    assert again.json() == first.json()\n    assert Refund.objects.count() == 1\n```"),
        ]),
    ]),
    ("mobile-app", "Fix crash on cold start when offline", "claude-sonnet-5.5", 1.5, True, [
        ("The app crashes on launch in airplane mode. Stack trace is in crash.log.", [
            ("tool", "read", "Read the crash log", {"path": "crash.log"}, "NullPointerException at FeatureFlags.load(FeatureFlags.kt:58)"),
            ("tool", "read", "Read FeatureFlags", {"path": "app/src/main/java/flags/FeatureFlags.kt"}, "96 lines"),
            ("text", "`FeatureFlags.load()` dereferences the network response before checking it. Offline, the response is null. "
                     "I made it fall back to the cached flags and, when there is no cache, to the defaults bundled with the app."),
            ("tool", "shell", "Run the unit tests", {"command": "./gradlew testDebugUnitTest"}, "BUILD SUCCESSFUL, 214 tests"),
            ("text", "Fixed. Cold start offline now uses cached flags. Added `FeatureFlagsOfflineTest` for both cases."),
        ]),
    ]),
    ("infra", "Plan the Terraform upgrade to 1.9", "claude-opus-5.5", 0.05, "working", [
        ("We're on Terraform 1.5. What breaks if we move to 1.9?", [
            ("tool", "shell", "List providers", {"command": "terraform providers"}, "aws ~> 5.31, random ~> 3.5"),
            ("text", "Three things to handle, in this order:\n\n1. `aws` provider 5.31 works with 1.9; no change.\n"
                     "2. Two `moved` blocks use the old syntax for module indexes.\n3. CI pins `hashicorp/setup-terraform@v2`, which caps at 1.6.\n\n"
                     "I'd do it in one PR per environment, staging first."),
        ]),
    ]),
    ("docs-site", "Write the getting-started guide", "claude-sonnet-5.5", 3, True, [
        ("Draft a getting-started page: install, first project, deploy.", [
            ("tool", "read", "Read the README", {"path": "README.md"}, "120 lines"),
            ("tool", "write", "Write the guide", {"path": "docs/getting-started.md"}, "Created docs/getting-started.md"),
            ("text", "Drafted `docs/getting-started.md`: install (3 commands), first project, deploy. Each step ends with what you should see."),
        ]),
    ]),
    ("data-pipeline", "Why did the nightly backfill skip Tuesday?", "auto", 26, False, [
        ("The nightly backfill has no rows for Tuesday. Find out why.", [
            ("tool", "shell", "Read the scheduler log", {"command": "grep backfill logs/scheduler-2026-12-01.log"}, "backfill: skipped, upstream partition not ready (timeout 2h)"),
            ("text", "The upstream partition landed 2 h 40 min late, and the job gives up after 2 h. "
                     "I'd make the job wait on the partition sensor instead of a fixed timeout, and rerun Tuesday."),
        ]),
    ]),
    ("payments-api", "Review PR 482: currency rounding", "claude-opus-5.5", 30, False, [
        ("Review PR 482.", [
            ("tool", "shell", "Show the diff", {"command": "git diff main...pr-482 --stat"}, "4 files changed, 61 insertions(+), 12 deletions(-)"),
            ("text", "One real problem: `round()` uses banker's rounding, so 0.125 EUR becomes 0.12. Use `Decimal.quantize` with `ROUND_HALF_UP`. The rest looks right."),
        ]),
    ]),
    ("mobile-app", "Translate onboarding strings to German", "claude-haiku-5.5", 50, False, [
        ("Translate the onboarding strings to German.", [
            ("tool", "write", "Write strings-de.xml", {"path": "app/src/main/res/values-de/strings.xml"}, "Created 34 strings"),
            ("text", "Done: 34 strings. Two need a native check: \"Get started\" and \"Skip for now\"."),
        ]),
    ]),
    ("infra", "Rotate the staging database password", "claude-sonnet-5.5", 76, False, [
        ("Rotate the staging DB password and update the app secret.", [
            ("tool", "shell", "Rotate the secret", {"command": "aws secretsmanager rotate-secret --secret-id staging/db"}, "RotationEnabled: true"),
            ("text", "Rotated. The app picks up the new secret on its next deploy; no restart needed."),
        ]),
    ]),
]


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _meta(end: datetime, model: str, credits: float) -> dict:
    return {
        "loop_id": {"rand": random.randint(1, 1 << 30)},
        "message_ids": [],
        "total_request_count": 3,
        "number_of_cycles": 3,
        "builtin_tool_uses": 2,
        "turn_duration": {"secs": random.randint(20, 240), "nanos": 0},
        "end_reason": "UserTurnEnd",
        "end_timestamp": _iso(end),
        "input_token_count": random.randint(20000, 90000),
        "output_token_count": random.randint(800, 6000),
        "cache_read_input_token_count": 0,
        "cache_write_input_token_count": 0,
        "model": model,
        "context_usage_percentage": random.uniform(8, 40),
        "final_context_usage_percentage": random.uniform(8, 40),
        "metering_usage": [{"value": round(credits, 3), "unit": "credit"}],
        "user_prompt_length": 80,
    }


def _session(cli: Path, home: Path, project: str, title: str, model: str,
             end: datetime, turns: list, history: list[tuple[datetime, float, str]],
             running_pid: int | None, working: bool = False) -> None:
    sid = str(uuid.uuid4())
    cwd = str(home / PROJECTS[project])
    Path(cwd).mkdir(parents=True, exist_ok=True)
    start = end - timedelta(minutes=12 * max(1, len(turns)))
    lines, metas = [], []
    t = start
    for prompt, steps in turns:
        lines.append({"version": "v1", "kind": "Prompt", "data": {
            "message_id": str(uuid.uuid4()),
            "content": [{"kind": "text", "data": prompt}],
            "meta": {"timestamp": int(t.timestamp())}}})
        for step in steps:
            t += timedelta(seconds=40)
            if step[0] == "text":
                lines.append({"version": "v1", "kind": "AssistantMessage", "data": {
                    "message_id": str(uuid.uuid4()), "content": [{"kind": "text", "data": step[1]}]}})
            else:
                _, name, purpose, inp, out = step
                tid = "tooluse_" + uuid.uuid4().hex[:22]
                lines.append({"version": "v1", "kind": "AssistantMessage", "data": {
                    "message_id": str(uuid.uuid4()),
                    "content": [{"kind": "toolUse", "data": {"toolUseId": tid, "name": name,
                                                             "input": {**inp, "__tool_use_purpose": purpose}}}]}})
                lines.append({"version": "v1", "kind": "ToolResults", "data": {
                    "message_id": str(uuid.uuid4()),
                    "content": [{"kind": "toolResult", "data": {"toolUseId": tid, "status": "success",
                                                                "content": [{"kind": "text", "data": out}]}}],
                    "results": {tid: {"tool": None, "result": {"Ok": out}}}}})
        metas.append(_meta(t, model, random.uniform(0.8, 3.5) * MODELS.get(model, 1.0)))
    if working:
        tid = "tooluse_" + uuid.uuid4().hex[:22]
        lines.append({"version": "v1", "kind": "AssistantMessage", "data": {
            "message_id": str(uuid.uuid4()),
            "content": [{"kind": "toolUse", "data": {"toolUseId": tid, "name": "shell", "input": {
                "command": "terraform plan -out=staging.plan", "__tool_use_purpose": "Plan staging on 1.9"}}}]}})
        # A tool result as the last entry reads as mid-turn: the card shows
        # the session thinking.
        out = "Plan: 0 to add, 3 to change, 0 to destroy."
        lines.append({"version": "v1", "kind": "ToolResults", "data": {
            "message_id": str(uuid.uuid4()),
            "content": [{"kind": "toolResult", "data": {"toolUseId": tid, "status": "success",
                                                        "content": [{"kind": "text", "data": out}]}}],
            "results": {tid: {"tool": None, "result": {"Ok": out}}}}})
    for when, credits, m in history:
        metas.append(_meta(when, m, credits))
    metas.sort(key=lambda m: m["end_timestamp"])
    doc = {
        "session_id": sid,
        "cwd": cwd,
        "created_at": _iso(start),
        "updated_at": _iso(end),
        "title": title,
        "session_created_reason": "user",
        "session_state": {
            "version": "v1",
            "conversation_metadata": {"user_turn_metadatas": metas,
                                      "last_context_usage": {"percentage": 21.0, "model_id": model}},
            "rts_model_state": {"conversation_id": sid,
                                "model_info": {"model_name": model, "model_id": model,
                                               "context_window_tokens": 200000,
                                               "rate_multiplier": MODELS.get(model, 1.0), "rate_unit": "credit"},
                                "context_usage_percentage": 21.0},
            "agent_name": "kiro_default",
        },
    }
    (cli / f"{sid}.json").write_text(json.dumps(doc))
    (cli / f"{sid}.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    if running_pid:
        (cli / f"{sid}.lock").write_text(json.dumps({"pid": running_pid, "started_at": _iso(start)}))
    ts = end.timestamp()
    for f in (cli / f"{sid}.json", cli / f"{sid}.jsonl"):
        os.utime(f, (ts, ts))


def write(home: Path, running_pid: int | None = None) -> None:
    random.seed(7)
    # This function deletes sessions and state under `home`. Only ever in a
    # folder it made itself: empty on first use, marked afterwards.
    home.mkdir(parents=True, exist_ok=True)
    marker = home / ".qd-demo-home"
    if not marker.exists():
        if any(p.name != "tmux" for p in home.iterdir()):
            raise SystemExit(f"{home} is not empty and not a demo home; pick a new folder")
        marker.write_text("Quarterdeck demo home, written by scripts/demo/seed.py\n")
    cli = home / ".kiro" / "sessions" / "cli"
    if cli.exists():
        for f in cli.iterdir():
            f.unlink()
    cli.mkdir(parents=True, exist_ok=True)
    # Fresh state each run: cached credit totals would keep the sessions of
    # the previous seed (deleted sessions keep their credits).
    state = home / ".osa-kiro"
    if state.exists():
        shutil.rmtree(state)
    state.mkdir()
    (state / "settings.json").write_text(json.dumps({"session-view-mode": "list", "last-view": "sessions"}))
    now = datetime.now().astimezone()
    # Older credit history, spread over the sessions so Stats shows 30 days
    # with weekends quieter than weekdays.
    history: dict[int, list] = {i: [] for i in range(len(SESSIONS))}
    for d in range(1, 30):
        day = now - timedelta(days=d)
        if day.weekday() >= 5 and random.random() < 0.7:
            continue
        for _ in range(random.randint(2, 6)):
            i = random.randrange(len(SESSIONS))
            model = random.choices(list(MODELS), weights=[3, 4, 2, 1])[0]
            when = day.replace(hour=random.randint(8, 19), minute=random.randint(0, 59))
            history[i].append((when, random.uniform(0.6, 4.0) * MODELS[model], model))
    for i, (project, title, model, hours, running, turns) in enumerate(SESSIONS):
        end = now - timedelta(hours=hours)
        _session(cli, home, project, title, model, end, turns, history[i],
                 running_pid if running else None, working=running == "working")


if __name__ == "__main__":
    import sys
    write(Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/qd-demo"))
    print("seeded")
