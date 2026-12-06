#!/bin/bash
# Build Quarterdeck as a native macOS .app bundle
#   --install   replace /Applications/Quarterdeck.app with the build
#               (scripts/install-app.sh; see there for running it from the app)
set -e
cd "$(dirname "$0")"

INSTALL=0
[ "${1:-}" = "--install" ] && INSTALL=1

echo "🔨 Building Quarterdeck.app..."

# Step 1: Build frontend
echo "  → Building frontend..."
cd frontend
npm run build
# Copy static assets that Vite doesn't include automatically (served under /app/)
cp -f public/icon-32.png dist/icon-32.png 2>/dev/null || true
cd ..

# Step 2: Ensure icon exists
if [ ! -f icon.icns ]; then
    echo "  → Generating app icon..."
    ./generate-icon.sh
fi

# Step 2.5: Write build stamp (git sha, dirty flag, source hash)
echo "  → Writing build stamp..."
python3 - <<'PYSTAMP'
import json, hashlib, subprocess, datetime, os, pathlib

def run(cmd):
    return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL).strip()

git_sha   = run(["git", "rev-parse", "HEAD"])
git_short = run(["git", "rev-parse", "--short", "HEAD"])
git_branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
dirty_out = run(["git", "status", "--porcelain"])
dirty = bool(dirty_out)

# Hash backend/*.py and frontend/src/** content
def source_hash(patterns):
    h = hashlib.sha256()
    files = []
    for p in patterns:
        files += sorted(pathlib.Path(".").glob(p))
    for f in files:
        try:
            h.update(f.read_bytes())
        except Exception:
            pass
    return h.hexdigest()[:16]

stamp = {
    "built_at":      datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "git_sha":       git_sha,
    "git_short":     git_short,
    "git_branch":    git_branch,
    "dirty":         dirty,
    "dirty_files":   dirty_out.splitlines() if dirty else [],
    "source_hashes": {
        "backend":      source_hash(["backend/*.py"]),
        "frontend_src": source_hash(["frontend/src/**/*.jsx", "frontend/src/**/*.js",
                                     "frontend/src/**/*.css"]),
    },
}

stamp_json = json.dumps(stamp, indent=2)

# Write into the source tree so PyInstaller bundles it. /api/health/build reads
# the copy next to backend/api.py, so each .app reports the build it was made
# from. There is no copy in ~/.osa-kiro: it would be shared by every checkout
# that builds, and the last build anywhere would overwrite it.
(pathlib.Path("backend") / "build-stamp.json").write_text(stamp_json)

print(f"     sha={git_short}  dirty={dirty}  backend={stamp['source_hashes']['backend']}  frontend={stamp['source_hashes']['frontend_src']}")
PYSTAMP

# Step 3: Activate venv and run PyInstaller
echo "  → Packaging with PyInstaller..."
source venv/bin/activate
pyinstaller Quarterdeck.spec --noconfirm --clean

# Step 4: Report
APP_PATH="dist/Quarterdeck.app"
if [ -d "$APP_PATH" ]; then
    SIZE=$(du -sh "$APP_PATH" | cut -f1)
    echo ""
    echo "✅ Built: $APP_PATH ($SIZE)"
    echo "   Run:     open $APP_PATH"
    echo "   Install: ./build-app.sh --install   (or: scripts/install-app.sh $APP_PATH)"
    echo ""
    echo "   Do not use 'cp -r' into an existing install: it follows symlinks,"
    echo "   and this bundle has them (Python.framework/Versions/Current, the"
    echo "   Resources cross-links), so cp tries to copy a directory onto a"
    echo "   symlink and reports 'Not a directory' for each one. It also leaves"
    echo "   files from the previous build behind. Replace the bundle instead."
    echo ""
    echo "Requires tmux and kiro-cli on PATH (brew install tmux)."
    echo "On first run macOS will ask to allow controlling Finder/Terminal —"
    echo "that is used for the default directory and terminal hand-off only."
    # The install comes last: run from the app, it quits the app that reads
    # this output (see scripts/install-app.sh).
    if [ "$INSTALL" = "1" ]; then
        if [ -n "${QUARTERDECK_REBUILD_SHA:-}" ]; then
            # POST /api/build/rebuild checked that this checkout was a clean
            # main at this commit before it started the build. Check again:
            # another session may have switched branch or edited files while
            # the build ran, and then the bundle holds a mix.
            NOW_SHA=$(git rev-parse HEAD)
            NOW_BRANCH=$(git rev-parse --abbrev-ref HEAD)
            NOW_DIRTY=$(git --no-optional-locks status --porcelain)
            if [ "$NOW_SHA" != "$QUARTERDECK_REBUILD_SHA" ] || [ "$NOW_BRANCH" != "main" ] || [ -n "$NOW_DIRTY" ]; then
                echo "❌ The checkout changed during the build. Not installing."
                echo "   Started at main ${QUARTERDECK_REBUILD_SHA:0:7}, now $NOW_BRANCH ${NOW_SHA:0:7}."
                if [ -n "$NOW_DIRTY" ]; then
                    echo "   Uncommitted changes:"
                    printf '%s\n' "$NOW_DIRTY" | head -10 | sed 's/^/     /'
                fi
                exit 1
            fi
        fi
        scripts/install-app.sh "$APP_PATH"
    fi
else
    echo "❌ Build failed — no .app produced"
    exit 1
fi
