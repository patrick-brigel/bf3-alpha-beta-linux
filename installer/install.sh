#!/bin/sh
# Fill the game volumes from the repack archive.
#
# Checks the archive, extracts each build straight into its own volume, and
# deletes what the game never opens.  A marker file in each volume makes a
# second run do nothing.
set -eu

ARCHIVE=/archive.7z
PASSWORD=nchardcore

# A complete copy of the AIO repack.  Checked first, since a truncated one
# unpacks for gigabytes before failing.
KNOWN_SIZE=8456095543
KNOWN_SHA256=786f1c808819ae7df943bcfd1a8a55468f29dbbc304711c82118db297f1c9146

# stderr, because archive_prefix() returns its answer on stdout.
log() { echo "[install] $*" >&2; }
die() { echo "[install] ERROR: $*" >&2; exit 1; }

# <volume mount>|<directory inside the archive>
TARGETS='
/vol/alpha|BF3 Alpha Trial
/vol/beta|BF3 Open Beta Client
/vol/beta-server|BF3 Open Beta Servers
'

# -- what never gets installed ----------------------------------------------
# Debug symbols, redistributable installers and the input patcher: none of
# them are opened by the game.
PRUNE_GLOBS='
dinput8.dll
*.bat
config.ini
bf3.idb
*.pdb
BF.Main_Win32_Final_serverr.exe
'
PRUNE_DIRS='
__Installer
Support
redist
'
# "pb" stays: at startup the server copies pbag.dll and pbcl.dll out of it
# into the instance directory and loads them from there, even with PunkBuster
# switched off.

# Read a line at a time: every target path contains spaces, so word-splitting
# $TARGETS would break them apart.
each_target() { echo "$TARGETS" | grep .; }

already_installed() {
    missing=$(each_target | while IFS='|' read -r mount _; do
        [ -f "$mount/.installed" ] || echo missing
    done)
    [ -z "$missing" ]
}

verify() {
    if [ "${BF3_SKIP_CHECKSUM:-0}" = "1" ]; then
        log "not checking the archive (BF3_SKIP_CHECKSUM=1)"
        return
    fi
    # Size first: catches an interrupted download without hashing 8 GB.
    actual_size=$(wc -c < "$ARCHIVE")
    [ "$actual_size" = "$KNOWN_SIZE" ] || die \
"the archive is $actual_size bytes, expected $KNOWN_SIZE.
The download is incomplete, or this is a different build.
BF3_SKIP_CHECKSUM=1 skips the check."
    log "checking sha256 — about 20s for 8 GB"
    actual=$(sha256sum < "$ARCHIVE" | cut -d" " -f1)
    [ "$actual" = "$KNOWN_SHA256" ] || die \
"checksum mismatch.
  expected $KNOWN_SHA256
  got      $actual
The archive is damaged.  BF3_SKIP_CHECKSUM=1 skips the check."
    log "checksum ok"
}

archive_prefix() {
    # Whatever directory sits above "BF3 Alpha Trial", if any.  -slt prints
    # one "Path = ..." per entry; the default listing is a table whose last
    # column is the path, which cannot be cut reliably when folder names
    # contain spaces.
    7z l -slt -p"$PASSWORD" "$1" 2>/dev/null \
        | sed -n -e 's|^Path = \(.*\)BF3 Alpha Trial[/\\].*|\1|p' \
                 -e 's|^Path = \(.*\)BF3 Alpha Trial$|\1|p' \
        | head -n1 | tr '\\' '/'
}

extract() {
    archive="$1" prefix="$2"
    each_target | while IFS='|' read -r mount inside; do
        [ -f "$mount/.installed" ] && { log "$mount is already populated"; continue; }
        log "extracting '$inside' into $mount"
        mkdir -p "$mount"
        # -o keeps the archive's structure, so the files land in
        # $mount/<inside>/... and are then moved up one level.
        7z x -y -p"$PASSWORD" -o"$mount/.staging" "$archive" "$prefix$inside/*" >/dev/null \
            || die "extracting '$inside' failed (wrong password, or the archive is not the AIO repack)"
        staged="$mount/.staging/$prefix$inside"
        [ -d "$staged" ] || die "'$inside' is not in this archive"
        # Same filesystem, so this renames rather than copies.
        find "$staged" -mindepth 1 -maxdepth 1 -exec mv -t "$mount/" {} +
        rm -rf "$mount/.staging"
    done
}

prune() {
    each_target | while IFS='|' read -r mount inside; do
        [ -f "$mount/.installed" ] && continue
        removed=0
        for glob in $PRUNE_GLOBS; do
            count=$(find "$mount" -maxdepth 2 -type f -iname "$glob" 2>/dev/null | grep -c . || true)
            find "$mount" -maxdepth 2 -type f -iname "$glob" -delete 2>/dev/null || true
            removed=$((removed + count))
        done
        for directory in $PRUNE_DIRS; do
            count=$(find "$mount" -maxdepth 2 -type d -iname "$directory" 2>/dev/null | grep -c . || true)
            find "$mount" -maxdepth 2 -type d -iname "$directory" -exec rm -rf {} + 2>/dev/null || true
            removed=$((removed + count))
        done
        log "$mount: removed $removed unused path(s), $(du -sh "$mount" | cut -f1) remains"
        {
            echo "installed $(date -u +%Y-%m-%dT%H:%M:%SZ)"
            echo "from $inside"
            echo "pruned: $PRUNE_GLOBS $PRUNE_DIRS" | tr -s ' \n' ' '
            echo
        } > "$mount/.installed"
    done
}

if already_installed; then
    log "the games are already installed"
    exit 0
fi

[ -f "$ARCHIVE" ] || die \
"the repack archive is not there.  Put
  Battlefield 3 Alpha-Beta AIO Repack v3.7z
in ~/Downloads, or say where it is: ./bf3 install /path/to/archive.7z"

verify
PREFIX="$(archive_prefix "$ARCHIVE")"
[ -n "$PREFIX" ] && log "archive wraps everything in '$PREFIX'"
extract "$ARCHIVE" "$PREFIX"
prune
log "done — the games are installed"
