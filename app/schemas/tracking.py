"""Live delivery tracking: what the shopper, the shop and the rider's map read.

Coordinates inside a route are [longitude, latitude], as GeoJSON has them;
everywhere else they are named fields. No handover code, phone number or
street address belongs in any of these.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class TrackRouteRead(BaseModel):
    coordinates: list[list[float]]
    distance_m: int
    duration_s: int
    #: "straight" is a direction and an estimate, not a road.
    source: Literal["road", "straight"]


class RouteStepRead(BaseModel):
    instruction: str
    type: str
    modifier: str | None
    name: str | None
    #: From this manoeuvre to the next one.
    distance_m: int
    duration_s: int
    #: Where the manoeuvre happens, [longitude, latitude].
    location: list[float]


class RouteRead(TrackRouteRead):
    steps: list[RouteStepRead] = []


class TrackRiderRead(BaseModel):
    first_name: str | None
    vehicle_type: str
    rating: float | None
    latitude: float | None
    longitude: float | None
    heading: float | None
    updated_at: datetime | None


class TrackPickupRead(BaseModel):
    name: str | None
    latitude: float | None
    longitude: float | None


class TrackDropoffRead(BaseModel):
    latitude: float | None
    longitude: float | None


class TrackEventRead(BaseModel):
    status: str
    label: str
    at: datetime


class TrackRead(BaseModel):
    package_id: uuid.UUID | None
    delivery_id: uuid.UUID
    status: str
    step_label: str
    is_live: bool
    is_stale: bool
    #: On a rider's day run: doors before this one. Null when it doesn't apply.
    stops_before: int | None = None
    rider: TrackRiderRead | None
    pickup: TrackPickupRead
    dropoff: TrackDropoffRead
    route: TrackRouteRead | None
    #: Arrival at the end of `route`: the shop before pickup and on a return,
    #: the customer after pickup.
    eta_minutes: int | None
    eta_at: datetime | None
    timeline: list[TrackEventRead]


class OrderTrackingRead(BaseModel):
    order_id: uuid.UUID
    server_time: datetime
    #: Packages an ODOS delivery exists for; empty when there is none.
    packages: list[TrackRead]


class BusyAreaRead(BaseModel):
    latitude: float
    longitude: float
    level: Literal[1, 2, 3]
    label: str
