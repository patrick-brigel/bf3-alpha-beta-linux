#!/bin/sh
# Write deploy/.env, the one file this stack is configured from: what it can
# detect about this machine (user id, display, X cookie, audio socket, CPU
# limit) and every setting worth changing by hand, at its default.
#
# Run it again after anything it detects changes; a new login session moves
# the X cookie.  Values already in .env are kept, so a re-run never undoes an
# edit.
set -eu

cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
ENV_FILE=.env
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
ARCHIVE_NAME='Battlefield 3 Alpha-Beta AIO Repack v3.7z'

say() { echo "  $*"; }

# Everything below is recomputed on every run, so without this a re-run put
# BLAZE_IP back to 127.0.0.1, silently, and dropped every other edit.  Not
# sourced: the values are unquoted, so `. ./.env` trips over
# SERVER_NAME=BF3 server.
kept() {  # kept <name> [default] -- what .env already says, else the default
    _kept=""
    if [ -f "$ENV_FILE" ]; then
        _kept="$(sed -n "s/^$1=//p" "$ENV_FILE" | tail -1)"
    fi
    [ -n "$_kept" ] || _kept="${2:-}"
    printf '%s' "$_kept"
}

# -- display ---------------------------------------------------------------
# Wayland first: wine draws to this socket directly and needs nothing from
# the host's X session.  The X socket and cookie are still mounted, because
# compose cannot skip a bind mount -- see "How the game reaches your screen"
# in the README for what that does and does not buy you.
WAYLAND_NAME="${WAYLAND_DISPLAY:-}"
[ -z "$WAYLAND_NAME" ] && [ -S "$RUNTIME_DIR/wayland-0" ] && WAYLAND_NAME=wayland-0
WAYLAND_SOCKET="$RUNTIME_DIR/$WAYLAND_NAME"
if [ -n "$WAYLAND_NAME" ] && [ -S "$WAYLAND_SOCKET" ]; then
    :
else
    # compose cannot skip a bind mount, so this has to point somewhere that is
    # not a socket.  The launcher tests for one and falls back to X.
    WAYLAND_NAME=""
    WAYLAND_SOCKET=/dev/null
fi

# A Wayland session may leave DISPLAY unset while XWayland is running, so
# fall back to looking for the socket.
X_DISPLAY="${DISPLAY:-}"
[ -z "$X_DISPLAY" ] && [ -S /tmp/.X11-unix/X0 ] && X_DISPLAY=:0

XAUTH_FILE=""
for candidate in "${XAUTHORITY:-}" "$RUNTIME_DIR"/xauth_* "$HOME/.Xauthority"; do
    [ -f "$candidate" ] || continue
    XAUTH_FILE="$candidate"
    break
done
# compose cannot skip a bind mount, so this needs to point somewhere.
[ -n "$XAUTH_FILE" ] || XAUTH_FILE=/dev/null

# -- audio -----------------------------------------------------------------
PULSE_DIR="$RUNTIME_DIR/pulse"
[ -d "$PULSE_DIR" ] || PULSE_DIR=/dev/null

# -- how many CPUs the game may see ----------------------------------------
# The engine starts a worker thread per hardware thread and crashes past 32
# of them.  wine counts CPUs by reading /sys/devices/system/cpu/online, which
# compose mounts this file over.
CPUS="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 8)"
LIMIT="${BF3_CPU_LIMIT:-8}"
[ "$CPUS" -lt "$LIMIT" ] && LIMIT="$CPUS"
printf '0-%s\n' "$((LIMIT - 1))" > cpu-online

# -- what .env already says, or the default ----------------------------------
# Read before the write below: "> $ENV_FILE" truncates the file the moment
# the block starts, so reading inside it always finds it empty.
BLAZE_IP="${BLAZE_IP:-$(kept BLAZE_IP 127.0.0.1)}"
LOGIN_TOKEN="${LOGIN_TOKEN:-$(kept LOGIN_TOKEN "$(id -un)")}"
# This machine's name, for compose to hand to the containers: none of them can
# read it for itself, and their own hostnames are no substitute (compose.yaml
# says why).
LOGIN_HOST="${LOGIN_HOST:-$(kept LOGIN_HOST "$(hostname -s 2>/dev/null || uname -n)")}"
SERVER_NAME="${SERVER_NAME:-$(kept SERVER_NAME "BF3 ($(id -un))")}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-$(kept ADMIN_PASSWORD)}"
GAME_ID="${GAME_ID:-$(kept GAME_ID 1)}"
BF3_LEVEL="${BF3_LEVEL:-$(kept BF3_LEVEL)}"
BF3_GAMEMODE="${BF3_GAMEMODE:-$(kept BF3_GAMEMODE)}"
BF3_ALL_UNLOCKS="${BF3_ALL_UNLOCKS:-$(kept BF3_ALL_UNLOCKS 0)}"
BF3_SCORE_FACTOR="${BF3_SCORE_FACTOR:-$(kept BF3_SCORE_FACTOR 25)}"
GRAPHICS_DRIVER="${BF3_GRAPHICS_DRIVER:-$(kept BF3_GRAPHICS_DRIVER auto)}"
ARCHIVE_DIR="${BF3_ARCHIVE_DIR:-$(kept BF3_ARCHIVE_DIR "$HOME/Downloads")}"
REPACK_URL="${BF3_REPACK_URL:-$(kept BF3_REPACK_URL)}"
REPACK_SHA256="${BF3_REPACK_SHA256:-$(kept BF3_REPACK_SHA256)}"

