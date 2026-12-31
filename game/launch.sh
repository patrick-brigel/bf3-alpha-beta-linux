#!/bin/bash
# In-container launcher: runs one role of the BF3 alpha/beta stack.
#
#   alpha-server | beta-server | alpha-client | beta-client
#   alpha-ready  | beta-ready     wait until the server in here can be joined
set -uo pipefail

ROLE="${1:-}"

# --- settings, from ~/.config/bf3/bf3.env and the unit ------------------------
BLAZE_IP="${BLAZE_IP:-127.0.0.1}"        # where the backend is
LOGIN_TOKEN="${LOGIN_TOKEN:-Player1}"    # the player's name
LOGIN_HOST="${LOGIN_HOST:-}"             # machine appended to it
GAME_ID="${GAME_ID:-1}"                  # 1 = any running game; or a GameID
SERVER_ID="${SERVER_ID:-1}"              # 2, 3, ... for more servers side by side
SERVER_NAME="${SERVER_NAME:-BF3 server}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"     # unset = no RCON password is configured
BF3_LEVEL="${BF3_LEVEL:-}"               # beta only, as the alpha has one map
BF3_GAMEMODE="${BF3_GAMEMODE:-}"
BF3_GAME_REPORTS="${BF3_GAME_REPORTS:-1}"      # 0 = the beta server records no stats
BF3_ALL_UNLOCKS="${BF3_ALL_UNLOCKS:-0}"  # 1 = hand out every unlock, ignoring the career
BF3_SCORE_FACTOR="${BF3_SCORE_FACTOR:-25}"     # beta only: multiplies every score awarded
BF3_CLIENT_EXTRA="${BF3_CLIENT_EXTRA:-}"  # extra settings for the beta client
# ------------------------------------------------------------------------------

# Only configured when a password is given.  A default would ship every
# unconfigured server with the same published password, and RCON is what
# kicks, bans and changes the map.
ADMIN_ARGS=()
[ -n "$ADMIN_PASSWORD" ] && ADMIN_ARGS=(+admin.password "$ADMIN_PASSWORD")

# The name the game shows and the account the client logs into: username plus
# the machine it plays from, so two people both called "patrick" get two
# careers instead of sharing one.
PLAYER_NAME="$LOGIN_TOKEN${LOGIN_HOST:+@$LOGIN_HOST}"

# /data holds the wine prefixes and the Vulkan driver's shader cache.
export HOME=/data/home
mkdir -p "$HOME"

# Quiet by default.  Set WINEDEBUG (e.g. "+seh,+debugstr") for wine's tracing.
export WINEDEBUG="${WINEDEBUG:--all}"

# Load wine's own dinput8, not the patcher beside each exe.  Its job, pointing
# EA's redirector hostname at the local Blaze server, is done by /etc/hosts.
# The image's DLLs are native ones.  Without mscoree a new prefix does not ask
# for wine-mono, which nothing here needs.
export WINEDLLOVERRIDES="dinput8=b;d3d11,d3d10core,dxgi,d3dcompiler_43=n;mscoree=${WINEDLLOVERRIDES:+;$WINEDLLOVERRIDES}"

# Clients draw through Wayland.  A server draws nothing, but it creates a window
# and waits for it; wine's null driver gives it one without any display.
case "$ROLE" in *-client) GRAPHICS_DRIVER=wayland ;; *) GRAPHICS_DRIVER=null ;; esac

# Treats every weapon, attachment and rank as owned and ignores the stored
# career.  Off by default, so unlocks come from what round reports write.
case "$BF3_ALL_UNLOCKS" in 1) ALL_UNLOCKS=true ;; *) ALL_UNLOCKS=false ;; esac

log() { echo "[launch] $*"; }

# SERVER_ID keys everything two servers would otherwise share: the wine
# prefix, the instance directory and the ports.  Server 1 keeps the plain
# names.
case "$SERVER_ID" in 1) SUFFIX="" ;; *) SUFFIX="-$SERVER_ID" ;; esac
INSTANCE="Instance$SUFFIX"
SERVER_NAME="$SERVER_NAME${SUFFIX:+ $SERVER_ID}"

game_wanted() {
    # GameID 1 asks the backend for any running game of this build.  Real
    # games are numbered from 2; asking for one that is not up is refused
    # rather than redirected elsewhere.
    case "$GAME_ID" in 1|"") printf 'matchmaking' ;;
    *) printf 'GameID %s' "$GAME_ID" ;; esac
}

