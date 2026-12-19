"""Sleigh routing and fog-beacon brightness calibration utilities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

BASE_BEACON_LUMENS = 1200.0
MAX_BEACON_LUMENS = 9500.0
BLIZZARD_FOG_THRESHOLD = 0.85


@dataclass(frozen=True)
class Waypoint:
    """Single delivery stop along a sleigh route."""

    name: str
    distance_nm: float
    wind_knots: float = 0.0
    priority: int = 1


def compute_beacon_lumens(
    fog_density: float,
    altitude_ft: float,
    ambient_lux: float = 0.0,
) -> float:
    """Compute calibrated sleigh fog-beacon lumens for given weather conditions.

    Args:
        fog_density: Normalized snow/fog density between 0.0 (clear) and 1.0 (whiteout).
        altitude_ft: Non-negative sleigh cruise altitude in feet.
        ambient_lux: Non-negative ambient moonlight/city light in lux.

    Returns:
        Calibrated output in lumens, capped at MAX_BEACON_LUMENS.
    """
    if not 0.0 <= fog_density <= 1.0:
        raise ValueError("fog_density must be between 0.0 and 1.0")
    if altitude_ft < 0.0:
        raise ValueError("altitude_ft must be non-negative")
    if ambient_lux < 0.0:
        raise ValueError("ambient_lux must be non-negative")

    altitude_factor = 1.0 + min(altitude_ft, 20000.0) / 40000.0
    fog_multiplier = 1.0 + (fog_density * 3.5)
    if fog_density >= BLIZZARD_FOG_THRESHOLD:
        fog_multiplier += (fog_density - BLIZZARD_FOG_THRESHOLD) * 4.0

    ambient_offset = min(ambient_lux * 0.25, 300.0)
    lumens = (BASE_BEACON_LUMENS * fog_multiplier * altitude_factor) - ambient_offset
    return round(max(BASE_BEACON_LUMENS, min(lumens, MAX_BEACON_LUMENS)), 2)


def plan_sleigh_route(
    waypoints: Iterable[Waypoint],
    max_range_nm: float = 1200.0,
) -> list[Waypoint]:
    """Order delivery waypoints by priority then distance within sleigh range.

    Args:
        waypoints: Non-empty iterable of Waypoint records.
        max_range_nm: Maximum total route range in nautical miles.

    Returns:
        Ordered list of waypoints sorted by (priority, distance_nm, name).
    """
    if max_range_nm <= 0.0:
        raise ValueError("max_range_nm must be positive")

    stops = list(waypoints)
    if not stops:
        raise ValueError("waypoints must not be empty")

    total_distance = 0.0
    for stop in stops:
        if not stop.name.strip():
            raise ValueError("waypoint name must not be empty")
        if stop.distance_nm < 0.0:
            raise ValueError(f"waypoint {stop.name!r} distance_nm must be non-negative")
        if stop.priority < 1:
            raise ValueError(f"waypoint {stop.name!r} priority must be >= 1")
        total_distance += stop.distance_nm

    if total_distance > max_range_nm:
        raise ValueError(
            f"total route distance {total_distance:.1f} nm exceeds max range {max_range_nm:.1f} nm"
        )

    return sorted(stops, key=lambda w: (w.priority, w.distance_nm, w.name))


def estimate_eta_minutes(
    distance_nm: float,
    airspeed_knots: float = 120.0,
    headwind_knots: float = 0.0,
) -> float:
    """Estimate flight duration in minutes accounting for headwind."""
    if distance_nm < 0.0:
        raise ValueError("distance_nm must be non-negative")
    if airspeed_knots <= 0.0:
        raise ValueError("airspeed_knots must be positive")

    groundspeed = airspeed_knots - headwind_knots
    if groundspeed <= 0.0:
        raise ValueError("headwind cancels or exceeds sleigh airspeed")

    return round((distance_nm / groundspeed) * 60.0, 2)
