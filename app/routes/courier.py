from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.controllers.courier_controller import (
    advance_delivery,
    claim_delivery_offer,
    create_courier_profile,
    decline_offer,
    fetch_active_delivery,
    fetch_courier_profile,
    fetch_delivery,
    fetch_delivery_route,
    fetch_home,
    list_busy_areas,
    list_delivery_history,
    list_delivery_pool,
    record_dropoff_photo,
    update_courier_location,
    update_courier_status,
    upload_application_document,
    verify_dropoff,
    verify_pickup,
)
from app.core import idempotency
from app.core.auth import get_current_user
from app.core.database import get_db
from app.models import CourierWithdrawalRequest, User
from app.schemas.courier import (
    CourierApplicationCreate,
    CourierApplicationRead,
    CourierDocumentRead,
    CourierEarningsRead,
    CourierHomeRead,
    CourierLocationUpdate,
    CourierProfileCreate,
    CourierProfileRead,
    CourierStatusUpdate,
    CourierWalletTransactionPage,
    CourierWithdrawalCreate,
    CourierWithdrawalPage,
    CourierWithdrawalRead,
    DeliveryIntentRequest,
    DeliveryOfferRead,
    DeliveryRead,
    DeliveryTimelineRead,
    DocumentKind,
    HandoverCodeRequest,
    InviteAnswer,
    OfferDeclineRead,
    OfferDeclineRequest,
)
from app.schemas.tracking import BusyAreaRead, RouteRead
from app.services.courier_application_service import (
    answer_invite,
    fetch_my_application,
    submit_application,
)
from app.services.courier_wallet_service import (
    create_withdrawal,
    earnings,
    list_withdrawals,
    serialize_withdrawal,
    wallet_transactions,
)
from app.services.delivery_handover_service import HandoverCodeRejected

router = APIRouter(prefix="/courier", tags=["courier"])


