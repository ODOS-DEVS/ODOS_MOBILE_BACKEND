import asyncio
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DataError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import settings
from app.core.error_reporting import init_error_reporting
from app.core.log_redaction import hide_tokens_in_logs
from app.core.redis_client import close_redis, get_redis
from app.middleware.body_limit import BodyLimitMiddleware
from app.middleware.event_logging import EventLoggingMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.middleware.unhandled_errors import UnhandledExceptionMiddleware
from app.routes import (
    account,
    admin,
    admin_delivery,
    admin_homepage,
    admin_invitations_public,
    admin_rbac,
    admin_services,
    advanced_analytics,
    assistant,
    auth,
    behavior,
    cart,
    catalog,
    chat,
    courier,
    courier_day,
    customer_segmentation,
    customer_wallet,
    delivery,
    email_marketing,
    guides,
    health,
    home_feed,
    loyalty,
    negotiations,
    notifications,
    orders,
    payment_methods,
    payments,
    promo_analytics,
    provider_projects,
    public_pages,
    realtime,
    recommendations,
    resources,
    reviews,
    safety,
    saved_stores,
    services,
    shopper_alerts,
    support_email,
    vendor,
    vendor_analytics,
    vendor_campaigns,
    vouchers,
    wishlist,
)
from app.services.delivery_auto_release_service import process_delivery_auto_release
from app.services.delivery_ops_monitor_service import process_delivery_sla_alerts
from app.services.financial_integrity_service import run_financial_integrity_check
from app.services.payment_reconciliation_service import process_stuck_payment_reconciliation
from app.services.promo_reminder_service import process_promo_expiry_reminders
from app.services.realtime_service import realtime_manager
from app.services.refund_escalation_service import process_refund_escalations
from app.services.return_auto_approval_service import process_return_auto_approvals
from app.services.service_escrow import process_booking_escrow_release
from app.services.service_maintenance import process_services_maintenance
from app.services.shopper_alerts_service import run_shopper_alerts
from app.services.support_mail.mailbox import read_support_mailbox
from app.services.vendor_order_reminder_service import process_vendor_order_reminders

# Before anything that might log. Defaults to WARNING, which reproduces the previous
# behaviour exactly -- the root logger was at WARNING with no handlers, so application
# INFO records went nowhere. `force=True` because uvicorn installs its own configuration
# first and basicConfig is otherwise a no-op once any handler exists.
logging.basicConfig(
    level=settings.log_level.strip().upper() or "WARNING",
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    force=True,
)

init_error_reporting("api")
hide_tokens_in_logs()

app = FastAPI(title="ODOS Mobile Backend")

VENDOR_REMINDER_INTERVAL_SECONDS = 180
DELIVERY_SLA_MONITOR_INTERVAL_SECONDS = 120
PROMO_REMINDER_INTERVAL_SECONDS = 1800
NEGOTIATION_REMINDER_INTERVAL_SECONDS = 600
ORDER_EXPIRY_INTERVAL_SECONDS = 300
#: How long a customer's email takes to reach the support desk, at most.
SUPPORT_MAILBOX_INTERVAL_SECONDS = 60
PAYMENT_RECONCILIATION_INTERVAL_SECONDS = 300
#: Holds release on a 48-hour grace, so a 15-minute sweep is ample
#: precision and keeps the query off the database the rest of the time.
BOOKING_ESCROW_INTERVAL_SECONDS = 900
#: Payment windows are measured in minutes, so this sweeps more
#: often than the escrow release -- a held slot is unsellable.
SERVICES_MAINTENANCE_INTERVAL_SECONDS = 300
DELIVERY_AUTO_RELEASE_INTERVAL_SECONDS = 1800
# Hourly. The vendor window is measured in hours, so a tighter loop buys nothing.
RETURN_AUTO_APPROVAL_INTERVAL_SECONDS = 3600
REFUND_ESCALATION_INTERVAL_SECONDS = 3600
FINANCIAL_INTEGRITY_INTERVAL_SECONDS = 3600
# Price drops and saved-search digests. Hourly: price drops caused by a sale window
# opening are caught within the hour; edits are caught immediately by the hook.
SHOPPER_ALERTS_INTERVAL_SECONDS = 3600
logger = logging.getLogger(__name__)


