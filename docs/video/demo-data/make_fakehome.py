"""Build a fake HOME with synthetic Kiro sessions for the promo screenshots.

All projects, sessions, prompts and credits here are invented. Run the dev
backend with HOME pointed at the output folder so no real data shows.

usage: python make_fakehome.py <fakehome> <pid> [<pid> ...]
The pids must be alive processes (e.g. `sleep 7200`); they keep .lock files valid.
"""
import json, os, random, sys, uuid
from datetime import datetime, timedelta, timezone

home = os.path.abspath(sys.argv[1]); pids = [int(p) for p in sys.argv[2:]]
cli = f"{home}/.kiro/sessions/cli"; state = f"{home}/.osa-kiro"
for d in (cli, state, f"{state}/approvals", f"{state}/stacks", f"{state}/gates", f"{home}/work"):
    os.makedirs(d, exist_ok=True)
now = datetime.now(timezone.utc)
iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
rnd = random.Random(7)

PROJECTS = ["billing-api", "mobile-app", "data-pipeline", "docs-site", "infra", "web-dashboard"]
for p in PROJECTS:
    os.makedirs(f"{home}/work/{p}", exist_ok=True)

def msg(kind, content, ts=None):
    d = {"message_id": str(uuid.uuid4()), "content": content}
    if ts: d["meta"] = {"timestamp": int(ts.timestamp())}
    return {"version": "v1", "kind": kind, "data": d}

def text(t): return {"kind": "text", "data": t}

def tool(cmd, purpose, cwd):
    tid = "tooluse_" + uuid.uuid4().hex[:20]
    return tid, {"kind": "toolUse", "data": {"toolUseId": tid, "name": "shell",
            "input": {"command": cmd, "working_dir": cwd, "__tool_use_purpose": purpose}}}

def result(tid, cmd, cwd, out):
    return {"version": "v1", "kind": "ToolResults", "data": {"message_id": str(uuid.uuid4()),
        "content": [{"kind": "toolResult", "data": {"toolUseId": tid, "content": [{"kind": "json",
            "data": {"exit_status": "exit status: 0", "stdout": out, "stderr": ""}}], "status": "success"}}],
        "results": {tid: {"tool": {"tool_use_purpose": "", "kind": {"BuiltIn": {"ExecuteCmd": {"command": cmd, "working_dir": cwd}}}},
                          "result": {"Success": {"items": [{"Json": {"exit_status": "exit status: 0", "stdout": out, "stderr": ""}}]}}}}}}

def session(project, title, model, started_min_ago, turns, end="text", lock=None, ctx=12.0):
    sid = str(uuid.uuid4()); cwd = f"{home}/work/{project}"
    t0 = now - timedelta(minutes=started_min_ago)
    lines = []; metas = []; t = t0
    for i, (prompt, steps, answer) in enumerate(turns):
        lines.append(msg("Prompt", [text(prompt)], t))
        for cmd, purpose, out in steps:
            tid, tu = tool(cmd, purpose, cwd)
            lines.append(msg("AssistantMessage", [text(purpose + "."), tu]))
            if out is not None:
                lines.append(result(tid, cmd, cwd, out))
        if answer:
            lines.append(msg("AssistantMessage", [text(answer)]))
        t += timedelta(minutes=rnd.randint(2, 9))
        metas.append({"end_reason": "UserTurnEnd", "end_timestamp": iso(t), "model": model,
                      "metering_usage": [{"value": round(rnd.uniform(0.2, 1.4), 2), "unit": "credit"}]})
    meta = {"session_id": sid, "cwd": cwd, "created_at": iso(t0), "updated_at": iso(t), "title": title,
            "session_created_reason": "user",
            "session_state": {"version": "v1",
                "conversation_metadata": {"user_turn_metadatas": metas,
                    "last_context_usage": {"percentage": ctx, "model_id": model}},
                "rts_model_state": {"conversation_id": sid, "model_info": {"model_name": model, "model_id": model},
                                    "context_usage_percentage": ctx},
                "permissions": {}, "agent_name": "dev"}}
    json.dump(meta, open(f"{cli}/{sid}.json", "w"))
    with open(f"{cli}/{sid}.jsonl", "w") as f:
        for l in lines: f.write(json.dumps(l) + "\n")
    if lock:
        json.dump({"pid": lock, "started_at": iso(t0)}, open(f"{cli}/{sid}.lock", "w"))
    ts = (now - timedelta(seconds=40)).timestamp() if lock else t.timestamp(); os.utime(f"{cli}/{sid}.json", (ts, ts)); os.utime(f"{cli}/{sid}.jsonl", (ts, ts))
    return sid, cwd

