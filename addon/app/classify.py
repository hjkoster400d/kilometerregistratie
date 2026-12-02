"""Trip classification rules (pure, no I/O so it is trivially testable).

Rules:
  * A trip is BUSINESS if its start OR end point lies in a work zone. home->work
    and work->home are therefore both business.
  * A trip is also BUSINESS if the car was charging around its start or end; such
    a trip gets the note ``bij laden`` (appended, never overwriting a note).
  * Everything else is PRIVATE.

"Lies in a zone" is decided from the GPS coordinates against the zone's own
latitude/longitude/radius (haversine), and additionally from the zone list HA
reports for the tracker (``in_zones``). Coordinates are leading because the
tracker's zone state lags behind the ignition and only names one zone.

A manual override always wins and is handled by the caller (tracker / API), not here.
"""
from __future__ import annotations

import math
from typing import Iterable, Mapping, Optional

from .storage import BUSINESS, PRIVATE

CHARGING_NOTE = "bij laden"

_EARTH_RADIUS_M = 6_371_000.0


def classify(
    start_zone: Optional[str],
    end_zone: Optional[str],
    work_zones: Iterable[str],
) -> str:
    """Return 'business' if either endpoint zone id is a work zone, else 'private'."""
    work = set(work_zones)
    if (start_zone in work) or (end_zone in work):
        return BUSINESS
    return PRIVATE


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres between two WGS84 points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(a))


def in_zone(lat: Optional[float], lon: Optional[float], zone: Mapping) -> bool:
    """True when (lat, lon) lies within the zone's radius (edge inclusive)."""
    if lat is None or lon is None:
        return False
    try:
        zlat, zlon = float(zone["latitude"]), float(zone["longitude"])
        radius = float(zone.get("radius") or 0)
    except (KeyError, TypeError, ValueError):
        return False
    return haversine_m(float(lat), float(lon), zlat, zlon) <= radius


def match_zone(
    lat: Optional[float],
    lon: Optional[float],
    reported_zones: Iterable[str],
    candidate_ids: Iterable[str],
    zone_geo: Mapping[str, Mapping],
) -> Optional[str]:
    """The first candidate zone id this point lies in, or None.

    A point is in a zone when HA reported the tracker in it (``reported_zones``:
    ``in_zones`` or the zone state) or when its coordinates fall inside the zone's
    radius according to ``zone_geo`` (zone id -> {latitude, longitude, radius}).
    """
    reported = set(reported_zones or ())
    for zone_id in candidate_ids:
        if zone_id in reported:
            return zone_id
        geo = zone_geo.get(zone_id)
        if geo is not None and in_zone(lat, lon, geo):
            return zone_id
    return None


def classify_trip(
    start_work: Optional[str],
    end_work: Optional[str],
    charging: bool,
) -> tuple[str, str]:
    """(classification, reason) from the endpoint work-zone matches and charging.

    ``reason`` is a short human-readable explanation for the log (no coordinates).
    """
    reasons = []
    if start_work:
        reasons.append(f"start in {start_work}")
    if end_work:
        reasons.append(f"einde in {end_work}")
    if charging:
        reasons.append("geladen bij start/einde")
    if reasons:
        return BUSINESS, ", ".join(reasons)
    return PRIVATE, "start en einde buiten werkzones, niet geladen"


def merge_note(note: Optional[str], addition: str = CHARGING_NOTE) -> str:
    """Append ``addition`` to an existing note without overwriting or duplicating it."""
    current = (note or "").strip()
    if not current:
        return addition
    if addition.lower() in current.lower():
        return current
    return f"{current}; {addition}"


def is_charging_state(state: Optional[str]) -> bool:
    """Whether a charging entity's state means "charging".

    Works for a binary_sensor (``on``), a text status (``charging``) and a charging
    power sensor (any number > 0). Unknown/unavailable/0/off count as not charging.
    """
    if state is None:
        return False
    value = str(state).strip().lower()
    if value in ("on", "true", "charging", "laden"):
        return True
    try:
        return float(value) > 0
    except ValueError:
        return False


def is_charging_active_state(state: Optional[str]) -> bool:
    """Raw state of the mbapi2020 ``chargingactive`` binary_sensor: only ``on`` counts.

    The HA UI shows it translated ("Opladen" / "Niet aan het opladen"); the stored
    state is ``on`` / ``off`` / ``unavailable`` / ``unknown``.
    """
    return str(state or "").strip().lower() == "on"


# Raw states of the mbapi2020 ``chargeinletcoupler`` sensor that mean "a cable is in
# the car's charge inlet". mbapi2020 (custom_components/mbapi2020/client.py,
# _get_car_values_handle_chargeinletcoupler) maps CHARGE_INLETS_COUPLER_STATE_* to
# "plugged", "vehicle plugged", "vehicle not plugged", "defect" and "unknown".
COUPLER_PLUGGED_STATES = ("plugged", "vehicle plugged")


def is_coupler_plugged_state(state: Optional[str]) -> bool:
    """Whether a charge-inlet-coupler state means the charging cable is plugged in."""
    return str(state or "").strip().lower() in COUPLER_PLUGGED_STATES