# The player name, composed the way wine/entrypoint.sh composes it, to show
# at the end.
case "$LOGIN_TOKEN" in
*@*) PLAYER_NAME="$LOGIN_TOKEN" ;;
*)   PLAYER_NAME="$LOGIN_TOKEN${LOGIN_HOST:+@$LOGIN_HOST}" ;;
esac

# -- write it out ----------------------------------------------------------
{
    echo "# The one file this stack is configured from.  Edit it freely;"
    echo "# ./generate-env.sh re-detects the machine block and keeps the rest."
    echo "# Written $(date -u +%Y-%m-%dT%H:%M:%SZ)."
    echo
    echo "# --- this machine (detected) ---------------------------------------"
    echo "HOST_UID=$(id -u)"
    echo "HOST_GID=$(id -g)"
    echo "DISPLAY=$X_DISPLAY"
    echo "XAUTH_FILE=$XAUTH_FILE"
    echo "WAYLAND_DISPLAY=$WAYLAND_NAME"
    echo "WAYLAND_SOCKET=$WAYLAND_SOCKET"
    echo "PULSE_DIR=$PULSE_DIR"
    echo
    echo "# --- who plays -----------------------------------------------------"
    echo "# The player name is LOGIN_TOKEN@LOGIN_HOST, so the same username"
    echo "# from two machines is two players.  Accounts are created on first"
    echo "# login; there are no passwords."
    echo "LOGIN_TOKEN=$LOGIN_TOKEN"
    echo "LOGIN_HOST=$LOGIN_HOST"
    echo
    echo "# --- the network ---------------------------------------------------"
    echo "# The address every part of the stack reaches the backend at, and"
    echo "# the only one it listens on.  127.0.0.1 keeps everything on this"
    echo "# machine.  Put your LAN address here to play with the house, or"
    echo "# this machine's overlay-VPN address (WireGuard, Tailscale, ZeroTier,"
    echo "# Netbird) to play with people who are not in it.  Nothing here"
    echo "# authenticates anyone, so it does not belong on a public address."
    echo "BLAZE_IP=$BLAZE_IP"
    echo
    echo "# --- the game ------------------------------------------------------"
    echo "# Shown in the server list."
    echo "SERVER_NAME=$SERVER_NAME"
    echo "# Remote admin (RCON) password.  Empty configures none, which is the"
    echo "# safer default: RCON kicks, bans and changes the map."
    echo "ADMIN_PASSWORD=$ADMIN_PASSWORD"
    echo "# 1 matchmakes into any running game; a real GameID joins that one."
    echo "GAME_ID=$GAME_ID"
    echo "# Empty uses the build's own default.  Beta maps:"
    echo "# Levels/MP_007/MP_007 or Levels/MP_Subway/MP_Subway"
    echo "BF3_LEVEL=$BF3_LEVEL"
    echo "# ConquestLarge0 / RushLarge0 / TeamDeathmatch0 / ..."
    echo "BF3_GAMEMODE=$BF3_GAMEMODE"
    echo "# 1 treats every weapon and attachment as owned, ignoring the career."
    echo "BF3_ALL_UNLOCKS=$BF3_ALL_UNLOCKS"
    echo "# Beta only: every score is multiplied by this, so it sets how fast a"
    echo "# career advances.  The build ships at 2."
    echo "BF3_SCORE_FACTOR=$BF3_SCORE_FACTOR"
    echo "# How the client draws: auto uses wine's own Wayland driver where"
    echo "# the session has a socket, x11 goes through XWayland instead.  The"
    echo "# reason to pick x11 is the window frame -- on Wayland wine draws"
    echo "# its own, and it looks like Windows 2000; under X11 your window"
    echo "# manager decorates the window like any other."
    echo "BF3_GRAPHICS_DRIVER=$GRAPHICS_DRIVER"
    echo
    echo "# --- the repack ----------------------------------------------------"
    echo "# Where the archive lives.  The installer looks for"
    echo "# \"$ARCHIVE_NAME\" here by name, and only"
    echo "# downloads if BF3_REPACK_URL is set."
    echo "BF3_ARCHIVE_DIR=$ARCHIVE_DIR"
    echo "BF3_REPACK_URL=$REPACK_URL"
    echo "BF3_REPACK_SHA256=$REPACK_SHA256"
} > "$ENV_FILE"

echo "wrote $ENV_FILE and cpu-online:"
say "user            $(id -u):$(id -g)"
if [ -n "$WAYLAND_NAME" ]; then
    say "display         Wayland $WAYLAND_NAME"
else
    say "display         ${X_DISPLAY:-(none found)}"
    say "X cookie        $XAUTH_FILE"
fi
say "pulseaudio      $PULSE_DIR"
say "cpus shown      $(cat cpu-online)  (host has $CPUS)"
say "backend address $BLAZE_IP"
say "player name     $PLAYER_NAME"
if [ -f "$ARCHIVE_DIR/$ARCHIVE_NAME" ]; then
    say "repack          found in $ARCHIVE_DIR"
else
    say "repack          NOT in $ARCHIVE_DIR — put it there, or set"
    say "                BF3_REPACK_URL in .env"
fi

if [ -z "$WAYLAND_NAME" ] && [ -z "$X_DISPLAY" ]; then
    echo
    echo "WARNING: no display found, Wayland or X — the game would have"
    echo "         nowhere to draw.  Run this from inside your desktop session."
fi