def _plain(message: str) -> str:
    """Our own sentence, without the "Value error, " pydantic puts before it."""
    return message.strip().removeprefix("Value error, ")


def _field_errors(detail: object) -> list[dict[str, object]] | None:
    """Field-located errors, kept alongside the flattened `detail` message.

    `detail` stays one sentence for every client that shows it as-is (the
    mobile app among them); `errors` is additive, for forms that want to put
    each message next to its field. Only `loc`, `msg` and `type` are passed
    on -- never the rejected input, which may be a password.
    """
    if not isinstance(detail, list):
        return None
    errors = []
    for item in detail:
        if isinstance(item, dict) and isinstance(item.get("msg"), str):
            errors.append(
                {
                    "loc": [str(part) for part in item.get("loc") or []],
                    "msg": _plain(item["msg"]),
                    "type": str(item.get("type") or "value_error"),
                }
            )
    return errors or None


def _detail_to_message(detail: object) -> str:
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    if isinstance(detail, list) and detail:
        first = detail[0]
        if isinstance(first, dict):
            msg = first.get("msg")
            if isinstance(msg, str) and msg.strip():
                return _plain(msg)
        return "Please check the submitted values."
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    return "Something went wrong."


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(_: Request, exc: StarletteHTTPException):
    content: dict[str, object] = {"detail": _detail_to_message(exc.detail)}
    errors = _field_errors(exc.detail)
    if errors:
        content["errors"] = errors
    # DeliveryError (and any future business-error subclass) carries a stable
    # machine-readable `code` alongside the human-readable detail, so clients
    # can branch on business-rule violations instead of string-matching.
    error_code = getattr(exc, "code", None)
    if error_code:
        content["code"] = error_code
    return JSONResponse(
        status_code=exc.status_code,
        content=content,
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_: Request, exc: RequestValidationError):
    content: dict[str, object] = {"detail": _detail_to_message(exc.errors())}
    errors = _field_errors(exc.errors())
    if errors:
        content["errors"] = errors
    return JSONResponse(status_code=422, content=content)


@app.exception_handler(DataError)
async def data_error_handler(_: Request, exc: DataError):
    """A value Postgres will not store is a bad request, not a server fault.

    The one that actually happens is a NUL byte. Postgres text columns reject
    0x00 outright, so any field carrying one raised `DataError` from inside the
    commit and surfaced as "Something went wrong on our end" with a full
    traceback in the logs. Reproduced by sending a chat message containing
    `\x00`, and again on a profile name -- so it was never about chat, and
    fixing it per-endpoint would have meant finding every endpoint.

    Answered as 400 with the reason, because the caller can fix it: the byte is
    invisible, usually pasted in, and never meant. Anything else DataError
    covers -- a numeric overflow, a bad date -- is equally the caller's input
    and equally not a 500.
    """
    message = str(getattr(exc, "orig", exc))
    if "NUL (0x00)" in message:
        detail = "That text contains a character we can't store. Remove it and try again."
    else:
        detail = "We couldn't accept one of those values. Check the form and try again."
    logger.info("Rejected unstorable value: %s", message[:200])
    return JSONResponse(status_code=400, content={"detail": detail})


@app.exception_handler(UnicodeEncodeError)
@app.exception_handler(OverflowError)
async def impossible_value_handler(request: Request, exc: UnicodeEncodeError | OverflowError):
    """Half an emoji, a date past the year 9999 or a number like 1e400: nothing
    here can hold them, and only the caller can put them right."""
    logger.warning("Rejected impossible value on %s: %s", request.url.path, type(exc).__name__, exc_info=exc)
    return JSONResponse(
        status_code=400,
        content={"detail": "We couldn't accept one of those values. Check the form and try again."},
    )


