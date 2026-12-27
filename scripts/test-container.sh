#!/usr/bin/env bash
#
# Asserts that the gateway image runs without root and can still write its database: on a new
# volume, on one left behind by a version that ran as root, and under `docker run --user`.
#
#   docker build -t switchboard . && ./scripts/test-container.sh switchboard
#
# Uses host port 18000 (override with PORT) and removes the containers and volumes it makes.

set -euo pipefail

IMAGE="${1:?usage: $0 <image>}"
PORT="${PORT:-18000}"
NAME="switchboard-test-$$"
# Exactly what docker-compose.yml grants.
COMPOSE_FLAGS=(--security-opt no-new-privileges:true --cap-drop ALL
    --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add SETGID --cap-add SETUID)

secret() { openssl rand -base64 32 | tr '+/' '-_'; }
ADMIN_TOKEN="$(secret)"

cleanup() {
    local status=$?
    if [[ $status -ne 0 ]]; then docker logs "$NAME" 2>&1 | tail -50 || true; fi
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker volume rm -f "$NAME-new" "$NAME-old" "$NAME-user" >/dev/null 2>&1 || true
}
trap cleanup EXIT

die() { echo "FAILED: $1" >&2; exit 1; }

# check <description> <docker run flags...>
check() {
    local what="$1" health="" status; shift
    echo "== $what"
    docker run -d --name "$NAME" -p "127.0.0.1:$PORT:8000" --health-interval 2s \
        -e ENCRYPTION_KEY="$(secret)" -e ADMIN_TOKENS="$ADMIN_TOKEN" -e CLIENT_TOKENS="$(secret)" \
        "$@" "$IMAGE" >/dev/null

    for _ in $(seq 60); do
        health="$(docker inspect -f '{{.State.Health.Status}}' "$NAME")"
        [[ "$health" == healthy ]] && break
        sleep 1
    done
    [[ "$health" == healthy ]] || die "the container's health is '$health'"
    curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null || die "/health did not answer"

    # `docker exec` starts as root whatever the server runs as, so look at PID 1 itself.
    status="$(docker exec "$NAME" cat /proc/1/status)"
    grep -qE '^Uid:[[:space:]]+10001[[:space:]]+10001[[:space:]]+10001[[:space:]]+10001$' <<<"$status" \
        || die "the server is not user 10001: $(grep '^Uid:' <<<"$status")"
    grep -qE '^CapEff:[[:space:]]+0+$' <<<"$status" || die "the server kept root's capabilities"

    curl -fsS -o /dev/null "http://127.0.0.1:$PORT/admin/keys" \
        -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
        -d '{"provider": "groq", "api_key": "not-a-real-key"}' || die "could not store a key"
    [[ "$(docker exec "$NAME" stat -c %u /app/data/switchboard.db)" == 10001 ]] \
        || die "the database is not owned by the server's user"

    docker stop -t 10 "$NAME" >/dev/null
    [[ "$(docker inspect -f '{{.State.ExitCode}}' "$NAME")" != 137 ]] \
        || die "the server ignored SIGTERM and had to be killed"
    docker rm "$NAME" >/dev/null
    echo "   ok"
}

check "new volume" -v "$NAME-new:/app/data" "${COMPOSE_FLAGS[@]}"

# A new volume copies the owner of the image's folder, so give this one back to root.
docker run --rm -v "$NAME-old:/app/data" --entrypoint sh "$IMAGE" -c '
    chown 0:0 /app/data && chmod 755 /app/data &&
    python -c "import sqlite3; sqlite3.connect(\"/app/data/switchboard.db\").execute(\"CREATE TABLE old (x)\")" &&
    [ "$(stat -c %u /app/data/switchboard.db)" = 0 ]' || die "could not prepare the old volume"
check "volume owned by root" -v "$NAME-old:/app/data" "${COMPOSE_FLAGS[@]}"

check "--user 10001:10001" -v "$NAME-user:/app/data" --user 10001:10001
