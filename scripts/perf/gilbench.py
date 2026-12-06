"""How long another thread waits for the GIL while a scan runs.

usage (from the repo root): venv/bin/python scripts/perf/gilbench.py <mode>
  projects              warm projects scan in this process
  projects-cold         projects scan with an empty counts file (temp)
  search                full search index rebuild into a temp db
  delivery              delivery index load and pass on a temp copy of index.json
  projects-cold-worker  as projects-cold, in the scan worker process
  search-worker         as search, in the scan worker process
  archive               archive index from empty, as the first pass after launch
  usage                 credits per day on a temp copy of usage-days.json
  stats                 session statistics ("all") after a warm archive index
  warmup                archive-warmup without its 45 s sleep: archive, usage,
                        stats, one line per step

A ticker thread sleeps 5 ms in a loop; its lateness is the time it could not
run, which is what a request on the server's event loop would wait. Reads the
real ~/.kiro sessions and ~/.osa-kiro/delivery; writes temp files, except
`projects`, which saves ~/.osa-kiro/projects-counts.json when counts changed,
as the app does.
"""
import os, sys, threading, time, tempfile, pathlib, statistics
sys.path.insert(0, os.getcwd())
which = sys.argv[1]
late = []
stop = threading.Event()
def ticker():
    while not stop.is_set():
        t = time.perf_counter(); time.sleep(0.005)
        late.append(time.perf_counter() - t - 0.005)
import backend.api as api
from backend import search, delivery_index
th = threading.Thread(target=ticker, daemon=True); th.start(); time.sleep(0.2); late.clear()
t0 = time.perf_counter()
if which == "projects":
    api._compute_projects()
elif which == "projects-cold":
    api.PROJECTS_COUNTS_FILE = pathlib.Path(tempfile.mkdtemp()) / "counts.json"
    api._compute_projects()
elif which == "search":
    search._DB_PATH = pathlib.Path(tempfile.mkdtemp()) / "search.db"
    search.refresh_stale(api.SESSIONS_DIR)
elif which == "search-worker":
    from backend.scan_worker import ScanWorker
    w = ScanWorker(); w.start()
    w.call("search", timeout=3600, sessions_dir=str(api.SESSIONS_DIR),
           db=str(pathlib.Path(tempfile.mkdtemp()) / "search.db"))
    w.stop()
elif which == "projects-cold-worker":
    from backend.scan_worker import ScanWorker
    w = ScanWorker(); w.start()
    d = pathlib.Path(tempfile.mkdtemp())
    w.call("projects", timeout=600, sessions_dir=str(api.SESSIONS_DIR),
           counts_file=str(d / "counts.json"), out=str(d / "projects.json"))
    from backend.cache import cached_json
    print("payload projects:", len(cached_json(d / "projects.json", None, copy=False)["payload"]["projects"]))
    w.stop()
elif which in ("usage", "stats", "warmup"):
    from backend import usage as usage_mod
    import shutil
    tmp = pathlib.Path(tempfile.mkdtemp()) / "usage-days.json"
    if usage_mod.CACHE_FILE and usage_mod.CACHE_FILE.exists():
        shutil.copy(usage_mod.CACHE_FILE, tmp)
    usage_mod.CACHE_FILE = tmp
    steps = {"archive": api._archive_snapshot, "usage": api.get_usage,
             "stats": lambda: api._compute_stats("all", "", "")}
    if which != "warmup":
        stop.set(); th.join(); api._archive_snapshot()  # warm index, not measured
        stop.clear(); th = threading.Thread(target=ticker, daemon=True); th.start()
        time.sleep(0.2); late.clear(); t0 = time.perf_counter()
        steps[which]()
    else:
        for name, fn in steps.items():
            n, ts = len(late), time.perf_counter()
            fn()
            part = sorted(late[n:]) or [0.0]
            print(f"  {name}: {time.perf_counter() - ts:.2f} s; lateness p50 "
                  f"{statistics.median(part)*1000:.1f} ms, max {part[-1]*1000:.0f} ms, "
                  f"over 50 ms: {sum(1 for x in part if x > 0.05)}")
elif which == "archive":
    api._archive_snapshot()
elif which == "delivery":
    idx = delivery_index.DeliveryIndex(api.DELIVERY_DIR)
    idx.cache = pathlib.Path(tempfile.mkdtemp()) / "index.json"
    import shutil; shutil.copy(api.DELIVERY_DIR / "index.json", idx.cache)
    idx.load()
    for p in sorted(idx.root.glob('*.jsonl'), reverse=True):
        idx.scan_file(p)
dur = time.perf_counter() - t0
stop.set(); th.join()
late.sort()
print(f"{which}: {dur:.2f} s; ticker lateness p50 {statistics.median(late)*1000:.1f} ms, "
      f"p99 {late[int(len(late)*0.99)]*1000:.1f} ms, max {late[-1]*1000:.0f} ms, "
      f"over 50 ms: {sum(1 for x in late if x > 0.05)}")
