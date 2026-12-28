"""Road routes for live deliveries, from an OSRM-compatible routing server.

The only module that talks to the routing server. It sends coordinates and
nothing else, and it always answers: when the server is off, slow, down or
rate limited the caller gets a straight line marked `source: "straight"`.

Calls are kept few on purpose. The default server is a shared public one that
allows one request a second, and one delivery is watched by several people:

* a finished route is remembered per delivery leg and trimmed as the rider
  moves along it, so polling costs nothing until they leave it;
* it is also remembered by its rounded end points;
* one thread fetches a leg at a time, everyone else gets the last route or a
  straight line straight away;
* a failure pauses all calls for a while instead of being retried by each poll.

Everything here is in memory and per process, and no function takes a database
session: callers end their transaction first, so a slow server never holds a
connection.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import requests

from app.core.config import settings
from app.services.delivery_zone_service import ROAD_FACTOR, haversine_km

logger = logging.getLogger(__name__)

Point = tuple[float, float]  # (latitude, longitude)

TIMEOUT_SECONDS = 3.0
MIN_CALL_INTERVAL_SECONDS = 1.0
#: How long all calls stop after the server fails.
FAILURE_PAUSE_SECONDS = 30.0
#: Longer than any delivery ODOS makes.
FURTHEST_KM = 300.0
#: A leg is not asked about again sooner than this, however far off it the
#: rider goes.
LEG_REFETCH_SECONDS = 15.0
ENDS_TTL_SECONDS = 15 * 60
LEG_TTL_SECONDS = 30 * 60
MAX_CACHED = 500

#: Within this of the last route, the rider is still on it.
ON_ROUTE_METERS = 80.0
#: Up to this far off, the last route is still a better answer than a straight
#: line while a new one can't be fetched.
NEAR_ROUTE_METERS = 300.0

#: Average city speed for a straight-line estimate, in km/h.
STRAIGHT_KMH = 24.0
#: The routing server times a car. These vehicles can't keep up with one.
_TOP_KMH = {"on_foot": 5.0, "bike": 15.0}

_clock = time.monotonic


@dataclass
class _Road:
    """A route as fetched. Never changed after it is stored."""

    points: list[Point]
    #: Metres from the start to each point, along the line.
    along: list[float]
    distance_m: float
    duration_s: float
    #: Contract-shaped steps, each with `_at`, its start along the line.
    steps: list[dict]


@dataclass
class _Leg:
    road: _Road | None = None
    asked_at: float = float("-inf")
    used_at: float = 0.0
    fetching: threading.Lock = field(default_factory=threading.Lock)


_state = threading.Lock()
_legs: OrderedDict[tuple, _Leg] = OrderedDict()
_ends: OrderedDict[tuple, tuple[float, _Road]] = OrderedDict()
_next_call_at = 0.0
_paused_until = 0.0


def reset() -> None:
    """Forget every route and pause (tests)."""
    global _next_call_at, _paused_until
    with _state:
        _legs.clear()
        _ends.clear()
        _next_call_at = 0.0
        _paused_until = 0.0


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------


def _meters(a: Point, b: Point) -> float:
    return haversine_km(a[0], a[1], b[0], b[1]) * 1000


def _snap(points: list[Point], along: list[float], at: Point) -> tuple[float, int, Point, float]:
    """The nearest place on the line to `at`: (metres away, segment index,
    point, metres along). Flat-earth maths, fine at city scale."""
    k_lat = 111_320.0
    k_lng = 111_320.0 * math.cos(math.radians(at[0]))
    best = (float("inf"), 0, points[0], 0.0)
    for i in range(len(points) - 1):
        ax, ay = (points[i][1] - at[1]) * k_lng, (points[i][0] - at[0]) * k_lat
        bx, by = (points[i + 1][1] - at[1]) * k_lng, (points[i + 1][0] - at[0]) * k_lat
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        t = 0.0 if length_sq == 0 else min(1.0, max(0.0, -(ax * dx + ay * dy) / length_sq))
        away = math.hypot(ax + t * dx, ay + t * dy)
        if away < best[0]:
            here = (
                points[i][0] + t * (points[i + 1][0] - points[i][0]),
                points[i][1] + t * (points[i + 1][1] - points[i][1]),
            )
            best = (away, i, here, along[i] + t * (along[i + 1] - along[i]))
    return best


# --------------------------------------------------------------------------
# Answers
# --------------------------------------------------------------------------


def _paced(distance_m: float, duration_s: float, vehicle_type: str | None) -> float:
    top = _TOP_KMH.get(vehicle_type or "")
    return duration_s if top is None else max(duration_s, distance_m / (top / 3.6))


def _lnglat(point: Point) -> list[float]:
    return [round(point[1], 6), round(point[0], 6)]


def straight(origin: Point, destination: Point, vehicle_type: str | None = None) -> dict:
    distance = _meters(origin, destination) * float(ROAD_FACTOR)
    return {
        "coordinates": [_lnglat(origin), _lnglat(destination)],
        "distance_m": round(distance),
        "duration_s": round(_paced(distance, distance / (STRAIGHT_KMH / 3.6), vehicle_type)),
        "source": "straight",
        "steps": [],
    }


def _remaining(road: _Road, snapped: tuple[float, int, Point, float], vehicle_type: str | None) -> dict:
    """What is left of a road route from where the rider is on it."""
    _, segment, here, done = snapped
    total = road.along[-1] or 1.0
    share = max(0.0, 1.0 - done / total)
    distance = road.distance_m * share
    ahead = road.points[segment + 1 :]
    if len(ahead) > 1 and _meters(here, ahead[0]) < 1:
        ahead = ahead[1:]

    steps: list[dict] = []
    for i, step in enumerate(road.steps):
        ends = road.steps[i + 1]["_at"] if i + 1 < len(road.steps) else total
        is_last = i + 1 == len(road.steps)
        if not is_last and ends <= done:
            continue
        shown = {k: v for k, v in step.items() if k != "_at"}
        # Under way on this one already: its turn is behind the rider.
        if not is_last and done - step["_at"] > 20:
            left = (ends - done) / max(ends - step["_at"], 1.0)
            shown.update(
                type="continue",
                modifier="straight",
                instruction=f"Continue on {step['name']}" if step["name"] else "Continue straight",
                distance_m=round(step["distance_m"] * left),
                duration_s=round(step["duration_s"] * left),
                location=_lnglat(here),
            )
        steps.append(shown)

    return {
        "coordinates": [_lnglat(here), *(_lnglat(p) for p in ahead)],
        "distance_m": round(distance),
        "duration_s": round(_paced(distance, road.duration_s * share, vehicle_type)),
        "source": "road",
        "steps": steps,
    }


def route_for_leg(
    leg: object,
    origin: Point,
    destination: Point,
    *,
    vehicle_type: str | None = None,
    fetch: bool = True,
) -> dict:
    """The way from the rider to where they are going.

    `leg` names the delivery; with the destination it identifies one leg, and
    everyone watching it shares one remembered route. `fetch=False` never
    calls the server. Must not be called with a database transaction open.
    """
    entry = _leg((leg, round(destination[0], 5), round(destination[1], 5)))
    road = entry.road
    snapped = _snap(road.points, road.along, origin) if road else None
    if snapped and snapped[0] <= ON_ROUTE_METERS:
        return _remaining(road, snapped, vehicle_type)

    if fetch and _clock() - entry.asked_at >= LEG_REFETCH_SECONDS and entry.fetching.acquire(blocking=False):
        try:
            fresh = _road_between(origin, destination, entry)
        finally:
            entry.fetching.release()
        if fresh is not None:
            entry.road = fresh
            return _remaining(fresh, _snap(fresh.points, fresh.along, origin), vehicle_type)

    if snapped and snapped[0] <= NEAR_ROUTE_METERS:
        return _remaining(road, snapped, vehicle_type)
    return straight(origin, destination, vehicle_type)


def _leg(key: tuple) -> _Leg:
    now = _clock()
    with _state:
        entry = _legs.get(key)
        if entry is None or now - entry.used_at > LEG_TTL_SECONDS:
            entry = _legs[key] = _Leg()
        entry.used_at = now
        _legs.move_to_end(key)
        while len(_legs) > MAX_CACHED:
            _legs.popitem(last=False)
        return entry


# --------------------------------------------------------------------------
# The routing server
# --------------------------------------------------------------------------


def _road_between(origin: Point, destination: Point, entry: _Leg) -> _Road | None:
    """A remembered route between the same rounded ends, else a new one."""
    global _next_call_at, _paused_until
    key = (round(origin[0], 4), round(origin[1], 4), round(destination[0], 4), round(destination[1], 4))
    now = _clock()
    with _state:
        known = _ends.get(key)
        if known is not None and now - known[0] <= ENDS_TTL_SECONDS:
            return known[1]
        base = (settings.routing_base_url or "").strip().rstrip("/")
        if not base or now < _paused_until or now < _next_call_at:
            return None
        _next_call_at = now + MIN_CALL_INTERVAL_SECONDS
        entry.asked_at = now

    # A phone claiming to be in another country is not worth a slow answer: one
    # that times out pauses the calls for every rider.
    if haversine_km(*origin, *destination) > FURTHEST_KM:
        return None

    try:
        road = _parse(_get(base, origin, destination))
    except Exception as exc:
        # The type only: the message holds the URL, and that holds an address.
        logger.warning("Routing server call failed (%s)", type(exc).__name__)
        with _state:
            _paused_until = _clock() + FAILURE_PAUSE_SECONDS
        return None
    if road is None:
        return None
    with _state:
        _ends[key] = (_clock(), road)
        _ends.move_to_end(key)
        while len(_ends) > MAX_CACHED:
            _ends.popitem(last=False)
    return road


def _get(base: str, origin: Point, destination: Point) -> dict:
    ends = f"{origin[1]:.6f},{origin[0]:.6f};{destination[1]:.6f},{destination[0]:.6f}"
    # requests, not httpx: httpx logs every URL at INFO.
    response = requests.get(
        f"{base}/route/v1/driving/{ends}",
        params={"overview": "full", "geometries": "geojson", "steps": "true"},
        headers={"User-Agent": settings.routing_user_agent},
        timeout=TIMEOUT_SECONDS,
    )
    # 400 is how OSRM says "no road between these": an answer, not an outage.
    if response.status_code == 400:
        return {"code": "NoRoute"}
    response.raise_for_status()
    return response.json()


def _parse(body: dict) -> _Road | None:
    if body.get("code") != "Ok" or not body.get("routes"):
        return None
    route = body["routes"][0]
    points = [(float(lat), float(lng)) for lng, lat in route["geometry"]["coordinates"]]
    if len(points) < 2:
        return None
    along = [0.0]
    for a, b in zip(points, points[1:], strict=False):
        along.append(along[-1] + _meters(a, b))
    if along[-1] <= 0:
        return None

    distance = float(route["distance"])
    steps: list[dict] = []
    travelled = 0.0
    for raw in (s for leg in route.get("legs") or [] for s in leg.get("steps") or []):
        maneuver = raw["maneuver"]
        kind = str(maneuver.get("type") or "turn")
        step_distance, step_duration = float(raw["distance"]), float(raw["duration"])
        if kind.startswith("exit ") and steps:
            # Leaving a roundabout is part of the instruction that entered it.
            steps[-1]["distance_m"] += round(step_distance)
            steps[-1]["duration_s"] += round(step_duration)
        else:
            name = (raw.get("name") or raw.get("ref") or "").strip() or None
            steps.append(
                {
                    "instruction": instruction(maneuver, name),
                    "type": kind,
                    "modifier": maneuver.get("modifier"),
                    "name": name,
                    "distance_m": round(step_distance),
                    "duration_s": round(step_duration),
                    "location": [float(c) for c in maneuver["location"]],
                    "_at": travelled / distance * along[-1] if distance else 0.0,
                }
            )
        travelled += step_distance
    return _Road(points, along, distance, float(route["duration"]), steps)


# --------------------------------------------------------------------------
# Words
# --------------------------------------------------------------------------

_COMPASS = ("north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west")
_TURNS = {
    "uturn": "Make a U-turn",
    "sharp right": "Turn sharp right",
    "right": "Turn right",
    "slight right": "Bear right",
    "straight": "Go straight",
    "slight left": "Bear left",
    "left": "Turn left",
    "sharp left": "Turn sharp left",
}


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def instruction(maneuver: dict, name: str | None) -> str:
    """One OSRM manoeuvre as a sentence a rider can follow."""
    kind = maneuver.get("type") or "turn"
    modifier = maneuver.get("modifier") or "straight"
    side = "left" if "left" in modifier else "right" if "right" in modifier else None
    onto = f" onto {name}" if name else ""

    if kind == "depart":
        heading = _COMPASS[round(float(maneuver.get("bearing_after") or 0) / 45) % 8]
        return f"Head {heading}" + (f" on {name}" if name else "")
    if kind == "arrive":
        return "You've arrived" + (f", it's on your {side}" if side else "")
    if kind in {"roundabout", "rotary", "roundabout turn"}:
        exit_number = maneuver.get("exit")
        if exit_number:
            return f"At the roundabout, take the {_ordinal(int(exit_number))} exit{onto}"
        return f"At the roundabout, {_TURNS.get(modifier, 'go straight').lower()}{onto}"
    if kind == "new name":
        return f"Continue{onto}" if name else "Continue straight"
    if kind == "fork":
        return (f"Keep {side} at the fork" if side else "Go straight at the fork") + onto
    if kind == "merge":
        return (f"Merge {side}" if side else "Merge") + onto
    if kind == "on ramp":
        return (f"Take the ramp on the {side}" if side else "Take the ramp") + onto
    if kind == "off ramp":
        return (f"Take the exit on the {side}" if side else "Take the exit") + onto
    if kind == "end of road" and side:
        return f"At the end of the road, turn {side}{onto}"
    if modifier == "straight":
        return f"Continue{onto}" if name else "Continue straight"
    return f"{_TURNS.get(modifier, 'Continue')}{onto}"
