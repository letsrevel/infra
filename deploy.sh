#!/bin/bash
set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Discord deploy-notification helpers (best-effort, never fail the deploy).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=notify-discord.sh
source "$SCRIPT_DIR/notify-discord.sh"
# Image-change detection (IMAGE_BACKEND/IMAGE_FRONTEND, image_id).
# shellcheck source=image-diff.sh
source "$SCRIPT_DIR/image-diff.sh"

echo -e "${GREEN}Revel Infrastructure Deployment${NC}"
echo "=================================="
echo ""

# Check if .env exists
if [ ! -f .env ]; then
    echo -e "${RED}Error: .env file not found!${NC}"
    echo "Please create a .env file from .env.example:"
    echo "  cp .env.example .env"
    echo "  # Then edit .env with your configuration"
    exit 1
fi

# Check if Docker is running
if ! docker info > /dev/null 2>&1; then
    echo -e "${RED}Error: Docker is not running!${NC}"
    exit 1
fi

# Check if Docker Compose is available
if ! command -v docker compose &> /dev/null; then
    echo -e "${RED}Error: Docker Compose is not installed!${NC}"
    exit 1
fi

echo -e "${YELLOW}Checking configuration...${NC}"

# Body of a double-quoted .env value, decoded as Compose does: \a \b \f \n \r \t \v
# \\ \" \$ become the character; any other \X is kept as is, backslash included.
# Compose's \0ddd octal escapes aren't mirrored: vanishingly rare in a .env.
dq_decode() {
    local s="$1" out="" c
    while [ -n "$s" ]; do
        c="${s:0:1}" s="${s:1}"
        if [ "$c" = "\\" ] && [ -n "$s" ]; then
            c="${s:0:1}" s="${s:1}"
            case "$c" in
            a) c=$'\a' ;; b) c=$'\b' ;; f) c=$'\f' ;; n) c=$'\n' ;;
            r) c=$'\r' ;; t) c=$'\t' ;; v) c=$'\v' ;;
            \\ | \" | \$) ;;
            *) c="\\$c" ;;
            esac
        fi
        out+="$c"
    done
    printf '%s' "$out"
}
# Right-hand side of a KEY=value line, read the way Compose does: "..." decodes escapes
# via dq_decode, '...' only turns \' into ', and anything after the closing quote (a
# trailing comment) is ignored; an unquoted value stops at " #" and loses surrounding
# whitespace. Regexes live in variables: bash 3.2 treats a quoted pattern literally.
env_decode() {
    local v="$1" dq='^"(([^"\\]|\\.)*)"' sq="^'(([^'\\\\]|\\\\.)*)'"
    if [[ $v =~ $dq ]]; then
        dq_decode "${BASH_REMATCH[1]}"
    elif [[ $v =~ $sq ]]; then
        printf '%s' "${BASH_REMATCH[1]}" | sed "s/\\\\'/'/g"
    else
        v="${v%% #*}"
        v="${v#"${v%%[![:space:]]*}"}"
        printf '%s' "${v%"${v##*[![:space:]]}"}"
    fi
}

# Load environment variables. Parse line-by-line instead of sourcing so a
# value with unquoted spaces or shell metacharacters can't break the script.
# Exported values win over .env when Compose interpolates ${VAR} (WEB_MEM_LIMIT,
# CANARY_PASSWORD, ...), so each value must reach the shell exactly as Compose
# would read it: a value setup.sh escaped ("p\$ss") decoded to p$ss (#56), and
# an inline comment or trailing whitespace dropped rather than passed through.
# As in Compose and deploy-rollout.sh, an image tag set in the shell wins over .env.
# Record that before the loop: a duplicate key in .env must still take the last value.
shell_revel_tag="${REVEL_TAG+set}" shell_revel_frontend_tag="${REVEL_FRONTEND_TAG+set}"
# Each line is read in the forms Compose accepts (and setup.sh / image-diff.sh read):
# leading space, an `export ` prefix and spaces around `=`. A skipped form would let an
# earlier duplicate win here, while Compose and deploy-rollout.sh take the last value.
while IFS= read -r line; do
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    line="${line#"${line%%[![:space:]]*}"}"
    if [[ "$line" =~ ^export[[:space:]]+ ]]; then
        line="${line#export}"
        line="${line#"${line%%[![:space:]]*}"}"
    fi
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    key="${key%"${key##*[![:space:]]}"}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    [ "$key" = REVEL_TAG ] && [ -n "$shell_revel_tag" ] && continue
    [ "$key" = REVEL_FRONTEND_TAG ] && [ -n "$shell_revel_frontend_tag" ] && continue
    raw="${line#*=}"
    raw="${raw#"${raw%%[![:space:]]*}"}" # a space after = must not hide the quotes from env_decode
    value="$(env_decode "$raw")"
    export "$key=$value"
done < .env

# Check critical environment variables
REQUIRED_VARS=("DB_NAME" "DB_USER" "DB_PASSWORD")
MISSING_VARS=()

for var in "${REQUIRED_VARS[@]}"; do
    if [ -z "${!var}" ]; then
        MISSING_VARS+=("$var")
    fi
done

if [ ${#MISSING_VARS[@]} -ne 0 ]; then
    echo -e "${RED}Error: Missing required environment variables:${NC}"
    for var in "${MISSING_VARS[@]}"; do
        echo "  - $var"
    done
    exit 1
fi

echo -e "${GREEN}✓ Configuration validated${NC}"
echo ""

# Parse command line arguments
COMMAND=${1:-up}

case $COMMAND in
    up)
        echo -e "${YELLOW}Starting services...${NC}"
        docker compose up -d
        echo ""
        echo -e "${GREEN}✓ Services started${NC}"
        echo ""
        echo "Access your services at:"
        # Same defaults as the Caddyfile; .env overrides them.
        env_domain() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d "\"'" || true; }
        FRONTEND_DOMAIN_SHOWN="$(env_domain FRONTEND_DOMAIN)"
        API_DOMAIN_SHOWN="$(env_domain API_DOMAIN)"
        GRAFANA_DOMAIN_SHOWN="$(env_domain GRAFANA_DOMAIN)"
        echo "  - Frontend: https://${FRONTEND_DOMAIN_SHOWN:-letsrevel.io}"
        echo "  - API: https://${API_DOMAIN_SHOWN:-api.letsrevel.io}"
        echo "  - Grafana: https://${GRAFANA_DOMAIN_SHOWN:-grafana.letsrevel.io}"
        echo ""
        echo "To view logs, run: docker compose logs -f"
        ;;

    down)
        echo -e "${YELLOW}Stopping services...${NC}"
        docker compose down
        echo -e "${GREEN}✓ Services stopped${NC}"
        ;;

    restart)
        echo -e "${YELLOW}Restarting services...${NC}"
        docker compose restart
        echo -e "${GREEN}✓ Services restarted${NC}"
        ;;

    logs)
        SERVICE=${2:-}
        if [ -z "$SERVICE" ]; then
            docker compose logs -f
        else
            docker compose logs -f "$SERVICE"
        fi
        ;;

    ps)
        docker compose ps
        ;;

    pull)
        echo -e "${YELLOW}Pulling latest images...${NC}"
        docker compose pull
        echo -e "${GREEN}✓ Images updated${NC}"
        ;;

    update)
        # Optional argument: a backend image tag (for example 3.2.0, or latest).
        # Without it, REVEL_TAG from .env is used (default latest), as before.
        TAG=${2:-}
        resolve_images  # .env is loaded now: pick up REVEL_TAG from it
        # Snapshot image IDs across the pull so we only announce a component
        # whose image actually changed. `docker compose up -d` already recreates
        # just the containers whose image/spec moved, so recreation needs no
        # gating here — only the Discord notifications below do. Take the old
        # snapshot before a tag switch, from the ref the services use now, so a
        # switch to a tag that is already local is still announced.
        OLD_BACKEND_IMAGE_ID=$(image_id "$IMAGE_BACKEND")
        OLD_FRONTEND_IMAGE_ID=$(image_id "$IMAGE_FRONTEND")
        if [ -n "$TAG" ]; then
            use_backend_tag "$TAG" || exit 1
        fi
        check_images || exit 1
        echo -e "${YELLOW}Updating services (backend image: ${IMAGE_BACKEND})...${NC}"
        [ -n "$TAG" ] || pin_notice
        docker compose pull
        # The pull succeeded, so the tag exists: keep it in .env for later compose commands.
        if [ -n "$TAG" ]; then
            save_backend_tag "$TAG"
            echo -e "${GREEN}✓ Saved REVEL_TAG=${TAG} in .env${NC}"
        fi
        NEW_BACKEND_IMAGE_ID=$(image_id "$IMAGE_BACKEND")
        NEW_FRONTEND_IMAGE_ID=$(image_id "$IMAGE_FRONTEND")
        docker compose up -d
        # `docker compose up -d` only recreates a container when its image or
        # compose spec changes — NOT when an edited *mounted config file* changes.
        # So Caddyfile / Alloy / Prometheus config edits would otherwise be ignored.
        # Reload/restart the config-mounted services explicitly:
        echo -e "${YELLOW}Applying config changes (caddy reload, alloy/prometheus restart)...${NC}"
        # Graceful, validated reload — if the new Caddyfile is invalid, Caddy keeps
        # serving the OLD config (no downtime); we finish applying the other
        # configs, then fail the deploy so the problem can't go unnoticed.
        CADDY_RELOAD_FAILED=0
        if ! docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile; then
            CADDY_RELOAD_FAILED=1
            echo -e "${RED}WARNING: caddy reload failed — old config is still serving. Fix the Caddyfile and re-run.${NC}"
        fi
        # These don't serve user traffic, so a restart is fine to pick up config.
        # Only restart the ones present under the active COMPOSE_PROFILES — on slim
        # deployments without the observability profile they don't exist, and an
        # unconditional restart would abort the update (set -e).
        OBS_SERVICES=$(docker compose config --services 2>/dev/null \
            | grep -E '^(alloy|prometheus)$' || true)
        if [ -n "$OBS_SERVICES" ]; then
            # shellcheck disable=SC2086
            docker compose restart $OBS_SERVICES
        fi
        if [ "$CADDY_RELOAD_FAILED" -ne 0 ]; then
            echo -e "${RED}✗ Update incomplete: caddy is still serving the previous config.${NC}"
            exit 1
        fi
        echo -e "${GREEN}✓ Services updated${NC}"
        # Announce the live versions on Discord (no-op without webhook URLs).
        # Only announce a component whose image actually changed in this update.
        if [ "$OLD_BACKEND_IMAGE_ID" != "$NEW_BACKEND_IMAGE_ID" ]; then
            notify_deploy "${DISCORD_BACKEND_WEBHOOK_URL:-}" "🚀" "Backend" "$(get_backend_version)" 5763719
        fi
        if [ "$OLD_FRONTEND_IMAGE_ID" != "$NEW_FRONTEND_IMAGE_ID" ]; then
            notify_deploy "${DISCORD_FRONTEND_WEBHOOK_URL:-}" "🎨" "Frontend" "$(get_frontend_version)" 5793266
        fi
        ;;

    backup)
        echo -e "${YELLOW}Creating database backup...${NC}"
        BACKUP_FILE="backup_$(date +%Y%m%d_%H%M%S).sql"
        # The PG17/PostGIS 3.7 image has no postgis_tiger_geocoder: leave it out, or the dump cannot be restored (infra#109).
        docker compose exec -T revel_postgres pg_dump --exclude-extension=postgis_tiger_geocoder -N tiger -N tiger_data \
            -U "$DB_USER" "$DB_NAME" > "$BACKUP_FILE"
        echo -e "${GREEN}✓ Backup created: $BACKUP_FILE${NC}"
        ;;

    *)
        echo "Usage: $0 {up|down|restart|logs|ps|pull|update [tag]|backup}"
        echo ""
        echo "Commands:"
        echo "  up       - Start all services"
        echo "  down     - Stop all services"
        echo "  restart  - Restart all services"
        echo "  logs     - View logs (optionally specify service name)"
        echo "  ps       - List running services"
        echo "  pull     - Pull latest Docker images"
        echo "  update   - Pull and restart services. Optional tag pins the backend"
        echo "             image and is saved in .env as REVEL_TAG: '$0 update 3.2.0'"
        echo "             ('$0 update latest' follows latest again)"
        echo "  backup   - Create database backup"
        exit 1
        ;;
esac
