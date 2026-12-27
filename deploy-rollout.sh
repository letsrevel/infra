#!/bin/bash
set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

cd "$(dirname "$0")"

# Discord deploy-notification helpers (best-effort, never fail the deploy).
# shellcheck source=notify-discord.sh
source "./notify-discord.sh"
# Image-change detection (IMAGE_BACKEND/IMAGE_FRONTEND, image_id).
# shellcheck source=image-diff.sh
source "./image-diff.sh"
# Compose-config change detection (load_config_hashes, config_changed).
# shellcheck source=config-diff.sh
source "./config-diff.sh"
# Caddy reload that sees a replaced Caddyfile (reload_caddy, caddyfile_state).
# shellcheck source=caddy-reload.sh
source "./caddy-reload.sh"

# The docker-rollout plugin is pinned: this commit (v0.14 plus a 3 s settle time) and its
# checksum. Read the plugin source again before a bump, see mixed_replicas (infra#88).
ROLLOUT_COMMIT="f71cfaf1f0216576f615c814318a9dfc950bd9c8"
ROLLOUT_SHA256="d6afe855b40fbc9fdb6ae182fd9fa414d96e0bc0717ff2598eabea1d5fb8d8f8"

# Services that can run two replicas side by side: `docker rollout`, zero downtime.
# beat and telegram cannot, so they are recreated.
ROLLING_SERVICES=(web celery_default celery_webhooks frontend)
BACKEND_SERVICES=(web celery_default celery_webhooks beat telegram)

# rollout_sha256 <file>: the checksum, or nothing when the file is missing.
rollout_sha256() {
    [ -f "$1" ] || return 0
    sha256sum "$1" | cut -d' ' -f1
}

# Install the pinned docker-rollout. Another version that is already there is replaced.
install_rollout() {
    local dir=~/.docker/cli-plugins tmp
    if [ "$(rollout_sha256 "$dir/docker-rollout")" = "$ROLLOUT_SHA256" ]; then
        echo -e "${GREEN}docker-rollout already installed${NC}"
        return 0
    fi
    echo -e "${YELLOW}Installing docker-rollout (${ROLLOUT_COMMIT})...${NC}"
    mkdir -p "$dir"
    tmp=$(mktemp "$dir/.docker-rollout.XXXXXX")
    if ! curl -fsSL "https://raw.githubusercontent.com/wowu/docker-rollout/${ROLLOUT_COMMIT}/docker-rollout" -o "$tmp"; then
        rm -f "$tmp"
        echo -e "${RED}Cannot download docker-rollout. Nothing was installed.${NC}" >&2
        return 1
    fi
    if [ "$(rollout_sha256 "$tmp")" != "$ROLLOUT_SHA256" ]; then
        rm -f "$tmp"
        echo -e "${RED}The docker-rollout download has the wrong checksum. Nothing was installed.${NC}" >&2
        return 1
    fi
    chmod 755 "$tmp"
    mv "$tmp" "$dir/docker-rollout"
    echo -e "${GREEN}docker-rollout installed${NC}"
}

# mixed_replicas <service> <deploy|roll>
# Succeeds, with a message, when the service has running and stopped replicas together, or
# when `ps` fails: the caller must then stop. A running `docker compose run` container counts
# too: only `ps -a` lists it, so docker-rollout takes it for a stopped replica and fails.
# Confirmed in the source of docker-rollout v0.14 and in a real run (infra#88): when any
# replica is stopped, it removes only the stopped ones, runs `up --no-recreate` and exits 0.
# The running replicas keep the old image and the old .env, and the rollout looks successful.
mixed_replicas() {
    local svc=$1 verb=$2 all running cid mixed=0
    if ! all=$(docker compose ps -a -q "$svc") || ! running=$(docker compose ps -q "$svc"); then
        echo -e "${RED}docker compose ps failed for $svc${NC}" >&2
        return 0
    fi
    if [ -n "$running" ]; then
        [ "$(wc -w <<<"$running")" -eq "$(wc -w <<<"$all")" ] || mixed=1
    else
        # No replica runs: fine, unless a `run` container is open. docker-rollout cannot remove it.
        for cid in $all; do
            [ "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.oneoff"}} {{.State.Running}}' "$cid" 2>/dev/null)" != "True true" ] || mixed=1
        done
    fi
    [ "$mixed" -eq 1 ] || return 1
    echo -e "${RED}$svc has running and stopped replicas: $verb would leave a running replica on the old image or the old .env. Remove the stopped container, or end an open 'docker compose run $svc' ('docker compose ps -a', then 'docker rm <id>'), and re-run $verb.${NC}" >&2
}

