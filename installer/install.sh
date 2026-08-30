#!/bin/sh
# Fill the game volumes from the repack archive.
#
# Finds the archive, checks it, extracts each build straight into its own
# volume, and deletes what the game never opens.  A marker file in each
# volume makes a second run do nothing.
#
# Set BF3_REPACK_URL to download the archive; otherwise put it in
# BF3_ARCHIVE_DIR yourself.
set -eu

ARCHIVE_DIR=/archive
PASSWORD="${BF3_REPACK_PASSWORD:-nchardcore}"

# A complete copy of the AIO repack.  Checked whenever the archive has this
# name, since a truncated one unpacks for gigabytes before failing.
KNOWN_NAME='Battlefield 3 Alpha-Beta AIO Repack v3.7z'
KNOWN_SIZE=8456095543
KNOWN_SHA256=786f1c808819ae7df943bcfd1a8a55468f29dbbc304711c82118db297f1c9146

# stderr, because fetch() and archive_prefix() return their answer on stdout.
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

find_archive() {
    # For a split archive, 7z takes the .001 and finds the rest itself.
    if [ -n "${BF3_ARCHIVE_NAME:-}" ]; then
        printf '%s' "$ARCHIVE_DIR/$BF3_ARCHIVE_NAME"
        return
    fi
    # By name first; an archive directory usually holds other .7z files too.
    [ -f "$ARCHIVE_DIR/$KNOWN_NAME" ] && { printf '%s' "$ARCHIVE_DIR/$KNOWN_NAME"; return; }
    for candidate in "$ARCHIVE_DIR"/*.7z.001 "$ARCHIVE_DIR"/*.7z; do
        [ -f "$candidate" ] && { printf '%s' "$candidate"; return; }
    done
    printf ''
}

fetch() {
    archive="$(find_archive)"
    if [ -n "$archive" ]; then
        log "using the archive already in $ARCHIVE_DIR: $(basename "$archive")"
    else
        [ -n "${BF3_REPACK_URL:-}" ] || die \
"no archive in $ARCHIVE_DIR and BF3_REPACK_URL is not set.

Either drop the repack's .7z there, or set BF3_REPACK_URL to where your copy
lives.  Nothing is downloaded from a default location on purpose."
        archive="$ARCHIVE_DIR/$(basename "${BF3_REPACK_URL%%\?*}")"
        log "downloading to $archive"
        curl -fL --retry 3 --retry-delay 5 -C - -o "$archive.part" "$BF3_REPACK_URL"
        mv "$archive.part" "$archive"
    fi

    verify "$archive"
    printf '%s' "$archive"
}

verify() {
    archive="$1"
    # Before the size check, so this skips both.
    if [ "${BF3_SKIP_CHECKSUM:-0}" = "1" ]; then
        log "not checking the archive (BF3_SKIP_CHECKSUM=1)"
        return
    fi
    expected="${BF3_REPACK_SHA256:-}"
    if [ -z "$expected" ] && [ "$(basename "$archive")" = "$KNOWN_NAME" ]; then
        expected="$KNOWN_SHA256"
        # Size first: catches an interrupted download without hashing 8 GB.
        actual_size=$(wc -c < "$archive")
        [ "$actual_size" = "$KNOWN_SIZE" ] || die \
"$(basename "$archive") is $actual_size bytes, expected $KNOWN_SIZE.
The download is incomplete — finish or redo it."
    fi
    if [ -z "$expected" ]; then
        log "no checksum known for $(basename "$archive") — skipping the check"
        return
    fi
    log "checking sha256 of $(basename "$archive") — about 20s for 8 GB"
    actual=$(sha256sum < "$archive" | cut -d" " -f1)
    [ "$actual" = "$expected" ] || die \
"checksum mismatch.
  expected $expected
  got      $actual
The archive is incomplete or is a different build.  BF3_REPACK_SHA256
overrides the expected value; BF3_SKIP_CHECKSUM=1 skips the check."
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

if already_installed && [ "${BF3_FORCE_INSTALL:-0}" != "1" ]; then
    log "every volume is already populated — nothing to do"
    log "(BF3_FORCE_INSTALL=1 to redo it)"
    exit 0
fi

ARCHIVE="$(fetch)"
PREFIX="$(archive_prefix "$ARCHIVE")"
[ -n "$PREFIX" ] && log "archive wraps everything in '$PREFIX'"
extract "$ARCHIVE" "$PREFIX"
prune
log "done — the game volumes are ready"