game_port() {  # game_port <alpha|beta>
    # Two apart: the server binds <port> for the game and <port>+1 to answer
    # server queries (-Server.QueryPortOffset 1).
    local base
    case "$1" in alpha) base=25100 ;; *) base=25200 ;; esac
    printf '%s' "$(( base + (SERVER_ID - 1) * 2 ))"
}

wait_blaze() {
    local i
    log "Waiting for the Blaze backend at $BLAZE_IP..."
    for ((i = 0; i < 60; i++)); do
        (exec 3<>"/dev/tcp/$BLAZE_IP/42127") 2>/dev/null && return 0
        sleep 1
    done
    log "ERROR: no backend at $BLAZE_IP:42127.  Is it still running there?"
    log "       If not, run ./bf3 stop and start again."
    return 1
}

# Run by the unit's ExecStartPost, inside the server's container.  The server
# can be joined a little after it binds its game port.  systemd sets the limit.
wait_ready() {  # wait_ready <alpha|beta>
    local port
    port="$(printf ':%04X ' "$(game_port "$1")")"
    until grep -q "$port" /proc/net/udp /proc/net/udp6 2>/dev/null; do sleep 1; done
    sleep 15
}

TAIL_PID=""
WINE_PID=""
# Run the game and keep a pid we can signal.  Podman signals PID 1 only, and
# that is this shell: with wine in the foreground nothing forwards the stop, so
# every stop ran its full timeout then SIGKILLed the game mid-write.
run_game() {
    "$@" &
    WINE_PID=$!
    trap 'kill "$WINE_PID" 2>/dev/null' TERM INT
    wait "$WINE_PID"
    local status=$?
    stop_runtime_log
    return "$status"
}

# -- the server's own log, in the container log ----------------------------
# BF3 writes its runtime log to the instance directory and mirrors it into a
# window nobody can see headless.  Tailing it to stdout is what makes
# `podman logs` show what the server thinks is happening, rather than only
# the few lines this script prints.
tail_runtime_log() {
    local dir="$1"
    # Each run writes a new file with a timestamp in its name, so follow the
    # one that appears after this point.  Taking the newest that already
    # exists follows the previous run's log and looks convincingly live.
    local marker="/tmp/.bf3-runtimelog-marker.$$"
    : > "$marker"
    (
        local f="" waited=0
        while [ "$waited" -lt 150 ]; do
            f="$(find "$dir" -maxdepth 1 -name 'RuntimeLog_*.log' -newer "$marker" \
                 2>/dev/null | sort | tail -1)"
            [ -n "$f" ] && break
            sleep 0.2; waited=$((waited + 1))
        done
        rm -f "$marker"
        # The Alpha Trial server is a Retail build and writes none, so
        # giving up quietly is normal here.
        [ -n "$f" ] || exit 0
        exec tail -n +1 -F "$f" 2>/dev/null
    ) &
    TAIL_PID=$!
}

stop_runtime_log() {
    [ -n "${TAIL_PID:-}" ] || return 0
    kill "$TAIL_PID" 2>/dev/null
    TAIL_PID=""
}

# Pick the wine prefix, create it if new, and move into the game directory.
# Client prefixes are per player: two clients in one prefix share a wineserver
# and the game's single-instance lock, so the second exits immediately.
use_prefix() {  # use_prefix <prefix name> <game directory>
    local name="$1"
    case "$name" in
    *-client) name="$name-$LOGIN_TOKEN" ;;
    *-server) name="$name$SUFFIX" ;;
    esac
    export WINEPREFIX="/data/prefixes/$name"
    mkdir -p "$WINEPREFIX"
    ensure_prefix
    cd "/bf3/$2" || exit 1
    [ -f .installed ] || {
        log "ERROR: $2 is not installed.  Run ./bf3 install."
        exit 1
    }
}

