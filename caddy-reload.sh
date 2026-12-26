# shellcheck shell=bash
# Caddy reload helpers, sourced by deploy.sh and deploy-rollout.sh (after image-diff.sh).
#
# The Caddyfile is a single-file bind mount. `git pull` replaces the file, so a running
# container keeps the old one, and a plain `caddy reload` reloads the OLD config and
# reports success (infra#79). So compare the host file with the file in the container first.

CADDY_MOUNTED=/etc/caddy/Caddyfile
CADDY_NEW=/tmp/Caddyfile.new
# The last copy that Caddy accepted, so caddyfile_state can tell that it is already applied.
CADDY_APPLIED=/tmp/Caddyfile.applied

# caddy_host_file: the host file that docker-compose.yml mounts. Shell wins over .env, as in Compose.
caddy_host_file() {
    local path
    path="${CADDYFILE_PATH-$(_env_file_value CADDYFILE_PATH)}"
    printf '%s' "${path:-./Caddyfile}"
}

# _caddy_same <file in the container>: 0 same as the host file, 1 different, 2 cannot compare.
_caddy_same() {
    local host rc
    host=$(caddy_host_file)
    [ -r "$host" ] || return 2
    # `if` keeps `set -e` out; both exit codes are read from PIPESTATUS.
    if docker compose exec -T caddy cat "$1" </dev/null 2>/dev/null | cmp -s - "$host"; then
        return 0
    else
        rc=("${PIPESTATUS[@]}")
    fi
    [ "${rc[0]}" -eq 0 ] || return 2
    return 1
}

# caddyfile_state: same | stale | unknown.
caddyfile_state() {
    local rc=0
    _caddy_same "$CADDY_MOUNTED" || rc=$?
    if [ "$rc" -eq 1 ] && _caddy_same "$CADDY_APPLIED"; then rc=0; fi
    case "$rc" in 0) echo same ;; 1) echo stale ;; *) echo unknown ;; esac
}

# reload_caddy: graceful reload from the Caddyfile that is on the host now. Non-zero, with a
# message, when any step fails: Caddy then keeps serving the previous config.
reload_caddy() {
    local host rc=0 config=$CADDY_MOUNTED
    host=$(caddy_host_file)
    _caddy_same "$CADDY_MOUNTED" || rc=$?
    if [ "$rc" -eq 2 ]; then
        echo -e "${RED:-}Cannot compare $host with $CADDY_MOUNTED in the caddy container: no reload. Is caddy running, and is $host readable?${NC:-}" >&2
        return 1
    fi
    if [ "$rc" -eq 1 ]; then
        echo -e "${YELLOW:-}The caddy container still has an older Caddyfile: reload from a copy of $host.${NC:-}"
        if ! docker compose cp -L "$host" "caddy:$CADDY_NEW"; then
            echo -e "${RED:-}Cannot copy $host into the caddy container: no reload.${NC:-}" >&2
            return 1
        fi
        config=$CADDY_NEW
    fi
    if ! docker compose exec -T caddy caddy reload --config "$config" --adapter caddyfile </dev/null; then
        echo -e "${RED:-}caddy reload failed: the previous config is still serving. Fix $host and reload again.${NC:-}" >&2
        return 1
    fi
    if [ "$config" = "$CADDY_NEW" ]; then
        # Bookkeeping only: without it, the next deploy prints the Caddyfile notice again.
        docker compose exec -T caddy mv "$CADDY_NEW" "$CADDY_APPLIED" </dev/null || true
    fi
}
