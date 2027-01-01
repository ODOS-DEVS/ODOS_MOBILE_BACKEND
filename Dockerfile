# syntax=docker/dockerfile:1

# One image, three roles. The API, the Celery worker and Celery beat all run the same code and
# differ only in their command — so they share an image. Building three would mean three things
# to keep in sync and three chances for the worker to run a different revision than the API.

# ---------- builder ----------
# Wheels are compiled here with a full toolchain, then only the resulting venv is copied into
# the runtime. Keeps compilers out of the shipped image: smaller, and a smaller attack surface.
FROM python:3.13-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

# libpq-dev for psycopg; build-essential for anything without a matching manylinux wheel.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Copied alone so this layer is cached until the dependency list actually changes — editing
# application code then rebuilds in seconds rather than re-resolving every wheel.
COPY requirements.txt .
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --upgrade pip \
    && /opt/venv/bin/pip install -r requirements.txt


# ---------- runtime ----------
FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

# libpq5 is the runtime half of libpq-dev. curl backs the container healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 curl \
    && rm -rf /var/lib/apt/lists/*

# Unprivileged. A process that cannot write to its own code directory cannot be made to persist
# a compromise there — and Celery refuses to run as root anyway, for the same reason.
RUN useradd --create-home --uid 10001 odos

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY --chown=odos:odos alembic.ini ./
COPY --chown=odos:odos alembic ./alembic
COPY --chown=odos:odos scripts ./scripts
COPY --chown=odos:odos app ./app

# Local-disk media is a development fallback only — a container filesystem does not survive a
# redeploy, so production serves media from Cloudinary.
RUN mkdir -p /app/uploads && chown -R odos:odos /app/uploads

USER odos
EXPOSE 8000

# Start period sized for a busy host: on staging the API took ~110 s to come up
# while the web and admin images built on the same machine, and the old 20 s
# window plus three retries rolled a healthy deploy back (STG-9).
HEALTHCHECK --interval=15s --timeout=5s --start-period=180s --retries=5 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

# Migrations run here, before the API starts. They did not used to, and that cost two outages.
#
# The old reasoning was sound in isolation: with more than one API replica, every container
# racing `alembic upgrade head` can half-apply a schema, so migrating belonged in a release step
# the platform runs once. The flaw was that it depended on the platform being configured to run
# it. Twice it was not -- the image was built, this CMD ran, and the API served code whose models
# referenced columns the database did not have. Every query touching those tables returned 500
# while /api/health stayed green: first `stores.offerings`, then `stores.provider_service_areas`.
#
# A default that silently serves a broken API when the operator forgets a step is the wrong
# default, however correct its reasoning. So the race is now solved rather than avoided:
# `scripts/migrate.py` takes a Postgres advisory lock, so exactly one container migrates and the
# rest wait for it and then start against a schema they can trust. Safe at any replica count,
# and it needs nothing configured on the platform.
#
# A release step is still better where a platform supports one, because it fails the deploy
# before any new container serves traffic. Run `python scripts/migrate.py` as that step; this CMD
# then finds the database already at head and starts immediately.
#
# --proxy-headers so uvicorn honours X-Forwarded-Proto from nginx and generates https:// URLs.
# --timeout-keep-alive above the live map's 5 s polling: at uvicorn's default of 5 s the server closes a
# connection just as the proxy reuses it, and that request fails.
CMD ["sh", "-c", "python scripts/migrate.py && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*' --timeout-keep-alive 75"]