async def _vendor_order_reminder_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_vendor_order_reminders)
        except Exception:
            import logging

            logging.getLogger(__name__).exception("Vendor order reminder loop failed")
        await asyncio.sleep(VENDOR_REMINDER_INTERVAL_SECONDS)


async def _delivery_sla_monitor_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_delivery_sla_alerts)
        except Exception:
            logger.exception("Delivery SLA monitor loop failed")
        await asyncio.sleep(DELIVERY_SLA_MONITOR_INTERVAL_SECONDS)


async def _delivery_offer_expiry_loop() -> None:
    """Widen hybrid offers past their fallback and retire offers past SLA.

    Offers last a minute, so this looks every few seconds.

    Celery beat ran this, but the in-process scheduler never did, so
    a deployment without Celery left unclaimed offers sitting forever."""
    from app.services.delivery_dispatch_service import process_stale_offer_expiry

    while True:
        try:
            await asyncio.to_thread(process_stale_offer_expiry)
        except Exception:
            logger.exception("Delivery offer expiry loop failed")
        await asyncio.sleep(10)


async def _delivery_watch_loop() -> None:
    from app.services.delivery_watch_service import process_delivery_watch

    while True:
        try:
            await asyncio.to_thread(process_delivery_watch)
        except Exception:
            logger.exception("Delivery watch loop failed")
        await asyncio.sleep(120)


async def _day_run_loop() -> None:
    """Draws up riders' day runs, passes on unanswered ones, and keeps orders
    from several shops moving."""
    from app.services.day_run_service import process_day_runs

    while True:
        try:
            await asyncio.to_thread(process_day_runs)
        except Exception:
            logger.exception("Day run loop failed")
        await asyncio.sleep(60)


async def _promo_reminder_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_promo_expiry_reminders)
        except Exception:
            logger.exception("Promo expiry reminder loop failed")
        await asyncio.sleep(PROMO_REMINDER_INTERVAL_SECONDS)


async def _order_lifecycle_loop() -> None:
    while True:
        try:
            from app.services.order_expiry_service import (
                process_order_lifecycle_maintenance,
            )

            await asyncio.to_thread(process_order_lifecycle_maintenance)
        except Exception:
            logger.exception("Order lifecycle maintenance loop failed")
        await asyncio.sleep(ORDER_EXPIRY_INTERVAL_SECONDS)


async def _negotiation_reminder_loop() -> None:
    while True:
        try:
            from app.services.negotiation_reminder_service import (
                process_negotiation_agreement_reminders,
            )

            await asyncio.to_thread(process_negotiation_agreement_reminders)
        except Exception:
            logger.exception("Negotiation agreement reminder loop failed")
        await asyncio.sleep(NEGOTIATION_REMINDER_INTERVAL_SECONDS)


async def _payment_reconciliation_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_stuck_payment_reconciliation)
        except Exception:
            logger.exception("Payment reconciliation loop failed")
        await asyncio.sleep(PAYMENT_RECONCILIATION_INTERVAL_SECONDS)


async def _financial_integrity_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(run_financial_integrity_check)
        except Exception:
            logger.exception("Financial integrity check failed")
        await asyncio.sleep(FINANCIAL_INTEGRITY_INTERVAL_SECONDS)


async def _delivery_auto_release_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_delivery_auto_release)
        except Exception:
            logger.exception("Delivery auto-release loop failed")
        await asyncio.sleep(DELIVERY_AUTO_RELEASE_INTERVAL_SECONDS)


async def _return_auto_approval_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_return_auto_approvals)
        except Exception:
            logger.exception("Return auto-approval loop failed")
        await asyncio.sleep(RETURN_AUTO_APPROVAL_INTERVAL_SECONDS)


