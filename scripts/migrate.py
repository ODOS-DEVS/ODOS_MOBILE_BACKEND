"""Bring the database to head, safely, from however many containers start at once.

Migrations used to be kept out of the image because several API replicas
booting together would all race `alembic upgrade head`, and two processes
applying the same DDL is how you get a half-migrated schema. The answer was a
release step the platform was supposed to run.

That answer failed twice in production, the same way both times: the platform
built the image, ran the plain uvicorn CMD, and served code whose models
referenced columns the database did not have. Every query touching those
tables returned 500 while `/api/health` stayed green -- first with
`stores.offerings`, then with `stores.provider_service_areas`.

So the race is solved here instead of being avoided. A Postgres advisory lock
means exactly one process migrates; the rest block until it finishes and then
carry on with a schema they can trust. The lock lives in the database every
replica already shares, so it needs no coordination service and no ordering
between containers.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

# Running a script by path puts the *script's* directory on sys.path, not the
# working directory -- so `python scripts/migrate.py` from /app cannot import
# `app`. The container found this before I did: the first deploy of this file
# crashed on `ModuleNotFoundError: No module named 'app'` while my local run
# passed, because my shell happened to export PYTHONPATH.
#
# Fixed here rather than by demanding a particular invocation, so this works
# the same as `python scripts/migrate.py`, `python -m scripts.migrate`, and
# from any working directory.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import create_engine  # noqa: E402

#: Any constant works as long as every replica agrees. Derived from the
#: application name so this cannot collide with an advisory lock taken
#: elsewhere in the same database.
LOCK_KEY = 8_241_773_092_461_002

#: Generous: a migration adding an index to a large table is slow, and giving
#: up early is worse than waiting -- the alternative is booting against a
#: schema that is still being changed underneath us.
LOCK_TIMEOUT_SECONDS = 15 * 60


def _database_url() -> str:
    """The same URL the app will use, read the same way.

    Through the app's settings rather than straight off the environment: that
    is what applies the driver normalisation in `config.py`, and it means a
    local run picks up `.env` exactly as every other entry point does. A
    mismatch here would be the worst kind -- migrating one database and
    serving another.
    """
    from app.core.config import settings

    url = (settings.database_url or "").strip()
    if not url:
        sys.exit("DATABASE_URL is not set; refusing to start without a database.")
    # psycopg2 does not understand the async driver prefix the app may use.
    return url.replace("postgresql+asyncpg://", "postgresql://")


def main() -> None:
    engine = create_engine(_database_url(), pool_pre_ping=True, future=True)

    # The lock is held for as long as this connection is open, so the upgrade
    # has to run inside the `with`, not after it.
    with engine.connect() as connection:
        waited = 0.0
        while True:
            acquired = connection.exec_driver_sql(
                f"SELECT pg_try_advisory_lock({LOCK_KEY})"
            ).scalar()
            if acquired:
                break
            if waited >= LOCK_TIMEOUT_SECONDS:
                sys.exit(
                    "Timed out waiting for another container to finish migrating. "
                    "Refusing to start: serving code against a half-migrated schema "
                    "is what this lock exists to prevent."
                )
            if waited == 0:
                print("==> Another container is migrating; waiting for it", flush=True)
            time.sleep(2)
            waited += 2

        try:
            print("==> Running migrations", flush=True)
            # A subprocess rather than alembic's Python API: it is the same
            # command a person would run by hand, so a failure here reads the
            # same in the deploy log as it does on a laptop.
            result = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                # Explicit cwd for the same reason as the sys.path line above:
                # alembic finds alembic.ini relative to the working directory,
                # so without this the script only works when invoked from the
                # repo root. In the container that happens to be true; relying
                # on it is how the next environment breaks.
                cwd=REPO_ROOT,
                check=False,
            )
            if result.returncode != 0:
                sys.exit(
                    "Migration failed. Refusing to start the API: the models would "
                    "reference columns the database does not have, and every query "
                    "touching them would 500 while /api/health stayed green."
                )
            print("==> Database is at head", flush=True)
        finally:
            connection.exec_driver_sql(f"SELECT pg_advisory_unlock({LOCK_KEY})")


if __name__ == "__main__":
    main()
