"""My day, and help on the road. Mounted beside routes/courier.py."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.controllers import courier_controller as rider
from app.controllers.courier_controller import _require_courier
from app.core.auth import get_current_user
from app.core.database import get_db
from app.models import Courier, User
from app.schemas.courier import CourierHomeRead, DeliveryRead, RunOfferRead
from app.services import day_run_service as day_runs
from app.services import rider_help_service as help_service

router = APIRouter(prefix="/courier", tags=["courier"])
DB = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def working_rider(user: CurrentUser, db: DB) -> Courier:
    return _require_courier(db, user)


Rider = Annotated[Courier, Depends(working_rider)]


class DayBookingCreate(BaseModel):
    zone_id: UUID
    date: date


class DayAreaRead(BaseModel):
    zone_id: UUID
    name: str
    city: str | None
    at_least: float
    min_orders: int
    orders_so_far: int


class DayRead(BaseModel):
    date: date
    areas: list[DayAreaRead]


class DayBookingRead(BaseModel):
    id: UUID
    date: date
    area: str
    #: booked | running (a run is ready or under way) | no_run
    status: str
    at_least: float
    trip_id: UUID | None
    #: The run was ridden to its last stop.
    finished: bool = False


class DaysRead(BaseModel):
    closes_at_hour: int
    days: list[DayRead]
    bookings: list[DayBookingRead]


@router.get("/days", response_model=DaysRead)
def get_days(courier: Rider, db: DB):
    """Which days and areas can be booked, and what I booked."""
    return day_runs.days_open(db, courier)


@router.post("/days/bookings", response_model=DayBookingRead, status_code=201)
def post_day_booking(payload: DayBookingCreate, courier: Rider, db: DB):
    """One area a day; booking another area for the same day moves it."""
    return day_runs.book_day(db, courier, payload.zone_id, payload.date)


@router.delete("/days/bookings/{booking_id}", status_code=204)
def delete_day_booking(booking_id: UUID, courier: Rider, db: DB):
    day_runs.cancel_booking(db, courier, booking_id)


@router.get("/days/run", response_model=RunOfferRead | None)
def get_waiting_run(courier: Rider, db: DB):
    """The run waiting for my answer: every stop, the distance and the pay."""
    return rider.run_offer(db, courier)


@router.post("/days/runs/{trip_id}/accept", response_model=DeliveryRead)
def post_accept_run(trip_id: UUID, courier: Rider, user: CurrentUser, db: DB):
    day_runs.accept_run(db, user, courier, trip_id)
    return rider.fetch_active_delivery(db, user)


@router.post("/days/runs/{trip_id}/decline", status_code=204)
def post_decline_run(trip_id: UUID, courier: Rider, db: DB):
    day_runs.decline_run(db, courier, trip_id)


# --- On the road ------------------------------------------------------------


class AlertCreate(BaseModel):
    kind: Literal["danger", "breakdown"]
    note: str | None = Field(default=None, max_length=300)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)


class AlertCode(BaseModel):
    code: str = Field(pattern=r"^\s*\d{4}\s*$")


class ShopRating(BaseModel):
    rating: int = Field(ge=1, le=5)
    tags: list[Annotated[str, Field(max_length=40)]] = Field(default=[], max_length=5)


class PlaceNote(BaseModel):
    note: str = Field(max_length=200)


class HeadingHome(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    minutes: int = Field(default=120, ge=30, le=240)

    @model_validator(mode="after")
    def in_ghana(self):
        from app.core.ghana_regions import require_pin_in_ghana

        require_pin_in_ghana(self.latitude, self.longitude)
        return self


class RiderPreferences(BaseModel):
    auto_cashout: bool


@router.post("/alerts", response_model=CourierHomeRead)
def post_alert(payload: AlertCreate, courier: Rider, user: CurrentUser, db: DB):
    """Danger: ODOS is told at once. Breakdown: another rider takes over."""
    help_service.raise_alert(
        db, user, courier, payload.kind, note=payload.note, latitude=payload.latitude, longitude=payload.longitude
    )
    return rider.fetch_home(db, user)


@router.post("/alerts/{alert_id}/take-over", response_model=DeliveryRead)
def post_take_over(alert_id: UUID, payload: AlertCode, courier: Rider, user: CurrentUser, db: DB):
    """I'm with the rider who broke down: this is the code they read to me."""
    help_service.take_over(db, user, courier, alert_id, payload.code)
    return rider.fetch_active_delivery(db, user)


@router.post("/alerts/{alert_id}/ride-on", response_model=CourierHomeRead)
def post_ride_on(alert_id: UUID, courier: Rider, user: CurrentUser, db: DB):
    """My bike works again. Nobody needs to come."""
    help_service.ride_on(db, courier, alert_id)
    return rider.fetch_home(db, user)


@router.post("/deliveries/{delivery_id}/leave-behind", response_model=DeliveryRead | None)
def post_leave_behind(delivery_id: UUID, user: CurrentUser, db: DB):
    """This shop still isn't ready: go on without it. Returns the next stop."""
    return rider.leave_behind(db, user, delivery_id)


@router.post("/deliveries/{delivery_id}/rate-shop", status_code=204)
def post_rate_shop(delivery_id: UUID, payload: ShopRating, user: CurrentUser, db: DB):
    rider.rate_shop(db, user, delivery_id, payload.rating, payload.tags)


@router.put("/deliveries/{delivery_id}/place-note", status_code=204)
def put_place_note(delivery_id: UUID, payload: PlaceNote, user: CurrentUser, db: DB):
    """How to find this door, for whoever comes here next."""
    rider.leave_place_note(db, user, delivery_id, payload.note)


@router.put("/heading-home", response_model=CourierHomeRead)
def put_heading_home(payload: HeadingHome, courier: Rider, user: CurrentUser, db: DB):
    """Ask for deliveries that end nearer to here."""
    rider.head_home(db, courier, payload.latitude, payload.longitude, payload.minutes)
    return rider.fetch_home(db, user)


@router.delete("/heading-home", response_model=CourierHomeRead)
def delete_heading_home(courier: Rider, user: CurrentUser, db: DB):
    rider.head_home(db, courier, None, None, 0)
    return rider.fetch_home(db, user)


@router.patch("/preferences", response_model=CourierHomeRead)
def patch_preferences(payload: RiderPreferences, courier: Rider, user: CurrentUser, db: DB):
    courier.auto_cashout = payload.auto_cashout
    db.commit()
    return rider.fetch_home(db, user)

