# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Important Constraints

**ABSOLUTELY FORBIDDEN COMMANDS:**
- **NEVER** run `git commit` or `git push` on main. ALWAYS open PRs.
- **NEVER** perform `ssh` or `scp` operations on the server without the user giving you explicit permissions
- On non-`main` branches, commit, push and open PRs freely (decided 2026-10-01). The only gate is merging: **merge only when the user explicitly approves it** (or they merge themselves)
- The user handles file transfers to the server

## Writing Style: ASD-STE100

**Standing rule (decided 2026-11-20).** Write in ASD-STE100 Simplified Technical English wherever possible.
This applies to chat replies, PR titles and descriptions, issues, and responses (for example, replies to review comments).

- Keep each sentence short: 20 words or fewer for instructions, 25 words or fewer for descriptions.
- Use the active voice and simple verb tenses.
- Write one instruction in each sentence. Give the steps in the sequence that the reader does them.
- Use one word for one meaning, and use the same term for the same thing every time.
- Use articles ("a", "the"). Do not remove words only to make the text shorter.
- Use vertical lists for sequences and for text that has many parts.

Code, identifiers, commands, quoted text, log output, and technical names stay as they are.
Do not rewrite existing documentation only to apply this rule.

## Working Environment

**Local Development:** Commands are run locally on the developer's machine. To execute commands on the production server, use `ssh revel "cd infra && <command>"` format.

**Server Directory:** The infrastructure is deployed in the `infra` directory on the production server.

## Repository Overview

This is the infrastructure repository for **Revel**, a Django-based application platform. It contains the complete Docker Compose setup orchestrating all application services, infrastructure components, and a comprehensive observability stack. This repository is part of a multi-repo architecture alongside:

- **revel-backend** - Django REST API with business logic, living at `../revel-backend`
- **revel-frontend** - SvelteKit web application, living at `../revel-frontend`
- **infra** (this repo) - Deployment and infrastructure configuration

The application runs on a **Hetzner CCX33** instance (8 vCPU, 32GB RAM, 240GB disk).

## Architecture

Services, networks, volumes, and resource limits are all defined in `docker-compose.yml` — read it for the current topology. Non-obvious points:

- `alloy` (eBPF profiling collector) requires privileged mode.
- `./media` bind mount is shared between `web`, `celery_default`, `celery_webhooks`, `beat`, `post_deploy`, `telegram`, and `caddy`.
- `./sentinel` holds LLM sentinel data.

## Common Commands

Deploy production and the demo with `bin/revelctl deploy --be <tag> [--fe <tag>]` (add `--demo` for the demo). It pins the versions, checks the backend/frontend compatibility ranges, takes a backup when one is needed, and records the deploy in the history. See `DEPLOY.md`. Use `revelctl rollback`, `status`, `history` and `backup` for the rest.

`./deploy.sh` is the helper that runs on the host (`revelctl deploy` calls `deploy-rollout.sh`): `./deploy.sh up` (start with validation), `logs`, `ps`, `backup`. Do not use `./deploy.sh update` to ship a release: it has no backup gate, no compatibility check and no history, and it follows `latest` unless `REVEL_TAG` is pinned.

### Configuration Reloads

```bash
# Reload Prometheus alert rules (observability/alerts is a directory mount)
docker compose exec prometheus kill -HUP 1

# Apply a change to prometheus-config.yml: a single-file mount, HUP reads the old file after a `git pull`
docker compose up -d --no-deps --force-recreate prometheus

# Reload Alertmanager configuration
docker compose restart alertmanager

# Reload Caddy configuration. Do not use a plain `caddy reload` after a `git pull`: the
# container still has the old file, and the reload reports success (infra#79).
./deploy-rollout.sh reload-caddy
```

## Environment Configuration

The `.env` file controls all configuration. Critical variables:

**Database:**
- `DB_USE_PGBOUNCER=True` - Always use PgBouncer in production
- `DB_HOST=pgbouncer` and `DB_PORT=6432` when using PgBouncer
- `DB_CONN_MAX_AGE=0` when using PgBouncer (connection pooling conflicts)

**Redis (one instance, partitioned by logical DB index):**
- `CACHE_REDIS_DB=2` (Django cache), `CELERY_REDIS_DB=0` (broker), `AIOGRAM_REDIS_DB=1` (Telegram FSM)
- **Keep all three disjoint.** The index is a namespace, not an isolation boundary — `maxmemory-policy volatile-lru` evicts any TTL'd key on the index, and a `FLUSHDB` (what Django's `cache.clear()` compiles to) wipes every consumer sharing it
- Repointing `CACHE_REDIS_DB` is safe — the next deploy starts on a cold cache. Repointing `CELERY_REDIS_DB` strands queued tasks; repointing `AIOGRAM_REDIS_DB` drops in-flight bot conversations
- `redis-cli INFO keyspace` shows which indices are actually populated