async def _refund_escalation_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_refund_escalations)
        except Exception:
            logger.exception("Refund escalation loop failed")
        await asyncio.sleep(REFUND_ESCALATION_INTERVAL_SECONDS)


async def _booking_escrow_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_booking_escrow_release)
        except Exception:
            logger.exception("Booking escrow release loop failed")
        await asyncio.sleep(BOOKING_ESCROW_INTERVAL_SECONDS)


async def _services_maintenance_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(process_services_maintenance)
        except Exception:
            logger.exception("Services maintenance loop failed")
        await asyncio.sleep(SERVICES_MAINTENANCE_INTERVAL_SECONDS)


async def _shopper_alerts_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(run_shopper_alerts)
        except Exception:
            logger.exception("Shopper alerts loop failed")
        await asyncio.sleep(SHOPPER_ALERTS_INTERVAL_SECONDS)


async def _support_mailbox_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(read_support_mailbox)
        except Exception:
            logger.exception("Support mailbox loop failed")
        await asyncio.sleep(SUPPORT_MAILBOX_INTERVAL_SECONDS)


def _bootstrap_admin_rbac() -> None:
    """Sync the permission catalogue and seed default roles.

    Failure is logged and swallowed on purpose: a seeding problem must not stop
    the API from serving. The existing super admin flag works without any of
    these rows, so the platform stays administrable either way.
    """
    from app.core.database import SessionLocal
    from app.services.admin_rbac_bootstrap import bootstrap_admin_rbac

    db = SessionLocal()
    try:
        bootstrap_admin_rbac(db)
    except Exception:
        logger.exception("Admin RBAC bootstrap failed; continuing without it")
    finally:
        db.close()


_background: set[asyncio.Task] = set()


def _keep_running(job) -> None:
    """Python may drop a task nobody holds on to, and its job would stop without a word."""
    task = asyncio.create_task(job)
    _background.add(task)
    task.add_done_callback(_background.discard)


@app.on_event("startup")
async def on_startup() -> None:
    # Initialize payment providers
    from app.services.payment_initialization import initialize_payment_providers
    initialize_payment_providers()

    realtime_manager.bind_loop(asyncio.get_running_loop())
    _keep_running(asyncio.to_thread(get_redis))

    # Administrator roles and the permission catalogue. Idempotent and guarded
    # by an advisory lock, so every worker can call it and only one does the
    # work. Deliberately above the scheduler early-return below: access control
    # has to be in place whether or not this process runs the periodic jobs.
    #
    # Awaited, not fired off as a task. A bare asyncio.create_task() is not
    # retained anywhere and can be collected before it runs — which is exactly
    # what happened the first time this was written. The work is two queries
    # once seeded, and serving requests before the permission rows exist is the
    # worse trade.
    await asyncio.to_thread(_bootstrap_admin_rbac)

    # The periodic jobs run EITHER here as asyncio loops, or in a Celery worker driven by
    # beat — never both, or every job fires twice. SCHEDULER_ENABLED defaults to True, so a
    # deployment that knows nothing about Celery behaves exactly as it always has; the Docker
    # Compose stack sets it False on the API and runs the worker/beat services instead.
    if not settings.scheduler_enabled:
        logger.info(
            "In-process scheduler disabled; expecting Celery beat to run the periodic jobs."
        )
        return

    _keep_running(_vendor_order_reminder_loop())
    _keep_running(_delivery_sla_monitor_loop())
    _keep_running(_delivery_offer_expiry_loop())
    _keep_running(_delivery_watch_loop())
    _keep_running(_day_run_loop())
    _keep_running(_promo_reminder_loop())
    _keep_running(_negotiation_reminder_loop())
    _keep_running(_order_lifecycle_loop())
    _keep_running(_payment_reconciliation_loop())
    _keep_running(_delivery_auto_release_loop())
    _keep_running(_return_auto_approval_loop())
    _keep_running(_refund_escalation_loop())
    _keep_running(_financial_integrity_loop())
    _keep_running(_booking_escrow_loop())
    _keep_running(_services_maintenance_loop())
    _keep_running(_shopper_alerts_loop())
    _keep_running(_support_mailbox_loop())


