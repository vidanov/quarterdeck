#!/bin/sh
# The AGENTS.md dev setup (start.sh) with two counters for roadmap section 1:
# a `tmux` shim first on PATH that logs every tmux call the backend makes, and
# the backend and Vite output with an epoch timestamp on every line.
#   build/measure/runs/tmux.log  "<epoch> <tmux subcommand>"
#   build/measure/runs/dev.log   "<epoch> <line>" (uvicorn's access log included)
# Then open the page with probe.py and count with count.py.
set -e
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
M="$ROOT/build/measure"
mkdir -p "$M/shim" "$M/runs"
TMUX_BIN=$(command -v tmux)
cat > "$M/shim/tmux" <<SHIM
#!/bin/zsh -f
zmodload zsh/datetime
a=("\$@"); [[ "\$a[1]" == "-f" ]] && a=("\${(@)a[3,-1]}")
print -r -- "\$EPOCHREALTIME \$a[1]" >> "$M/runs/tmux.log"
exec "$TMUX_BIN" "\$@"
SHIM
chmod +x "$M/shim/tmux"
cd "$ROOT"
export PATH="$M/shim:$PATH"
./start.sh 2>&1 | perl -MTime::HiRes=time -ne '$|=1; printf "%.3f %s", time, $_' | tee -a "$M/runs/dev.log"
