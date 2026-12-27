# Pinned to a digest, not just a tag: `python:3.11-slim` is a moving target, and a
# contributor rebuilding next month would otherwise get a different base than the
# one CI tested. Dependabot's docker ecosystem proposes the bumps.
FROM python:3.11-slim@sha256:9c900dea9e8fb7e16277c179b555cc72d29a352dbc33cff48ad5a0412fd5bfc7

WORKDIR /app

# The server runs as this user; docker-entrypoint.sh switches to it. A fixed id, so that
# files in the volume keep the same owner when the image is rebuilt.
RUN groupadd --gid 10001 switchboard \
    && useradd --uid 10001 --gid switchboard --home-dir /app --no-create-home --shell /usr/sbin/nologin switchboard \
    && install -d -o switchboard -g switchboard /app/data

# requirements.txt only, never requirements-dev.txt — the production image must
# not ship a test runner. CI asserts this; see .github/workflows/ci.yml.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# COPY keeps the checkout's modes, which under a umask of 077 lock out everyone but root.
RUN chmod -R a+rX /app

# Environment variable to indicate we're running in Docker
ENV IN_DOCKER=true

# Not curl, which the slim image does not have, nor urllib, which would obey HTTP_PROXY.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import http.client as h; c = h.HTTPConnection('127.0.0.1', 8000, timeout=4); c.request('GET', '/ready'); raise SystemExit(c.getresponse().status != 200)"]

# No USER: volumes made by older versions belong to root, and only root can fix that. Run
# through sh, so that it works even if the checkout lost the executable bit.
ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
