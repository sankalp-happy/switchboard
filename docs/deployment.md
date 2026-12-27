# Deployment

The [README](../README.md) has the one-command install. This page is for whoever runs the gateway:
what the stack consists of, and what to do about proxies, backups and upgrades.

## Services

| Service | Image | Host port | Purpose |
|---|---|---|---|
| `gateway` | built from `.` | `GATEWAY_PORT`, 8000 | The API |
| `redis` | `redis:7-alpine` | none | The response cache |
| `admin-ui` | built from `./vis` | `ADMIN_UI_PORT`, 3000 | nginx with the dashboard, and a proxy to the gateway |
| `prometheus` | `prom/prometheus:latest` | `PROMETHEUS_PORT`, 9090 | Metrics |
| `grafana` | `grafana/grafana:latest` | `GRAFANA_PORT`, 3001 | Charts |

All services restart by themselves unless you stop them. The gateway does not wait for Redis,
because it can serve without it.

`setup.sh` creates `.env` with new secrets, picks free ports, starts the stack and waits for it.
It is safe to run again: it keeps the values in `.env` and does not touch the data volume.
`--minimal` leaves out Prometheus and Grafana. `./setup.sh --help` lists the other options.

Compose passes only the settings named in `docker-compose.yml` to the gateway. A misspelled name in
`.env` therefore has no effect. `setup.sh` warns about such names.

## Container user and volume

The server runs as user and group 10001, without any capabilities. The container itself starts as
root: `docker-entrypoint.sh` gives the files in `/app/data` to that user, then switches to it. Volumes
from older versions belong to root, so this makes them writable. Compose grants only the four
capabilities the script needs, and sets `no-new-privileges`.

- **A folder instead of the volume:** its files will belong to user 10001 on the host.
- **`docker run --user`:** the script then cannot change any owner, so `/app/data` must already be
  writable for that user.
- **A mount that refuses `chown`:** the script prints a warning and goes on.

`scripts/test-container.sh` checks this for a new volume, for one owned by root and for `--user`.
CI runs it on every change.

## Health and readiness

Neither needs a token.

| Path | Answers |
|---|---|
| `/health` | Always 200 while the process runs. `cache` is `ok` or `unavailable` |
| `/ready` | 200, or 503 if the database does not answer. Redis does not count |

The image's health check uses `/ready`. Point a load balancer at `/ready` on the **gateway's** port.
The dashboard's port does not pass it on, and answers 200 with the dashboard's page.

## Behind a reverse proxy

SwitchBoard does not do TLS. If callers are not on the same machine or a private network, put a
proxy with TLS in front, or tokens and prompts travel unencrypted.

The proxy needs three settings:

- **Body size: 32 MB.** That is the gateway's own limit. nginx allows 1 MB by default, which long
  conversations and images exceed.
- **No buffering of streams.** Answers are server-sent events and must arrive as they are written.
  The gateway sends `X-Accel-Buffering: no`, which nginx obeys. Other proxies need their own setting.
- **A read timeout over 120 seconds.** The gateway waits that long for a silent provider, and longer
  if it then tries another key.

For nginx:

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    client_max_body_size 32m;
    proxy_buffering off;
    proxy_read_timeout 150s;
}
```

The bundled nginx in `vis/default.conf.template` already allows 32 MB and 150 seconds.

Compose publishes the gateway, dashboard, Prometheus and Grafana on all interfaces of the host.
Close those ports in your firewall if only the proxy should be reachable.

The gateway sends no CORS headers. The dashboard needs none, because the same nginx serves it and
the API.

## Backups

Two things are needed to restore an installation:

- **The database**, `/app/data/switchboard.db` in the volume `switchboard-data`.
- **`.env`.** Without its `ENCRYPTION_KEY` the provider keys in the database cannot be read.

Store them in different places: together they reveal every provider key. Redis needs no backup.

Do not copy the database file while the gateway runs. Recent changes are in a second file,
`switchboard.db-wal`. Let SQLite make the copy:

```bash
docker compose exec --user 10001 gateway python -c "
import sqlite3
sqlite3.connect('/app/data/switchboard.db').backup(sqlite3.connect('/tmp/backup.db'))"
docker compose cp gateway:/tmp/backup.db ./switchboard-backup.db
```

To restore it, stop the gateway and replace the file. The old `-wal` and `-shm` files must go,
because they belong to the old database:

```bash
docker compose stop gateway
docker compose run --rm --no-deps -v "$PWD/switchboard-backup.db:/backup.db:ro" gateway sh -c \
  'rm -f /app/data/switchboard.db-wal /app/data/switchboard.db-shm && cp /backup.db /app/data/switchboard.db'
