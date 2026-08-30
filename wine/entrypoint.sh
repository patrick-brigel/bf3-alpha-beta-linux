#!/bin/bash
# In-container launcher: runs one role of the BF3 alpha/beta stack.
#
# All-in-one roles (start everything in the right order):
#   alpha | beta
# Individual roles:
#   alpha-server | beta-server | alpha-client | beta-client
# Utility:
#   shell | vulkan-check
set -uo pipefail

ROLE="${1:-help}"
shift || true

GAME_ROOT="${GAME_ROOT:-/bf3}"

# --- tunables (override with -e on podman run) ---------------------------------
BLAZE_IP="${BLAZE_IP:-127.0.0.1}"        # IP the blaze server binds/announces (max 15 chars)
LOGIN_TOKEN="${LOGIN_TOKEN:-Player1}"    # your username (auto-created on the blaze server)
LOGIN_HOST="${LOGIN_HOST:-}"             # machine appended to it; compose fills it in
GAME_ID="${GAME_ID:-1}"                  # 1 = matchmaking (any running game); or a GameID
SERVER_NAME="${SERVER_NAME:-BF3 server}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"     # unset = no RCON password is configured
# Only configured when a password is given.  A default would ship every
# unconfigured server with the same published password, and RCON is what
# kicks, bans and changes the map.
if [ -n "$ADMIN_PASSWORD" ]; then
    ADMIN_ARGS=(+admin.password "$ADMIN_PASSWORD")
else
    ADMIN_ARGS=()
fi
GAME_PORT="${GAME_PORT:-}"               # default: 25100 alpha / 25200 beta (query port is +1)
BF3_LEVEL="${BF3_LEVEL:-}"               # beta: Levels/MP_007/MP_007 or Levels/MP_Subway/MP_Subway
BF3_GAMEMODE="${BF3_GAMEMODE:-}"         # beta: ConquestLarge0 / RushLarge0 / TeamDeathmatch0 / ...
BF3_SERVER_WINDOW="${BF3_SERVER_WINDOW:-0}"  # 1 shows the server's own window
BF3_GAME_REPORTS="${BF3_GAME_REPORTS:-1}"      # 1 = let the beta server report round results
BF3_ALL_UNLOCKS="${BF3_ALL_UNLOCKS:-0}"  # 1 = hand out every unlock, ignoring the career
BF3_SCORE_FACTOR="${BF3_SCORE_FACTOR:-25}"     # beta only: multiplies every score awarded
SERVER_SETTLE="${SERVER_SETTLE:-15}"     # extra seconds after server port opens before client joins
SERVER_ID="${SERVER_ID:-1}"              # 2, 3, ... to run more servers side by side
BF3_CLIENT_EXTRA="${BF3_CLIENT_EXTRA:-}"  # extra settings for the game client
BF3_GRAPHICS_DRIVER="${BF3_GRAPHICS_DRIVER:-auto}"  # auto | wayland | x11
# -------------------------------------------------------------------------------

# The name the game shows and the account the client logs into: username plus
# the machine it plays from, so two people both called "patrick" get two
# careers instead of sharing one.  generate-env.sh composes it the same way;
# keep the two in step.
case "$LOGIN_TOKEN" in
*@*) PLAYER_NAME="$LOGIN_TOKEN" ;;       # already carries a machine
*)   PLAYER_NAME="$LOGIN_TOKEN${LOGIN_HOST:+@$LOGIN_HOST}" ;;
esac

# /data holds the wine prefixes and the winetricks download cache.
export HOME=/data/home
export XDG_DATA_HOME="$HOME/.local/share"
export XDG_CACHE_HOME="$HOME/.cache"
mkdir -p "$HOME"

# Quiet by default.  Set WINEDEBUG (e.g. "+seh,+debugstr") for wine's tracing.
export WINEDEBUG="${WINEDEBUG:--all}"
DXVK_VERSION="${DXVK_VERSION:-none}"     # set by the image; see wine/Containerfile

