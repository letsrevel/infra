# Maintenance window: security patch round (infra#95)

This runbook covers one short window on the production server.
Expected time: about 15 minutes. Expected outage: 3 to 5 minutes (the reboot).

Status: the versions in the "To" column are already in `docker-compose.yml` at HEAD. The "From" column is history. Use the runbook as a template for the next window.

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

The `ghcr.io/letsrevel/revel*` images do not change. The commands in this runbook name only the infrastructure services, so they never pull or recreate an application container (except the recovery fallback in post-check 4), even when `REVEL_TAG` or `REVEL_FRONTEND_TAG` is unset (Compose then resolves it to `latest`).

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
SILENCE_ID=$(docker compose exec -T alertmanager amtool silence add \
  --alertmanager.url=http://localhost:9093 \
  alertname=~".+" --duration=45m --comment="infra#95 maintenance window")
echo "$SILENCE_ID"        # write this ID down: step 6 expires only this silence
```

Stop here if any service is unhealthy. Fix that first.

Rollback: nothing has changed yet.

## 1. Backup

```bash
./deploy.sh backup   # on the server; `revelctl backup` is the off-host dump (see DEPLOY.md)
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

Use one shell for steps 2 to 4, because the variables stay in it.

```bash
grep COMPOSE_PROFILES .env      # the profiles that prod runs
INFRA_SVCS=$(docker compose config --services \
  | grep -xE 'caddy|revel_postgres|redis-exporter|blackbox-exporter|alloy|clamav' | tr '\n' ' ')
echo "$INFRA_SVCS"             # only services that prod runs; do not add --profile flags
docker compose pull $INFRA_SVCS
```

`docker compose config --services` follows `COMPOSE_PROFILES`, so the list holds only the services that prod runs. Pulling does not restart anything. The application images are not pulled.

Rollback: nothing has changed yet. Old images stay on the disk until you prune.

## 3. Host packages (`apt`)

```bash
sudo apt-get update
apt list --upgradable 2>/dev/null | grep -E 'linux-image|libc6|systemd|docker-ce|containerd|runc'
sudo apt-get install --only-upgrade -y \
  libc6 systemd docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo apt-get -s full-upgrade | grep -E '^(Inst|Remv)'    # read the list: no package should be removed
sudo apt-get full-upgrade -y
apt list --installed 'linux-image-*' 2>/dev/null | grep -v 'meta'   # the new kernel must be here
```

Plain `apt-get upgrade` does not install a new kernel package, because the kernel meta-package needs a new dependency. `full-upgrade` does. If the new `linux-image-*` package is still missing, install it by name (the name from the `apt list --upgradable` output above) before the reboot.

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

### Stop the database clients

Stop every client before the database image changes. A client that runs on a changed collation can use text indexes that are now wrong.
Record the running clients first, so that `web` and `beat` are in the list and start again later. Then drain Celery, as `safe-reboot.sh` does:

```bash
CLIENT_SVCS=$(docker compose ps --services --status running \
  | grep -xE 'web|celery_default|celery_webhooks|beat|post_deploy|telegram' | tr '\n' ' ')
echo "$CLIENT_SVCS"
docker compose stop beat web
docker compose exec -T celery_default python manage.py reboot_check --wait --timeout 600 --interval 5
docker compose stop $CLIENT_SVCS
```

Keep the clients stopped until the collation check below passes. The site is down from here.

### Containers

```bash
docker compose up -d $INFRA_SVCS
```

`up -d` with service names recreates only the named containers whose image changed. The Postgres container restarts, and PgBouncer reconnects. No application container is recreated.
Caddy needs no extra reload: the new container reads the same Caddyfile.

```bash
docker compose ps
docker compose logs --tail=30 revel_postgres | grep -iE 'ready|error|warning'
docker compose exec -T revel_postgres pg_isready
docker compose exec pgbouncer pg_isready -h localhost -p 6432
```

### PostGIS extension

The new image has PostGIS 3.7 libraries. The database still has the 3.5 SQL objects. Update them in each database that uses PostGIS. This function updates `postgis` and every installed `postgis_*` extension in one step (PostGIS 3.x):

```bash
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c '\dx'
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c 'SELECT postgis_extensions_upgrade();'
```

Fallback, if the function fails: run `ALTER EXTENSION <name> UPDATE;` for `postgis` and for every other PostGIS-related extension that `\dx` shows (for example `postgis_topology`, `postgis_raster`, `postgis_tiger_geocoder`, `address_standardizer`). Leave the others alone.

Check the result:

```bash
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c 'SELECT postgis_full_version();'
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" -c 'SELECT version();'
```

