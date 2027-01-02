# Deploys with `revelctl`

`bin/revelctl` deploys pinned backend and frontend versions to production or to the demo.
It runs on your own machine and connects to the host with `ssh`.
It replaces the old `deploy.sh` and `deploy-demo.sh` in the `revel-backend` checkout.

| Target | ssh host | Path on the host | Flag |
|---|---|---|---|
| Production | `revel` | `infra` | (none) |
| Demo | `personal` | `infra/revel` | `--demo` |

## Install

1. Install [uv](https://docs.astral.sh/uv/). The script has no other dependencies.
2. Link the script into your path: `ln -s "$PWD/bin/revelctl" ~/bin/revelctl`.
3. Make sure that `ssh revel` (and `ssh personal` for the demo) works without a password prompt.
4. Recommended: turn on SSH connection multiplexing for the host alias. `revelctl` runs many short `ssh` calls in a burst, and the host can refuse them once its connection rate limit is reached. Add this to `~/.ssh/config`, in the `Host revel` block (and in the `Host personal` block for the demo):
   ```
   ControlMaster auto
   ControlPath ~/.ssh/cm-%r@%h:%p
   ControlPersist 10m
   ```
   All calls then share one connection.
5. Optional: install `pg_restore` locally (macOS: `brew install libpq`, then add `$(brew --prefix libpq)/bin` to your `PATH`: the formula is keg-only). See "Backups".

## Commands

```bash
revelctl status [--demo] [--no-migrations]   # running images, tags, digests, pending migrations
revelctl history [--demo] [-n 20]            # the last deploys on that host
revelctl backup [--demo] [--keep 14]         # database dump to this machine, by hand
revelctl deploy --be 3.2.0 [--fe 2.41.0] [--dry-run] [--yes] [--force] [--keep 14] [--demo]
revelctl rollback [--be 3.1.0] [--fe 2.40.0] [--dry-run] [--yes] [--force] [--keep 14] [--demo]
```

Tags can have a `v` prefix (`v3.2.0` and `3.2.0` are the same). `deploy` refuses `latest`: a deploy always pins a version.

### `status`

`status` reads `REVEL_TAG` and `REVEL_FRONTEND_TAG` from `.env` on the host (only these two keys) and shows each application service with its state, image, image ID and registry digest.
It then runs `migrate --check` for the version tag of the running `web` image in a throwaway `post_deploy` container. When `web` does not run, or its image has no version tag (for example `latest`), the result is `unknown`. This check only reads the database. `--no-migrations` skips it.

### `deploy`

`revelctl deploy` does these steps in this sequence:

1. It checks that both tags exist in `ghcr.io/letsrevel`. A missing tag stops the deploy before any host contact.
2. With `--fe`, it checks that the host's `deploy-rollout.sh` accepts a frontend tag (see "Frontend pin").
3. It reads the current state from the host (read-only) and shows the plan: current and target versions, the target digests and the `Compat:` line (see "Compatibility ranges").
   If the target backend is older than the running backend, it stops. Use `revelctl rollback --be <tag>` for a downgrade. The rollback checks restore-only releases, warns about unknown migrations and skips the post-deploy tasks. `--force` deploys anyway. When the order cannot be told, the deploy does not stop.
4. With `--dry-run` it stops here. A dry run changes nothing on the host.
5. It asks `Deploy? [y/N]`. `--yes` skips the question. Without a terminal and without `--yes`, it stops.
6. It pulls the target backend image. This does not change a running container.
7. It runs `migrate --check` on the target image against the live database. Then it reads the running backend again. If the backend changed since the plan (for example, another deploy ran), it stops and nothing is rolled out. If migrations are pending, or if the check cannot tell, it takes a backup first (see "Backups"). It also takes a backup when the `rollback` value is not `false`: the target is older than the running backend, or the order cannot be told. An older image cannot see that the schema is ahead of it. If the backup fails, the deploy stops and nothing is rolled out. After a backup, it reads the running backend again and stops if it changed.
8. It runs `./deploy-rollout.sh deploy <be> [<fe>]` on the host, detached from the `ssh` session, and shows the output in your terminal (see "A lost connection").
9. It adds one line to `deploy-history.jsonl` on the host.
10. After a successful rollout, it removes old application images (see "Images kept for rollback").

The exit code is the exit code of the rollout. It is 130 after Ctrl-C (when the rollout had already ended, its result counts instead), 255 when there is no result from the host, and 1 when another rollout already runs.

### A lost connection

The rollout does not depend on your connection. On the host it writes to `rollout-logs/<run-id>.log` in the infra directory and holds the lock `rollout-logs/lock`. The host keeps the last 10 logs (mode 600). It needs `flock` and `setsid` (util-linux).

- `revelctl` sends a keepalive on each `ssh` call. A dead connection ends after about 60 seconds (about 5 minutes for the backup streams). A step that prints nothing does not end it. With connection multiplexing, the values of the connection that opened first apply.
- After a lost connection, `revelctl` connects again, shows the log from the start and waits for the end. It gives up after 20 tries in a row that do not reach the host, 15 seconds apart. It never starts the rollout a second time. Then the history line and the image prune follow as usual.
- A second rollout does not start while one holds the lock. A `./deploy-rollout.sh` that you start by hand on the host does not take this lock.
- Ctrl-C stops the rollout on the host (`TERM` to its processes). `revelctl` then says one of these:
  - The rollout stopped. The services can be on mixed versions.
  - The rollout had already ended. Its result counts.
  - The rollout does not run and left no result. The history gets `unknown`.
  - The rollout still runs, or `revelctl` cannot tell.
- Ctrl-C after the rollout skips the image prune. `revelctl` still writes the history line, or prints it.

When `revelctl` has no result (Ctrl-C, no connection, or the rollout ended without an exit code, for example after a host reboot), it writes `interrupted` or `unknown` to the history. Without a connection that write can fail too: `revelctl` then prints the line. Check that the file does not have the line, then add it by hand. To recover:

1. Run `revelctl status [--demo]`.
2. On the host, read `rollout-logs/<run-id>.log`.
3. On the host, run `flock -n rollout-logs/lock true && echo free`. Continue only when it prints `free`.
4. On the host, run the command that `revelctl` printed: `./deploy-rollout.sh deploy <be> [<fe>]`. After a rollback it starts with `REVEL_SKIP_POST_DEPLOY=1`: keep that.

See "What a deploy replaces" for the services that the script rolls.

### What a deploy replaces

`./deploy-rollout.sh deploy` replaces these containers:

- When the backend image changed: `web`, `celery_default`, `celery_webhooks`, `beat` and `telegram`. Then it runs the post-deploy tasks.
- When the frontend image changed: `frontend`.
- When only the compose config of one of these services changed, or an active one has no container: that service. The config is its part of `docker-compose.yml` and the full content of `.env`. There are no post-deploy tasks and no Discord message, because no release shipped.

`web`, the two Celery workers and `frontend` roll with zero downtime. `beat` and `telegram` are recreated.

A change to any key of `.env` changes the config of every service that has `env_file: .env`, so the next deploy rolls them all. `REVEL_TAG` and `REVEL_FRONTEND_TAG` are the exception.
An upgrade of Docker Compose can change the hash format. Then the next deploy also rolls them all once.

**Not replaced.** A deploy never recreates `caddy`, the database, Redis, PgBouncer or the observability services. When their config changed, the output has a `NOT APPLIED` line with the command. Run it in a maintenance window. When the Caddyfile changed, the line names `./deploy-rollout.sh reload-caddy`, which has no downtime.

**Docker Compose 5.5.0 or later is necessary for the config check.** An older version leaves the content of `.env` out of `docker compose config --hash`, so the hash never matches the running container. The script then prints one warning and checks only the images. To apply a config change there, run `./deploy-rollout.sh roll <service>`.

**An interrupted rotation.** `deploy` stops before the pull when a `rotate.py` command did not finish: a secret is `pending`, or it is `staged` but its rollout was not verified. The message names the secrets. Run `python3 rotation/rotate.py status`, then `python3 rotation/rotate.py rollback <name>` for each of them (`rollback <bundle>` for a bundle member), and deploy again. A finished `stage` that waits for `finalize` does not stop a deploy. A `rollback` that restored `.env` but failed in its roll or verify does not stop a deploy either: when `roll` asks for a deploy first, deploy, then run the `rollback` again.

**Running and stopped replicas together.** `docker rollout` replaces only the stopped replicas of such a service, and the running ones keep the old image. So `deploy` stops when it must replace such a service, and names it. At that point it has pulled the images, but it has not changed `.env` or a container. Until a deploy completes, `roll` and `rotate.py` can refuse to run, because the local image is newer than the container. A service that this deploy does not replace is not checked. Remove the stopped container (`docker compose ps -a`, then `docker rm <id>`) and run the deploy again. An open `docker compose run` container of the service has the same effect: end it first. `revelctl` records this as `rollout failed (exit 1)`.

`./deploy-rollout.sh install` installs `docker-rollout` from a pinned commit and checks its SHA-256. It replaces another installed version. `deploy` does not install or update it.

## Frontend pin

`--fe 2.41.0` pins the frontend: `deploy-rollout.sh` pulls `revel-frontend:2.41.0` and, after the pull, writes `REVEL_FRONTEND_TAG=2.41.0` to `.env`.
`--fe` takes `X.Y.Z` (`2.44.1`). A leading `v` is accepted and stripped, so `--fe v2.44.1` pins the same image. Frontend releases from 2.34.0 on carry the plain `X.Y.Z` image tag.
Without `--fe`, the frontend keeps the `REVEL_FRONTEND_TAG` that `.env` has now. When `.env` does not set it (or sets `latest`), the frontend follows `latest`: the rollout ships a newer frontend image if one was published, and the plan says so.

The host needs the `deploy-rollout.sh` of this repository from infra#102 or later. With an older copy, `revelctl deploy --fe` stops before it changes anything and asks you to update the infra checkout on the host first.
The demo uses its own `deploy-rollout.sh` (in the `personal` infra repo). It takes the frontend tag as a second argument and stores it as `REVEL_FRONTEND_TAG` in the demo `.env`, like production. `revelctl deploy --demo --fe ...` works once the demo host has that script version; otherwise the same host-script probe as on production stops it.

### `history`

Each deploy adds one JSON line to `deploy-history.jsonl` in the infra checkout on the host (the file is gitignored). A line has these keys:

| Key | Value |
|---|---|
| `time` | UTC time when the deploy started |
| `who` | `$USER` on the machine that ran `revelctl` |
| `target` | `prod` or `demo` |
| `be`, `fe` | the target tags (`fe` is `null` when the frontend was not pinned) |
| `be_digest`, `fe_digest` | the digests of the target images. After a successful rollout they come from the running containers. Otherwise they are the registry digests of the target tags |
| `running_be_digest`, `running_fe_digest` | only after a failed rollout: the digests of the images that run after it |
| `previous_be`, `previous_fe` | `REVEL_TAG` and `REVEL_FRONTEND_TAG` before the deploy (`null` when `.env` did not set them) |
| `previous_be_digest`, `previous_fe_digest` | the digests of the images that ran before the deploy |
| `previous_be_image` | the tag of the backend image that ran before the deploy (`null` when the image has no tag, or when no `web` container ran) |
| `migrations` | `none`, `pending` or `unknown`: the result of `migrate --check` for the target |
| `kind` | `deploy` or `rollback` (a line from before `kind` existed has no such key) |
| `rollback` | `true`, `false` or `unknown`: whether the target is older than the running backend image. It is `unknown` when the order cannot be told: the running `web` image has no version tag (for example `latest`, or no `web` container), or the `.env` tag and the tag of the running image differ |
| `backup` | the local path of the backup, or `null` |
| `compat` | `ok`, `skipped` or `forced`: the result of the compatibility check (see "Compatibility ranges"). `deploy` and `rollback` lines |
| `forced` | `true` when `--force` was used. `deploy` and `rollback` lines |
| `restore_only`, `unknown_migrations`, `post_deploy` | only on `rollback` lines. `restore_only`: the releases with a restore-only marker that the rollback crosses (`[]` for none, `null` when the check did not run). `unknown_migrations`: how many migrations or apps in the database the target image does not know (`unknown` when the check could not read them). `post_deploy`: `skipped` or `run` (a roll forward, or a host script that cannot skip the tasks) |
| `result` | `ok`, `rollout failed (exit N)`, `interrupted` (Ctrl-C, or no connection to read the result), `unknown` (the host has no result for the rollout), `aborted: rollout already running`, `aborted: backup failed`, `aborted: backend changed` (the running backend changed since the plan), `aborted: frontend pin changed` (the `REVEL_FRONTEND_TAG` pin in `.env` changed since the compatibility check) or `aborted: recheck failed` (the second read of the running backend failed) |

`revelctl history` prints the last lines as a table.

### `rollback`

`revelctl rollback` goes back to an earlier backend version. It uses the same steps as `deploy`, with these differences:

- It always takes a backup first.
- It never reverses migrations. The database keeps its schema.
- It skips the post-deploy tasks (`REVEL_SKIP_POST_DEPLOY=1` for `deploy-rollout.sh`). The tasks of a newer release must not run against older code. An older `deploy-rollout.sh` on the host, and the demo copy, do not know this variable and run the tasks. `revelctl` checks the script on the host, and the plan then says `Post-deploy tasks: WILL RUN`. If `revelctl` cannot read the script (for example, the ssh connection fails), it stops.
- It writes a history line with `kind` set to `rollback`.

**The target.** With `--be`, the target is that version. Without `--be`, `revelctl` reads the last 1000 lines of `deploy-history.jsonl` on the host. It takes the newest line with `result` `ok` whose backend is older than the running backend. A rollback line in the history does not confuse this: after you roll back from Y to X, the next `revelctl rollback` goes to the deploy before X. On production, the frontend target is the `fe` of that line. If that deploy did not pin the frontend (`fe` is `null`), it is the `previous_fe` of that line: the pin that ran with that backend. If that pin was `latest` or not set, the frontend does not change. `--fe` overrides it. The demo works the same way. If no line fits, `revelctl` stops and asks for `--be`. If the running backend version is unknown (for example the `latest` tag), it also stops and asks for `--be`.

**The order.** The target must be older than the running backend. If it is not, `revelctl` stops and tells you to use `deploy`. If it cannot tell the order, it stops. `--force` goes on in both cases. If the target is not older, a forced rollback is a roll forward: it runs the post-deploy tasks, because a later deploy of the same tag sees no new image and runs no tasks. If the order is unknown, a forced rollback skips the tasks. The plan then tells you how to run them by hand if the target is newer.

**Restore-only releases.** Some releases change the data so that older code cannot read it. A code rollback does not fix this. The backend CHANGELOG marks such a release with this line in its release section. Put it under `### Deployment`. `revelctl` finds the line anywhere in the release section:

```
- **Restore-only:** <reason>
```

`revelctl` reads `CHANGELOG.md` of the running version from GitHub (tag `v<running>`). It looks at every release `v` where `target < v <= running`. If one has the marker, `revelctl` stops and lists `release: reason`. If it cannot read the CHANGELOG, or the file has no `## [` release section, it stops too (it fails closed). `--force` goes on and prints a WARNING. When the running version is unknown (only possible with `--force`), `revelctl` skips this check and prints a WARNING.
When a restore is needed, see [Restore a dump](#restore-a-dump).

**Unknown migrations.** After the pull and before the question, `revelctl` compares the migrations in the database with the migrations in the target image. It prints a WARNING for each app. The WARNING lists the database rows with a number higher than the latest migration of that app in the image. It does not compare names: a migration with a lower number that only the database has (for example a merge migration) is not listed. It lists the apps that the image does not have apart. It never stops because of this check. If it cannot read the lists, it says so and goes on. `--dry-run` skips this check, because it needs the image. Without `--yes` and without a terminal, `revelctl` stops before the pull.

**Dry run.** `--dry-run` runs only read commands on the host. It does not pull the image.

## Compatibility ranges

Each side declares the range of the other side that it works with. `revelctl` reads the ranges from the image labels and compares them with the versions that it deploys.

| Image | Where the range is declared | Label |
|---|---|---|
| Backend | `pyproject.toml`, `[tool.revel] frontend` | `io.letsrevel.requires.frontend` |
| Frontend | `package.json`, `revel.backend` | `io.letsrevel.requires.backend` |

**The format.** A range has 1 to 4 comparators. Separate them with spaces. A comparator is an operator and a version: `>=`, `>`, `<=`, `<` or `==`, then `X.Y.Z`. Use digits only. Do not use `v` or a suffix. All comparators must hold. Example: `>=2.44.0 <3.0.0`.

**The versions.** The backend version is the target backend. The frontend version is `--fe`. Without `--fe`, it is the `REVEL_FRONTEND_TAG` that `.env` has now. A rollback without `--be` and without `--fe` takes the frontend from the history line (`fe`, else `previous_fe`). It uses the `.env` pin when the history line has no frontend or has `latest`. A rollback with `--be` and without `--fe` does not read the history, so it uses the `.env` pin. A suffix such as `-rc1` is ignored in the comparison.

**The policy.** `deploy` and `rollback` run the check after the registry check and before the plan.

- A declared range that the other version does not meet: `revelctl` stops with exit 2. The message names both versions and the range. `--force` goes on. The plan then says `Compat:   FORCED (...)`.
- A label that is missing or that `revelctl` cannot parse: it prints a WARNING and goes on. The other side still decides.
- No label on either side: it prints a WARNING and goes on.
- An error while it reads the labels of one image: it prints a WARNING and goes on. The range on the other image still decides.
- An error while it reads the labels of both images: it prints a WARNING and goes on. The earlier registry check still stops with exit 2 when the backend image or the `--fe` image is not found.
- The frontend version is unknown (`REVEL_FRONTEND_TAG` is `latest` or not set): the check is skipped. The demo is checked like production.
- Without `--fe`, the rollout uses the frontend pin in `.env`. If the result is `ok` or `FORCED` and the pin changes after the check, `revelctl` stops with exit 1 before the rollout.

**The order.** The rollout always updates the backend first, then the frontend. The check covers the final pair only. It does not cover the short time in which the new backend runs with the old frontend.

Only `revelctl deploy` and `revelctl rollback` check the ranges. The host scripts (`./deploy.sh update <tag>`, `./deploy-rollout.sh deploy <be> [<fe>]`) do not read the labels.

**The plan and the history.** The plan has one line: `Compat:   ok`, `Compat:   skipped (<reason>)` or `Compat:   FORCED (<reason>)`. The history line has `compat` with `ok`, `skipped` or `forced`, and `forced` with `true` or `false`.

## Backups

A deploy takes a backup when migrations are pending or unknown, or when the `rollback` value is not `false` (the target is older than the running backend, or the order is unknown). `revelctl rollback` always takes a backup. `revelctl backup` takes the same backup by hand.

- The dump is `pg_dump -Fc` inside the `revel_postgres` container. The database user and name come from the container's environment, so `revelctl` never sees or prints the credentials.
- The dump leaves out the `postgis_tiger_geocoder` extension and its `tiger` and `tiger_data` schemas (`--exclude-extension=postgis_tiger_geocoder -N tiger -N tiger_data`). The current PostGIS image does not have this extension, so a dump that holds it cannot be restored (infra#109). The app does not use the geocoder.
- The dump goes straight over `ssh` to the machine that runs `revelctl`, to `~/revel-backups/<target>/<target>_pre_<be tag>_<UTC time>.dump` (`manual` instead of the tag for `revelctl backup`). The directory has mode 0700 and the file mode 0600. `REVELCTL_BACKUP_DIR` changes the root directory.
- `revelctl` checks the dump: `pg_dump` exit code 0, a size above 0, the `PGDMP` header, and then `pg_restore -l` must list its contents. It uses the local `pg_restore` when it is installed. If not, it sends the file back to the host and runs `pg_restore -l` in the `revel_postgres` container (this only lists the contents). If one check fails, the file is deleted and the deploy stops.
- `revelctl` keeps the newest 14 dumps per target (`--keep N`) and deletes the older ones. It orders the dumps by the UTC time in the file name, and by the file time when the name has none. It always keeps the new dump.

### Restore a dump

A restore replaces all the data in the database. Do it on the demo first. On production, do it only with the owner.
In the commands, `<host>` and `<path>` are the ssh host and the path from the table at the top.

1. Find the backend tag that matches the dump. A deploy takes the dump before it migrates, so the schema is the one of the backend that ran before the deploy, not the tag in the file name (that is the deploy target).
   Run `revelctl history [--demo]` and find the line whose `backup` is this file. In `deploy-history.jsonl` on the host, read `previous_be_image` on that line. This is the tag of the image that ran when `revelctl` took the dump. Do not use `previous_be`. It comes from `.env`, and a failed rollout can leave `.env` ahead of the running image.
   A `manual` dump from `revelctl backup` has no history line. Use the backend tag that ran when you took the dump (`revelctl status` at that time). If you do not know it, stop and ask the owner.
   If `previous_be_image` is `null` or `latest`, read `previous_be_digest` from `deploy-history.jsonl` on the host, then find the version tag with that digest: `ssh <host> "docker image ls --digests ghcr.io/letsrevel/revel"`. If no version tag has that digest, stop and ask the owner.
   Then check that step 7 can run. This command changes nothing:
   `ssh <host> "cd <path> && [ ! -L .env ] && { [ ! -d rotation ] || command -v flock >/dev/null; } && echo OK"`.
   If it does not print `OK`, stop here. Replace a symlinked `.env` with a regular file, or install `flock` (package `util-linux`). Then start again at step 1.
2. Stop and remove the containers that use the database. Step 7 creates them again on the right tag:
   `ssh <host> "cd <path> && docker compose rm -s -f web celery_default celery_webhooks beat telegram"`.
3. Copy the dump into the database container:
   `cat <dump> | ssh <host> "docker exec -i revel_postgres sh -c 'cat > /tmp/restore.dump'"`.
4. Restore the dump into a new scratch database, `revel_restore`. The live database does not change in this step. The host needs free disk for a second copy of the database:
   `ssh <host> "docker exec revel_postgres sh -c 'dropdb -U \"\$POSTGRES_USER\" --if-exists revel_restore && createdb -U \"\$POSTGRES_USER\" -T template0 revel_restore && pg_restore -l /tmp/restore.dump > /tmp/restore.toc && grep -vE \"postgis_tiger_geocoder|SCHEMA - (tiger|tiger_data) |^[0-9]+; [0-9]+ [0-9]+ [A-Z][A-Z ]* (tiger|tiger_data) |^[0-9]+; [0-9]+ [0-9]+ (COMMENT|ACL) - SCHEMA (tiger|tiger_data) \" /tmp/restore.toc > /tmp/restore.list && pg_restore --exit-on-error --single-transaction --no-owner -U \"\$POSTGRES_USER\" -L /tmp/restore.list -d revel_restore /tmp/restore.dump'"`.
   `-T template0` creates an empty database without extensions. The dump then creates the PostGIS extensions and fills their tables itself. The demo restore drill (2026-12-03) verified this.
   The `pg_restore -l` and `grep -vE` filter removes the `postgis_tiger_geocoder` extension, the `tiger` and `tiger_data` schemas, the comments and grants on these two schemas, and the objects in them from the restore. It does not remove objects in other schemas that have the name `tiger`. Dumps taken before infra#109 hold them, and the current PostGIS image does not have the extension, so without the filter `pg_restore` stops with `extension "postgis_tiger_geocoder" is not available`. Newer dumps do not hold them, so the filter removes nothing there. The command uses it for every dump.
   If `pg_restore` fails, it stops at the first error and `revel_restore` stays empty. Do not continue. Keep the error output and ask the owner. To start the services again without a restore, run `ssh <host> "cd <path> && docker compose up -d --no-deps web celery_default celery_webhooks beat telegram"`.
   Then check that the tag from step 1 knows every migration in the dump. A rollout can fail after its new `web` container applied migrations. The old image then keeps running on the newer schema, and a later dump holds that schema. Run these two commands on your machine:
   `ssh <host> "docker exec revel_postgres sh -c 'psql -U \"\$POSTGRES_USER\" -d revel_restore -Atc \"SELECT app || chr(46) || name FROM django_migrations\"'" | sort > dump-migrations.txt`
   `ssh <host> "cd <path> && REVEL_TAG=<tag> docker compose run --rm --no-deps -T post_deploy python manage.py showmigrations --plan" | sed -E 's/^\[.\] +//' | sort > image-migrations.txt`
   Then run this check on your machine. It must print `OK` and nothing else:
   `test -s dump-migrations.txt && test -s image-migrations.txt && awk -F. 'NR==FNR { n = substr($2, 1, 4) + 0; if (n > max[$1]) max[$1] = n; next } ($1 in max) && substr($2, 1, 4) + 0 > max[$1] { print; found = 1 } END { exit found }' image-migrations.txt dump-migrations.txt && echo OK`.
   The check prints each migration in the dump whose number is higher than the newest migration of that app in the image. It ignores old rows of removed or squashed migrations and of removed apps. If a command failed, a file is empty, or the dump has a newer migration, it prints no `OK`.
   If it prints a migration, the image is older than the dump. Do not continue. Look in the history for a `rollout failed` line before the dump's line, and ask the owner which tag to use. The live database has not changed yet. To start the services again, use the command above.
5. Replace the live database with `revel_restore`. A new database also removes the tables that newer migrations created:
   `ssh <host> "docker exec revel_postgres sh -c 'dropdb -U \"\$POSTGRES_USER\" --force \"\$POSTGRES_DB\" && psql -U \"\$POSTGRES_USER\" -d postgres -c \"ALTER DATABASE revel_restore RENAME TO \\\"\$POSTGRES_DB\\\"\"'"`.
6. Delete the copy of the dump and its lists: `ssh <host> "docker exec revel_postgres rm -f /tmp/restore.dump /tmp/restore.toc /tmp/restore.list"`.
7. Set the tag from step 1 in `.env` and start the services on it. If the checkout has a `rotation/` directory, the command holds `rotation/state.lock`. Then a `rotate.py` command cannot write `.env` at the same time. The demo has no `rotation/` directory, so the command skips the lock there. The command stops at once in these cases:
   - `.env` is a symlink. `sed -i` would replace the link with a file.
   - A `rotate.py` command runs. Run step 7 again after it ends.
   - `rotation/` exists and `flock` is not installed.

   If the command stops here, the live database already holds the dump. Do not run the command from step 4: it starts the old tag on the restored schema. Fix the cause, then run step 7 again.

   `ssh <host> "cd <path> && [ ! -L .env ] && { [ ! -d rotation ] || { command -v flock >/dev/null && (umask 077 && : >>rotation/state.lock) && exec 9>>rotation/state.lock && flock -n 9; } || { echo 'Cannot lock rotation/state.lock: a rotate.py command runs, or flock is not installed.' >&2; exit 1; }; } && { grep -qE '^[[:space:]]*(export[[:space:]]+)?REVEL_TAG[[:space:]]*=' .env || echo 'REVEL_TAG=<tag>' >> .env; } && sed -i -E 's/^[[:space:]]*(export[[:space:]]+)?REVEL_TAG[[:space:]]*=.*/REVEL_TAG=<tag>/' .env && docker compose pull web && docker compose up -d --no-deps web celery_default celery_webhooks beat telegram"`.
   `web` runs `migrate` when it starts. With the matching tag there is nothing to apply.
8. Check the result: `revelctl status [--demo]` must show the tag from step 1 and no pending migrations.

The demo may not run every service in these lists. Remove a name that `docker compose` does not know.

## Images kept for rollback

After a successful rollout `revelctl` removes old `ghcr.io/letsrevel/revel` and `ghcr.io/letsrevel/revel-frontend` images on the host. It keeps:

- the newest 3 images of each repository;
- the images that ran before this deploy, so that the previous version stays available for a rollback (an older image that the host pruned is pulled again by tag when you run `revelctl rollback`);
- the images that run now.

It uses `docker image rm` without `-f`, so Docker also refuses to remove an image that a container uses.
It never runs `docker volume prune` or `docker image prune`.
To remove dangling images by hand, see `docker image prune -f` in [MAINTENANCE.md](MAINTENANCE.md), section "7. Clean up".

## Tests

```bash
python3 -m unittest bin/test_revelctl.py bin/test_revelctl_rollback.py bin/test_revelctl_compat.py bin/test_revelctl_status.py bin/test_revelctl_remote.py   # revelctl, with ssh, docker, the registry and the CHANGELOG faked
bash tests/test-deploy-tags.sh             # deploy-rollout.sh tag arguments and the post-deploy skip, with docker stubbed
bash tests/test-rollout-changes.sh         # what a deploy replaces, the Caddy reload and the docker-rollout pin, with docker stubbed
bash tests/test-caddy-log-filter.sh        # the log filter is complete and the same in the three Caddyfiles
```