# is_rolling <service>: succeeds for a service that `docker rollout` replaces.
is_rolling() {
    case " ${ROLLING_SERVICES[*]} " in *" $1 "*) return 0 ;; esac
    return 1
}

# replace_service <service>: replace its containers, with zero downtime where possible.
replace_service() {
    if is_rolling "$1"; then
        echo -e "${YELLOW}Rolling out $1...${NC}"
        docker rollout -t 120 "$1"
    else
        echo -e "${YELLOW}Recreating $1...${NC}"
        docker compose up -d --no-deps --force-recreate "$1"
    fi
}

# report_not_applied: name the config changes that a deploy never applies by itself: the
# database, the proxy and the observability services, and a replaced Caddyfile.
report_not_applied() {
    local svc
    while read -r svc _; do
        case " ${BACKEND_SERVICES[*]} frontend post_deploy " in *" $svc "*) continue ;; esac
        if [ -n "$svc" ] && config_changed "$svc"; then
            echo -e "${YELLOW}NOT APPLIED: the config of $svc changed, or it has no container. A deploy does not touch it. In a maintenance window: docker compose up -d --no-deps $svc${NC}"
        fi
    done <<<"$CONFIG_HASHES"
    case "$(caddyfile_state)" in
        stale) echo -e "${YELLOW}NOT APPLIED: the Caddyfile changed. To reload it with no downtime: $0 reload-caddy${NC}" ;;
        unknown) echo -e "${YELLOW}WARNING: cannot compare the Caddyfile with the caddy container: it is not checked.${NC}" ;;
    esac
}

# component_behind <image_ref> <service...>
# Succeeds when any container (running or stopped) of these services runs an image ID
# that differs from the local tag's image, or was created from another image ref (a new
# REVEL_TAG with the same image ID). Used so a `deploy` that was cut short, or a `pull`
# done by hand, is still finished by the next `deploy`, and so a container never keeps
# an old ref that a later `docker compose up -d` would recreate without a rollout.
component_behind() {
    local ref=$1 cid ids want svc
    shift
    want=$(image_id "$ref")
    [ -n "$want" ] || return 1
    for svc in "$@"; do
        # A failed `ps` must stop the deploy: an empty list would read as "not behind".
        ids=$(docker compose ps -a -q "$svc") || { echo -e "${RED}docker compose ps failed for $svc${NC}" >&2; exit 1; }
        for cid in $ids; do
            [ "$(docker inspect --format '{{.Image}}' "$cid")" != "$want" ] && return 0
            [ "$(docker inspect --format '{{.Config.Image}}' "$cid")" != "$ref" ] && return 0
        done
    done
    return 1
}

# One-time migration (causes brief downtime)
# Run this ONCE after updating config files
migrate() {
    echo -e "${YELLOW}=== ONE-TIME MIGRATION ===${NC}"
    echo -e "${RED}WARNING: This will cause brief downtime!${NC}"
    read -p "Continue? (y/N) " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        echo "Aborted."
        exit 1
    fi

    echo -e "${YELLOW}Stopping services...${NC}"
    docker compose down web frontend celery_default celery_webhooks

    echo -e "${YELLOW}Starting services with new config...${NC}"
    docker compose up -d

    echo -e "${YELLOW}Restarting Alloy to pick up new config...${NC}"
    docker compose restart alloy

    echo -e "${YELLOW}Reloading Caddy config...${NC}"
    reload_caddy

    echo -e "${GREEN}Migration complete!${NC}"
    echo -e "Future deploys will be zero-downtime using: ${YELLOW}$0 deploy${NC}"
}

