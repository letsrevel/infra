# shellcheck shell=bash
# Compose-config change detection, sourced by deploy-rollout.sh (infra#99).
#
# Compose writes the hash of a service's config to the container label
# com.docker.compose.config-hash. `docker compose config --hash` prints the hash of the
# config on disk. Use only this hash form: `docker compose config` prints the .env values.
#
# Only Compose 5.5.0 and later include the env_file content in `config --hash`
# (docker/compose#14002). Before that, the hash of a service with `env_file: .env` never
# matches its label, and each deploy would roll everything. So an older Compose is not used.
#
# A check that cannot run must never block a deploy: it warns, and the answer is "not changed".

CONFIG_HASHES=""

# load_config_hashes: read the hashes of all active services once. The image
# tags in .env do not change them (see REVEL_TAG in docker-compose.yml). On failure it prints one warning and leaves CONFIG_HASHES empty.
load_config_hashes() {
    local version why=""
    CONFIG_HASHES=""
    # .env can hold a value that the live service does not accept yet. Only rotate.py can finish it.
    if grep -Eqs '"step": *"pending"' rotation/state.json; then
        echo -e "${YELLOW:-}WARNING: config changes (docker-compose.yml, .env) are not checked, only images: a rotate.py command was interrupted. Run 'rotation/rotate.py status', finish it, then deploy again.${NC:-}"
        return 0
    fi
    version=$(docker compose version --short 2>/dev/null) || version=""
    if ! [[ "$version" =~ ^v?([0-9]+)\.([0-9]+) ]]; then
        why="cannot read the Compose version"
    elif ((BASH_REMATCH[1] < 5 || (BASH_REMATCH[1] == 5 && BASH_REMATCH[2] < 5))); then
        why="Compose $version is older than 5.5.0"
    elif ! CONFIG_HASHES=$(docker compose config --hash '*' 2>/dev/null) || [ -z "$CONFIG_HASHES" ]; then
        CONFIG_HASHES=""
        why="'docker compose config --hash' failed"
    fi
    [ -z "$why" ] || echo -e "${YELLOW:-}WARNING: config changes (docker-compose.yml, .env) are not checked, only images: $why. To apply a config change: ./deploy-rollout.sh roll <service>${NC:-}"
}

# config_changed <service>: succeeds when a container of the service was created from another
# config than the one on disk, or when an active service has no container yet. One-off containers (`docker compose run`) do not count.
config_changed() {
    local svc=$1 want cids cid labels oneoff have found=0
    [ -n "$CONFIG_HASHES" ] || return 1
    want=$(awk -v s="$svc" '$1 == s { print $2 }' <<<"$CONFIG_HASHES")
    [ -n "$want" ] || return 1 # not in the active profiles
    cids=$(docker compose ps -a -q "$svc" 2>/dev/null) || cids="?"
    for cid in $cids; do
        labels=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.oneoff"}}|{{index .Config.Labels "com.docker.compose.config-hash"}}' "$cid" 2>/dev/null) || labels="|"
        oneoff=${labels%%|*} have=${labels#*|}
        [ "$oneoff" != "True" ] || continue
        found=1
        if [ -z "$have" ]; then
            echo -e "${YELLOW:-}WARNING: cannot read the config hash of a $svc container: its config is not checked.${NC:-}" >&2
            continue
        fi
        [ "$have" = "$want" ] || return 0
    done
    [ "$found" -eq 0 ]
}
