import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.controllers.payment_controller import (
    create_checkout_session,
    create_kutanapay_checkout_session,
    handle_kutanapay_webhook,
    handle_paystack_webhook,
    paystack_checkout_redirect,
    simulated_payment_outcome,
    verify_checkout_session,
)
from app.core.auth import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import limit_payment_checkout
from app.models import User
from app.schemas.payment import (
    CheckoutSessionCreate,
    CheckoutSessionRead,
    PaymentVerificationRead,
)

router = APIRouter(prefix="/payments", tags=["payments"])
logger = logging.getLogger(__name__)


@router.post("/checkout", response_model=CheckoutSessionRead)
def initialize_checkout_payment(
    request: Request,
    payload: CheckoutSessionCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    limit_payment_checkout(current_user)
    return create_checkout_session(db, request, current_user, payload)


@router.post("/checkout/{reference}/verify", response_model=PaymentVerificationRead)
def verify_checkout_payment(
    reference: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return verify_checkout_session(db, current_user, reference)


@router.post("/paystack/webhook")
async def receive_paystack_webhook(
    request: Request,
    db: Session = Depends(get_db),
    x_paystack_signature: str | None = Header(default=None),
):
    raw_body = await request.body()
    # Settling a payment is blocking database work; off the event loop so a
    # webhook burst doesn't stall every other request (INT-009).
    return await run_in_threadpool(
        handle_paystack_webhook,
        db,
        raw_body=raw_body,
        signature=x_paystack_signature,
    )


@router.get("/paystack/redirect", name="paystack_checkout_redirect")
def receive_paystack_redirect(
    request: Request,
    return_url: str,
):
    return paystack_checkout_redirect(request, return_url=return_url)


@router.post("/kutanapay/checkout", response_model=CheckoutSessionRead)
def initialize_kutanapay_checkout(
    request: Request,
    payload: CheckoutSessionCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    limit_payment_checkout(current_user)
    return create_kutanapay_checkout_session(db, request, current_user, payload)


@router.post("/kutanapay/webhook", name="kutanapay_webhook")
async def receive_kutanapay_webhook(
    request: Request,
    x_webhook_signature: Annotated[str | None, Header()] = None,
    x_webhook_event: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
):
    """KutanaPay's signed callback.

    The raw bytes are read before any parsing, because the signature is an HMAC
    over exactly what was sent -- re-serialising parsed JSON changes key order
    and whitespace and the comparison then always fails.
    """
    raw_body = await request.body()
    return await run_in_threadpool(
        handle_kutanapay_webhook,
        db,
        raw_body=raw_body,
        signature=x_webhook_signature,
        event_type=x_webhook_event,
    )


# --- Staging only -----------------------------------------------------------
#
# Both routes 404 unless settings.payments_are_simulated, which is false wherever a
# real payment could be taken. On production they do not appear to exist.


def _require_simulation() -> None:
    if not settings.payments_are_simulated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")


@router.get("/simulated/{reference}", response_class=HTMLResponse, include_in_schema=False)
def simulated_checkout_page(reference: str):
    """Stands in for the gateway's hosted checkout.

    Deliberately plain and deliberately labelled: anyone who reaches this page should
    be in no doubt that no money is moving.
    """
    _require_simulation()
    import html as _html

    from app.core.config import settings as _settings

    # The environment's own name, not a hard-coded "Staging": on the local
    # stack it read Staging (UX-022, A5-R7).
    environment = (_settings.sentry_environment or "").strip().lower()
    label = "Local" if environment in {"local", "development", "dev"} else "Staging"
    # The path parameter goes into the page, so it is escaped.
    reference = _html.escape(reference, quote=True)
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Simulated payment</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin:0; min-height:100vh; display:grid; place-items:center;
         font-family: system-ui, sans-serif; background:#f5f6f7; color:#15191d; }}
  @media (prefers-color-scheme: dark) {{ body {{ background:#0f1418; color:#e9eef2; }} }}
  .card {{ width:min(26rem,92vw); padding:1.75rem; border-radius:10px; background:#fff;
           box-shadow:0 1px 3px rgba(0,0,0,.14); }}
  @media (prefers-color-scheme: dark) {{ .card {{ background:#171e24; }} }}
  .tag {{ display:inline-block; font-size:.72rem; letter-spacing:.09em; text-transform:uppercase;
          background:#8a6a12; color:#fff; padding:.2rem .5rem; border-radius:3px; }}
  h1 {{ font-size:1.2rem; margin:.9rem 0 .35rem; }}
  p {{ margin:0 0 1.25rem; opacity:.75; font-size:.92rem; line-height:1.5; }}
  code {{ font-family: ui-monospace, Menlo, monospace; font-size:.8rem; opacity:.7; }}
  form {{ display:flex; flex-direction:column; gap:.6rem; }}
  button {{ font:inherit; font-weight:600; padding:.7rem; border-radius:7px; cursor:pointer; border:1px solid transparent; }}
  .ok {{ background:#0b6e4b; color:#fff; }}
  .no {{ background:transparent; border-color:currentColor; color:inherit; }}
</style></head>
<body><div class="card">
  <span class="tag">{label}</span>
  <h1>Simulated payment</h1>
  <p>No money moves here. Choose an outcome and this order follows exactly the same
     path it would after a real one.</p>
  <form method="post" action="/api/payments/simulated/{reference}">
    <button class="ok" name="outcome" value="success" type="submit">Payment successful</button>
    <button class="no" name="outcome" value="failed" type="submit">Payment failed</button>
  </form>
  <p style="margin:1.1rem 0 0"><code>{reference}</code></p>
</div></body></html>""")


@router.post("/simulated/{reference}", include_in_schema=False)
def settle_simulated_checkout(
    reference: str,
    outcome: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    """Settle it, then send the customer where the real gateway would have.

    A failure here is never allowed to end as a bare 500. The payment may
    already have settled by the time anything goes wrong -- that is exactly
    what happened when this raised a ValidationError after committing -- so
    the shopper is still sent back to where they can see the truth, and the
    error is logged with the reference rather than vanishing into a generic
    response.
    """
    _require_simulation()
    try:
        _, landing = simulated_payment_outcome(db, reference=reference, outcome=outcome)
    except HTTPException:
        # Already a deliberate answer (unknown reference, wrong provider).
        raise
    except Exception:
        logger.exception(
            "Simulated payment settlement failed for reference=%s outcome=%s",
            reference,
            outcome,
        )
        # Send them somewhere that reads the real state rather than leaving
        # them on a form with a stack trace behind it.
        return RedirectResponse(
            "/payment/return?settled=unknown", status_code=status.HTTP_303_SEE_OTHER
        )
    # 303 so the browser follows with GET rather than re-posting the form.
    return RedirectResponse(landing or "/", status_code=status.HTTP_303_SEE_OTHER)
