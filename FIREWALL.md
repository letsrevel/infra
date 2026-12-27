# Edge firewall (Hetzner Cloud firewall)

This document describes a Hetzner Cloud firewall for the production server.
The firewall closes the direct path to the origin, so that only Cloudflare can reach port 443.

Status on 2026-12-01: prod publishes ports 80 and 443 on `0.0.0.0`. No Hetzner Cloud firewall exists yet.

## Why

Cloudflare is the only thing that should talk to Caddy over HTTPS.
A request sent straight to the server IP does not pass through Cloudflare.
It skips the WAF, the rate limits, and the bot rules.
Port 443 is the surface that matters, because it serves the application.

## Rules

| Direction | Protocol | Port | Source | Reason |
|---|---|---|---|---|
| in | tcp | 22 | the owner's sources (`<OWNER_SSH_SOURCES>`) | SSH |
| in | tcp | 80 | `0.0.0.0/0` (add `::/0` if a host has only an `AAAA` record, see "IPv6") | ACME HTTP-01 and the HTTP to HTTPS redirect |
| in | tcp | 443 | Cloudflare IPv4 ranges | application traffic |

Notes:

- Hetzner firewalls drop all inbound traffic that no rule admits. Outbound traffic stays open.
- The firewall runs outside the host. Docker does not bypass it, unlike `ufw`.
- Caddy publishes `80/tcp` and `443/tcp` only (`docker-compose.yml`, `caddy.ports`). HTTP/3 (UDP 443) is not published, so no UDP rule is needed.
- Do not write the owner's IP addresses in this repository. Keep them in the `OWNER_SSH_SOURCES` variable on your own machine.

### Why port 80 stays open to everyone (option A)

Port 80 on Caddy serves two things only:

1. ACME HTTP-01 challenges.
2. The automatic HTTP to HTTPS redirect (308).

Evidence:

- None of the three Caddyfiles has an `http://` or `:80` site address. All sites listen on `:443`.
  `caddy adapt` on `Caddyfile`, `Caddyfile.cloudflare` and `Caddyfile.generic` (Caddy 2.11.9) returns one server, `srv0`, with `listen: [":443"]`.
- Caddy adds the port 80 listener at run time for its automatic HTTPS redirect and for ACME. It does not route port 80 requests to the app.
- The `redir` lines in `Caddyfile` (line 82 and line 407) are inside HTTPS sites.
- The catch-all site `https://` (`Caddyfile`, line 417) uses on-demand TLS with the HTTP-01 challenge only. See the comment above it.

Let's Encrypt must reach port 80 from its own addresses in two cases:

- A host is DNS-only (grey cloud) while Caddy gets its first certificate. See "Organization custom domains" in `README.md` (infra#67).
- A host is set to grey cloud later, and a certificate renews.

A Cloudflare-only rule on port 80 would break these cases.

Every DNS-only host needs an `A` record, because the rules above admit only IPv4 on port 80. A host with only an `AAAA` record fails HTTP-01. If you must support that, set `PORT80_V6=1` in the build step below. It adds `::/0` to the port 80 rule.

### Stricter variant (option B): Cloudflare only on port 80 too

Use the same rules, but give port 80 the same source as port 443. In the build step below, set `PORT80_MODE=cf`.
Then open port 80 for the grey phase:

1. Add a temporary rule: `tcp/80` from `0.0.0.0/0`.
2. Set the host to DNS-only in Cloudflare.
3. Wait until Caddy has the certificate (`docker compose logs caddy | grep -i "certificate obtained"`).
4. Set the host to proxied (orange cloud).
5. Remove the temporary rule.

Do this for every new host and every custom domain that needs the grey phase.

### IPv6 (unchecked)

The rules above contain no IPv6 rules. Hetzner drops IPv6 inbound traffic that no rule admits.
Nobody has checked whether the server has a public IPv6 address in use, or whether Cloudflare connects to the origin over IPv6.
Check this before you apply the firewall:

```bash
ssh revel "ip -6 addr show scope global"
```

Then open the DNS records of each host in the Cloudflare dashboard (or the Cloudflare DNS API). Look for an `AAAA` record that points to the server.
Do not use `dig AAAA` for this check. For a proxied (orange cloud) host, `dig` returns Cloudflare addresses, not the origin address.

If Cloudflare connects to the origin over IPv6, set `WITH_CF_V6=1` in the build step below. It adds the Cloudflare IPv6 ranges to the 443 rule.
The nightly workflow already compares them.

## Source of truth for the ranges

The `trusted_proxies static` line in `Caddyfile` holds the Cloudflare ranges.
The nightly workflow `.github/workflows/cloudflare-ip-drift.yml` compares that line with <https://www.cloudflare.com/ips/>.
Use the same line to build the firewall rules. Do not copy the ranges by hand.

## Apply the firewall

Requirements: the `hcloud` CLI, a project API token with write access (`HCLOUD_TOKEN`), and `jq`.
Run these commands on your own machine, from the repository root.

```bash
export OWNER_SSH_SOURCES='<CIDR>,<CIDR>'   # example format: 203.0.113.7/32
export SERVER_NAME='<hetzner server name>'

# 1. Build the rules file. Set the three switches that your setup needs (see the sections above).
#    Use the same values every time you rebuild the file.
export WITH_CF_V6=0      # 1 = add the Cloudflare IPv6 ranges to port 443
export PORT80_MODE=open  # open = 0.0.0.0/0 (option A), cf = Cloudflare only (option B)
export PORT80_V6=0       # 1 = also admit ::/0 on port 80 (hosts with only an AAAA record)

ranges=$(grep -E '^[[:space:]]*trusted_proxies static ' Caddyfile \
  | sed -E 's/^[[:space:]]*trusted_proxies static //' | tr ' ' '\n' | grep -v '^$')
cf_v4=$(printf '%s\n' "$ranges" | grep -v ':' | jq -R . | jq -s .)
cf_v6=$(printf '%s\n' "$ranges" | grep ':' | jq -R . | jq -s .)
ssh_src=$(printf '%s' "$OWNER_SSH_SOURCES" | tr ',' '\n' | jq -R . | jq -s .)

jq -n --argjson v4 "$cf_v4" --argjson v6 "$cf_v6" --argjson ssh "$ssh_src" \
  --arg withv6 "$WITH_CF_V6" --arg p80 "$PORT80_MODE" --arg p80v6 "$PORT80_V6" '
  ($v4 + (if $withv6 == "1" then $v6 else [] end)) as $cf
  | (if $p80 == "cf" then $cf
     else ["0.0.0.0/0"] + (if $p80v6 == "1" then ["::/0"] else [] end) end) as $http
  | [
      {direction:"in", protocol:"tcp", port:"22",  source_ips:$ssh},
      {direction:"in", protocol:"tcp", port:"80",  source_ips:$http},
      {direction:"in", protocol:"tcp", port:"443", source_ips:$cf}
    ]' > /tmp/revel-fw-rules.json

# 2. Check the file. Make sure that port 22 lists your current source.
jq . /tmp/revel-fw-rules.json

# 3. Create the firewall and apply it to the server.
hcloud firewall create --name revel-prod --rules-file /tmp/revel-fw-rules.json
hcloud firewall apply-to-resource revel-prod --type server --server "$SERVER_NAME"
```

Before step 3, keep a second SSH session open.
After step 3, check that a new SSH session works and that the site answers through Cloudflare.

### Verify

```bash
# From a machine that is not in the SSH sources and not Cloudflare:
curl -sS -m 5 -o /dev/null -w '%{http_code}\n' https://<SERVER_IP>/ -k   # expect a timeout
curl -sS -m 5 -o /dev/null -w '%{http_code}\n' http://<SERVER_IP>/        # expect any HTTP response, not a timeout

# Through Cloudflare:
curl -sS -o /dev/null -w '%{http_code}\n' https://<FRONTEND_DOMAIN>/      # expect 200
```

### Roll back

```bash
hcloud firewall remove-from-resource revel-prod --type server --server "$SERVER_NAME"
```

The server accepts all inbound traffic again at once. The firewall object stays, so you can fix the rules and apply it again.

## Keep it in sync

When the nightly drift workflow opens an issue:

1. Update the `trusted_proxies static` line in `Caddyfile` and `Caddyfile.cloudflare`. Pull the change on the host and run `./deploy-rollout.sh reload-caddy`.
2. Rebuild the rules file with step 1 above. Set `WITH_CF_V6`, `PORT80_MODE` and `PORT80_V6` to the same values as when you applied the firewall. If you use other values, the new rules drop your IPv6 ranges or your option B choice.
3. Replace the rules on the live firewall:

   ```bash
   hcloud firewall replace-rules revel-prod --rules-file /tmp/revel-fw-rules.json
   ```

4. Run the checks in "Verify".

Do step 3 in the same hour as the Caddyfile reload.
If Cloudflare adds a range and the firewall does not admit it, requests from that range time out.
