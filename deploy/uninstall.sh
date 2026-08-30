#!/bin/sh
# Remove what this stack put on the machine: the containers it started, the
# volumes holding the games and the wine prefixes, and the images built to
# run them.
#
#   ./uninstall.sh                everything except the careers
#   ./uninstall.sh --careers      also every career (the bf3-blaze-data volume)
#   ./uninstall.sh --keep-images  leave the built images in place
#   ./uninstall.sh --dry-run      print what would go, remove nothing
#   ./uninstall.sh --yes          do not ask first
#
# Careers are kept by default, being the one thing here that cannot be
# reinstalled: the games come back out of the repack in minutes, but rank,
# unlocks and stats exist only in bf3-blaze-data.
#
# Nothing outside this repository is touched.  Every volume and image is
# named individually below, and containers are found by the image they were
# started from.  This exists to save you from `podman volume prune` and
# `podman system prune`.
set -eu

SELF="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/$(basename -- "$0")"
cd "$(dirname -- "$SELF")"

CAREERS=0
KEEP_IMAGES=0
DRY_RUN=0
ASSUME_YES=0
for arg in "$@"; do
    case "$arg" in
        --careers)     CAREERS=1 ;;
        --keep-images) KEEP_IMAGES=1 ;;
        --dry-run)     DRY_RUN=1 ;;
        -y|--yes)      ASSUME_YES=1 ;;
        -h|--help)     awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$SELF"; exit 0 ;;
        *) echo "unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

command -v podman >/dev/null 2>&1 || { echo "podman not on PATH" >&2; exit 1; }

say() { echo "  $*"; }

IMAGES='localhost/bf3-wine localhost/bf3-blaze localhost/bf3-installer'
GAME_VOLUMES='bf3-alpha bf3-beta bf3-beta-server bf3-wine-data'
CAREER_VOLUME=bf3-blaze-data

VOLUMES="$GAME_VOLUMES"
if [ "$CAREERS" = 1 ]; then
    VOLUMES="$VOLUMES $CAREER_VOLUME"
fi

# -- say what this is about to do ------------------------------------------
if [ "$DRY_RUN" = 0 ] && [ "$ASSUME_YES" = 0 ]; then
    echo "About to remove:"
    say "containers  every one started from this stack's images"
    say "volumes     $VOLUMES"
    if [ "$KEEP_IMAGES" = 0 ]; then
        say "images      $IMAGES"
    fi
    if [ "$CAREERS" = 1 ]; then
        say ""
        say "That includes every career: rank, unlocks and stats, for everyone."
    fi
    if [ ! -t 0 ]; then
        echo "Nothing removed: no terminal to ask at. Re-run with --yes." >&2
        exit 1
    fi
    printf 'Go ahead? [y/N] '
    read -r reply || reply=""
    case "$reply" in
        y|Y|yes|YES) ;;
        *) echo "nothing removed"; exit 0 ;;
    esac
fi

echo
echo "before:"
podman system df | sed 's/^/  /'

# -- containers ------------------------------------------------------------
# Found by the image they run, as in clean-up.sh: the compose project name is
# whatever directory or -p someone used, so it is not searchable.  Running
# ones are stopped first, since a client holding a game open is the point.
echo
echo "containers:"
found=0
PODS=""
for image in $IMAGES; do
    for id in $(podman ps -aq --filter "ancestor=$image:latest" 2>/dev/null); do
        found=1
        short="$(echo "$id" | cut -c1-12)"
        pod="$(podman inspect -f '{{.Pod}}' "$id" 2>/dev/null || true)"
        if [ -n "$pod" ]; then
            PODS="$PODS $pod"
        fi
        if [ "$DRY_RUN" = 1 ]; then
            say "would remove $short"
        else
            podman stop -t 10 "$id" >/dev/null 2>&1 || true
            if podman rm "$id" >/dev/null 2>&1; then
                say "removed $short"
            else
                say "kept    $short (podman refused it)"
            fi
        fi
    done
done
if [ "$found" = 0 ]; then
    say "none"
fi

# -- the pods compose put them in ------------------------------------------
# Ours by construction: a compose pod holds one project's services, and those
# were the containers above.  Without -f, so a pod that still holds something
# is left alone rather than emptied.
if [ -n "$PODS" ]; then
    echo
    echo "pods:"
    for pod in $(echo "$PODS" | tr ' ' '\n' | sort -u); do
        short="$(echo "$pod" | cut -c1-12)"
        if [ "$DRY_RUN" = 1 ]; then
            say "would remove $short"
        elif podman pod rm "$pod" >/dev/null 2>&1; then
            say "removed $short"
        else
            say "kept    $short (something else is still in it)"
        fi
    done
fi

# -- volumes ---------------------------------------------------------------
echo
echo "volumes:"
for volume in $VOLUMES; do
    if ! podman volume exists "$volume" 2>/dev/null; then
        say "gone    $volume"
    elif [ "$DRY_RUN" = 1 ]; then
        say "would remove $volume"
    elif podman volume rm "$volume" >/dev/null 2>&1; then
        say "removed $volume"
    else
        say "kept    $volume (a container still holds it)"
    fi
done
if [ "$CAREERS" = 0 ] && podman volume exists "$CAREER_VOLUME" 2>/dev/null; then
    say "kept    $CAREER_VOLUME (the careers; --careers removes them too)"
fi

# -- images ----------------------------------------------------------------
if [ "$KEEP_IMAGES" = 0 ]; then
    echo
    echo "images:"
    for image in $IMAGES; do
        if ! podman image exists "$image:latest" 2>/dev/null; then
            say "gone    $image:latest"
        elif [ "$DRY_RUN" = 1 ]; then
            say "would remove $image:latest"
        elif podman rmi "$image:latest" >/dev/null 2>&1; then
            say "removed $image:latest"
        else
            say "kept    $image:latest (a container still uses it)"
        fi
    done
fi

echo
echo "after:"
podman system df | sed 's/^/  /'
echo
if [ "$DRY_RUN" = 1 ]; then
    echo "Nothing was removed (--dry-run)."
    exit 0
fi
if [ -n "$(podman images --filter dangling=true -q)" ]; then
    echo "Untagged images from earlier builds are still there: ./clean-up.sh"
fi
echo "To install again:  podman compose --profile install up"
echo ".env and cpu-online are untouched; ./generate-env.sh rewrites them."