# Zero-downtime deployment. Optional arguments: a backend image tag (for example
# 3.2.0, or latest), then a frontend image tag (for example 2.41.0). With a tag,
# the deploy pulls that tag and, after the pull succeeds, writes REVEL_TAG=<tag>
# (and REVEL_FRONTEND_TAG=<fe_tag>) to .env. Without a tag, it uses the values
# from .env (default latest), as before. A frontend tag needs a backend tag.
deploy() {
    local tag="${1:-}" fe_tag="${2:-}"
    echo -e "${YELLOW}=== ZERO-DOWNTIME DEPLOY ===${NC}"
    if [ -n "$fe_tag" ] && [ -z "$tag" ]; then
        echo -e "${RED}A frontend tag needs a backend tag: $0 deploy <backend_tag> <frontend_tag>${NC}" >&2
        return 1
    fi
    if [ -n "$tag" ]; then
        use_backend_tag "$tag" || return 1
    fi
    if [ -z "$tag" ]; then
        # Without a tag the deploy does not write .env, but it rolls services onto it. During a
        # rotation, that would race the `roll` of rotate.py. No flock: warn, as before.
        if command -v flock >/dev/null 2>&1; then
            lock_rotation || return 1
        else
            echo -e "${YELLOW}WARNING: flock not found: a running rotate.py command is not detected.${NC}"
        fi
    fi
    if [ -n "$fe_tag" ]; then
        use_frontend_tag "$fe_tag" || return 1
    fi
    check_images || return 1
    # A stopped rotate.py command can leave .env, the live credential, PgBouncer and the services
    # on different values. Only rotate.py can resolve that. Its lock is free then.
    local unfinished
    unfinished=$(unfinished_rotation) ||
        echo -e "${YELLOW}WARNING: cannot read rotation/state.json: an interrupted rotate.py command is not detected.${NC}"
    if [ -n "$unfinished" ]; then
        echo -e "${RED}A rotate.py command did not finish ($unfinished): the services and .env can hold different secrets. Run 'python3 rotation/rotate.py status', then 'python3 rotation/rotate.py rollback <name>' for each of them ('rollback aws' or 'rollback apple_wallet' for a member of that bundle), and deploy again.${NC}" >&2
        return 1
    fi
    local svc
    echo -e "${YELLOW}Backend image: ${IMAGE_BACKEND}${NC}"
    [ -z "$fe_tag" ] || echo -e "${YELLOW}Frontend image: ${IMAGE_FRONTEND}${NC}"
    [ -n "$tag" ] || pin_notice

    # Snapshot image IDs, pull, snapshot again: only roll out a component whose
    # image actually moved. `docker rollout` / `--force-recreate` recreate
    # containers unconditionally, so gating here is what saves the needless churn.
    local old_backend old_frontend new_backend new_frontend
    old_backend=$(image_id "$IMAGE_BACKEND")
    old_frontend=$(image_id "$IMAGE_FRONTEND")

    echo -e "${YELLOW}Pulling images...${NC}"
    docker compose pull web frontend celery_default celery_webhooks beat telegram
    new_backend=$(image_id "$IMAGE_BACKEND")
    new_frontend=$(image_id "$IMAGE_FRONTEND")

    local backend_changed=0 frontend_changed=0
    [ "$old_backend" != "$new_backend" ] && backend_changed=1
    [ "$old_frontend" != "$new_frontend" ] && frontend_changed=1
    # A container that still runs an older image than the local tag is also rolled
    # (an earlier deploy or a manual pull moved the tag but did not finish).
    component_behind "$IMAGE_BACKEND" "${BACKEND_SERVICES[@]}" && backend_changed=1
    component_behind "$IMAGE_FRONTEND" frontend && frontend_changed=1

    # A moved image rolls every service of that image. Without one, a service whose compose
    # config changed is rolled alone (infra#99). Web first, frontend last, in both cases.
    local to_roll=()
    load_config_hashes
    for svc in "${BACKEND_SERVICES[@]}"; do
        if [ "$backend_changed" -eq 1 ]; then
            to_roll+=("$svc")
        elif config_changed "$svc"; then
            echo -e "${YELLOW}$svc: the config changed, or it has no container.${NC}"
            to_roll+=("$svc")
        fi
    done

    local roll_frontend=$frontend_changed
    if [ "$frontend_changed" -eq 0 ] && config_changed frontend; then
        echo -e "${YELLOW}frontend: the config changed, or it has no container.${NC}"
        roll_frontend=1
    fi

    # Only the services that this run replaces: the state of another one must not block a
    # release or a rollback. The pull changed no container and .env is not written yet, so a
    # refusal leaves everything as it runs now (infra#85).
    local mixed=0 checked=(${to_roll[@]+"${to_roll[@]}"})
    [ "$roll_frontend" -eq 0 ] || checked+=(frontend)
    for svc in ${checked[@]+"${checked[@]}"}; do
        if is_rolling "$svc" && mixed_replicas "$svc" deploy; then mixed=1; fi
    done
    if [ "$mixed" -eq 1 ]; then
        echo -e "${RED}Nothing was replaced and .env is unchanged, but the images are pulled: roll and rotate.py can refuse to run until a deploy completes.${NC}" >&2
        return 1
    fi

    # The pull succeeded, so the tag exists: keep it in .env for later compose commands.
    if [ -n "$tag" ]; then
        save_backend_tag "$tag"
        echo -e "${GREEN}Saved REVEL_TAG=${tag} in .env${NC}"
    fi
    if [ -n "$fe_tag" ]; then
        save_frontend_tag "$fe_tag"
        echo -e "${GREEN}Saved REVEL_FRONTEND_TAG=${fe_tag} in .env${NC}"
    fi

    if [ "${#to_roll[@]}" -eq 0 ] && [ "$roll_frontend" -eq 0 ]; then
        echo -e "${GREEN}No new images — nothing to deploy.${NC}"
        report_not_applied
        return 0
    fi

    [ "$backend_changed" -eq 1 ] || echo -e "${GREEN}Backend image unchanged.${NC}"
    for svc in ${to_roll[@]+"${to_roll[@]}"}; do
        replace_service "$svc"
    done

    if [ "$backend_changed" -eq 1 ]; then
        # Post-deploy tasks (revel-backend#1510). web is healthy at this point, so its
        # entrypoint has run `migrate`. Run in the foreground so the per-task lines show
        # in this output. --no-deps: do not touch web again. A failure here does not
        # fail the deploy, because the new release is already live. The status check
        # shows which tasks need attention.
        # A rollback (revelctl rollback) sets REVEL_SKIP_POST_DEPLOY=1: the tasks of a
        # newer release must not run against older code.
        if [ "${REVEL_SKIP_POST_DEPLOY:-}" = "1" ]; then
            echo -e "${YELLOW}Skipping post-deploy tasks (REVEL_SKIP_POST_DEPLOY=1, rollback).${NC}"
        else
            echo -e "${YELLOW}Running post-deploy tasks...${NC}"
            if ! docker compose run --rm --no-deps post_deploy; then
                echo -e "${RED}WARNING: the post-deploy runner did not finish. Read its output above.${NC}"
            fi
            if ! docker compose run --rm --no-deps post_deploy python manage.py post_deploy_status --check; then
                echo -e "${RED}WARNING: post-deploy tasks need attention (see the status above).${NC}"
            fi
        fi
    fi

    if [ "$roll_frontend" -eq 1 ]; then
        replace_service frontend
    else
        echo -e "${GREEN}Frontend unchanged — skipping frontend.${NC}"
    fi

    echo -e "${GREEN}Deploy complete!${NC}"
    report_not_applied

    # Announce the live versions on Discord (no-op without webhook URLs). This
    # script doesn't load .env, so pull the webhook vars from it explicitly.
    # Only announce a component whose image moved: a config change is not a release.
    _load_discord_env
    if [ "$backend_changed" -eq 1 ]; then
        notify_deploy "${DISCORD_BACKEND_WEBHOOK_URL:-}" "🚀" "Backend" "$(get_backend_version)" 5763719
    fi
    if [ "$frontend_changed" -eq 1 ]; then
        notify_deploy "${DISCORD_FRONTEND_WEBHOOK_URL:-}" "🎨" "Frontend" "$(get_frontend_version)" 5793266
    fi
}