# Load wine's own dinput8, not the patcher beside each exe.  Its job, pointing
# EA's redirector hostname at the local Blaze server, is done by /etc/hosts.
export WINEDLLOVERRIDES="dinput8=b${WINEDLLOVERRIDES:+;$WINEDLLOVERRIDES}"

# wine reads its display driver from the registry, not the environment, so
# this is written into each prefix.  X11 is the fallback; the block below
# picks Wayland when the host has a socket to talk to, unless
# BF3_GRAPHICS_DRIVER names one.
GRAPHICS_DRIVER=x11

# Treats every weapon, attachment and rank as owned and ignores the stored
# career.  Off by default, so unlocks come from what round reports write.
case "$BF3_ALL_UNLOCKS" in 1) ALL_UNLOCKS=true ;; *) ALL_UNLOCKS=false ;; esac

log() { echo "[bf3-launch] $*"; }

# The game finds Blaze by resolving EA's redirector hostname.  Without the
# hosts entry it reaches the real EA and hangs, so check before starting.
require_blaze_host() {
    local host=gosredirector.ea.com resolved
    resolved="$(getent hosts "$host" | awk '{print $1; exit}')"
    [ "$resolved" = "$BLAZE_IP" ] && return 0
    log "ERROR: $host resolves to ${resolved:-nothing}, not $BLAZE_IP."
    log "       That name is how the game reaches the Blaze backend.  Run the"
    log "       container with --add-host $host:$BLAZE_IP"
    log "       (deploy/compose.yaml sets it for you)."
    return 1
}

# The engine starts a worker thread per hardware thread and crashes past 32
# of them (bf3.exe+0x31BEA).  wine counts CPUs from
# /sys/devices/system/cpu/online, which compose mounts a shorter file over.
warn_cpu_count() {
    local cpus
    cpus="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 0)"
    [ "$cpus" -le 16 ] && return 0
    log "WARNING: the game will see $cpus CPUs and is likely to crash ~20s in."
    log "         deploy/compose.yaml caps this by mounting a shorter"
    log "         /sys/devices/system/cpu/online (BF3_CPU_LIMIT)."
}

# SERVER_ID keys everything two servers would otherwise share: the wine
# prefix, the instance directory and the ports.  Server 1 keeps the plain
# names.
case "$SERVER_ID" in 1) SUFFIX="" ;; *) SUFFIX="-$SERVER_ID" ;; esac
INSTANCE="Instance$SUFFIX"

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
    [ -n "$GAME_PORT" ] && { printf '%s' "$GAME_PORT"; return; }
    local base
    case "$1" in alpha) base=25100 ;; *) base=25200 ;; esac
    printf '%s' "$(( base + (SERVER_ID - 1) * 2 ))"
}


# The host's Wayland socket, if compose mounted one.  Tested for being a
# socket rather than for the variable being set: when the host has no Wayland
# session, compose mounts /dev/null over this path, which exists but is not one.
WAYLAND_SOCK="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/${WAYLAND_DISPLAY:-wayland-0}"
[ -S "$WAYLAND_SOCK" ] || WAYLAND_SOCK=""

# Wayland wherever there is one to talk to.  wine's own driver is measured
# working for both builds, and then nothing here renders through X.
#
# BF3_GRAPHICS_DRIVER=x11 goes back through XWayland instead, and the reason
# to is the window frame: winewayland.drv requests no server-side decoration,
# so wine draws the titlebar itself and it comes up in the Win2000 look no
# window manager setting reaches.  Under X11 the window is the window
# manager's to decorate, so KDE puts a Breeze titlebar on it like any other
# window.  The cost is that the client is back to needing your X socket and
# cookie, which is what the Wayland default was for.
auto_graphics_driver() { [ -n "$WAYLAND_SOCK" ] && GRAPHICS_DRIVER=wayland; }
case "$BF3_GRAPHICS_DRIVER" in
x11)      GRAPHICS_DRIVER=x11 ;;
wayland)  GRAPHICS_DRIVER=wayland ;;
auto|"")  auto_graphics_driver ;;
*)  log "WARNING: BF3_GRAPHICS_DRIVER='$BF3_GRAPHICS_DRIVER' is not auto,"
    log "         wayland or x11.  Choosing one as if it were auto."
    auto_graphics_driver ;;
