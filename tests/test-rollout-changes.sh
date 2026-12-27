#!/bin/bash
# Local test for what a deploy replaces: mixed replicas (infra#85, #88), compose config
# changes (infra#99), a replaced Caddyfile (infra#79) and the pinned docker-rollout.
# Stubs docker, flock and curl. Changes nothing outside a temp dir.
# Run from the repo root: bash tests/test-rollout-changes.sh
# SRC=<other checkout> runs the same tests against other scripts.
set -u
SRC="${SRC:-$(cd "$(dirname "$0")/.." && pwd)}"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
cp "$SRC"/*.sh "$T/"
mkdir -p "$T/bin" "$T/state" "$T/home"

# docker stub. state/<svc> holds one line per container: <id> <running|exited> <image id>
# <ref> <config hash> [oneoff]. state/hashes is the output of `config --hash '*'`.
cat >"$T/bin/docker" <<'S'
#!/bin/bash
echo "docker $*" >>"$STUB_LOG"
D=$STUB_DIR/state
case "$*" in
"compose pull"*) touch "$STUB_DIR/pulled" ;;
"compose version --short") cat "$D/version" ;;
"compose config --services") cut -d' ' -f1 "$D/hashes" ;;
"compose --profile * config --services") cut -d' ' -f1 "$D/hashes" ;;
"compose config --hash *")
    [ "${STUB_HASH_FAIL:-0}" = 1 ] && { echo "boom" >&2; exit 1; }
    cat "$D/hashes" ;;
"compose config"*) echo "SECRET=leak" ;;
"compose ps -a -q "*) [ ! -f "$D/${*: -1}" ] || cut -d' ' -f1 "$D/${*: -1}" ;;
"compose ps -q "*) [ ! -f "$D/${*: -1}" ] || awk '$2 == "running" { print $1 }' "$D/${*: -1}" ;;
"image inspect"*)
    case "$*" in *revel-frontend:*) f=fe ;; *) f=be ;; esac
    if [ -f "$STUB_DIR/pulled" ]; then cat "$D/image-$f-new"; else echo old; fi ;;
"inspect --format {{range .Mounts}}"*) cat "$D/mount" ;;
"inspect --format "*)
    line=$(cat "$D"/[a-z]* 2>/dev/null | awk -v c="${*: -1}" '$1 == c && NF >= 4 { print; exit }')
    read -r _ _ img ref hash oneoff <<<"$line"
    [ "$hash" != "-" ] || hash=""
    case "$3" in
    *State.Running*) if [ "${oneoff:-}" = oneoff ]; then echo "True true"; else echo "False false"; fi ;;
    *config-hash*) if [ "${oneoff:-}" = oneoff ]; then echo "True|$hash"; else echo "False|$hash"; fi ;;
    *Config.Image*) echo "$ref" ;;
    *.Image*) echo "$img" ;;
    esac ;;
"compose exec -T caddy cat "*)
    [ "${STUB_CADDY_DOWN:-0}" = 1 ] && exit 1
    cat "$STUB_DIR/caddy${*: -1}" 2>/dev/null || exit 1 ;;
"compose exec -T caddy sh -c echo pending >/dev/shm/Caddyfile.applied")
    [ "${STUB_CADDY_DOWN:-0}" = 1 ] && exit 1
    echo pending >"$STUB_DIR/caddy/dev/shm/Caddyfile.applied" ;;
"compose cp "*)
    [ "${STUB_CP_FAIL:-0}" = 1 ] && exit 1
    dst=${*: -1}; cp "${*: -2:1}" "$STUB_DIR/caddy${dst#caddy:}" ;;
"compose exec -T caddy rm -f "*) rm -f "$STUB_DIR/caddy$7" ;;
"compose exec -T caddy mv "*) mv "$STUB_DIR/caddy$6" "$STUB_DIR/caddy$7" ;;
"compose exec "*"caddy caddy reload"*)
    [ "${STUB_RELOAD_FAIL:-0}" = 1 ] && exit 1
    f=$(sed -E 's/.*--config ([^ ]+).*/\1/' <<<"$*")
    cp "$STUB_DIR/caddy$f" "$STUB_DIR/served"
    [ "${STUB_KILL:-0}" = 0 ] || kill -9 "$PPID" ;;
