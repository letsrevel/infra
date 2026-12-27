# shellcheck shell=bash
# Image-change detection helpers, sourced by deploy.sh and deploy-rollout.sh.
#
# Purpose: let a deploy skip work for a component whose image didn't actually
# change. `docker rollout` and `--force-recreate` recreate containers
# unconditionally, so without this a frontend-only release still churns the
# backend (and vice-versa). Cheap to avoid, so we avoid it.
#
# The two application images each back several compose services:
#   IMAGE_BACKEND  -> web, celery_default, celery_webhooks, beat, telegram
#   IMAGE_FRONTEND -> frontend
# so a single backend-image check gates every backend service at once.
#
# Tags: REVEL_TAG pins the backend image and REVEL_FRONTEND_TAG the frontend image
# (docker-compose.yml reads the same names, default `latest`). As in Compose, a
# variable set in the shell wins over the one in ./.env.

# _env_file_value <KEY>: the last KEY=value (or `export KEY=value`) in ./.env, with
# one pair of quotes and a whitespace-# comment removed. Enough for an image tag,
# which has no quotes or spaces. As in Compose, spaces around `=` are allowed.
_env_file_value() {
    local line v
    [ -f .env ] || return 0
    line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" .env | tail -n 1) || return 0
    v="${line#*=}"
    v="${v%%[[:space:]]#*}"
    v="${v#"${v%%[![:space:]]*}"}"
    v="${v%"${v##*[![:space:]]}"}"
    case "$v" in \"*\" | \'*\') v="${v:1:${#v}-2}" ;; esac
    printf '%s' "$v"
}

# Managed image repositories. roll() and component_behind match containers by these.
REPO_BACKEND="ghcr.io/letsrevel/revel"
REPO_FRONTEND="ghcr.io/letsrevel/revel-frontend"

# resolve_images: set IMAGE_BACKEND and IMAGE_FRONTEND to the refs Compose uses.
resolve_images() {
    local backend_tag frontend_tag
    backend_tag="${REVEL_TAG-$(_env_file_value REVEL_TAG)}"
    frontend_tag="${REVEL_FRONTEND_TAG-$(_env_file_value REVEL_FRONTEND_TAG)}"
    IMAGE_BACKEND="${REPO_BACKEND}:${backend_tag:-latest}"
    IMAGE_FRONTEND="${REPO_FRONTEND}:${frontend_tag:-latest}"
}
resolve_images

# pin_notice: print a note when the backend or the frontend does not follow `latest`,
# so that a deploy without a tag that stays on the pin ("No new images") is not a surprise.
pin_notice() {
    case "$IMAGE_BACKEND" in
        *:latest) ;;
        *) echo -e "${YELLOW:-}Note: the backend is pinned to ${IMAGE_BACKEND##*:} (REVEL_TAG). To follow latest again, deploy with the tag 'latest'.${NC:-}" ;;
    esac
    case "$IMAGE_FRONTEND" in
        *:latest) ;;
        *) echo -e "${YELLOW:-}Note: the frontend is pinned to ${IMAGE_FRONTEND##*:} (REVEL_FRONTEND_TAG). A deploy with a second tag changes it.${NC:-}" ;;
    esac
}