esac

wait_tcp() {  # wait_tcp <name> <port> <timeout_s>
    local name="$1" port="$2" timeout="$3" i
    log "Waiting for $name (port $port, up to ${timeout}s)..."
    for ((i = 0; i < timeout; i++)); do
        if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
            log "$name is up."
            return 0
        fi
        sleep 1
    done
    log "ERROR: $name did not open port $port within ${timeout}s"
    return 1
}

# -- the dedicated server's own display ------------------------------------
# The server draws nothing anyone looks at, but it still creates an 800x600
# window on startup and blocks until it has one: with no display its log stops
# at "Creating window with size 800x600" and it never registers a game.  So it
# gets a throwaway Xvfb inside the container, which is connected to nothing of
# yours.  This is the one thing here that still renders through X.
SERVER_ENV=()   # DISPLAY=..., only when the server draws through X
XVFB_PID=""
# Mesa on an Xvfb display has no DRI3 and says so twice.  Forcing software
# silences it, but only where there is no GPU node: with /dev/dri present
# (the all-in-one role mounts it for the client) Mesa refuses the override
# and warns about that instead.
SOFTWARE_GL=()
[ -e /dev/dri ] || SOFTWARE_GL=(LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe)
TAIL_PID=""
WINE_PID=""
ensure_server_display() {
    # Headless is the default and the reason the -server profiles need no
    # display from you at all.  It is also right in the all-in-one role, where
    # a session is mounted for the client: handing it to the server as well
    # only puts a console window on top of the game you wanted to look at.
    #
    # BF3_SERVER_WINDOW=1 asks for that window anyway, because the Alpha Trial
    # server is a Retail build that writes no log file -- measured: with the
    # Open Beta's logging flags bolted on its instance directory still holds
    # only serverid.dat, so the window is the only place that information
    # exists.  Then it draws the way the client does, on the same session.
    if [ "$BF3_SERVER_WINDOW" = "1" ]; then
        if [ "$GRAPHICS_DRIVER" = wayland ]; then
            log "Server display: the host's Wayland session, so its window shows."
            return 0
        fi
        if [ -n "${DISPLAY:-}" ]; then
            SERVER_ENV=(DISPLAY="$DISPLAY")
            log "Server display: $DISPLAY, so its window shows."
            return 0
        fi
        log "WARNING: BF3_SERVER_WINDOW=1 but no session is mounted here."
        log "         Use the alpha or beta profile rather than alpha-server."
    fi

    GRAPHICS_DRIVER=x11
    if ! command -v Xvfb >/dev/null 2>&1; then
        log "ERROR: no Xvfb in this image, so the server would stop at"
        log "       'Creating window' and never register.  Rebuild the image:"
        log "       podman compose build"
        return 1
    fi
    trap stop_server_display EXIT
    # Ten candidates, because the socket file does not prove a number is free:
    # an X server also binds the abstract socket @/tmp/.X11-unix/X<n>, which is
    # per network namespace, and everything here uses the host's.  Two servers
    # side by side would otherwise both pick 99 and the second would lose.
    local num=99 waited
    while [ "$num" -lt 109 ]; do
        Xvfb ":$num" -screen 0 800x600x24 -nolisten tcp >/dev/null 2>&1 &
        XVFB_PID=$!
        waited=0
        while [ "$waited" -lt 50 ]; do
            [ -e "/tmp/.X11-unix/X$num" ] && break
            kill -0 "$XVFB_PID" 2>/dev/null || break
            sleep 0.1; waited=$((waited + 1))
        done
        if [ -e "/tmp/.X11-unix/X$num" ] && kill -0 "$XVFB_PID" 2>/dev/null; then
            SERVER_ENV=(DISPLAY=":$num")
            log "Server display: private Xvfb :$num (your session is not here)."
            return 0
        fi
        stop_server_display
        num=$((num + 1))
    done
    log "ERROR: could not start Xvfb on :99-:108."
    return 1
}