@router.post("/application", response_model=CourierApplicationRead)
def post_courier_application(
    payload: CourierApplicationCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Apply to ride with ODOS. Any signed-in account may apply; re-submitting
    after a rejection updates the same application and sends it back to review.
    If a shop invited this phone, `invited_by` names it and the applicant answers
    with POST /courier/application/invite."""
    return submit_application(db, current_user, payload)


@router.get("/application", response_model=CourierApplicationRead)
def get_courier_application(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_my_application(db, current_user)


@router.post("/application/invite", response_model=CourierApplicationRead)
def post_answer_invite(
    payload: InviteAnswer,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Say yes or no to riding for the shop that invited this phone number."""
    return answer_invite(db, current_user, accept=payload.accept)


@router.get("/me", response_model=CourierProfileRead)
def get_my_courier_profile(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_courier_profile(db, current_user)


@router.post("/profile", response_model=CourierProfileRead)
def post_courier_profile(
    payload: CourierProfileCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return create_courier_profile(db, current_user, payload)


@router.patch("/status", response_model=CourierProfileRead)
def patch_courier_status(
    payload: CourierStatusUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_courier_status(db, current_user, payload)


@router.patch("/location", status_code=204)
def patch_courier_location(
    payload: CourierLocationUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    update_courier_location(db, current_user, payload)


@router.get("/pool", response_model=list[DeliveryOfferRead])
def get_delivery_pool(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_delivery_pool(db, current_user)


@router.post("/pool/{offer_id}/claim", response_model=DeliveryRead)
def post_claim_delivery_offer(
    offer_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return claim_delivery_offer(db, current_user, offer_id)


@router.get("/deliveries/active", response_model=DeliveryRead | None)
def get_active_delivery(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_active_delivery(db, current_user)


@router.get("/deliveries/history", response_model=list[DeliveryRead])
def get_delivery_history(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    limit: int = 50,
    after: UUID | None = None,
    outcome: Literal["delivered", "not_delivered"] | None = None,
    since: datetime | None = None,
    search: Annotated[str | None, Query(max_length=80)] = None,
):
    return list_delivery_history(
        db, current_user, limit=limit, after=after, outcome=outcome, since=since, search=search
    )


@router.get("/deliveries/{delivery_id}", response_model=DeliveryTimelineRead)
def get_delivery(
    delivery_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_delivery(db, current_user, delivery_id)


@router.get("/deliveries/{delivery_id}/route", response_model=RouteRead)
def get_delivery_route(
    delivery_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    latitude: Annotated[float, Query(ge=-90, le=90)],
    longitude: Annotated[float, Query(ge=-180, le=180)],
    db: Session = Depends(get_db),
):
    """The way from here to this delivery's next stop, with turn-by-turn steps."""
    return fetch_delivery_route(db, current_user, delivery_id, latitude, longitude)


@router.get("/busy-areas", response_model=list[BusyAreaRead])
def get_busy_areas(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_busy_areas(db, current_user)


# One endpoint per intent rather than a single {intent} path parameter: the
# OpenAPI schema then lists exactly what a rider can do, and an intent the app
# is not allowed to trigger cannot be reached by editing a URL segment.
def _intent_route(path: str, intent: str, summary: str):
    @router.post(f"/deliveries/{{delivery_id}}/{path}", response_model=DeliveryRead, summary=summary)
    def handler(  # noqa: D401
        delivery_id: UUID,
        current_user: Annotated[User, Depends(get_current_user)],
        payload: DeliveryIntentRequest | None = None,
        db: Session = Depends(get_db),
        _intent: str = intent,
    ):
        return advance_delivery(db, current_user, delivery_id, _intent, payload)

    handler.__name__ = f"post_delivery_{intent}"
    return handler


_intent_route("start-pickup", "start_pickup", "Heading to the vendor")
_intent_route("arrive-at-pickup", "arrive_at_pickup", "Arrived at the vendor")
_intent_route(
    "begin-pickup-verification",
    "begin_pickup_verification",
    "Ready to verify the handover with the vendor",
)
_intent_route("start-dropoff", "start_dropoff", "Heading to the customer")
_intent_route("arrive-at-customer", "arrive_at_customer", "Arrived at the customer")
_intent_route(
    "begin-delivery-verification",
    "begin_delivery_verification",
    "Ready to take the customer's delivery code",
)
_intent_route(
    "report-customer-unavailable",
    "report_customer_unavailable",
    "Customer could not be reached",
)
_intent_route("fail-delivery", "fail_delivery", "Delivery could not be completed")
_intent_route("start-return", "start_return", "Taking the order back to the vendor")
_intent_route("release", "release", "Hand the delivery back to the pool")


# --------------------------------------------------------------------------
# Stage 2
# --------------------------------------------------------------------------


def _working_rider(db: Session, user: User):
    from app.controllers.courier_controller import _require_courier

    return _require_courier(db, user)


@router.post("/application/documents", response_model=CourierDocumentRead)
async def post_application_document(
    current_user: Annotated[User, Depends(get_current_user)],
    kind: Annotated[DocumentKind, Form()],
    file: Annotated[UploadFile, File()],
    db: Session = Depends(get_db),
):
    """Upload one identity/licence/vehicle document privately. Returns the key
    to send as `<kind>_document_key` in POST /courier/application."""
    return await upload_application_document(db, current_user, kind, file)


@router.post("/offers/{offer_id}/decline", response_model=OfferDeclineRead)
def post_decline_offer(
    offer_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    payload: OfferDeclineRequest | None = None,
    db: Session = Depends(get_db),
):
    """Hide this offer from me. Other riders still see it."""
    return decline_offer(db, current_user, offer_id, payload.reason if payload else None)


@router.get("/home", response_model=CourierHomeRead)
def get_courier_home(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_home(db, current_user)


@router.get("/earnings", response_model=CourierEarningsRead)
def get_courier_earnings(
    current_user: Annotated[User, Depends(get_current_user)],
    period: Literal["day", "week", "month"] = "day",
    db: Session = Depends(get_db),
):
    return earnings(db, _working_rider(db, current_user), period)


@router.get("/wallet/transactions", response_model=CourierWalletTransactionPage)
def get_wallet_transactions(
    current_user: Annotated[User, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(get_db),
):
    return wallet_transactions(db, _working_rider(db, current_user), limit=limit, offset=offset)


@router.get("/wallet/withdrawals", response_model=CourierWithdrawalPage)
def get_wallet_withdrawals(
    current_user: Annotated[User, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(get_db),
):
    return list_withdrawals(db, _working_rider(db, current_user), limit=limit, offset=offset)


@router.post("/wallet/withdrawals", response_model=CourierWithdrawalRead, status_code=201)
def post_wallet_withdrawal(
    payload: CourierWithdrawalCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    """Ask ODOS to pay part of the wallet to MoMo. The amount is held at once;
    an admin pays it by hand and marks it paid."""
    made = idempotency.create_once(
        db, CourierWithdrawalRequest, "courier-withdrawal", current_user.id, idempotency_key,
        lambda: create_withdrawal(db, current_user, _working_rider(db, current_user), payload),
    )
    return serialize_withdrawal(db.get(CourierWithdrawalRequest, made.id))


def _code_refused(exc: HandoverCodeRejected) -> JSONResponse:
    return JSONResponse(status_code=422, content=exc.body())


@router.post(
    "/deliveries/{delivery_id}/verify-pickup",
    response_model=DeliveryRead,
    responses={422: {"description": "Wrong or locked code: {detail, attempts_left, locked}"}},
)
def post_verify_pickup(
    delivery_id: UUID,
    payload: HandoverCodeRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Type the shop's pickup code. A match collects the parcel (picked_up)."""
    try:
        return verify_pickup(db, current_user, delivery_id, payload.code)
    except HandoverCodeRejected as exc:
        return _code_refused(exc)


@router.post(
    "/deliveries/{delivery_id}/verify-dropoff",
    response_model=DeliveryRead,
    responses={422: {"description": "Wrong or locked code: {detail, attempts_left, locked}"}},
)
def post_verify_dropoff(
    delivery_id: UUID,
    payload: HandoverCodeRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Type the customer's delivery code. A match completes the delivery."""
    try:
        return verify_dropoff(db, current_user, delivery_id, payload.code)
    except HandoverCodeRejected as exc:
        return _code_refused(exc)


@router.post("/deliveries/{delivery_id}/dropoff-photo", response_model=DeliveryRead)
async def post_dropoff_photo(
    delivery_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    photo: Annotated[UploadFile, File()],
    note: Annotated[str | None, Form(max_length=500)] = None,
    db: Session = Depends(get_db),
):
    """The customer can't be reached: leave the parcel with photo proof. Moves
    the delivery to customer_unavailable (not delivered)."""
    return await record_dropoff_photo(db, current_user, delivery_id, photo, note)
