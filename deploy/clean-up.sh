#!/bin/sh
# Reclaim what rebuilding this stack leaves behind.
#
# Every build tags a new image and leaves the previous one untagged; an
# afternoon of changing blaze produces dozens.  They share most of their
# layers, so they cost less than their sizes suggest, but not nothing.
#
#   ./clean-up.sh                 untagged leftovers (safe, the usual case)
#   ./clean-up.sh --containers    also this stack's exited containers
#   ./clean-up.sh --images        also its own tagged images, to force a rebuild
#   ./clean-up.sh --dry-run       print what would go, remove nothing
#
# It never runs `podman volume prune` and never removes a volume at all.
# The games, the wine prefixes and every career live in named volumes, and
# prune takes any volume no container is holding, which is most of them most
# of the time because the compose containers are transient.  uninstall.sh,
# next to this, removes volumes, and only the ones it names.
set -eu

SELF="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/$(basename -- "$0")"
cd "$(dirname -- "$SELF")"

DO_CONTAINERS=0
DO_IMAGES=0
DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --containers) DO_CONTAINERS=1 ;;
        --images)     DO_IMAGES=1 ;;
        --dry-run)    DRY_RUN=1 ;;
        -h|--help)    awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$SELF"; exit 0 ;;
        *) echo "unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

command -v podman >/dev/null 2>&1 || { echo "podman not on PATH" >&2; exit 1; }

say() { echo "  $*"; }

# The images this repository builds.  Anything else on the machine is
# somebody else's and is never considered here.
OURS='localhost/bf3-wine localhost/bf3-blaze localhost/bf3-installer'

echo "before:"
podman system df | sed 's/^/  /'

# -- untagged leftovers ----------------------------------------------------
# Dangling only.  Never `-a`, which removes every image no *running*
# container uses and on a shared machine means a very long rebuild.
echo
echo "untagged images left by earlier builds:"
DANGLING="$(podman images --filter dangling=true -q | sort -u)"
if [ -z "$DANGLING" ]; then
    say "none"
elif [ "$DRY_RUN" = 1 ]; then
    say "would remove $(echo "$DANGLING" | wc -l)"
else
    podman image prune -f >/dev/null
    say "removed $(echo "$DANGLING" | wc -l)"
fi

# -- exited containers of this stack ---------------------------------------
# Off by default.  Compose recreates them, and while they exist they hold a
# reference to the data volumes, which is what stops a stray
# `podman volume prune` taking the install.
if [ "$DO_CONTAINERS" = 1 ]; then
    echo
    echo "exited containers from this stack:"
    found=0
    for image in $OURS; do
        for id in $(podman ps -aq --filter "ancestor=$image:latest" \
                                  --filter status=exited 2>/dev/null); do
            short="$(echo "$id" | cut -c1-12)"
            if [ "$DRY_RUN" = 1 ]; then
                say "would remove $short"
            elif podman rm "$id" >/dev/null 2>&1; then
                say "removed $short"
            else
                say "kept    $short (podman refused it)"
            fi
            found=1
        done
    done
    if [ "$found" = 0 ]; then
        say "none"
    elif [ "$DRY_RUN" = 0 ]; then
        say "note: the data volumes now have nothing referencing them."
        say "      do not run 'podman volume prune' until the stack is up again."
    fi
fi

# -- our own tagged images -------------------------------------------------
# Without -f, so podman refuses any image a container still references
# rather than pulling it out from under one.
if [ "$DO_IMAGES" = 1 ]; then
    echo
    echo "this stack's tagged images (next run rebuilds them):"
    for image in $OURS; do
        if podman image exists "$image:latest" 2>/dev/null; then
            if [ "$DRY_RUN" = 1 ]; then
                say "would remove $image:latest"
            elif podman rmi "$image:latest" >/dev/null 2>&1; then
                say "removed $image:latest"
            else
                say "kept    $image:latest (a container still uses it)"
            fi
        fi
    done
fi

echo
echo "after:"
podman system df | sed 's/^/  /'
echo
echo "Volumes were not touched.  ./uninstall.sh is what removes those."