# Roll services onto the current .env / compose config WITHOUT pulling images or
# migrating, so an env-only change (e.g. a secret rotation) never ships new code.
# Same per-service sequence as `deploy`. With no arguments it rolls the app services;
# services outside the active compose profiles are skipped. Refuses a service whose running container uses an
# older image than the local tag. Never `up -d` the whole stack.
roll() {
    local order=(web celery_default celery_webhooks beat telegram frontend) requested=("$@") svcs=() svc active
    [ "${#requested[@]}" -eq 0 ] && requested=("${order[@]}")

    # Known app services first, in deploy order, then anything else as given.
    for svc in "${order[@]}"; do
        case " ${requested[*]} " in *" $svc "*) svcs+=("$svc") ;; esac
    done
    for svc in "${requested[@]}"; do
        case " ${order[*]} " in *" $svc "*) ;; *) svcs+=("$svc") ;; esac
    done

    # A name that is not defined at all is a typo: fail before rolling anything.
    # One that is defined but sits in an inactive profile is skipped with a note.
    local defined bad=0
    defined=$(docker compose --profile '*' config --services)
    for svc in "${svcs[@]}"; do
        if ! grep -Fqx -- "$svc" <<<"$defined"; then
            echo -e "${RED}Unknown service: $svc (not defined in docker-compose.yml).${NC}" >&2
            bad=1
        fi
    done
    [ "$bad" -eq 0 ] || return 1

    active=$(docker compose config --services)

    # A local tag that moved since the containers were created (a `deploy` that pulled and then stopped before
    # its migrate/roll) would ship new code without its migrations: refuse and let `deploy` finish first.
    local cid cids ref want_ref stale=0
    for svc in "${svcs[@]}"; do
        grep -Fqx -- "$svc" <<<"$active" || continue
        cids=$(docker compose ps -a -q "$svc") || { echo -e "${RED}docker compose ps failed for $svc${NC}" >&2; return 1; }
        if is_rolling "$svc" && mixed_replicas "$svc" roll; then
            stale=1
        fi
        for cid in $cids; do
            ref=$(docker inspect --format '{{.Config.Image}}' "$cid") || {
                echo -e "${RED}$svc: container changed during the check; re-run roll.${NC}" >&2
                return 1
            }
            # Only the images with migrations (backend, frontend) are checked; canary,
            # alertmanager, grafana and the like are never managed by `deploy`. Match by
            # repository: a container on another tag than REVEL_TAG / REVEL_FRONTEND_TAG
            # (a pinned deploy that stopped after it saved the tag, or a hand edit of .env)
            # must not be rolled onto the new tag by roll.
            want_ref=$(expected_ref "$ref")
            [ -n "$want_ref" ] || continue
            if [ "$ref" != "$want_ref" ]; then
                echo -e "${RED}$svc runs $ref, but REVEL_TAG / REVEL_FRONTEND_TAG select $want_ref: run '$0 deploy' (roll never changes images).${NC}" >&2
                stale=1
                continue
            fi
            if [ -n "$(image_id "$ref")" ] && [ "$(docker inspect --format '{{.Image}}' "$cid")" != "$(image_id "$ref")" ]; then
                echo -e "${RED}$svc runs an older image than the local $ref: run '$0 deploy' (it applies the migrations through the web rollout and rolls the rest; roll never changes images).${NC}" >&2
                stale=1
            fi
        done
    done
    [ "$stale" -eq 0 ] || return 1

    for svc in "${svcs[@]}"; do
        if ! grep -Fqx -- "$svc" <<<"$active"; then
            echo -e "${YELLOW}Skipping $svc (defined, but not in the active compose profiles).${NC}"
            continue
        fi
        replace_service "$svc"
    done
    echo -e "${GREEN}Roll complete!${NC}"
}