**Observability:**
- `FEATURE_OBSERVABILITY=True` - Must be enabled for tracing
- `TRACING_SAMPLE_RATE=0.1` - 10% sampling to reduce overhead
- `OTEL_EXPORTER_OTLP_ENDPOINT=http://tempo:4318` - Tempo traces endpoint

**Alerting:**
- `PUSHOVER_USER_KEY` and `PUSHOVER_APP_TOKEN` - Required for mobile alerts
- Alert severities: `critical` (priority 2), `warning` (priority 1), `info` (priority 0)

## Alerting Architecture

Alerts are defined in `observability/alerts/`:
- `infrastructure.yml` - System resources, database, Redis, observability services
- `application.yml` - HTTP errors, ClamAV, auth failures, Stripe checkout checks
- `frontend.yml` - SvelteKit errors, login canary

Log-based alerts (refunds, account deletion) are Loki ruler rules in `observability/loki-rules/`.
Rule tests for Prometheus rules are in `observability/alerts-tests/`.

**Alert Workflow:**
1. Prometheus evaluates rules every 15s
2. Alerts fire after specified duration (e.g., `for: 5m`)
3. Alertmanager groups by `alertname`, `cluster`, `service`
4. Pushover sends mobile notification based on severity
5. Critical alerts require acknowledgment and retry every 60s

**Inhibition Rules:**
- `ServiceDown` suppresses latency warnings
- `PostgresDown` suppresses connection warnings

## Deployment Domains

Configured in `Caddyfile`:
- `letsrevel.io` (`FRONTEND_DOMAIN`) - Frontend (port 3000)
- `api.letsrevel.io` (`API_DOMAIN`) - API (port 8000), media files served from `/srv/revel_media`
- `docs.letsrevel.io` - Documentation
- `grafana.letsrevel.io` (`GRAFANA_DOMAIN`) - Grafana (port 3000)
- A catch-all block serves organization custom domains

**Important:** The `/metrics` endpoint is blocked on the API domain for security.

## Tuning & Configuration

Tuning values live in `docker-compose.yml` and the config files under version control — read them there. The one cross-service contract worth restating: PgBouncer runs in **transaction pool mode**, so Django must use `DB_CONN_MAX_AGE=0` (see Environment Configuration above). Beat uses `DatabaseScheduler` — periodic tasks are stored in PostgreSQL, not in code.

## Security Considerations

- Never expose PostgreSQL, Redis, or Prometheus ports externally
- `/metrics` endpoint on API is blocked in Caddyfile
- All services run within `revel_network` (isolated bridge network)
- Django admin login uses Google SSO (`GOOGLE_SSO_*` variables)
- Grafana requires admin credentials (`GRAFANA_ADMIN_*`)
- ClamAV scans uploads before storage

## Troubleshooting

**Service won't start:**
1. Check dependencies: `docker compose ps` (look for unhealthy dependencies)
2. Review logs: `docker compose logs [service_name]`
3. Verify environment variables: `docker compose config` shows interpolated values

**Database connection issues:**
- Ensure `DB_HOST=pgbouncer` and `DB_PORT=6432` in `.env`
- Check PgBouncer health: `docker compose exec pgbouncer pg_isready -h localhost -p 6432`
- Verify PostgreSQL: `docker compose exec revel_postgres pg_isready`

**Alert not firing:**
1. Check Prometheus rules loaded: `curl http://localhost:9090/api/v1/rules`
2. Verify alert is firing: `curl http://localhost:9090/api/v1/alerts`
3. Check Alertmanager: `docker compose logs alertmanager | grep -i pushover`
4. Test Pushover credentials via curl (see ALERTING_SETUP.md)

**High memory usage:**
- PostgreSQL shared_buffers (4GB) is always allocated
- ClamAV (up to 2GB) for virus definitions
- Check per-service: `docker stats`

## Development Workflow

When modifying infrastructure:

1. **Configuration changes:**
   - Edit files in `observability/` directory
   - Reload service: `docker compose restart [service]` or use HUP signal for Prometheus

2. **Adding new alerts:**
   - Add rule to `observability/alerts/*.yml`
   - Reload: `docker compose exec prometheus kill -HUP 1`
   - Verify: Check Prometheus UI at port 9090

3. **Adding Grafana dashboards:**
   - Create JSON in `observability/dashboards/`
   - Auto-loaded within 30 seconds (watch `docker compose logs grafana`)

4. **Updating application images:**
   - Run `bin/revelctl deploy --be <tag> [--fe <tag>]` from your machine (add `--demo` for the demo).
   - On the host, `revelctl` calls `./deploy-rollout.sh deploy <be> [<fe>]`.

5. **Testing changes locally:**
   - Use `.env.example` as template
   - Override domains in `/etc/hosts` if needed
   - Disable HTTPS in Caddyfile for local testing

## Related Documentation

- Full alerting guide: `ALERTING_SETUP.md`
- Service overview: `README.md`
- Dashboard management: `observability/dashboards/README.md`