# Create the wine prefix if it is new, and bring it up to date with the image.
ensure_prefix() {
    local system32="$WINEPREFIX/drive_c/windows/system32"
    # Prefixes were 64-bit once, which this wine refuses.  What the game saved
    # is under users; the rest is made again.
    if grep -qs '^#arch=win64' "$WINEPREFIX/system.reg"; then
        log "Replacing the 64-bit wine prefix; saved settings are kept..."
        find "$WINEPREFIX" -mindepth 1 -maxdepth 1 ! -name drive_c -exec rm -rf {} +
        find "$WINEPREFIX/drive_c" -mindepth 1 -maxdepth 1 ! -name users -exec rm -rf {} +
    fi
    if [ ! -f "$WINEPREFIX/system.reg" ]; then
        log "Creating wine prefix $WINEPREFIX (one-time)..."
        wineboot -u >/dev/null 2>&1 || log "WARNING: wineboot reported an error"
        wineserver -w
    fi
    # DXVK, which is Direct3D 11 on Vulkan, and the shader compiler.
    cp /usr/local/lib/bf3/*.dll "$system32/" || log "WARNING: could not install DXVK"
    # wine reads its display driver from the registry, once, when its desktop
    # starts.  The desktop that set this up has the wrong one, so it has to go.
    if ! grep -q "^\"Graphics\"=\"$GRAPHICS_DRIVER\"" "$WINEPREFIX/user.reg" 2>/dev/null; then
        wine reg add 'HKCU\Software\Wine\Drivers' /v Graphics /d "$GRAPHICS_DRIVER" /f \
            >/dev/null 2>&1
        wineserver -k
        wineserver -w
    fi
}

# Wine takes one game pixel for one desktop unit unless it knows the scale, so
# at 175% the window is enlarged and fullscreen runs off the screen.  Wine has
# one scale for all monitors; use that of the one at 0,0, its primary.
match_desktop_scale() {
    local dpi
    dpi="$(wayland-info 2>/dev/null | tr -d , | awk '
        $1 == "interface:"     { id = $NF }
        $1 == "output:"        { id = $2 }
        $1 == "logical_x:"     { x[id] = $2; y[id] = $4 }
        $1 == "logical_width:" { logical[id] = $2 + $4 }
        $1 == "width:"         { size = $2 + $5 }
        $1 == "flags:" && /current/ { mode[id] = size }
        END { for (id in logical) if (x[id] == 0 && y[id] == 0 && mode[id])
                  { printf "%.0f", 96 * mode[id] / logical[id]; exit } }')"
    wine reg add 'HKCU\Control Panel\Desktop' /v LogPixels /t REG_DWORD \
        /d "${dpi:-96}" /f >/dev/null 2>&1
    # The game does not say it is DPI-aware, so wine would enlarge its window.
    wine reg add 'HKLM\Software\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\bf3.exe' \
        /v dpiAwareness /t REG_DWORD /d 1 /f >/dev/null 2>&1
    # The scale is read when the wineserver starts, so the game needs a new one.
    wineserver -k
}

run_alpha_server() {
    use_prefix alpha-server "BF3 Alpha Trial"
    local port
    port="$(game_port alpha)"
    mkdir -p "$INSTANCE"
    log "Starting Alpha Trial server '$SERVER_NAME' (id $SERVER_ID) on port $port (blaze: ${BLAZE_IP}:10071)"
    [ -n "$ADMIN_PASSWORD" ] || log "No ADMIN_PASSWORD set, so RCON has no password configured."
    tail_runtime_log "$PWD/$INSTANCE"
    run_game wine bf3.exe \
        -serverInstancePath "Z:\\bf3\\BF3 Alpha Trial\\$INSTANCE" \
        "-blazeip${BLAZE_IP}:10071" -patchSSL \
        -Server.ServerName "$SERVER_NAME" \
        -GamePort "$port" -Network.ServerPort "$port" \
        "${ADMIN_ARGS[@]}" \
        -BFServer.PingSite ams -Region EU \
        -server -platform win32 -super layout.toc \
        -level Levels/MP_Subway/MP_Subway \
        -Game.DefaultLayerInclusion GameMode=RushLarge0 \
        -Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS"
}

cfg_set() {  # cfg_set <setting> <value> -- rewrite its line in the server's cfg
    sed -i "s|^-$1 .*|-$1 $2|" "$CFG.$SERVER_ID"
}

run_beta_server() {
    use_prefix beta-server "BF3 Open Beta Servers"
    local port
    port="$(game_port beta)"
    mkdir -p "$INSTANCE"
    # Level/gamemode for the beta server come from this file.  It is written
    # from the original every time, so that clearing a setting brings the
    # build's default back.
    CFG=Scripts/Win32Game.cfg
    [ -f "$CFG.orig" ] || cp "$CFG" "$CFG.orig"
    cp "$CFG.orig" "$CFG.$SERVER_ID"
    [ -n "$BF3_LEVEL" ] && cfg_set level "$BF3_LEVEL"
    [ -n "$BF3_GAMEMODE" ] && cfg_set Game.DefaultLayerInclusion "GameMode=$BF3_GAMEMODE"
    # Round results are the only thing that writes a stat, so with reports
    # disabled a career never moves.
    local disable_reports=true
    [ "$BF3_GAME_REPORTS" = "1" ] && disable_reports=false
    cfg_set Blaze.DisableGameReports "$disable_reports"
    # The cfg sets AllUnlocksAlwaysUnlocked twice and the command line does
    # not override it, so both copies are rewritten.
    cfg_set Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS"
    # "Modifier that is multiplied with all scores", the build's own words.
    # It ships at 2, and careers advance on those scores.
    cfg_set PointSystem.PointsMultiplier "$BF3_SCORE_FACTOR"
    mv "$CFG.$SERVER_ID" "$CFG"
    log "Round reporting: $([ "$disable_reports" = false ] && echo enabled || echo disabled)"
    log "Score multiplier: ${BF3_SCORE_FACTOR}x"
    # -BFServer.PingSite, not -PingSite: the short form binds nothing and the
    # setting keeps its default of "gva", which this build rejects.
    log "Starting Open Beta server '$SERVER_NAME' (id $SERVER_ID) on port $port (blaze: ${BLAZE_IP}:10041)"
    [ -n "$ADMIN_PASSWORD" ] || log "No ADMIN_PASSWORD set, so RCON has no password configured."
    tail_runtime_log "$PWD/$INSTANCE"
    run_game wine BF.Main_Win32_Final_server.exe \
        -serverInstancePath "Z:\\bf3\\BF3 Open Beta Servers\\$INSTANCE" \
        "-blazeip${BLAZE_IP}:10041" -patchSSL \
        -Server.ServerName "$SERVER_NAME" \
        -GamePort "$port" -Network.ServerPort "$port" \
        "${ADMIN_ARGS[@]}" \
        -BFServer.PingSite ams -Region EU \
        -Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS"
}

run_alpha_client() {
    use_prefix alpha-client "BF3 Alpha Trial"
    match_desktop_scale
    log "Starting Alpha Trial client as '$PLAYER_NAME' joining $(game_wanted) via ${BLAZE_IP}"
    run_game wine bf3.exe \
        -super layout.toc -skipFastLevelLoad 1 \
        -VeniceOnline.EnableSnowroller 1 \
        -loginToken "$PLAYER_NAME" \
        -requestState State_ClaimReservation \
        -Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS" \
        -requestStateParams "<data putinsquad=\"true\" gameid=\"$GAME_ID\" personaref=\"2\"></data>"
}

run_beta_client() {
    use_prefix beta-client "BF3 Open Beta Client"
    match_desktop_scale
    log "Starting Open Beta client as '$PLAYER_NAME' joining $(game_wanted) via ${BLAZE_IP}"
    wine /usr/local/lib/bf3/restore.exe &
    # BF3_CLIENT_EXTRA is deliberately unquoted: it is a list of settings
    # ("-Game.TimeBeforeSpawnIsAllowed 0"), and the engine wants them as
    # separate arguments.
    # shellcheck disable=SC2086
    run_game wine bf3.exe \
        -webMode MP -Origin_NoAppFocus \
        -loginToken "$PLAYER_NAME" \
        -requestState State_ClaimReservation \
        -Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS" \
        $BF3_CLIENT_EXTRA \
        -requestStateParams "<data putinsquad=\"true\" gameid=\"$GAME_ID\" personaref=\"2\" levelmode=\"mp\"></data>"
}

case "$ROLE" in
*-server|*-client)
    wait_blaze || exit 1
    log "Unlocks: $([ "$ALL_UNLOCKS" = true ] \
        && echo 'all handed out (BF3_ALL_UNLOCKS=1)' \
        || echo 'earned from the career the backend keeps')"
    ;;
esac

case "$ROLE" in
alpha-server)  run_alpha_server ;;
beta-server)   run_beta_server ;;
alpha-client)  run_alpha_client ;;
beta-client)   run_beta_client ;;
*-ready)       wait_ready "${ROLE%-ready}" ;;
*)             log "unknown role '$ROLE'"; exit 2 ;;
esac