# Show usage
usage() {
    echo "Usage: $0 {install|migrate|deploy [tag [frontend_tag]]|roll [service...]|reload-caddy}"
    echo ""
    echo "Commands:"
    echo "  install  - Install the pinned docker-rollout plugin (replaces another version)"
    echo "  migrate  - One-time migration (causes downtime, run once after config update)"
    echo "  deploy   - Zero-downtime deployment (use for all future deploys)."
    echo "             Optional tag pins the backend image, e.g. '$0 deploy 3.2.0'."
    echo "             The tag is saved in .env as REVEL_TAG; '$0 deploy latest' follows latest again."
    echo "             A second tag pins the frontend too (REVEL_FRONTEND_TAG), e.g. '$0 deploy 3.2.0 2.41.0'."
    echo "  roll     - Roll services onto the current .env, no pull, no migrate (secret rotation)"
    echo "  reload-caddy - Reload Caddy from the Caddyfile on the host, also after a git pull"
    echo ""
    echo "First time setup:"
    echo "  1. $0 install"
    echo "  2. $0 migrate"
    echo ""
    echo "Future deploys:"
    echo "  $0 deploy"
}

case "${1:-}" in
    install)
        install_rollout
        ;;
    migrate)
        install_rollout
        migrate
        ;;
    deploy)
        deploy "${2:-}" "${3:-}"
        ;;
    roll)
        shift
        roll "$@"
        ;;
    reload-caddy)
        reload_caddy
        ;;
    *)
        usage
        exit 1
        ;;
esac
