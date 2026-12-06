#!/bin/bash
# Install a built Quarterdeck.app in place of the installed one.
#
#   scripts/install-app.sh SRC_APP [DEST_APP]
#
# DEST_APP defaults to /Applications/Quarterdeck.app. build-app.sh --install
# calls this with dist/Quarterdeck.app.
#
# Environment:
#   QUARTERDECK_REBUILD_FROM_APP=1  set by POST /api/build/rebuild, which runs
#       this from inside the app it is about to quit. All output then goes to
#       QUARTERDECK_REBUILD_LOG (default ~/.osa-kiro/logs/rebuild-<time>.log)
#       before the quit, and the new app is opened at the end.
#   QUARTERDECK_APP_CONTROL  a program called as `<it> quit|wait-gone|open DEST`
#       in place of osascript and open. Tests use it to stand in for the app.
#
# Why the log file: on 2026-12-06 the app ran build-app.sh --install with its
# output on a pipe the app read. Quitting the app closed that pipe, the next
# echo died of SIGPIPE, and the script ended before rm and ditto: the app was
# gone and nothing was installed. Ignoring SIGPIPE does not help under set -e,
# because echo then fails with EPIPE and set -e ends the script just the same.
# Output must stop going to the app before the app quits.
set -euo pipefail

SRC="${1:?usage: install-app.sh SRC_APP [DEST_APP]}"
DEST="${2:-/Applications/Quarterdeck.app}"
NAME="$(basename "$DEST" .app)"
DEST_DIR="$(dirname "$DEST")"
# Next to DEST so the final step is a rename on the same volume. No .app
# suffix, so LaunchServices does not register a second Quarterdeck.
STAGE="$DEST_DIR/.$NAME-installing"
OLD="$DEST_DIR/.$NAME-previous"
FROM_APP="${QUARTERDECK_REBUILD_FROM_APP:-0}"
QUIT_WAIT_S=30

if [ ! -d "$SRC/Contents" ]; then
    echo "❌ $SRC is not an app bundle"
    exit 1
fi

# Whether the app still runs. LaunchServices answers for the GUI app only, not
# for helpers started from the same binary (the scan worker ends with the app).
# When osascript cannot answer, look for the app's own process: its executable
# under DEST/Contents/MacOS with no arguments (helpers carry arguments).
app_running() {
    local answer
    answer="$(osascript -e "application \"$NAME\" is running" 2>/dev/null || true)"
    case "$answer" in
        true) return 0 ;;
        false) return 1 ;;
    esac
    pgrep -f "^$DEST/Contents/MacOS/[^ ]*\$" >/dev/null
}

app_ctl() {
    if [ -n "${QUARTERDECK_APP_CONTROL:-}" ]; then
        "$QUARTERDECK_APP_CONTROL" "$@"
        return
    fi
    case "$1" in
        quit)
            osascript -e "quit app \"$NAME\"" 2>/dev/null || true ;;
        wait-gone)
            local i
            for ((i = 0; i < QUIT_WAIT_S; i++)); do
                app_running || return 0
                sleep 1
            done
            return 1 ;;
        open)
            open "$2" ;;
    esac
}

# 1. Copy while the old app still runs. A failed copy leaves it untouched.
#    `ditto` keeps the bundle's symlinks and code signature; `cp -r` does not.
echo "  → Copying the new build next to $DEST..."
rm -rf "$STAGE" "$OLD"
if ! ditto "$SRC" "$STAGE"; then
    rm -rf "$STAGE"
    echo "❌ Could not copy $SRC next to $DEST. The installed app is unchanged."
    exit 1
fi

# 2. Stop writing to the app before quitting it.
if [ "$FROM_APP" = "1" ]; then
    LOG="${QUARTERDECK_REBUILD_LOG:-$HOME/.osa-kiro/logs/rebuild-$(date +%Y%m%d-%H%M%S).log}"
    mkdir -p "$(dirname "$LOG")"
    # Fail here, while the page still reads this output, if the log cannot
    # be written.
    : >>"$LOG"
    echo "  → Quitting $NAME to install. The rest of this output goes to $LOG"
    # The route ends the page's stream on this line (backend/api.py
    # _REBUILD_QUITTING), so the page shows the result before the app quits.
    echo "__QUITTING__"
    exec >>"$LOG" 2>&1 </dev/null
    # Give the page a moment to receive the line above.
    sleep 1
fi

# 3. Quit. Replacing the bundle of a running app leaves it running from a
#    directory that no longer exists.
echo "  → Quitting a running $NAME, if any..."
QUIT=1
relaunch() {
    local status=$?
    if [ "$FROM_APP" = "1" ] && [ "${QUIT:-0}" = "1" ] && [ -d "$DEST" ]; then
        echo "  → Opening $DEST..."
        app_ctl open "$DEST" || echo "⚠️  could not open $DEST: open it from Finder"
    fi
    exit "$status"
}
# On failure too: the old app is put back below, and the user who clicked
# Rebuild should get an app back either way.
trap relaunch EXIT
app_ctl quit
if ! app_ctl wait-gone "$DEST"; then
    # Swapping now would leave it running from a deleted bundle.
    rm -rf "$STAGE"
    echo "❌ $NAME still runs ${QUIT_WAIT_S}s after the quit. Not installing."
    echo "   Quit it, then run: scripts/install-app.sh $SRC $DEST"
    exit 1
fi
sleep 1

# 4. Swap. Replace rather than merge, so nothing from the previous build
#    survives (a stale snapshots.json from an older layout did once).
echo "  → Installing to $DEST..."
if [ -e "$DEST" ]; then
    mv "$DEST" "$OLD"
fi
if ! mv "$STAGE" "$DEST"; then
    echo "❌ Could not move the new build into place; putting the old one back"
    [ -e "$OLD" ] && mv "$OLD" "$DEST"
    exit 1
fi
rm -rf "$OLD"

# 5. Clear the WKWebView JS cache so the new bundle's JS is not masked by a
#    cached version of the old one. Without this, relaunching after an install
#    can show the previous build's behaviour until the cache expires.
echo "  → Clearing WKWebView cache..."
for CACHE_DIR in \
    "$HOME/Library/Caches/com.vidanov.quarterdeck" \
    "$HOME/Library/Caches/Quarterdeck" \
    "$HOME/Library/WebKit/com.vidanov.quarterdeck" \
    "$HOME/Library/WebKit/Quarterdeck"; do
    if [ -d "$CACHE_DIR" ]; then
        find "$CACHE_DIR" -name "*.js" -delete 2>/dev/null || true
        find "$CACHE_DIR" -name "*.sqlite*" -delete 2>/dev/null || true
    fi
done

# PyInstaller also emits an onedir build next to the bundle, and a copy of
# *that* in /Applications is a working Quarterdeck with no Info.plist, so it
# takes port 19418 while having no bundle identity: the running-instance lookup
# cannot see it and the next launch shows a port-clash alert instead of raising
# the window. Found exactly that.
if [ -d "$DEST_DIR/$NAME" ] && [ ! -d "$DEST_DIR/$NAME/Contents" ]; then
    echo ""
    echo "⚠️  $DEST_DIR/$NAME (no .app) also exists: the onedir build. It will"
    echo "   fight this one for port 19418 and cannot be brought to the front,"
    echo "   because it has no bundle identity. Remove it:  rm -rf $DEST_DIR/$NAME"
fi
echo "✅ Installed. Remote serving runs in its own process, so restart it"
echo "   from Settings → Remote access to pick up backend changes."
if [ "$FROM_APP" != "1" ]; then
    echo "   Open it: open $DEST"
fi
