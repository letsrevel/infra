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
| in | tcp | 80 | `0.0.0.0/0` | ACME HTTP-01 and the HTTP to HTTPS redirect |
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

### Stricter variant (option B): Cloudflare only on port 80 too

Use the same rules, but give port 80 the same source as port 443.
Then open port 80 for the grey phase:

1. Add a temporary rule: `tcp/80` from `0.0.0.0/0`.
2. Set the host to DNS-only in Cloudflare.
3. Wait until Caddy has the certificate (`docker compose logs caddy | grep -i "certificate obtained"`).
4. Set the host to proxied (orange cloud).
5. Remove the temporary rule.

Do this for every new host and every custom domain that needs the grey phase.

### IPv6 (unchecked)

The rules above contain no IPv6 rules. Hetzner drops IPv6 inbound traffic that no rule admits.
Nobody has checked whether the server has a public IPv6 address in use, or whether the origin DNS records have `AAAA` entries.
Check this before you apply the firewall:

```bash
ssh revel "ip -6 addr show scope global"
dig +short AAAA <FRONTEND_DOMAIN> <API_DOMAIN>
```

If Cloudflare connects to the origin over IPv6, add the Cloudflare IPv6 ranges to the 443 rule.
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

# 1. Build the rules file. Only IPv4 ranges (see "IPv6 (unchecked)").
cf_v4=$(grep -E '^[[:space:]]*trusted_proxies static ' Caddyfile \
  | sed -E 's/^[[:space:]]*trusted_proxies static //' \
  | tr ' ' '\n' | grep -v ':' | grep -v '^$' | jq -R . | jq -s .)
ssh_src=$(printf '%s' "$OWNER_SSH_SOURCES" | tr ',' '\n' | jq -R . | jq -s .)

jq -n --argjson cf "$cf_v4" --argjson ssh "$ssh_src" '[
  {direction:"in", protocol:"tcp", port:"22",  source_ips:$ssh},
  {direction:"in", protocol:"tcp", port:"80",  source_ips:["0.0.0.0/0"]},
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

1. Update the `trusted_proxies static` line in `Caddyfile` and `Caddyfile.cloudflare`, and deploy.
2. Rebuild the rules file with step 1 above.
3. Replace the rules on the live firewall:

   ```bash
   hcloud firewall replace-rules revel-prod --rules-file /tmp/revel-fw-rules.json
   ```

4. Run the checks in "Verify".

Do step 3 in the same hour as the Caddyfile deploy.
If Cloudflare adds a range and the firewall does not admit it, requests from that range time out.