esac
exit 0
S
# shellcheck disable=SC2016 # the stub expands these
printf '#!/bin/bash\necho "$*" >"$STUB_DIR/flocked"\n[ "$1" = -w ] && exit "${STUB_RELOAD_LOCKED:-0}"\nexit "${STUB_LOCKED:-0}"\n' >"$T/bin/flock"
# curl stub: the download is $STUB_DIR/download.
cat >"$T/bin/curl" <<'S'
#!/bin/bash
echo "curl $*" >>"$STUB_LOG"
while [ $# -gt 0 ]; do [ "$1" = -o ] && cp "$STUB_DIR/download" "$2"; shift; done
exit 0
S
chmod +x "$T"/bin/*
export PATH="$T/bin:$PATH" STUB_DIR="$T" STUB_LOG="$T/docker.log" HOME="$T/home"
unset REVEL_TAG REVEL_FRONTEND_TAG REVEL_SKIP_POST_DEPLOY CADDYFILE_PATH
cd "$T" || exit 1

fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   - $1"; else echo "FAIL - $1 (got '$2', want '$3')"; fail=1; fi; }
has() { if grep -qF -- "$2" <<<"$OUT"; then echo "ok   - $1"; else echo "FAIL - $1 (no '$2' in the output)"; fail=1; fi; }
hasnt() { if grep -qF -- "$2" <<<"$OUT"; then echo "FAIL - $1 ('$2' in the output)"; fail=1; else echo "ok   - $1"; fi; }
BE=ghcr.io/letsrevel/revel FE=ghcr.io/letsrevel/revel-frontend
# reset: everything runs the current images and config; the Caddyfile is in step.
reset() {
    rm -rf state caddy served pulled && mkdir -p state caddy/etc/caddy caddy/tmp caddy/dev/shm && : >docker.log
    printf 'REVEL_TAG=3.2.0\nREVEL_FRONTEND_TAG=2.41.0\n' >.env
    echo 5.8.1 >state/version
    echo old >state/image-be-new
    echo old >state/image-fe-new
    : >state/hashes
    local s
    for s in caddy web celery_default celery_webhooks beat post_deploy telegram frontend revel_postgres prometheus; do
        echo "$s h-$s" >>state/hashes
        case $s in frontend) ref=$FE:2.41.0 ;; caddy | revel_postgres | prometheus) ref=x:1 ;; *) ref=$BE:3.2.0 ;; esac
        [ $s = post_deploy ] || echo "$s-1 running old $ref h-$s" >state/$s
    done
    echo "$PWD/Caddyfile" >state/mount
    echo v1 >Caddyfile && cp Caddyfile caddy/etc/caddy/Caddyfile
}
drift() { local s; for s in "$@"; do sed -i.bak "s/ h-$s\$/ h-before/; s/ h-$s / h-before /" "state/$s" && rm "state/$s.bak"; done; }
# run <args>: sets OUT, RC and ROLLED (the replaced services, in order).
run() {
    : >docker.log && rm -f pulled
    OUT=$(./deploy-rollout.sh "$@" 2>&1) && RC=0 || RC=$?
    # The stub prints this for each `compose config` form that shows the values of .env.
    if grep -qF 'SECRET=leak' <<<"$OUT" || grep -qE 'compose config( --format.*| [a-z_]+)?$' docker.log; then
        echo "FAIL - 'deploy-rollout.sh $*' resolved the compose config (it holds the .env values)"
        fail=1
    fi
    ROLLED=$(sed -nE 's/^docker rollout -t 120 //p; s/^docker compose up -d --no-deps --force-recreate //p' docker.log | tr '\n' ' ')
}
calls() { grep -cF -- "$1" docker.log; }
ALL_BE="web celery_default celery_webhooks beat telegram "

echo "# nothing changed"
reset; run deploy
check "none: exits 0" "$RC" 0
check "none: nothing rolled" "$ROLLED" ""
has "none: says so" "nothing to deploy"
hasnt "none: no notice" "NOT APPLIED"
hasnt "none: no warning" "WARNING"

echo "# image changed"
reset; echo new >state/image-be-new; run deploy
check "backend image: all backend services, web first" "$ROLLED" "$ALL_BE"
check "backend image: post-deploy tasks run" "$(calls 'compose run --rm --no-deps post_deploy')" 2
reset; echo new >state/image-fe-new; run deploy
check "frontend image: only frontend" "$ROLLED" "frontend "

reset; echo "beat-1 running older $BE:3.2.0 h-beat" >state/beat; run deploy
check "one container behind the local tag: all backend services" "$ROLLED" "$ALL_BE"

echo "# config changed (infra#99)"
reset; drift web; run deploy
check "config: exits 0" "$RC" 0
check "config: only web, zero downtime" "$(calls 'docker rollout -t 120 web')/$ROLLED" "1/web "
check "config: no post-deploy tasks" "$(calls 'post_deploy')" 0
reset; drift beat frontend celery_default; run deploy
check "config: order kept, frontend last" "$ROLLED" "celery_default beat frontend "
check "config: beat recreated, not rolled" "$(calls 'rollout -t 120 beat')" 0
reset; echo "web-2 running old $BE:3.2.0 h-before" >>state/web; run deploy
check "config: one old replica of two is enough" "$ROLLED" "web "
reset; echo "web-9 running old $BE:3.2.0 h-run oneoff" >>state/web; run deploy
check "config: a one-off container does not count" "$ROLLED" ""

reset; rm state/celery_webhooks state/prometheus; run deploy
check "no container: an app service is started" "$ROLLED" "celery_webhooks "
has "no container: another service is only named" "docker compose up -d --no-deps prometheus"
reset; run deploy; check "rotation lock taken without a tag" "$(cat flocked)" "-n 9"
reset; drift web; STUB_LOCKED=1 run deploy
check "rotation running: refused, nothing rolled" "$RC/$ROLLED" "1/"

echo "# image and config changed"
reset; drift web frontend; echo new >state/image-be-new; run deploy
check "both: backend, then frontend, once each" "$ROLLED" "${ALL_BE}frontend "
reset; drift beat frontend; echo new >state/image-be-new
REVEL_SKIP_POST_DEPLOY=1 run deploy 3.1.0
check "rollback: exits 0" "$RC" 0
check "rollback: same order" "$ROLLED" "${ALL_BE}frontend "
check "rollback: no post-deploy tasks" "$(calls 'post_deploy')" 0
check "rollback: tag saved" "$(grep -c '^REVEL_TAG=3.1.0$' .env)" 1

echo "# config of a service that a deploy never recreates"
reset; drift revel_postgres caddy prometheus; run deploy
check "others: nothing replaced" "$ROLLED" ""
check "others: no up at all" "$(calls 'compose up')" 0
for s in revel_postgres caddy prometheus; do has "others: $s command" "docker compose up -d --no-deps $s"; done
reset; drift caddy web; run deploy
has "others: also named after a rollout" "docker compose up -d --no-deps caddy"

echo "# the config check cannot run"
reset; drift web; echo new >state/image-be-new; STUB_HASH_FAIL=1 run deploy
check "hash fails: deploy goes on" "$RC/$ROLLED" "0/$ALL_BE"
has "hash fails: warns" "config --hash' failed"
reset; drift web; STUB_HASH_FAIL=1 run deploy
check "hash fails, no new image: nothing rolled" "$RC/$ROLLED" "0/"
for v in 2.38.2-desktop.1 v5.4.0 junk; do
    reset; drift web beat frontend caddy; echo "$v" >state/version; run deploy
    check "Compose $v: nothing rolled" "$RC/$ROLLED" "0/"
    check "Compose $v: one warning" "$(grep -c WARNING <<<"$OUT")" 1
    has "Compose $v: manual command" "./deploy-rollout.sh roll <service>"
done
reset; drift web; echo v5.5.0 >state/version; run deploy
check "Compose v5.5.0: checked" "$ROLLED" "web "
reset; sed -i.bak 's/ h-web$/ -/' state/web; rm state/web.bak; run deploy
check "label missing: not rolled" "$RC/$ROLLED" "0/"
has "label missing: warns" "cannot read the config hash of a web container"

reset; drift web; echo new >state/image-be-new; before=$(cat .env); mkdir -p rotation; echo '{"secrets": {"DB_PASSWORD": {"step": "pending"}}}' >rotation/state.json; run deploy 3.3.0
check "interrupted rotation: refused before the pull" "$RC/$ROLLED/$(calls 'compose pull')" "1//0"
check "interrupted rotation: .env unchanged" "$(cat .env)" "$before"
has "interrupted rotation: names the recovery" "rotation/rotate.py rollback <name>"
has "interrupted rotation: names the secret" "(DB_PASSWORD)"
run roll web
check "interrupted rotation: rotate.py can still roll" "$RC/$ROLLED" "0/web "
echo '{"secrets": {"DB_PASSWORD": {"step": "staged", "unrolled": true}}}' >rotation/state.json; run deploy 3.3.0
check "staged but not rolled: refused before the pull" "$RC/$ROLLED/$(calls 'compose pull')" "1//0"
echo '{"secrets": {"DB_PASSWORD": {"step": "staged", "unrolled": true, "rollback_incomplete": true}}}' >rotation/state.json; run deploy
check "failed roll of a rollback: a deploy can repair it" "$RC/$ROLLED" "0/$ALL_BE"
echo '{"secrets": {"DB_PASSWORD": {"step": "idle", "unrolled": true}}}' >rotation/state.json; run deploy
check "rolled back rotation: not refused" "$RC/$ROLLED" "0/$ALL_BE"
echo broken >rotation/state.json; run deploy
check "unreadable state: warns, not refused" "$RC/$(grep -c 'cannot read rotation/state.json' <<<"$OUT")" "0/1"
echo '{"secrets": {"DB_PASSWORD": {"step": "staged", "unrolled": false, "rollback_incomplete": false}}}' >rotation/state.json; echo old >state/image-be-new; run deploy
check "finished rotation: config roll" "$ROLLED" "web "
rm rotation/state.json

echo "# mixed replicas (infra#85)"
for s in web celery_default celery_webhooks frontend; do
    reset; echo new >state/image-be-new; before=$(cat .env)
    echo "$s-2 exited old x:1 h-$s" >>state/$s; run deploy 3.3.0 2.42.0
    check "mixed $s: refused" "$([ "$RC" != 0 ] && echo refused)" refused
    has "mixed $s: says how to recover" "$s has running and stopped replicas: deploy would"
    has "mixed $s: says that the images are pulled" "the images are pulled"
    check "mixed $s: nothing rolled" "$ROLLED" ""
    check "mixed $s: .env unchanged" "$(cat .env)" "$before"
done
reset; echo new >state/image-be-new; echo "frontend-2 exited old x:1 h-frontend" >>state/frontend
sed -i.bak 's/^frontend-2 exited old x:1/frontend-2 exited old ghcr.io\/letsrevel\/revel-frontend:2.41.0/' state/frontend; rm state/frontend.bak
REVEL_SKIP_POST_DEPLOY=1 run deploy 3.1.0
check "mixed frontend does not block a backend rollback" "$RC/$ROLLED" "0/$ALL_BE"
reset; sed -i.bak 's/running/exited/' state/web; rm state/web.bak; echo new >state/image-be-new; run deploy
check "all replicas stopped: not refused" "$RC/$ROLLED" "0/$ALL_BE"
reset; drift web; echo "celery_webhooks-9 run old $BE:3.2.0 h-run oneoff" >state/celery_webhooks; run deploy
check "only an open run container: refused, nothing rolled" "$RC/$ROLLED" "1/"
reset; echo "web-2 exited old $BE:3.2.0 h-web" >>state/web; run roll web
check "roll: still refused" "$RC/$ROLLED" "1/"
has "roll: message names roll" "re-run roll"

echo "# Caddyfile (infra#79)"
reset; run reload-caddy
check "in step: reload from the mount" "$RC/$(calls 'reload --config /etc/caddy/Caddyfile')/$(calls 'compose cp')" "0/1/0"
reset; echo v2 >Caddyfile; run deploy
has "stale: deploy names it" "reload-caddy"
check "stale: deploy does not reload" "$(calls 'caddy reload')" 0
run reload-caddy
check "stale: the new file is served" "$RC/$(cat served)" "0/v2"
run deploy
hasnt "stale: no notice after the reload" "NOT APPLIED"
{ echo first; yes 'a long Caddyfile line' | head -n 20000; } >caddy/etc/caddy/Caddyfile; rm -f caddy/dev/shm/*
run reload-caddy
check "a large file that differs in line 1 is not 'cannot compare'" "$RC/$(cat served)" "0/v2"
echo v1 >caddy/etc/caddy/Caddyfile
echo v1 >Caddyfile; run deploy
has "reverted after a reload from a copy: named" "NOT APPLIED: the Caddyfile changed"
run reload-caddy
check "reverted: the old file is served again" "$RC/$(cat served)" "0/v1"
echo v2 >Caddyfile; run deploy
has "the same change again: named" "NOT APPLIED: the Caddyfile changed"
run reload-caddy; echo v3 >Caddyfile; run deploy
has "changed again after a copy: named" "NOT APPLIED: the Caddyfile changed"
run reload-caddy
check "stale again: the newest file is served" "$RC/$(cat served)" "0/v3"
reset; echo v2 >Caddyfile
for f in STUB_RELOAD_FAIL STUB_CP_FAIL STUB_CADDY_DOWN; do
    export $f=1; run reload-caddy; unset $f
    check "$f: no false success" "$([ "$RC" != 0 ] && echo failed)/$(cat served 2>/dev/null)" "failed/"
    hasnt "$f: does not report a reload" "Caddy serves"
done
run deploy
has "after a failed reload the notice stays" "NOT APPLIED: the Caddyfile changed"
reset; STUB_CADDY_DOWN=1 run deploy
check "caddy down: deploy not blocked" "$RC" 0
has "caddy down: deploy warns" "cannot compare the Caddyfile"
reset; echo generic >Caddyfile.generic; echo "$PWD/Caddyfile.generic" >state/mount
echo 'CADDYFILE_PATH: ./Caddyfile.generic' >>.env; run reload-caddy
check "the file that is mounted is used, not a parsed .env" "$RC/$(cat served)" "0/generic"
has "the loaded file is named" "Caddy serves $PWD/Caddyfile.generic"
reset; : >state/mount; run reload-caddy
check "mount not found: no reload" "$RC/$(cat served 2>/dev/null)" "1/"
reset; : >.caddy-reload.lock; chmod 444 .caddy-reload.lock; run reload-caddy
check "lock file of another user: still reloads" "$RC/$(cat served)" "0/v1"
reset; STUB_RELOAD_LOCKED=1 run reload-caddy
check "another reload is running: refused" "$RC/$(cat served 2>/dev/null)" "1/"
# Killed after Caddy took the copy and before the record: v2 is served, the host goes back to v1.
reset; echo v2 >Caddyfile
STUB_KILL=1 run reload-caddy
check "interrupted reload: fails" "$([ "$RC" != 0 ] && echo failed)" failed
echo v1 >Caddyfile; run deploy
check "interrupted reload: v2 is served" "$(cat served)" v2
has "interrupted reload, then a revert: named" "NOT APPLIED: the Caddyfile changed"
# deploy.sh update: the same helper, and a failure still fails the update.
reset; printf 'DB_NAME=a\nDB_USER=b\nDB_PASSWORD=c\n' >>.env; echo v2 >Caddyfile
OUT=$(./deploy.sh update 2>&1) && RC=0 || RC=$?
check "deploy.sh update: the new file is served" "$RC/$(cat served)" "0/v2"
OUT=$(STUB_RELOAD_FAIL=1 ./deploy.sh update 2>&1) && RC=0 || RC=$?
check "deploy.sh update: reload failure fails" "$RC" 1

echo "# compose file: the image tags stay out of the config hash (infra#99)"
n=$(grep -c '^    env_file:' "$SRC/docker-compose.yml")
for k in REVEL_TAG REVEL_FRONTEND_TAG; do
    check "$k is empty in each service with env_file" "$(grep -cE "^      (- $k=|$k: \"\")\$" "$SRC/docker-compose.yml")" "$n"
done

echo "# pinned docker-rollout (infra#88)"
P=$HOME/.docker/cli-plugins/docker-rollout
reset; echo evil >download; run install
check "wrong checksum: fails, installs nothing" "$([ "$RC" != 0 ] && echo failed)/$(ls -A "$(dirname "$P")")" "failed/"
check "URL is a commit" "$(grep -cE 'docker-rollout/[0-9a-f]{40}/docker-rollout' docker.log)" 1
SUM=$(sha256sum download | cut -d' ' -f1)
sed -i.bak "s/^ROLLOUT_SHA256=.*/ROLLOUT_SHA256=\"$SUM\"/" deploy-rollout.sh
mkdir -p "$(dirname "$P")"; echo other >"$P"; run install
check "another version is replaced" "$RC/$(cat "$P")/$([ -x "$P" ] && echo x)" "0/evil/x"
run install
check "pinned version: no download" "$RC/$(calls curl)" "0/0"

if [ $fail = 0 ]; then
    echo "ALL PASSED"
else
    echo "SOME FAILED"
    exit 1
fi
