# shellcheck shell=bash
# Caddy reload helpers, sourced by deploy.sh and deploy-rollout.sh.
#
# The Caddyfile is a single-file bind mount. `git pull` replaces the file, so a running
# container keeps the old one, and a plain `caddy reload` reloads the OLD config and
# reports success (infra#79). So compare the host file with the file in the container first.

CADDY_MOUNTED=/etc/caddy/Caddyfile
CADDY_NEW=/tmp/Caddyfile.new
# The copy that Caddy serves now, or the word "pending" when a reload did not finish. /dev/shm
# is a tmpfs, so a container restart (which binds the mount to the current host file again)
# also removes this record.
CADDY_APPLIED=/dev/shm/Caddyfile.applied

# caddy_host_file: the host file that is mounted in the running container. Docker knows it, so
# .env is not parsed here: Compose accepts more forms of CADDYFILE_PATH than a simple parser.
caddy_host_file() {
    local cid path
    cid=$(docker compose ps -q caddy 2>/dev/null) && [ -n "$cid" ] || return 1
    path=$(docker inspect --format "{{range .Mounts}}{{if eq .Destination \"$CADDY_MOUNTED\"}}{{.Source}}{{end}}{{end}}" "$cid" 2>/dev/null) || return 1
    [ -n "$path" ] || return 1
    printf '%s' "$path"
}

# _caddy_same <file in the container>: 0 same as the host file, 1 different, 2 cannot compare.
# The file is read completely first: in a pipe, `cmp` stops at the first difference and the
# writer fails with SIGPIPE, which looks like a container that cannot be read.
_caddy_same() {
    local host tmp rc=0
    host=$(caddy_host_file) && [ -r "$host" ] || return 2
    tmp=$(mktemp) || return 2
    if docker compose exec -T caddy cat "$1" </dev/null >"$tmp" 2>/dev/null; then
        cmp -s "$tmp" "$host" || rc=1
    else
        rc=2
    fi
    rm -f "$tmp"
    return "$rc"
}

# caddyfile_state: same | stale | unknown. After a reload from a copy, only that copy counts:
# the mounted file is then not what Caddy serves (for example after a revert on the host).
caddyfile_state() {
    local rc=0
    _caddy_same "$CADDY_APPLIED" || rc=$?
    if [ "$rc" -eq 2 ]; then
        rc=0
        _caddy_same "$CADDY_MOUNTED" || rc=$?
    fi
    case "$rc" in 0) echo same ;; 1) echo stale ;; *) echo unknown ;; esac
}

# reload_caddy: graceful reload from the Caddyfile that is on the host now. Non-zero, with a
# message, when any step fails: Caddy then keeps serving the previous config.
# One reload at a time: two of them share the copy and the record. The lock file is not tracked
# in git, so a `git pull` does not replace it.
reload_caddy() {
    if ! command -v flock >/dev/null 2>&1; then
        echo -e "${YELLOW:-}WARNING: flock not found: do not run two Caddy reloads at the same time.${NC:-}"
        _reload_caddy
        return
    fi
    # Append creates the file; the lock opens it read-only, so it also works for another user.
    (umask 022 && : >>.caddy-reload.lock) 2>/dev/null || true
    (
        if ! flock -w 60 8; then
            echo -e "${RED:-}Another Caddy reload is running: no reload.${NC:-}" >&2
            exit 1
        fi
        _reload_caddy
    ) 8<.caddy-reload.lock
}

_reload_caddy() {
    local host rc=0 config=$CADDY_MOUNTED
    host=$(caddy_host_file) || host=""
    _caddy_same "$CADDY_MOUNTED" || rc=$?
    if [ "$rc" -eq 2 ]; then
        echo -e "${RED:-}Cannot compare the host Caddyfile (${host:-not found}) with $CADDY_MOUNTED in the caddy container: no reload. Is caddy running, and is the host file readable?${NC:-}" >&2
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
    # Written before the reload: an interrupt or a failure then repeats the deploy notice, and
    # never hides it. The record is for caddyfile_state only, so an error here is not fatal.
    docker compose exec -T caddy sh -c "echo pending >$CADDY_APPLIED" </dev/null || true
    if ! docker compose exec -T caddy caddy reload --config "$config" --adapter caddyfile </dev/null; then
        echo -e "${RED:-}caddy reload failed: the previous config is still serving. Fix $host and reload again.${NC:-}" >&2
        return 1
    fi
    if [ "$config" = "$CADDY_NEW" ]; then
        docker compose exec -T caddy mv "$CADDY_NEW" "$CADDY_APPLIED" </dev/null || true
    else
        docker compose exec -T caddy rm -f "$CADDY_APPLIED" </dev/null || true
    fi
    # Name the file: after a change of CADDYFILE_PATH, the container still mounts the old one.
    echo -e "${GREEN:-}Caddy serves $host. (A change of CADDYFILE_PATH needs: docker compose up -d --no-deps caddy)${NC:-}"
}