docker compose up -d gateway
```

The backup file must be readable for user 10001. Try a restore once before you rely on it.

`docker compose down` keeps the volume. `docker compose down -v` deletes it.

## Upgrading from 0.2.0

Make a backup first. Then:

```bash
git pull
docker compose up -d --build
```

The code is inside the image, so without `--build` the old version keeps running. No setting has
to be added to `.env`.

What happens by itself at the first start:

- New tables are added for client tokens, aliases, prices and the request log. Existing keys and
  custom providers are kept.
- The files in the volume are given to user 10001.
- Old cache entries are no longer read. They expire within an hour.

What you may notice:

- **The cache works without `GOOGLE_API_KEY`.** Identical requests now get the same answer for an
  hour. Set `CACHE_TTL_SECONDS=0` if you do not want that.
- **Answers are cached per caller.** Callers that shared answers before now have their own, so there
  can be fewer hits.
- **Streams are real**, and are cached too. 0.2.0 ignored `stream: true`.
- **`provider/model` names a provider.** A model id that starts with the name of one of your
  providers and a slash now goes to that provider. See
  [routing-and-keys.md](routing-and-keys.md#which-provider-and-model).
- **The database grows** by one row per request. Rows are deleted after `REQUEST_LOG_RETENTION_DAYS`,
  90 by default. They hold no prompts or answers.
- **Redis is limited to 512 MB** and drops the least recently used answers beyond that.
- **Requests over 32 MB are refused** with a 413.
- **Services restart by themselves**, also after the host restarts.

If you use your own Compose file, compare it with `docker-compose.yml`: the gateway needs the four
capabilities if you drop the others, and new settings must be passed on by name.

Going back to 0.2.0 has not been tested. Restore the backup if you do.

## One process only

Run one gateway container with one worker, which is what the image starts. Do not use `--workers` or
`--scale gateway`.

- Rate limits, circuit breakers and the price table are kept in the process. Two processes would
  each allow the full rate limit.
- SQLite is a local file. Several containers must not share it, least of all on a network drive.

The process handles many requests at the same time, because it mostly waits for providers. To see
what it can do on your machine, run `python scripts/benchmark.py`.

## Checking an installation

```bash
curl http://localhost:8000/ready
./scripts/verify-hardening.sh
```

The script reads tokens and ports from `.env`. It checks, among other things, that Redis cannot be
reached from the host, that the admin API, chat completions, `/openapi.json` and `/metrics` refuse
anonymous callers, that a client token cannot use `/admin`, and that the server does not run as
root. Run it after every change to
`docker-compose.yml` or `vis/default.conf.template`.

These choices are deliberate, and the script fails if you undo them:

- **The repository is not mounted into the gateway.** `.env` would come along, and with it the key that
  decrypts the database. For live reloading during development, use an untracked
  `docker-compose.override.yml`.
- **Redis is not published.** It holds answers in plain text.
- **Grafana requires a login.** Its charts show provider names and traffic.

## Known gaps

- `prom/prometheus` and `grafana/grafana` use `:latest`, so a rebuild can bring a new major version.
- Prometheus holds a full admin token. See [observability.md](observability.md).
- Compose is the only supported way to run the stack. There are no Kubernetes files.
- Releases are made by hand.
