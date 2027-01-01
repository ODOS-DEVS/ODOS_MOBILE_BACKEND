import asyncio
import ipaddress
from contextlib import contextmanager
from weakref import WeakKeyDictionary

from fastapi import HTTPException, status
from fastapi.concurrency import contextmanager_in_threadpool
from sqlalchemy import create_engine, event
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.config import settings

# Bare hostnames that always mean "a database next to us", regardless of shape.
_LOCAL_HOSTNAMES = {"localhost", "postgres", "postgresql", "db", "database"}


def _is_internal_host(host: str) -> bool:
    """True when the host is reachable on a private network rather than the internet.

    This deliberately tests the *shape* of the host instead of matching a list of
    known names. Coolify, Docker Compose, Kubernetes and Swarm all address a
    sibling database by its service name -- ``d4nwvegnlxnqgvkopgu50jhf``,
    ``odos-db``, ``postgres-primary`` -- which is a single DNS label with no dot
    and is unguessable ahead of time. A managed provider (Neon, RDS, Supabase)
    is always a fully-qualified name. That structural difference is the reliable
    signal; an allowlist of names is not, and getting it wrong forces TLS onto a
    container Postgres that does not speak it, which fails every connection.
    """
    if host in _LOCAL_HOSTNAMES:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Not an IP literal, so judge by DNS shape: no dot means a single label,
        # which can only resolve on an internal network.
        return "." not in host
    return address.is_loopback or address.is_private or address.is_link_local


def _build_connect_args(url: str) -> dict[str, object]:
    """libpq options that keep a Neon (or any managed/pooled) connection healthy.

    Neon terminates idle connections at its proxy and sits behind the public
    internet, so two things matter that do not for a Postgres container on the
    same Docker network:

    * TLS is mandatory. Neon rejects a plaintext connection, and a URL pasted
      without ``?sslmode=`` is the usual cause of a deploy that cannot reach its
      own database. We only default it in when the URL does not already say
      something, so an explicit ``sslmode=verify-full`` is never downgraded.
    * A dropped connection should be noticed by the client rather than
      discovered as a hung query. TCP keepalives turn a silently severed link
      into a prompt error that ``pool_pre_ping`` can then recycle.

    Neither is applied to an internal host: keepalives are pointless over a
    private network, and forcing TLS breaks a plain container Postgres.
    """
    # SQLAlchemy's parser, not urllib's: passwords here are not percent-encoded
    # and a "/" or "?" inside one makes urlsplit truncate the netloc, so it
    # reports the *username* as the host and we would force TLS onto loopback.
    try:
        parsed = make_url(url)
    except Exception:
        return {}

    host = (parsed.host or "").lower().strip("[]")
    if not host or _is_internal_host(host):
        return {}

    connect_args: dict[str, object] = {
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    }
    if "sslmode" not in parsed.query:
        connect_args["sslmode"] = "require"
    return connect_args


engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout,
    pool_recycle=settings.db_pool_recycle,
    connect_args=_build_connect_args(settings.database_url),
)

@event.listens_for(engine, "connect")
def _never_wait_for_ever(connection, _record) -> None:
    """One request waiting on a row another holds gives up and says so, rather
    than waiting for as long as the other one lasts."""
    with connection.cursor() as cursor:
        cursor.execute("SET lock_timeout = '20s'")
    connection.commit()


SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


class Base(DeclarativeBase):
    pass


#: Connections kept back for work that opens its own session, such as the
#: audit log and the background jobs.
_KEPT_BACK = 2
_seats: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def _seats_here() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _seats:
        connections = settings.db_pool_size + settings.db_max_overflow
        _seats[loop] = asyncio.Semaphore(max(1, connections - _KEPT_BACK))
    return _seats[loop]


@contextmanager
def _session():
    """A session for one request, rolling back if the request fails.

    The rollback is explicit rather than relying on the connection pool's
    reset-on-return, which would also discard the transaction. Stating it here
    means the guarantee lives in the code rather than in a pool default that a
    later configuration change could quietly alter.
    """
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


async def get_db():
    """Yield a session once there is a connection for this request.

    The wait happens here and not in the pool, because the pool waits inside a
    worker thread. In a busy moment every thread was waiting for a connection
    while the requests holding them waited for a thread to finish on, and the
    whole API stood still until the pool timed out.
    """
    seats = _seats_here()
    try:
        async with asyncio.timeout(settings.db_pool_timeout):
            await seats.acquire()
    except TimeoutError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ODOS is very busy right now. Try again in a moment.",
            headers={"Retry-After": "5"},
        ) from None
    try:
        async with contextmanager_in_threadpool(_session()) as db:
            yield db
    finally:
        seats.release()