# Run the game server and keep a pid we can signal.  Podman signals PID 1
# only, and that is this shell: with wine in the foreground nothing forwards
# the stop, so every `podman stop` ran its full timeout then SIGKILLed the
# server mid-write.
run_server_process() {
    "$@" &
    WINE_PID=$!
    trap 'kill "$WINE_PID" 2>/dev/null' TERM INT
    wait "$WINE_PID"
    local status=$?
    WINE_PID=""
    stop_runtime_log
    stop_server_display
    return "$status"
}

stop_server_display() {
    [ -n "$XVFB_PID" ] || return 0
    kill "$XVFB_PID" 2>/dev/null
    wait "$XVFB_PID" 2>/dev/null
    XVFB_PID=""
}

# -- the client's display --------------------------------------------------
# Wayland by default, and then there is no X server anywhere near the client:
# wine talks to the host compositor itself, which is measured working for both
# the Alpha Trial and the Open Beta.  That also means the container never
# needs your X socket and cookie, and a process holding those can read every
# keystroke you type into any window, screenshot the session and synthesise
# input.  On an X11 desktop there is no socket to find and it uses the X
# session compose mounts, exactly as before.
ensure_client_display() {
    if [ "$GRAPHICS_DRIVER" = wayland ]; then
        log "Display: the host's Wayland session ($WAYLAND_DISPLAY), through wine's own driver."
        return 0
    fi
    if [ -n "${DISPLAY:-}" ] && [ -e "/tmp/.X11-unix/X${DISPLAY#:}" ]; then
        log "Display: the host's X session $DISPLAY."
        return 0
    fi
    if [ -n "$WAYLAND_SOCK" ]; then
        log "ERROR: BF3_GRAPHICS_DRIVER=x11, but no X session was found here."
        log "       That path draws through XWayland, so the host needs one"
        log "       running.  Set BF3_GRAPHICS_DRIVER=auto to go back to"
        log "       wine's Wayland driver, which this session does have."
        return 1
    fi
    log "ERROR: no display to draw on: no Wayland socket is mounted here and"
    log "       no X session was found.  Run deploy/generate-env.sh from inside"
    log "       your desktop session, then start this again."
    return 1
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
        # No prefix here.  Every line already opens with "[UTC ...]", and
        # the all-in-one role pipes this through a sed that adds "[server] ".
        exec tail -n +1 -F "$f" 2>/dev/null
    ) &
    TAIL_PID=$!
}

stop_runtime_log() {
    [ -n "${TAIL_PID:-}" ] || return 0
    kill "$TAIL_PID" 2>/dev/null
    TAIL_PID=""
}

wait_udp() {  # wait_udp <name> <timeout_s> <port>... -- waits until any port is bound
    local name="$1" timeout="$2" i p pattern=""
    shift 2
    # Build the alternation once: this polls once a second for up to 15
    # minutes, and a grep per port per second adds up to thousands of forks.
    for p in "$@"; do
        pattern="${pattern:+$pattern|}$(printf ':%04X ' "$p")"
    done
    log "Waiting for $name (UDP port(s) $*, up to ${timeout}s)..."
    for ((i = 0; i < timeout; i++)); do
        if grep -qE "$pattern" /proc/net/udp /proc/net/udp6 2>/dev/null; then
            log "$name is up."
            return 0
        fi
        sleep 1
    done
    log "ERROR: $name did not bind any of UDP $* within ${timeout}s"
    return 1
}

