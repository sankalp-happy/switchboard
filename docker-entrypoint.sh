#!/bin/sh
# Runs the given command as the unprivileged `switchboard` user.
#
# It starts as root because volumes made before the image had that user belong to root, and
# SQLite must be able to write there. Started with `--user`, it can fix nothing and just runs
# the command. `exec` throughout: the server has to be PID 1 to receive `docker stop`.
set -e

if [ "$(id -u)" = 0 ]; then
    # Not fatal: some mounts refuse chown, yet are writable.
    find /app/data ! -user switchboard -exec chown -h switchboard:switchboard {} + ||
        echo "docker-entrypoint.sh: could not change the owner of /app/data" >&2
    export HOME=/app
    exec setpriv --reuid=switchboard --regid=switchboard --init-groups "$@"
fi
exec "$@"
