"""Celery tasks — thin wrappers around the existing periodic job functions.

Deliberately thin. Each task does nothing but call the service function that already exists and
is already exercised in production by the in-process loops. Putting logic here would mean the
Celery path and the asyncio path could drift, and only one of them is running at a time — so a
divergence would surface only after switching modes, which is the worst time to find it.

The service functions are imported **inside** each task rather than at module scope. Importing
them at the top pulls in the controllers, which pull in most of the application; doing that at
import time makes worker startup slow and makes an unrelated import error look like a Celery
configuration problem.

Errors are logged and swallowed rather than raised. These are periodic maintenance jobs: a
failed run should be visible and then retried on the next tick, not retried immediately in a
tight loop against whatever is broken. This matches what the asyncio loops already do.
"""

from __future__ import annotations

import logging

from app.core.celery_app import celery_app

logger = logging.getLogger(__name__)


def _run(job_name: str, run) -> str:
    """Execute one job, logging rather than propagating a failure.

    Returns a short status string, which shows up in the Celery result and in `celery events` —
    enough to tell "ran cleanly" from "ran and blew up" without opening the logs.
    """
    try:
        run()
    except Exception:
        logger.exception("Scheduled job failed", extra={"job": job_name})
        return f"{job_name}: failed"
    return f"{job_name}: ok"


@celery_app.task(name="app.tasks.vendor_order_reminders")
def vendor_order_reminders() -> str:
    """Nudge vendors about orders they have not yet acted on."""
    from app.services.vendor_order_reminder_service import process_vendor_order_reminders

    return _run("vendor_order_reminders", process_vendor_order_reminders)


@celery_app.task(name="app.tasks.delivery_sla_monitor")
def delivery_sla_monitor() -> str:
    """Flag late deliveries and credit customer goodwill on an SLA breach."""
    from app.services.delivery_ops_monitor_service import process_delivery_sla_alerts

    return _run("delivery_sla_monitor", process_delivery_sla_alerts)


@celery_app.task(name="app.tasks.delivery_offer_expiry")
def delivery_offer_expiry() -> str:
    """Retire courier offers nobody claimed in time, escalating vendor-only ones to the pool."""
    from app.services.delivery_dispatch_service import process_stale_offer_expiry

    return _run("delivery_offer_expiry", process_stale_offer_expiry)


@celery_app.task(name="app.tasks.delivery_watch")
def delivery_watch() -> str:
    """Chase deliveries that stopped moving, and forget where offline riders were."""
    from app.services.delivery_watch_service import process_delivery_watch

    return _run("delivery_watch", process_delivery_watch)


@celery_app.task(name="app.tasks.day_runs")
def day_runs() -> str:
    """Draw up riders' day runs, pass on unanswered ones, and keep orders from several shops moving."""
    from app.services.day_run_service import process_day_runs

    return _run("day_runs", process_day_runs)


@celery_app.task(name="app.tasks.promo_expiry_reminders")
def promo_expiry_reminders() -> str:
    """Remind shoppers and vendors before a saved voucher expires."""
    from app.services.promo_reminder_service import process_promo_expiry_reminders

    return _run("promo_expiry_reminders", process_promo_expiry_reminders)


@celery_app.task(name="app.tasks.negotiation_agreement_reminders")
def negotiation_agreement_reminders() -> str:
    """Warn before an agreed price lapses, and close out the ones that have."""
    from app.services.negotiation_reminder_service import (
        process_negotiation_agreement_reminders,
    )

    return _run("negotiation_agreement_reminders", process_negotiation_agreement_reminders)


@celery_app.task(name="app.tasks.order_lifecycle_maintenance")
def order_lifecycle_maintenance() -> str:
    """Expire unpaid orders, release their stock, finish held cancellations."""
    from app.services.order_expiry_service import process_order_lifecycle_maintenance

    return _run("order_lifecycle_maintenance", process_order_lifecycle_maintenance)


@celery_app.task(name="app.tasks.payment_reconciliation")
def payment_reconciliation() -> str:
    """Re-verify payments stuck `pending` directly against Paystack.

    The most consequential of the five: it is what rescues an order whose webhook never
    arrived. It re-reads state and acts only on transactions still pending, so a redelivered
    message re-does nothing.
    """
    from app.services.payment_reconciliation_service import (
        process_stuck_payment_reconciliation,
    )

    return _run("payment_reconciliation", process_stuck_payment_reconciliation)


@celery_app.task(name="app.tasks.refund_escalation")
def refund_escalation() -> str:
    """Settle refunds the vendor left past their window."""
    from app.services.refund_escalation_service import process_refund_escalations

    return _run("refund_escalation", process_refund_escalations)


@celery_app.task(name="app.tasks.return_auto_approval")
def return_auto_approval() -> str:
    """Approve returns the vendor let their window lapse on."""
    from app.services.return_auto_approval_service import process_return_auto_approvals

    return _run("return_auto_approval", process_return_auto_approvals)


@celery_app.task(name="app.tasks.delivery_auto_release")
def delivery_auto_release() -> str:
    """Remind at 36h, then auto-confirm delivery and settle the vendor at 48h."""
    from app.services.delivery_auto_release_service import process_delivery_auto_release

    return _run("delivery_auto_release", process_delivery_auto_release)


@celery_app.task(name="app.tasks.booking_escrow_release")
def booking_escrow_release() -> str:
    """Release service payments Odos is holding once the grace window passes.

    The counterpart of delivery auto-release: a customer who never confirms
    must not strand a provider's money indefinitely.
    """
    from app.services.service_escrow import process_booking_escrow_release

    return _run("booking_escrow_release", process_booking_escrow_release)


@celery_app.task(name="app.tasks.services_maintenance")
def services_maintenance() -> str:
    """Expire unpaid bookings holding slots, and quotes nobody answered."""
    from app.services.service_maintenance import process_services_maintenance

    return _run("services_maintenance", process_services_maintenance)


@celery_app.task(name="app.tasks.financial_integrity_check")
def financial_integrity_check() -> str:
    """Assert that wallet balances still equal the sum of their transactions.

    Read-only. Everything else in the financial system is correct by
    construction; this is the only thing that would notice if it stopped being.
    A discrepancy is logged for a human rather than auto-corrected.
    """
    from app.services.financial_integrity_service import run_financial_integrity_check

    return _run("financial_integrity_check", run_financial_integrity_check)


@celery_app.task(name="app.tasks.shopper_alerts")
def shopper_alerts() -> str:
    """Price-drop notices and the daily saved-search digest. Idempotent: each
    alert records what it last announced, and each saved search when."""
    from app.services.shopper_alerts_service import run_shopper_alerts

    return _run("shopper_alerts", run_shopper_alerts)


@celery_app.task(name="app.tasks.support_mailbox")
def support_mailbox() -> str:
    """Bring new email to support into the admin."""
    from app.services.support_mail.mailbox import read_support_mailbox

    return _run("support_mailbox", read_support_mailbox)
