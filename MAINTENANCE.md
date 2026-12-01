# Maintenance window: security patch round (infra#95)

This runbook covers one short window on the production server.
Expected time: about 15 minutes. Expected outage: 3 to 5 minutes (the reboot).

The owner runs the steps on the server. Nobody else connects to the server.
Run each command from `~/infra` on the server unless the step says otherwise.

## What changes

| Item | From | To |
|---|---|---|
| Caddy | `2.11.4` | `2.11.9` (fixes a header leak on HTTP 101 upgrades) |
| PostGIS image | `postgis/postgis:17-3.5` | `postgis/postgis:17-3.7` (same major version 17, so the data directory stays; the Debian base changes, see "Collation check") |
| `redis_exporter` | `latest` | `v1.99.0` |
| `blackbox-exporter` | `latest` | `v0.29.1` |
| `alloy` | `latest` | `v1.22.0` |
| `clamav` | `latest` | `1.5.5` |
| Host packages | current | kernel, `libc6`, `systemd`, `docker-ce` 29.10.1, `containerd` 2.4.2, `runc` |

The `ghcr.io/letsrevel/revel*` images do not change. `deploy.sh` pins them.

## Before the window

1. The demo rehearsal must be green. The owner deploys the demo PostGIS bump first, runs step 4 of this runbook there, and checks `SELECT postgis_full_version();`.
2. Merge the PR for this change. The server must have it in `~/infra` (`git pull`).
3. Pick a quiet hour. Tell the users if the platform has an event running.

## 0. Pre-checks

```bash
cd ~/infra && git status -sb && git log --oneline -1
df -h / /var/lib/docker          # at least 10 GB free
docker compose ps                # all services healthy
docker compose exec -T celery_default python manage.py reboot_check
uname -r                         # write down the current kernel
docker compose images | sort -u > ~/images-before.txt
dpkg -l | grep -E 'docker|containerd|runc|libc6|systemd' > ~/pkgs-before.txt   # for rollback
```

Silence the alerts that fire on a lockstep restart. `CanaryLoginFailed` fires on every full restart. Silence the rest of the stack for the same time.

```bash
docker compose exec alertmanager amtool silence add \
  --alertmanager.url=http://localhost:9093 \
  alertname=~".+" --duration=45m --comment="infra#95 maintenance window"
```

Stop here if any service is unhealthy. Fix that first.

Rollback: nothing has changed yet.

## 1. Backup

```bash
./deploy.sh backup
ls -lh backup_*.sql | tail -1
```

`deploy.sh backup` writes a plain SQL dump (`pg_dump`) to `backup_<date>.sql` in the current directory.
Check that the file is not empty. Copy it off the server before you continue (the owner handles file transfers).

Also record the extensions that exist now:

```bash
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c '\dx'
```

If `.env` is not loaded in your shell, run `set -a; . ./.env; set +a` first.

Rollback: nothing has changed yet.

## 2. Pull the new images

```bash
grep COMPOSE_PROFILES .env      # the profiles that prod runs
docker compose pull
```

Pulling does not restart anything. Prod's `COMPOSE_PROFILES` in `.env` decides which services exist, so do not add `--profile` flags.

Rollback: nothing has changed yet. Old images stay on the disk until you prune.

## 3. Host packages (`apt`)

```bash
sudo apt-get update
apt list --upgradable 2>/dev/null | grep -E 'linux-image|libc6|systemd|docker-ce|containerd|runc'
sudo apt-get install --only-upgrade -y \
  libc6 systemd docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo apt-get upgrade -y
```

The Docker daemon may restart during this step. Containers have `restart: always`, so they come back by themselves, but they use the old compose settings until step 4.
Expect a short outage and a `CanaryLoginFailed` blip.

Check the result:

```bash
docker --version                 # expect 29.10.1
containerd --version             # expect 2.4.2
runc --version
docker compose ps
```

If a package is not in the list, `apt-cache policy <package>` shows what the repository offers. Write down any version that differs from the plan.
The new kernel starts only after the reboot in step 5.

Rollback: `sudo apt-get install docker-ce=<old-version> docker-ce-cli=<old-version> containerd.io=<old-version>`.
`~/pkgs-before.txt` (made in step 0) lists the old versions.
Do not downgrade `libc6` or `systemd` by hand. Reboot into the old kernel from the Hetzner console instead if the new kernel fails to boot.

## 4. Switch containers and update PostGIS

### Containers

```bash
docker compose up -d
```

`up -d` starts only the services in `COMPOSE_PROFILES` and recreates only the containers whose image changed. The Postgres container restarts, and PgBouncer reconnects.
Caddy needs no extra reload: the new container reads the same Caddyfile.

```bash
docker compose ps
docker compose logs --tail=30 revel_postgres | grep -iE 'ready|error|warning'
docker compose exec -T revel_postgres pg_isready
docker compose exec pgbouncer pg_isready -h localhost -p 6432
```

### PostGIS extension

The new image has PostGIS 3.7 libraries. The database still has the 3.5 SQL objects. Update them in each database that uses PostGIS:

```bash
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c '\dx'
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c 'ALTER EXTENSION postgis UPDATE;'
```

Run `ALTER EXTENSION <name> UPDATE;` for every other PostGIS-related extension that `\dx` shows (for example `postgis_topology`, `postgis_raster`, `postgis_tiger_geocoder`, `address_standardizer`). Leave the others alone.

Check the result:

```bash
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c 'SELECT postgis_full_version();'
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c 'SELECT version();'
```

Expect PostGIS `3.7.x` and PostgreSQL `17.12`.

### Collation check (required)

The base operating system of the image changes. `17-3.5` uses Debian 11 (glibc 2.31). `17-3.7` uses Debian 13 (glibc 2.41).
PostgreSQL sorts text with the glibc collation. A new glibc can change the sort order, so text indexes can become wrong without an error.
Read the versions that the database stored, and the versions that glibc reports now:

```bash
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" \
  -c "SELECT datname, datcollversion, pg_database_collation_actual_version(oid) AS actual FROM pg_database;"
docker compose logs revel_postgres | grep -i 'collation'
```

- If `datcollversion` equals `actual` for all rows, the sort order is the same. Continue.
- If they differ, PostgreSQL prints a warning at each connection. Do this before the reboot:
  1. Stop every service that writes to the database: `docker compose stop web celery_default beat post_deploy telegram` (name only the services that `docker compose ps` lists). Stop any other client of the database too.
  2. Run `REINDEX DATABASE <db>;` in each affected database. It takes locks. Time it in the demo rehearsal first and write the time in the PR.
  3. Run `ALTER DATABASE <db> REFRESH COLLATION VERSION;` in each affected database.
  4. Start the services again (`docker compose up -d`).

(The demo rehearsal must run this check on a copy of real data, because the outcome is not known yet.)

Rollback:

- Before `ALTER EXTENSION`: set the image back to `postgis/postgis:17-3.5` in `docker-compose.yml` and run `docker compose up -d revel_postgres`. The data directory is compatible. If you already ran `REINDEX` and `REFRESH COLLATION VERSION`, run both again after you go back to 17-3.5, because glibc changes again.
- After `ALTER EXTENSION`: do not go back to 17-3.5. The database objects are on 3.7. Restore the dump from step 1 into a fresh volume with the old image instead. This is a long outage. Ask the lead first.
- Caddy: set the image back to `caddy:2.11.4`, then `docker compose up -d caddy`.
- Other images: put `latest` back for that service and run `docker compose up -d <service>`.

## 5. Reboot

```bash
./safe-reboot.sh --check         # dry run
./safe-reboot.sh                 # stops beat and web, drains Celery, stops all, reboots
```

The script asks for confirmation. Services start by themselves after boot (`restart: always`).
Wait 2 minutes, then reconnect.

Rollback: if the server does not boot, use the Hetzner console. Select the previous kernel in GRUB, or use the rescue system.

## 6. Post-checks

```bash
uname -r                         # expect the new kernel
docker --version                 # expect 29.10.1
docker compose ps                # all healthy; wait up to 3 minutes
docker compose run --rm --no-deps post_deploy python manage.py post_deploy_status --check
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c 'SELECT postgis_full_version();'
docker compose exec caddy caddy version        # expect v2.11.9
```

From outside the server:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://<API_DOMAIN>/api/healthcheck   # expect 200
curl -sS -o /dev/null -w '%{http_code}\n' https://<FRONTEND_DOMAIN>/              # expect 200
curl -sS -o /dev/null -w '%{http_code}\n' https://<FRONTEND_DOMAIN>/login         # expect 200
```

Then:

1. Open Grafana or Prometheus. Check that the targets of the jobs `redis`, `node`, `alloy` and `healthcheck` are up (the `healthcheck` job runs through `blackbox-exporter`).
2. If prod runs the `antivirus` profile, check that the `clamav` container is healthy (`docker compose logs --tail=20 clamav`).
3. Check `docker compose logs --tail=30 canary`. A single `502` right after `canary_starting` is a known, harmless start-up race. A second failure is not.
4. Expire the silence: `docker compose exec alertmanager amtool silence expire --alertmanager.url=http://localhost:9093 $(docker compose exec -T alertmanager amtool silence query -q --alertmanager.url=http://localhost:9093)`.

If a check fails, use the rollback of the step that caused it.

## 7. Clean up

Do this at least one day after the window, when everything is stable.

```bash
dpkg --list 'linux-image-*' | grep '^ii'
uname -r
```

Keep the running kernel and the one before it. Remove older ones:

```bash
sudo apt-get autoremove --purge -y
sudo apt-get clean
docker image prune -f             # dangling images only
```

Do not run `docker system prune --volumes`. Do not run `docker compose down -v`.
Remove old pinned image versions only when the new ones have run for a day:

```bash
docker image ls | grep -E 'caddy|postgis|redis_exporter|blackbox|alloy|clamav'
```

Delete the old `backup_*.sql` files once the owner has a copy off the server and the new setup is stable.