# Pick the wine prefix, create it if new, and move into the game directory.
# Client prefixes are per player: two clients in one prefix share a wineserver
# and the game's single-instance lock, so the second exits immediately.
use_prefix() {  # use_prefix <prefix name> <game directory>
    local name="$1"
    case "$name" in
    *-client) name="$name-${BF3_PLAYER_SLUG:-$LOGIN_TOKEN}" ;;
    *-server) name="$name$SUFFIX" ;;
    esac
    export WINEPREFIX="/data/prefixes/$name"
    mkdir -p "$WINEPREFIX"
    ensure_prefix
    cd "$GAME_ROOT/$2" || {
        log "ERROR: $GAME_ROOT/$2 is not there.  Is its volume mounted?"
        exit 1
    }
}

# One-time setup per wine prefix, plus the display driver, which wine reads
# from the registry.  DXVK gives Direct3D 11 on Vulkan; without it the game
# falls back to wined3d on OpenGL.
ensure_prefix() {
    if [ ! -f "$WINEPREFIX/system.reg" ]; then
        log "Creating wine prefix $WINEPREFIX (one-time)..."
        wineboot -u >/dev/null 2>&1 || log "WARNING: wineboot reported an error"
    fi
    if [ ! -f "$WINEPREFIX/.dxvk-$DXVK_VERSION" ]; then
        log "Installing DXVK $DXVK_VERSION into $WINEPREFIX (one-time)..."
        if cp /opt/dxvk/x32/d3d11.dll /opt/dxvk/x32/d3d10core.dll \
              /opt/dxvk/x32/dxgi.dll "$WINEPREFIX/drive_c/windows/syswow64/" \
        && cp /opt/dxvk/x64/d3d11.dll /opt/dxvk/x64/d3d10core.dll \
              /opt/dxvk/x64/dxgi.dll "$WINEPREFIX/drive_c/windows/system32/"; then
            touch "$WINEPREFIX/.dxvk-$DXVK_VERSION"
        else
            log "WARNING: could not install DXVK; wined3d will be used instead"
        fi
    fi
    # Only override once the files exist: wine loads neither the native DLL
    # nor its own builtin if the override points at a missing file.
    [ -f "$WINEPREFIX/.dxvk-$DXVK_VERSION" ] \
        && export WINEDLLOVERRIDES="d3d11,d3d10core,dxgi=n;$WINEDLLOVERRIDES"
    wine reg add 'HKCU\Software\Wine\Drivers' /v Graphics /d "$GRAPHICS_DRIVER" /f \
        >/dev/null 2>&1
}

ensure_d3dcompiler() {
    # Native d3dcompiler_43 for the client prefixes: wine's built-in shader
    # reflection is a partial stub. One-time per prefix; cached in /data.
    if [ ! -f "$WINEPREFIX/.d3dcompiler_43_done" ]; then
        log "Installing native d3dcompiler_43 into $WINEPREFIX (one-time)..."
        if winetricks -q d3dcompiler_43; then
            touch "$WINEPREFIX/.d3dcompiler_43_done"
        else
            log "WARNING: winetricks d3dcompiler_43 failed, continuing without it"
        fi
    fi
}

