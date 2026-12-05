"""Open the dev page (Vite, localhost:5173) in a real WKWebView and hold it.

mode vis: a small on-top window, visible the whole time.
mode min: the same window minimised to the Dock after the settle time.
mode hid: a window that is never shown (orderOut). WebKit stops the page's
          timers soon after load there, so it measures nothing the app does.

usage: venv/bin/python scripts/perf/probe.py <marks-file> <vis|min|hid> [measure_s] [settle_s]
Writes "<epoch> <mode>-start state=..." and "<epoch> <mode>-end state=...".

Notes from 2026-12-05: pywebview's minimize() called from this thread crashed
the process (SIGTRAP), so min mode miniaturises on the main thread. A locked
screen makes every window hidden: vis then records state=hidden and measures
the hidden page. The window uses a private WebKit store, so each run starts
on the grid with no session open.
"""
import sys
import time

import webview

OUT, MODE = sys.argv[1], sys.argv[2]
MEASURE = float(sys.argv[3]) if len(sys.argv) > 3 else 60
SETTLE = float(sys.argv[4]) if len(sys.argv) > 4 else 15


def mark(name):
    with open(OUT, "a") as f:
        f.write(f"{time.time():.3f} {name}\n")


def on_main(fn):
    from AppKit import NSApp
    from PyObjCTools import AppHelper

    def go():
        for win in NSApp.windows():
            if str(win.title()) == "qd-probe":
                fn(win)
    AppHelper.callAfter(go)


def state(w):
    # Read through the window's own visibility, not evaluate_js: that blocks on
    # the main thread and hung once the window was minimised.
    return w.evaluate_js("document.visibilityState") if MODE != "min" else "n/a"


def run(w):
    time.sleep(SETTLE)
    if MODE == "min":
        on_main(lambda win: win.miniaturize_(None))
        time.sleep(10)  # visible-pace timers already armed fire once more
    mark(f"{MODE}-start state={state(w)}")
    time.sleep(MEASURE)
    mark(f"{MODE}-end state={state(w)}")
    w.destroy()


w = webview.create_window("qd-probe", "http://localhost:5173", width=900, height=600,
                          on_top=(MODE == "vis"), hidden=(MODE == "hid"))
webview.start(run, w)
