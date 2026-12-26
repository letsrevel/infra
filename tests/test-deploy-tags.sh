#!/bin/bash
# Local test for the image tag arguments of `deploy-rollout.sh deploy [be [fe]]`.
# Stubs docker and flock and logs every docker call. Changes nothing outside a temp dir.
# Run from the repo root: bash tests/test-deploy-tags.sh
set -u
SRC="$(cd "$(dirname "$0")/.." && pwd)"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
cp "$SRC/deploy-rollout.sh" "$SRC/image-diff.sh" "$SRC/notify-discord.sh" \
    "$SRC/config-diff.sh" "$SRC/caddy-reload.sh" "$T/"
mkdir "$T/bin"
# docker stub: logs each call with the tags it sees; `image inspect` returns a new ID
# after a pull, so the deploy takes the rollout path; pull fails with STUB_PULL_FAIL=1.
cat >"$T/bin/docker" <<'S'
#!/bin/bash
echo "BE=${REVEL_TAG:-} FE=${REVEL_FRONTEND_TAG:-} docker $*" >>"$STUB_LOG"
case "$1 $2" in
"compose pull")
    [ "${STUB_PULL_FAIL:-0}" = 1 ] && exit 1
    touch "$STUB_DIR/pulled"
    ;;
"image inspect")
    if [ -f "$STUB_DIR/pulled" ]; then echo "sha256:new"; else echo "sha256:old"; fi
    ;;
esac
exit 0
S
printf '#!/bin/bash\nexit 0\n' >"$T/bin/flock"
chmod +x "$T/bin/docker" "$T/bin/flock"
export PATH="$T/bin:$PATH" STUB_DIR="$T" STUB_LOG="$T/docker.log"
cd "$T" || exit 1

fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   - $1"; else echo "FAIL - $1 (got '$2', want '$3')"; fail=1; fi; }
run() {
    rm -f "$T/pulled" "$STUB_LOG"
    (env -u REVEL_TAG -u REVEL_FRONTEND_TAG -u REVEL_SKIP_POST_DEPLOY ./deploy-rollout.sh deploy "$@") >/dev/null 2>&1
    echo $?
}

# Backend tag only: same as before this change. The frontend tag in .env stays as it is.
printf 'A=1\nREVEL_FRONTEND_TAG=2.40.0\n' >.env
check "be only: exits 0" "$(run 3.2.0)" 0
check "be only: REVEL_TAG saved" "$(grep '^REVEL_TAG=' .env)" "REVEL_TAG=3.2.0"
check "be only: frontend tag kept" "$(grep '^REVEL_FRONTEND_TAG=' .env)" "REVEL_FRONTEND_TAG=2.40.0"
check "be only: other lines kept" "$(grep -c '^A=1$' .env)" 1
check "be only: pull sees backend tag" "$(grep -c '^BE=3.2.0 FE= docker compose pull' "$STUB_LOG")" 1
check "be only: frontend rolled" "$(grep -c 'docker rollout -t 120 frontend' "$STUB_LOG")" 1

# Backend and frontend tags: both pinned for the run and saved after the pull.
check "be+fe: exits 0" "$(run 3.3.0 2.41.0)" 0
check "be+fe: REVEL_TAG saved" "$(grep '^REVEL_TAG=' .env)" "REVEL_TAG=3.3.0"
check "be+fe: REVEL_FRONTEND_TAG replaced" "$(grep '^REVEL_FRONTEND_TAG=' .env)" "REVEL_FRONTEND_TAG=2.41.0"
check "be+fe: one frontend line" "$(grep -c 'REVEL_FRONTEND_TAG=' .env)" 1
check "be+fe: pull sees both tags" "$(grep -c '^BE=3.3.0 FE=2.41.0 docker compose pull' "$STUB_LOG")" 1

# No frontend line yet: it is appended. A REVEL_TAG line is not mistaken for it.
printf 'REVEL_TAG=3.0.0\n' >.env
check "fe appended: exits 0" "$(run 3.3.1 2.42.0)" 0
check "fe appended: value" "$(grep '^REVEL_FRONTEND_TAG=' .env)" "REVEL_FRONTEND_TAG=2.42.0"
check "fe appended: backend line" "$(grep '^REVEL_TAG=' .env)" "REVEL_TAG=3.3.1"

# A deploy without a tag notes a pinned frontend (pin_notice).
printf 'REVEL_FRONTEND_TAG=2.41.0\n' >.env
rm -f "$T/pulled"
notice=$( (env -u REVEL_TAG -u REVEL_FRONTEND_TAG -u REVEL_SKIP_POST_DEPLOY ./deploy-rollout.sh deploy) 2>&1)
check "no tag: frontend pin noted" "$(grep -c 'frontend is pinned to 2.41.0' <<<"$notice")" 1
printf 'A=1\n' >.env
rm -f "$T/pulled"
notice=$( (env -u REVEL_TAG -u REVEL_FRONTEND_TAG -u REVEL_SKIP_POST_DEPLOY ./deploy-rollout.sh deploy) 2>&1)
check "no tag, no pin: no frontend note" "$(grep -c 'frontend is pinned' <<<"$notice")" 0
printf 'REVEL_TAG=3.3.1\nREVEL_FRONTEND_TAG=2.42.0\n' >.env

# Post-deploy tasks: they run by default and are skipped with REVEL_SKIP_POST_DEPLOY=1 (a rollback).
printf 'REVEL_TAG=3.3.1\n' >.env
run 3.4.0 >/dev/null
check "post_deploy runs by default" "$(grep -c 'docker compose run --rm --no-deps post_deploy' "$STUB_LOG")" 2
rm -f "$T/pulled" "$STUB_LOG"
skip_out=$( (env -u REVEL_TAG -u REVEL_FRONTEND_TAG REVEL_SKIP_POST_DEPLOY=1 ./deploy-rollout.sh deploy 3.3.0) 2>&1)
check "skip: backend still rolled" "$(grep -c 'docker rollout -t 120 web' "$STUB_LOG")" 1
check "skip: no post_deploy call" "$(grep -c 'post_deploy' "$STUB_LOG")" 0
check "skip: message printed" "$(grep -c 'Skipping post-deploy tasks' <<<"$skip_out")" 1
printf 'REVEL_TAG=3.3.1\nREVEL_FRONTEND_TAG=2.42.0\n' >.env

# Refusals change nothing.
for bad in 'foo;bar' '-x'; do
    before=$(cat .env)
    check "invalid fe '$bad' refused" "$([ "$(run 3.4.0 "$bad")" != 0 ] && echo refused)" refused
    check "invalid fe '$bad' no write" "$(cat .env)" "$before"
done
before=$(cat .env)
check "fe without be refused" "$([ "$(run '' 2.43.0)" != 0 ] && echo refused)" refused
check "fe without be no write" "$(cat .env)" "$before"
check "fe without be no docker call" "$([ -s "$STUB_LOG" ] && echo called || echo none)" none
check "pull failure exits non-zero" "$([ "$(STUB_PULL_FAIL=1 run 9.9.9 9.9.9)" != 0 ] && echo failed)" failed
check "pull failure leaves .env" "$(cat .env)" "$before"

if [ $fail = 0 ]; then
    echo "ALL PASSED"
else
    echo "SOME FAILED"
    exit 1
fi