# Each component gets its own wine prefix so they can run concurrently
# (also compatible with running them as separate containers).
run_alpha_server() {
    ensure_server_display || exit 1
    use_prefix alpha-server "BF3 Alpha Trial"
    ensure_d3dcompiler
    local port
    port="$(game_port alpha)"
    mkdir -p "$INSTANCE"
    log "Starting Alpha Trial server '$SERVER_NAME' (id $SERVER_ID) on port $port (blaze: ${BLAZE_IP}:10071)"
    [ -n "$ADMIN_PASSWORD" ] || log "No ADMIN_PASSWORD set, so RCON has no password configured."
    tail_runtime_log "$PWD/$INSTANCE"
    run_server_process env ${SERVER_ENV[@]+"${SERVER_ENV[@]}"} \
        ${SOFTWARE_GL[@]+"${SOFTWARE_GL[@]}"} wine bf3.exe \
        -serverInstancePath "Z:\\bf3\\BF3 Alpha Trial\\$INSTANCE" \
        "-blazeip${BLAZE_IP}:10071" -patchSSL \
        -Server.ServerName "$SERVER_NAME" \
        -GamePort "$port" -Network.ServerPort "$port" \
        ${ADMIN_ARGS[@]+"${ADMIN_ARGS[@]}"} \
        -BFServer.PingSite ams -Region EU \
        -server -platform win32 -super layout.toc \
        -level "${BF3_LEVEL:-Levels/MP_Subway/MP_Subway}" \
        -Game.DefaultLayerInclusion "GameMode=${BF3_GAMEMODE:-RushLarge0}" \
        -Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS"
}

cfg_set() {  # cfg_set <setting> <value> -- rewrite its line in Win32Game.cfg
    sed -i "s|^-$1 .*|-$1 $2|" Scripts/Win32Game.cfg
}

run_beta_server() {
    ensure_server_display || exit 1
    use_prefix beta-server "BF3 Open Beta Servers"
    local port
    port="$(game_port beta)"
    mkdir -p "$INSTANCE"
    # Level/gamemode for the beta server come from Scripts/Win32Game.cfg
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
    log "Round reporting: $([ "$disable_reports" = false ] && echo enabled || echo disabled)"
    log "Score multiplier: ${BF3_SCORE_FACTOR}x"
    # -BFServer.PingSite, not -PingSite: the short form binds nothing and the
    # setting keeps its default of "gva", which this build rejects.
    log "Starting Open Beta server '$SERVER_NAME' (id $SERVER_ID) on port $port (blaze: ${BLAZE_IP}:10041)"
    [ -n "$ADMIN_PASSWORD" ] || log "No ADMIN_PASSWORD set, so RCON has no password configured."
    tail_runtime_log "$PWD/$INSTANCE"
    run_server_process env ${SERVER_ENV[@]+"${SERVER_ENV[@]}"} \
        ${SOFTWARE_GL[@]+"${SOFTWARE_GL[@]}"} wine BF.Main_Win32_Final_server.exe \
        -serverInstancePath "Z:\\bf3\\BF3 Open Beta Servers\\$INSTANCE" \
        "-blazeip${BLAZE_IP}:10041" -patchSSL \
        -Server.ServerName "$SERVER_NAME" \
        -GamePort "$port" -Network.ServerPort "$port" \
        ${ADMIN_ARGS[@]+"${ADMIN_ARGS[@]}"} \
        -BFServer.PingSite ams -Region EU \
        -Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS"
}

run_alpha_client() {
    use_prefix alpha-client "BF3 Alpha Trial"
    ensure_client_display || exit 1
    ensure_d3dcompiler
    log "Starting Alpha Trial client as '$PLAYER_NAME' joining $(game_wanted) via ${BLAZE_IP}"
    wine bf3.exe \
        -super layout.toc -skipFastLevelLoad 1 \
        -VeniceOnline.EnableSnowroller 1 \
        -loginToken "$PLAYER_NAME" \
        -requestState State_ClaimReservation \
        -Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS" \
        -requestStateParams "<data putinsquad=\"true\" gameid=\"$GAME_ID\" personaref=\"2\"></data>"
}