# expected_ref <container image ref>: the ref this container must run (IMAGE_BACKEND
# or IMAGE_FRONTEND), matched by repository; empty for any other image.
expected_ref() {
    case "$1" in
        "$REPO_BACKEND":*) printf '%s' "$IMAGE_BACKEND" ;;
        "$REPO_FRONTEND":*) printf '%s' "$IMAGE_FRONTEND" ;;
    esac
}
# valid_tag <tag>: succeeds for a Docker tag (letters, digits, _ . -; 1-128 chars).
valid_tag() {
    [[ "$1" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]
}

# check_images: fail with a clear message when REVEL_TAG or REVEL_FRONTEND_TAG
# (from the shell or .env) is not a valid tag, for example when an inline comment
# was read into the value. Without this, the pull fails with "invalid reference".
check_images() {
    local ref
    for ref in "$IMAGE_BACKEND" "$IMAGE_FRONTEND"; do
        if ! valid_tag "${ref##*:}"; then
            echo "Invalid image tag in '$ref'. Check REVEL_TAG / REVEL_FRONTEND_TAG in the shell and in .env (write KEY=value, with no inline comment)." >&2
            return 1
        fi
    done
}

# use_backend_tag <tag>: deploy this backend tag in the current run. It exports
# REVEL_TAG, so every `docker compose` call of this run uses the tag. It does not
# write .env: call save_backend_tag after the pull succeeds. It also takes the
# rotation lock (lock_rotation) for the rest of the run.
use_backend_tag() {
    if ! valid_tag "$1"; then
        echo "Invalid image tag: '$1' (use letters, digits, _ . -; for example 3.2.0 or latest)." >&2
        return 1
    fi
    if [ -L .env ]; then
        echo ".env is a symlink: set REVEL_TAG=$1 in the target file, then run the deploy without a tag." >&2
        return 1
    fi
    lock_rotation || return 1
    export REVEL_TAG="$1"
    resolve_images
}

# use_frontend_tag <tag>: the same for the frontend image (REVEL_FRONTEND_TAG).
# Call it after use_backend_tag, which takes the rotation lock for the run. It does
# not write .env: call save_frontend_tag after the pull succeeds.
use_frontend_tag() {
    if ! valid_tag "$1"; then
        echo "Invalid frontend image tag: '$1' (use letters, digits, _ . -; for example 2.41.0)." >&2
        return 1
    fi
    export REVEL_FRONTEND_TAG="$1"
    resolve_images
}

# lock_rotation: take the lock that rotate.py holds while it changes .env
# (rotation/state.lock, flock), and keep it until this script exits. A tagged
# deploy writes .env, so it must not run during a rotation: one write would undo
# the other. Fails at once, like rotate.py, because a rotation holds the lock
# across its prompts. rotate.py only calls `roll`, which never takes this lock.
# deploy-rollout.sh also takes it for a deploy without a tag, which rolls services onto .env.
lock_rotation() {
    if ! command -v flock >/dev/null 2>&1; then
        echo "flock not found (util-linux), so the deploy cannot check for a running rotation: it stops. Install flock, or set REVEL_TAG in .env by hand and deploy without a tag." >&2
        return 1
    fi
    if ! { mkdir -p rotation && (umask 077 && : >>rotation/state.lock) && exec 9>>rotation/state.lock; } 2>/dev/null; then
        echo "Cannot open rotation/state.lock for writing (check its owner and mode): the deploy stops." >&2
        return 1
    fi
    if ! flock -n 9; then
        echo "A rotate.py command is running (rotation/state.lock). Run the deploy after it ends." >&2
        exec 9>&-
        return 1
    fi
}

# unfinished_rotation: print the names (never values) of the secrets for which .env and the
# live service can differ after a stopped rotate.py command: `pending`, or staged but not rolled
# and verified (`unrolled`). `rotate.py rollback` resolves both. Not listed:
# - a finished stage, which waits for `finalize` for days;
# - `rollback_incomplete`: the live service and .env hold the old value again, only the roll or the
#   verify failed. A deploy can be the way to repair that, so it must not wait for the rollback;
# - `idle`, where `unrolled` can still be true after a rollback.
# Fails when the state file exists but cannot be read.
unfinished_rotation() {
    [ -f rotation/state.json ] || return 0
    python3 -c '
import json
with open("rotation/state.json", encoding="utf-8") as f:
    secrets = json.load(f)["secrets"]
print(" ".join(sorted(n for n, e in secrets.items() if not e.get("rollback_incomplete") and (
    e.get("step") == "pending" or (e.get("step") == "staged" and e.get("unrolled"))))))' 2>/dev/null
}

# save_backend_tag <tag>: write REVEL_TAG=<tag> to ./.env, so that later compose
# commands (up -d, roll, rotation) keep the same image. Without this, they would
# read the old value and move the services off the deployed tag. The new file
# keeps the mode and owner of .env and replaces it atomically. The temp name
# matches the `.env.bak.*` rule in .gitignore, so a copy that an interrupt leaves
# behind is never committed.
save_backend_tag() {
    _save_env_tag REVEL_TAG "$1"
}

# save_frontend_tag <tag>: the same for REVEL_FRONTEND_TAG.
save_frontend_tag() {
    _save_env_tag REVEL_FRONTEND_TAG "$1"
}

# _save_env_tag <KEY> <tag>: replace the first KEY= line of ./.env (drop any later
# ones), or append it, as described for save_backend_tag.
_save_env_tag() {
    local tmp=".env.bak.revel-tag.$$"
    cp -p .env "$tmp"
    awk -v key="$1" -v tag="$2" '
        $0 ~ "^[[:space:]]*(export[[:space:]]+)?" key "[[:space:]]*=" { if (!done) { print key "=" tag; done = 1 }; next }
        { print }
        END { if (!done) print key "=" tag }
    ' .env > "$tmp" || { rm -f "$tmp"; return 1; }
    mv "$tmp" .env
}

# image_id <image_ref>
# Prints the local image ID (sha256:...) for a tag, or nothing if the image is
# not present locally. Never fails the caller — a missing image is a valid
# "before" state (first-ever pull), reported as an empty string.
image_id() {
    docker image inspect --format '{{.Id}}' "$1" 2>/dev/null || true
}
