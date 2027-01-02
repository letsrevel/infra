#!/bin/bash
# The `log default` block (credential redaction) is complete and the same in all three Caddyfiles.
# Reads files only. Run from the repo root: bash tests/test-caddy-log-filter.sh
set -u
SRC="${SRC:-$(cd "$(dirname "$0")/.." && pwd)}"

block() { awk '/^\tlog default \{$/ {on = 1} on {print} on && /^\t\}$/ {exit}' "$SRC/$1"; }

want=$(block Caddyfile | grep -v '^[[:space:]]*#')
fail=0
case "$want" in
*"request>uri multi_regexp"*) ;;
*) echo "FAIL: Caddyfile has no log filter block"; fail=1 ;;
esac
for f in Caddyfile.cloudflare Caddyfile.generic; do
    [ "$(block "$f" | grep -v '^[[:space:]]*#')" = "$want" ] || { echo "FAIL: the log block in $f differs from Caddyfile"; fail=1; }
done
# The URI and the Referer carry the same URLs, so they take the same patterns.
patterns() { awk -v field="$1" '$1 == field {on = 1; next} on && $1 == "}" {exit} on' <<<"$want"; }
[ "$(patterns 'request>uri')" = "$(patterns 'request>headers>Referer')" ] ||
    { echo "FAIL: the URI and Referer patterns differ"; fail=1; }
# A second filter on one field silently replaces the first.
dup=$(awk '$1 ~ /^request>/ {print $1}' <<<"$want" | sort | uniq -d)
[ -z "$dup" ] || { echo "FAIL: more than one filter for: $dup"; fail=1; }
# Nothing leaves the list by accident, even with the same edit in all three files.
query=$(grep -F '([?&](?:' <<<"$want")
for name in token sig code state access_token ot et referral_invite returnUrl return_url redirect url; do
    grep -qE "[:|]${name}[|)]" <<<"$query" || { echo "FAIL: query parameter $name is not masked"; fail=1; }
done
paths=$(grep -F '(/(?:' <<<"$want")
for name in claim-invitation webhook tokens member-register-invites member-invite join/event join/org \
    referral/invitations; do
    grep -qE "[:|]${name}[|)]" <<<"$paths" || { echo "FAIL: path prefix $name is not masked"; fail=1; }
done
grep -qF '(/reservations/)' <<<"$want" || { echo "FAIL: the reservation handle is not masked"; fail=1; }
for header in X-Event-Token X-Org-Token X-Guest-Hold X-Api-Key; do
    grep -qF "request>headers>$header delete" <<<"$want" || { echo "FAIL: header $header is not deleted"; fail=1; }
done
# The patterns hide the values: run them on invented URLs. Python reads these patterns as Caddy (RE2) does.
BLOCK="$want" python3 - <<'PY' || fail=1
import os
import re
import sys

rules = re.findall(r'^\s*regexp "(.+)" "(.+)"$', os.environ["BLOCK"], re.M)
rules = rules[: len(rules) // 2]  # the URI patterns; the Referer has the same ones (checked above)


def mask(url):
    for pattern, replacement in rules:
        url = re.sub(pattern, re.sub(r"\$\{(\d)\}", r"\\g<\1>", replacement), url)
    return url


query = "token sig code state access_token ot et referral_invite returnUrl return_url redirect url".split()
paths = (
    "claim-invitation webhook tokens member-register-invites member-invite join/event join/org referral/invitations"
).split()
cases = {}
for name in query:
    cases[f"/x?{name}=S%2FCRET&page=2"] = f"/x?{name}=REDACTED&page=2"
    cases[f"/x?page=2&{name}=SCRET"] = f"/x?page=2&{name}=REDACTED"
for path in paths:
    cases[f"https://a.test/b/{path}/SCRET/c?d=1"] = f"https://a.test/b/{path}/REDACTED/c?d=1"
cases["/reservations/SCRET/checkout-session/public"] = "/reservations/REDACTED/checkout-session/public"
for same in ("/x?status=open&barcode=123&design=4", "/api/events/0000", "/api/reservations/0000/cancel"):
    cases[same] = same
bad = {url: mask(url) for url, expected in cases.items() if mask(url) != expected}
for url, got in bad.items():
    print(f"FAIL: {url} gives {got}")
sys.exit(1 if bad or not rules else 0)
PY
[ "$fail" = 0 ] && echo "ok: log filter blocks match"
exit "$fail"