run_beta_client() {
    use_prefix beta-client "BF3 Open Beta Client"
    ensure_client_display || exit 1
    ensure_d3dcompiler
    log "Starting Open Beta client as '$PLAYER_NAME' joining $(game_wanted) via ${BLAZE_IP}"
    # BF3_CLIENT_EXTRA is deliberately unquoted: it is a list of settings
    # ("-Game.TimeBeforeSpawnIsAllowed 0"), and the engine wants them as
    # separate arguments.
    # shellcheck disable=SC2086
    wine bf3.exe \
        -webMode MP -Origin_NoAppFocus \
        -loginToken "$PLAYER_NAME" \
        -requestState State_ClaimReservation \
        -Persistence.AllUnlocksAlwaysUnlocked "$ALL_UNLOCKS" \
        $BF3_CLIENT_EXTRA \
        -requestStateParams "<data putinsquad=\"true\" gameid=\"$GAME_ID\" personaref=\"2\" levelmode=\"mp\"></data>"
}

run_all() {  # run_all <alpha|beta>
    local flavor="$1"
    log "=== All-in-one $flavor: ${flavor}-server -> ${flavor}-client ==="
    log "Waiting for the Blaze backend (its own container; see deploy/compose.yaml)."
    # Blaze must accept connections before the game server starts
    # (generous timeout: the first run still has a wine prefix to build)
    wait_tcp "blaze redirector" 42127 900 || exit 1
    wait_tcp "blaze server port" 10071 60 || exit 1

    "run_${flavor}_server" 2>&1 | sed -u 's/^/[server] /' &
    # Up once it binds its game UDP port.  One port only: waiting on several
    # would match another server's and call this one ready too early.
    wait_udp "$flavor server" 900 "$(game_port "$flavor")" || exit 1
    log "Server is up, letting it settle for ${SERVER_SETTLE}s..."
    sleep "$SERVER_SETTLE"

    # Backgrounded and waited on rather than run in the foreground: podman
    # signals PID 1 only, and a bash blocked on a foreground pipeline defers
    # its traps until that pipeline finishes.  `podman compose down` and ^C
    # both sat out the stop timeout, then SIGKILLed the pair mid-write.
    "run_${flavor}_client" 2>&1 | sed -u 's/^/[client] /' &
    local client=$!
    trap 'log "Stopping."; pkill -TERM -P $$ 2>/dev/null' TERM INT
    wait "$client"
    local status=$?
    trap - TERM INT
    log "Client exited (status $status), shutting down the game server."
    # The background job is the left side of a pipeline, so its pid is the
    # subshell's; killing that leaves wine running to be SIGKILLed on
    # teardown.  Signal the process group instead.
    pkill -TERM -P $$ 2>/dev/null
    wait 2>/dev/null
    exit "$status"
}

# Everything that talks to Blaze needs the hostname pointed at it first.
case "$ROLE" in
alpha|beta|*-server|*-client)
    require_blaze_host || exit 1
    warn_cpu_count
    log "Unlocks: $([ "$ALL_UNLOCKS" = true ] \
        && echo 'all handed out (BF3_ALL_UNLOCKS=1)' \
        || echo 'earned from the career the backend keeps')"
    ;;
esac

case "$ROLE" in
alpha|beta)      run_all "$ROLE" ;;
alpha-server)    run_alpha_server ;;
beta-server)     run_beta_server ;;
alpha-client)    run_alpha_client ;;
beta-client)     run_beta_client ;;
shell)
    use_prefix shell ""
    if [ -n "${BF3_CMD:-}" ]; then exec bash -c "$BF3_CMD"; fi
    exec bash "$@"
    ;;
vulkan-check)    exec vulkaninfo --summary ;;
*)
    cat <<'EOF'
Usage: bf3-launch <role>

All-in-one (the Blaze backend runs as its own container):
  alpha          Alpha Trial server + Alpha Trial client
  beta           Open Beta server + Open Beta client

Individual roles (the backend has to be up first):
  alpha-server | beta-server | alpha-client | beta-client

Utility:
  shell          Interactive shell (or run $BF3_CMD)
  vulkan-check   Print detected Vulkan GPUs

Environment: see the tunables block at the top of this script.
EOF
    exit 1
    ;;
esac
