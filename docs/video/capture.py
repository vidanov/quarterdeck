"""Capture real Quarterdeck UI screenshots from the demo backend (fake HOME, synthetic data).

usage: vv/bin/python capture.py <outdir> [shot ...]
"""
import json, os, sys, time
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:19451/app/"
OUT = sys.argv[1]; WANT = set(sys.argv[2:])
os.makedirs(OUT, exist_ok=True)
FAKE = os.environ["FAKEHOME"]

def fresh_approval():
    """The backend auto-denies a held call after 120 s; write a new one before each run."""
    ids = json.load(open(f"{FAKE}/demo-ids.json")); sid = ids["billing"]; d = f"{FAKE}/.osa-kiro/approvals"
    for f in os.listdir(d): os.remove(f"{d}/{f}")
    open(f"{d}/a1b2c3d4e5f6", "w").write(f"{sid}:a1b2c3d4e5f6:execute_bash:" + json.dumps(
        {"command": "alembic upgrade head --sql | psql $STAGING_DB", "summary": "Apply the migration to the staging database"}))

if os.environ.get("NOGATE"):
    # Screens for scenes that are not about approvals: no held tool call.
    for f in os.listdir(f"{FAKE}/.osa-kiro/approvals"): os.remove(f"{FAKE}/.osa-kiro/approvals/{f}")
else:
    fresh_approval()
INIT = """
try { ['session-view-mode','session-view-mode-desktop','session-view-mode-mobile','session-view-mode-flat'].forEach(k=>localStorage.setItem(k,'cards'));
      localStorage.setItem('chat-font-size','medium'); } catch(e) {}
"""

def shot(pg, name, full=False):
    pg.wait_for_timeout(int(os.environ.get("SHOT_WAIT", "900")))
    # Privacy: the fake HOME lives under a temp path that names the real user. Show it as "~".
    pg.evaluate("""(home) => { const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        let n; while ((n = w.nextNode())) if (n.nodeValue.includes(home)) n.nodeValue = n.nodeValue.split(home).join('~');
        document.querySelectorAll('[title]').forEach(e => { if (e.title.includes(home)) e.title = e.title.split(home).join('~'); }); }""", FAKE)
    pg.screenshot(path=f"{OUT}/{name}.png", full_page=full)
    print("saved", name)

def page(b, w=1600, h=1000, dark=False, mobile=False):
    ctx = b.new_context(viewport={"width": w, "height": h}, device_scale_factor=2 if not mobile else 3,
                        color_scheme="dark" if dark else "light", is_mobile=mobile, has_touch=mobile)
    ctx.add_init_script(INIT)
    pg = ctx.new_page(); pg.goto(BASE); pg.wait_for_timeout(2500)
    return pg

def run(name):
    return not WANT or name in WANT

with sync_playwright() as p:
    b = p.chromium.launch(channel="chrome", args=["--force-color-profile=srgb"])
    pg = page(b)
    if run("home"): shot(pg, "home")
    if run("buttons"):
        for el in pg.query_selector_all("button, [role=button]"):
            t = (el.get_attribute("title") or el.get_attribute("aria-label") or el.inner_text() or "").strip().replace("\n", " ")
            if t: print("BTN", t[:90])
    if run("billing"):
        pg.locator(".sb-row", has_text="Add idempotency").first.click(); shot(pg, "billing")
    if run("mobile"):
        pg.locator(".sb-row", has_text="Fix the crash").first.click(); shot(pg, "mobile")
    if run("stats"):
        pg.get_by_role("button", name="Stats").first.click(); pg.wait_for_timeout(1500); shot(pg, "stats")
    if run("collections"):
        pg.get_by_role("button", name="Collections").first.click(); pg.wait_for_timeout(800)
        tabs = pg.get_by_text("Collections", exact=True); print("ctabs", tabs.count())
        tabs.nth(tabs.count() - 1).click(); pg.wait_for_timeout(500)
        pg.get_by_text("Release 2.4").first.click(); shot(pg, "collections")
    if run("stacks"):
        pg.get_by_role("button", name="Stacks").first.click(); shot(pg, "stacks")
    if run("home2"):
        pg.locator(".sb-row", has_text="Fix the crash").first.click(); pg.wait_for_timeout(600)
        pg.get_by_role("button", name="Sessions").first.click(); shot(pg, "home2")
    if run("foldermenu"):
        pg.locator(".qc-model-btn").first.click(); shot(pg, "foldermenu"); pg.keyboard.press("Escape")
    if run("modelmenu"):
        pg.locator(".sb-row", has_text="Fix the crash").first.click(); pg.wait_for_timeout(1200)
        pg.locator(".session-model-btn").first.hover(); shot(pg, "modelmenu")
    if run("sidechat"):
        # Side chat would spawn a real kiro-cli helper. Stub its endpoints: illustrative answer only.
        pg.route("**/side-chat/open", lambda r: r.fulfill(json={"ok": True}))
        pg.route("**/side-chat/close", lambda r: r.fulfill(json={"ok": True}))
        pg.route("**/side-chat/poll", lambda r: r.fulfill(json={"alive": True, "thinking": False, "lines": [
            "> How many days are left in the backfill?", "",
            "12 of 30 days are loaded. 18 days remain, about 1.4M rows each.",
            "At the current pace the backfill ends in about 40 minutes."]}))
        pg.locator(".sb-row", has_text="Backfill").first.click(); pg.wait_for_timeout(1200)
        pg.locator("[title^='Open side chat']").first.click(); pg.wait_for_timeout(2500)
        shot(pg, "sidechat")
        pg.locator(".side-chat-close").first.click()
    if run("stackview"):
        pg.get_by_role("button", name="Stacks").first.click(); shot(pg, "stackview")
    if run("settings"):
        pg.get_by_role("button", name="Settings").first.click(); pg.wait_for_timeout(1200); shot(pg, "settings")
        pg.get_by_role("button", name="Security").first.click(); pg.wait_for_timeout(1000); shot(pg, "security")
        for el in pg.query_selector_all("button, [role=tab]"):
            t = (el.inner_text() or "").strip().replace("\n", " ")
            if t and len(t) < 40: print("SET", t)
    if run("probe"):
        pg.locator(".sb-row", has_text="Fix the crash").first.click(); pg.wait_for_timeout(1500)
        for el in pg.query_selector_all(".detail-panel button, main button"):
            t = (el.get_attribute("title") or el.get_attribute("aria-label") or el.inner_text() or "").strip().replace("\n", " ")
            cls = el.get_attribute("class") or ""
            if t: print("BTN", cls[:40], "|", t[:80])
    if run("dark"):
        pd = page(b, dark=True); pd.locator(".sb-row", has_text="Add idempotency").first.click(); shot(pd, "dark")
    if run("phone"):
        pm = page(b, 390, 844, mobile=True); shot(pm, "phone")
        
    b.close()
