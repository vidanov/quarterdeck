"""Run Quarterdeck against made-up sessions, for screenshots and videos.

    venv/bin/python scripts/demo/run_demo.py [--port 19461] [--home /tmp/qd-demo]

Everything happens under a separate HOME: the backend reads the demo sessions
written by `seed.py` and keeps its state in `<home>/.osa-kiro`. Your own
sessions, settings, keychain and tmux server are not touched:

- HOME points at the demo folder before the backend is imported, so every path
  in `backend/config.py` resolves there.
- TMUX_TMPDIR gives the backend its own tmux server, and
  QUARTERDECK_ADOPT_LIMIT=0 makes it adopt nothing.
- The keychain helpers are replaced with an in-memory dict and the local token
  is empty, so the loopback API needs no token. Bind is 127.0.0.1 only.
- The summary worker cannot start kiro-cli, so nothing spends credits.

Open http://127.0.0.1:<port>/ once it is up. Build the frontend first
(`npm --prefix frontend run build`); the backend serves `frontend/dist`.
"""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=19461)
    ap.add_argument("--home", default="/tmp/qd-demo")
    args = ap.parse_args()

    home = Path(args.home)
    home.mkdir(parents=True, exist_ok=True)
    (home / "tmux").mkdir(exist_ok=True)
    os.environ["HOME"] = str(home)
    os.environ["TMUX_TMPDIR"] = str(home / "tmux")
    os.environ["QUARTERDECK_ADOPT_LIMIT"] = "0"
    os.environ["DECK_PORT"] = str(args.port)
    os.environ.pop("DECK_DEV", None)

    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(Path(__file__).parent))
    import seed
    seed.write(home, running_pid=os.getpid())

    from backend import auth
    fake_kc: dict[str, str] = {}
    auth._keychain_read = lambda account: fake_kc.get(account, "")
    auth._keychain_write = lambda account, value: fake_kc.__setitem__(account, value) or True
    auth._keychain_delete = lambda account: fake_kc.pop(account, None)
    auth.read_local_token = lambda: ""
    auth.ensure_local_token = lambda: ""

    from backend import acp_worker

    def _no_worker():
        raise RuntimeError("summary worker is off in the demo")
    acp_worker._spawn = _no_worker

    from backend import api
    if hasattr(api, "ensure_local_token"):
        api.ensure_local_token = lambda: ""
    if hasattr(api, "read_local_token"):
        api.read_local_token = lambda: ""

    import uvicorn
    print(f"[demo] HOME={home}  http://127.0.0.1:{args.port}/")
    uvicorn.run(api.app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