Expect PostGIS `3.7.x` and PostgreSQL `17.12`. The PostGIS output must not say that procs need an upgrade.

### Collation check (required)

The base operating system of the image changes. `17-3.5` uses Debian 11 (glibc 2.31). `17-3.7` uses Debian 13 (glibc 2.41).
PostgreSQL sorts text with the glibc collation. A new glibc can change the sort order, so text indexes can become wrong without an error.
Read the versions that the database stored, and the versions that glibc reports now:

```bash
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" \
  -c "SELECT datname, datcollversion, pg_database_collation_actual_version(oid) AS actual FROM pg_database;"
docker compose logs revel_postgres | grep -i 'collation'
```

Also list the non-default collations that changed. Run this in the application database:

```bash
docker compose exec -T revel_postgres psql -U "$DB_USER" -d "$DB_NAME" \
  -c "SELECT collname, collversion, pg_collation_actual_version(oid) FROM pg_collation WHERE collversion IS NOT NULL AND collversion <> pg_collation_actual_version(oid);"
```

- If `datcollversion` equals `actual` for all rows, the sort order is the same. Start the clients: `docker compose start $CLIENT_SVCS`.
- If they differ, the clients stay stopped. Do this:
  1. Run `REINDEX DATABASE <db>;` in each affected database. It takes locks. Time it in the demo rehearsal first and write the time in the PR.
  2. Run `ALTER DATABASE <db> REFRESH COLLATION VERSION;` in each affected database. `template1` and `postgres` also need it if their versions differ. They need no `REINDEX` unless they hold indexes on text. The application database is the one to time.
  3. Start the clients: `docker compose start $CLIENT_SVCS`.

(The demo rehearsal must run this check on a copy of real data, because the outcome is not known yet.)

Rollback:

- Before `ALTER EXTENSION`: set the image back to `postgis/postgis:17-3.5` in `docker-compose.yml` and run `docker compose up -d revel_postgres`, then start the clients. The data directory is compatible. If you already ran `REINDEX` and `REFRESH COLLATION VERSION`, run both again after you go back to 17-3.5, because glibc changes again.
- After `ALTER EXTENSION`: do not go back to 17-3.5. The database objects are on 3.7. Restore the dump from step 1 into a fresh volume with the old image instead. This is a long outage. Ask the lead first.
- Caddy: set the image back to `caddy:2.11.4`, then `docker compose up -d caddy`.
- Other images: put `latest` back for that service and run `docker compose up -d <service>`.
- Backend image (`web` and the Celery services): use `revelctl rollback`. See [DEPLOY.md](DEPLOY.md#rollback).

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
4. Restart `web` in place once, and check that it comes back (infra#97). A reboot restarts the same container, and a new start-up fault can hide until the next restart:

   ```bash
   TS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
   docker compose restart web
   docker compose ps web                                     # expect healthy; wait up to 2 minutes
   docker compose logs --since "$TS" web | grep -c PermissionError || true   # expect 0
   ```

   If `web` does not become healthy, recreate it. This is the only step that recreates an application container. First check that the recreate uses the image that runs now. The two IDs must be equal:

   ```bash
   docker inspect -f '{{.Image}}' "$(docker compose ps -aq web)"                 # image of the current container
   docker image inspect -f '{{.Id}}' "$(docker compose config --images web | grep -E '^ghcr\.io/letsrevel/revel:')"   # image that a recreate uses
   ```

   If the IDs are different, stop and open an issue. Do not recreate `web`. If they are equal, run `docker compose up -d --no-deps --force-recreate web`, and open an issue.
5. Expire only the maintenance silence: `docker compose exec alertmanager amtool silence expire --alertmanager.url=http://localhost:9093 <SILENCE_ID from step 0>`. Do not expire other silences.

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

## Recreate Caddy after a config change

A deploy never recreates `caddy`. When its compose config changed (its part of `docker-compose.yml`, or any key of `.env`), the deploy prints a `NOT APPLIED` line for caddy. This needs its own window, because all sites are down until the new container listens: expect less than 5 seconds. A test with a one-site config on a laptop took 0.2 seconds; the production config is larger. Certificates stay in the `caddy_data` volume.

1. Silence `CanaryLoginFailed` for the window.
2. Check that the new container starts with a valid Caddyfile:

   ```bash
   docker compose run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
   ```

3. Recreate the container:

   ```bash
   docker compose up -d --no-deps caddy
   docker compose logs --tail=20 caddy
   ```

4. Do the three `curl` checks of section 6.

Rollback: restore the previous `docker-compose.yml` or `.env`, and run step 3 again.