P = iter(pids)
S = {}
# 1. waiting on approval
S["billing"] = session("billing-api", "Add idempotency keys to the payment webhooks", "claude-sonnet-4.6", 38, [
    ("Add idempotency keys to the Stripe webhook handler so retries never charge twice.",
     [("rg -n 'def handle_webhook' src/", "Find the webhook handler", "src/webhooks/stripe.py:41:def handle_webhook(event):"),
      ("pytest tests/webhooks -q", "Run the webhook tests", "18 passed in 2.31s")],
     "The handler now stores each event id in `processed_events` and skips duplicates. 18 tests pass."),
    ("Good. Apply the migration to staging.",
     [("alembic upgrade head --sql | psql $STAGING_DB", "Apply the migration to the staging database", None)], None),
], end="tool", lock=next(P), ctx=21.4)
# 2. running
S["mobile"] = session("mobile-app", "Fix the crash in the iOS share sheet", "claude-opus-4.5", 22, [
    ("The app crashes when a user shares a PDF from the share sheet. Find and fix it.",
     [("xcrun simctl spawn booted log show --last 5m | grep ShareExtension", "Read the simulator crash log",
       "ShareExtension: Fatal error: Unexpectedly found nil while unwrapping an Optional value (ShareViewController.swift:88)"),
      ("sed -n 70,100p ShareExtension/ShareViewController.swift", "Read the code around line 88", "    let url = item.attachments!.first!.url!"),
      ("xcodebuild test -scheme ShareExtension -destination 'platform=iOS Simulator,name=iPhone 17'", "Run the share extension tests", "Test Suite 'ShareExtensionTests' started")], None),
], lock=next(P), ctx=34.0)
# 3. running
S["pipeline"] = session("data-pipeline", "Backfill November events into the warehouse", "claude-sonnet-4.6", 54, [
    ("Backfill all November events into the warehouse, one day per batch.",
     [("python backfill.py --from 2026-11-01 --to 2026-11-30 --dry-run", "Check the plan with a dry run", "30 batches, 41.2M rows"),
      ("python backfill.py --from 2026-11-01 --to 2026-11-30", "Run the backfill", "batch 12/30 2026-11-12 1.41M rows ok")], None),
], lock=next(P), ctx=18.2)
# 4. your turn
S["docs"] = session("docs-site", "Rewrite the quick start for the new CLI", "claude-haiku-4.5", 70, [
    ("Rewrite the quick start page for the new CLI flags.",
     [("cat docs/quickstart.md | wc -l", "Measure the current page", "212")],
     "I rewrote the quick start in 74 lines: install, log in, first run, next steps. Should I also update the screenshots, or keep the old ones for now?"),
], lock=next(P), ctx=9.5)
# finished sessions
finished = [
    ("infra", "Rotate the staging database password", "claude-sonnet-4.6", 180),
    ("web-dashboard", "Upgrade the dashboard to React 19", "claude-opus-4.5", 260),
    ("billing-api", "Write tests for the CSV invoice importer", "claude-sonnet-4.6", 400),
    ("data-pipeline", "Summarise last week's failed jobs", "claude-haiku-4.5", 600),
    ("mobile-app", "Add dark mode to the settings screen", "claude-sonnet-4.6", 900),
    ("docs-site", "Fix broken links in the API reference", "auto", 1300),
]
for proj, title, model, ago in finished:
    S[title] = session(proj, title, model, ago, [(title + ".", [("make test", "Run the test suite", "All checks passed")],
                                                  "Done. All checks pass and the change is committed on a branch.")])

# pending approval for the billing session (expires 120 s after mtime; touch to refresh)
sid = S["billing"][0]
req = uuid.uuid4().hex[:12]
open(f"{state}/approvals/{req}", "w").write(f"{sid}:{req}:execute_bash:" + json.dumps(
    {"command": "alembic upgrade head --sql | psql $STAGING_DB", "summary": "Apply the migration to the staging database"}))
open(f"{state}/gates/{sid}", "w").write("1")

# task stack on the pipeline session
json.dump([{"id": uuid.uuid4().hex[:8], "text": t} for t in [
    "Check row counts per day against the source",
    "Rebuild the daily_revenue view",
    "Write a short report of what was backfilled"]], open(f"{state}/stacks/{S['pipeline'][0]}.json", "w"))

# collections
json.dump([{"id": str(uuid.uuid4()), "name": "Release 2.4", "source": "user",
            "created_at": iso(now - timedelta(days=3)), "updated_at": iso(now),
            "members": [{"session_id": S[k][0], "cwd": S[k][1], "title": t, "agent": None, "model": None, "prompt": None}
                        for k, t in [("billing", "Add idempotency keys to the payment webhooks"),
                                     ("mobile", "Fix the crash in the iOS share sheet"),
                                     ("docs", "Rewrite the quick start for the new CLI")]]}],
          open(f"{state}/collections.json", "w"))

# 30 days of credits per project and model (cache of sessions that no longer exist)
files, cwds, models = {}, {}, {}
weights = {"billing-api": 1.6, "mobile-app": 1.3, "data-pipeline": 1.0, "web-dashboard": .7, "docs-site": .45, "infra": .35}
mweights = {"claude-sonnet-4.6": .55, "claude-opus-4.5": .25, "claude-haiku-4.5": .12, "auto": .08}
for d in range(30):
    day = (now - timedelta(days=d)).astimezone().date().isoformat()
    weekend = (now - timedelta(days=d)).astimezone().weekday() >= 5
    for proj, w in weights.items():
        for m, mw in mweights.items():
            c = w * mw * rnd.uniform(1.2, 4.2) * (0.25 if weekend else 1)
            key = f"{cli}/old-{proj}-{m}-{day}.json"
            files[key] = [0, {day: round(c, 3)}]; cwds[key] = f"{home}/work/{proj}"; models[key] = {m: {day: round(c, 3)}}
json.dump({"files": files, "cwds": cwds, "models": models}, open(f"{state}/usage-days.json", "w"))

json.dump({"auto_summary_disabled": True, "stall-minutes": 0, "concierge_disabled": True, "dispatch-model": "claude-sonnet-4.6",
           "folder-models": {f"{home}/work/mobile-app": {"model": "claude-opus-4.5", "effort": "high"},
                             f"{home}/work/docs-site": {"model": "claude-haiku-4.5"}},
           "pinned-folders": [{"cwd": f"{home}/work/{p}", "folder": p} for p in PROJECTS[:4]],
           "last-view": "sessions", "dispatch-cwd-mode": "fixed", "dispatch-cwd-fixed": f"{home}/work/mobile-app"}, open(f"{state}/settings.json", "w"), indent=1)
json.dump({k: v[0] for k, v in S.items()}, open(f"{home}/demo-ids.json", "w"), indent=1)
print("ok", home)