@app.on_event("shutdown")
async def on_shutdown() -> None:
    close_redis()

# add_middleware prepends, so the last registered layer is the outermost one.
# UnhandledExceptionMiddleware is registered before CORS and therefore sits *inside*
# CORSMiddleware, which is what lets a 500 carry CORS headers back to a browser.
# Innermost, so that running out of room reaches the route as an ordinary 413.
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(UnhandledExceptionMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(EventLoggingMiddleware)
app.add_middleware(SecurityHeadersMiddleware)

uploads_directory = Path(settings.media_root)
uploads_directory.mkdir(parents=True, exist_ok=True)

# Support, privacy and terms are served at the site root rather than under
# /api: they are pages a person opens in a browser, and the App Store requires
# a working Support URL and Privacy Policy URL.
app.include_router(public_pages.router)
app.include_router(health.router, prefix="/api")
app.include_router(auth.router, prefix="/api/auth")
app.include_router(account.router, prefix="/api")
app.include_router(cart.router, prefix="/api")
app.include_router(catalog.router, prefix="/api")
app.include_router(recommendations.router, prefix="/api")
app.include_router(assistant.router, prefix="/api")
app.include_router(delivery.router, prefix="/api")
app.include_router(behavior.router, prefix="/api")
app.include_router(chat.router, prefix="/api")
app.include_router(notifications.router, prefix="/api")
app.include_router(orders.router, prefix="/api")
app.include_router(payments.router, prefix="/api")
app.include_router(payment_methods.router, prefix="/api")
app.include_router(loyalty.router, prefix="/api")
app.include_router(guides.router, prefix="/api")
app.include_router(guides.admin_router, prefix="/api")
app.include_router(resources.router, prefix="/api")
app.include_router(resources.admin_router, prefix="/api")
app.include_router(home_feed.router, prefix="/api")
app.include_router(services.router, prefix="/api")
app.include_router(services.bookings_router, prefix="/api")
app.include_router(services.vendor_router, prefix="/api")
app.include_router(services.quotations_router, prefix="/api")
app.include_router(provider_projects.router, prefix="/api")
app.include_router(admin_services.router, prefix="/api")
app.include_router(admin_homepage.router, prefix="/api")
app.include_router(admin_rbac.router, prefix="/api")
app.include_router(admin_delivery.router, prefix="/api")
app.include_router(support_email.router, prefix="/api")
# Unauthenticated, token-gated: the account does not exist yet.
app.include_router(admin_invitations_public.router, prefix="/api")
app.include_router(customer_wallet.router, prefix="/api")
app.include_router(realtime.router, prefix="/api")
app.include_router(reviews.router, prefix="/api")
app.include_router(safety.router, prefix="/api")
app.include_router(safety.admin_router, prefix="/api")
app.include_router(vouchers.router, prefix="/api")
app.include_router(vendor.router, prefix="/api")
app.include_router(courier.router, prefix="/api")
app.include_router(courier_day.router, prefix="/api")
app.include_router(vendor_analytics.router, prefix="/api")
app.include_router(vendor_campaigns.router, prefix="/api")
app.include_router(email_marketing.router, prefix="/api")
app.include_router(customer_segmentation.router, prefix="/api")
app.include_router(advanced_analytics.router, prefix="/api")
app.include_router(admin.router, prefix="/api")
app.include_router(promo_analytics.router, prefix="/api")
app.include_router(negotiations.router, prefix="/api")
app.include_router(saved_stores.router, prefix="/api")
app.include_router(wishlist.router, prefix="/api")
app.include_router(shopper_alerts.search_router, prefix="/api")
app.include_router(shopper_alerts.me_router, prefix="/api")

app.mount("/uploads", StaticFiles(directory=uploads_directory), name="uploads")
