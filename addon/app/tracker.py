"""Trip tracker — the core state machine.

Consumes ignition `state_changed` events and:
  * on 0 -> non-zero: opens a trip, snapshotting odometer + location + zone.
  * on non-zero -> 0: closes the open trip, snapshots again, computes km, classifies.
  * after closing: a background step waits for the tracker to report the parked
    position (the Mercedes cloud updates GPS seconds to minutes after ignition-off)
    and, when a charging entity is configured, for the charging window after the
    end; then it classifies the trip definitively (manual overrides untouched).

Transition detection is a pure function (`detect_transition`) so it can be unit
tested without HA or a database. Odometer deltas below `MIN_TRIP_KM` are discarded
as noise (e.g. GPS jitter or a key-on with no real movement).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping, Optional

from .classify import (
    CHARGING_NOTE,
    classify_trip,
    is_charging_active_state,
    is_charging_state,
    is_coupler_plugged_state,
    match_zone,
    merge_note,
)
from .config import Config
from .geocode import city_for
from .ha_client import HAClient
from .storage import Storage, Trip

log = logging.getLogger(__name__)

TRIP_START = "start"
TRIP_END = "end"


def _is_off(value: Optional[str]) -> bool:
    """True when the ignition value represents 'off'.

    Treat 0, empty, 'off', and HA's unknown/unavailable as off. Any other numeric
    value counts as 'on' — so we do not depend on knowing whether running is 1/2/4.
    """
    if value in (None, "", "0", "off", "unknown", "unavailable"):
        return True
    return False


def detect_transition(old: Optional[str], new: Optional[str]) -> Optional[str]:
    """Return TRIP_START, TRIP_END, or None for an ignition value change."""
    old_off, new_off = _is_off(old), _is_off(new)
    if old_off and not new_off:
        return TRIP_START
    if not old_off and new_off:
        return TRIP_END
    return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def pick_zone(loc: Mapping, zone_ids: list[str], zone_geo: Mapping) -> Optional[str]:
    """Zone to store for a snapshot: a work/charging zone it lies in, else HA's zone."""
    matched = match_zone(loc.get("lat"), loc.get("lon"), loc.get("in_zones") or [],
                         zone_ids, zone_geo)
    return matched or loc.get("zone")


def work_zone_matches(
    trip: Trip,
    previous: Optional[Trip],
    zone_ids: list[str],
    zone_geo: Mapping,
) -> tuple[Optional[str], Optional[str]]:
    """(start match, end match) of a trip's stored endpoints against ``zone_ids``.

    The start also counts when the previous trip ended in the zone: the car is
    parked where that trip ended, while the start snapshot can already be a
    position on the road when the tracker updated just before it was read.
    """
    start = match_zone(trip.start_lat, trip.start_lon, [trip.start_zone], zone_ids, zone_geo)
    if start is None and previous is not None:
        start = match_zone(previous.end_lat, previous.end_lon, [previous.end_zone],
                           zone_ids, zone_geo)
    end = match_zone(trip.end_lat, trip.end_lon, [trip.end_zone], zone_ids, zone_geo)
    return start, end


class TripTracker:
    # Seconds between position polls while waiting for the parked position.
    POSITION_POLL_SECONDS = 10

    def __init__(self, config: Config, ha: HAClient, storage: Storage):
        self.config = config
        self.ha = ha
        self.storage = storage
        self._tasks: set[asyncio.Task] = set()
        # Injectable for tests.
        self._sleep = asyncio.sleep
        self._clock = lambda: datetime.now(timezone.utc)

    @property
    def _zone_ids(self) -> list[str]:
        return list(dict.fromkeys([*self.config.work_zones, *self.config.charging_zones]))

    async def handle_event(self, data: dict) -> None:
        old = (data.get("old_state") or {}).get("state")
        new = (data.get("new_state") or {}).get("state")
        transition = detect_transition(old, new)
        if transition == TRIP_START:
            await self._start_trip(raw_value=new)
        elif transition == TRIP_END:
            await self._end_trip(raw_value=new, old_value=old)

    async def drain(self) -> None:
        """Wait for pending background finalisation (used by tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _start_trip(self, raw_value: Optional[str]) -> None:
        existing = self.storage.open_trip()
        if existing is not None:
            log.warning("Ignition on while trip %s still open; ignoring", existing.id)
            return
        odo = await self.ha.get_odometer()
        loc = await self.ha.get_location()
        zone = pick_zone(loc, self._zone_ids, await self.ha.get_zones(self._zone_ids))
        start_city = await city_for(loc["lat"], loc["lon"])
        trip = Trip(
            start_time=self._clock().isoformat(),
            start_odo=odo,
            start_lat=loc["lat"],
            start_lon=loc["lon"],
            start_zone=zone,
            start_city=start_city,
            license_plate=self.config.license_plate,
            raw_ignition_start=raw_value,
            created_at=_now_iso(),
            updated_at=_now_iso(),
        )
        trip_id = self.storage.create_trip(trip)
        log.info("Trip %s started: odo=%s zone=%s city=%s", trip_id, odo, zone, start_city)

    async def _end_trip(self, raw_value: Optional[str], old_value: Optional[str]) -> None:
        trip = self.storage.open_trip()
        if trip is None:
            log.warning("Ignition off but no open trip; ignoring")
            return
        ended_at = self._clock()
        odo = await self.ha.get_odometer()
        loc = await self.ha.get_location()
        km = None
        if odo is not None and trip.start_odo is not None:
            km = round(odo - trip.start_odo, 1)

        # Discard noise: tiny or non-positive odometer deltas are not real trips.
        # Delete the pending row entirely so noise never shows up in the UI.
        if km is not None and km < self.config.min_trip_km:
            log.info("Trip %s deleted as noise (km=%s < %s)", trip.id, km, self.config.min_trip_km)
            self.storage.delete_trip(trip.id)
            return

        zone_geo = await self.ha.get_zones(self._zone_ids)
        self.storage.update_trip(
            trip.id,
            end_time=ended_at.isoformat(),
            end_odo=odo,
            km=km,
            end_lat=loc["lat"],
            end_lon=loc["lon"],
            end_zone=pick_zone(loc, self._zone_ids, zone_geo),
            end_city=await city_for(loc["lat"], loc["lon"]),
            raw_ignition_end=old_value,
            updated_at=_now_iso(),
        )
        # Provisional classification from the snapshot taken at ignition-off; the
        # background step below replaces it once the parked position is known.
        reason = self._classify(trip.id, zone_geo, charging=False)
        log.info("Trip %s ended: km=%s (voorlopig: %s)", trip.id, km, reason)
        self._spawn(self._finalize(trip.id, ended_at))

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _finalize(self, trip_id: int, ended_at: datetime) -> None:
        """Use the parked position and the charging window, then classify for good.

        shortcut: runs in memory; an add-on restart inside the wait keeps the
        provisional classification. Upgrade to a persisted job if that matters.
        """
        try:
            await self._refresh_end_position(trip_id, ended_at)
            charging = await self._charged(trip_id, ended_at)
            if self.storage.get_trip(trip_id) is None:
                return  # deleted in the meantime
            zone_geo = await self.ha.get_zones(self._zone_ids)
            reason = self._classify(trip_id, zone_geo, charging=charging)
            log.info("Trip %s definitief: %s", trip_id, reason)
        except Exception:  # noqa: BLE001 - a failed refinement keeps the provisional class
            log.exception("Finalising trip %s failed; keeping provisional classification", trip_id)

    async def _refresh_end_position(self, trip_id: int, ended_at: datetime) -> None:
        """Poll the tracker until it reports a position from after ignition-off."""
        deadline = self._clock() + timedelta(seconds=self.config.position_wait_seconds)
        while True:
            loc = await self.ha.get_location()
            updated = _parse_time(loc.get("updated"))
            fresh = updated is not None and updated >= ended_at
            if fresh or self._clock() >= deadline:
                break
            await self._sleep(self.POSITION_POLL_SECONDS)
        if loc.get("lat") is None or loc.get("lon") is None:
            log.info("Trip %s: geen nieuwere positie na uitzetten", trip_id)
            return
        trip = self.storage.get_trip(trip_id)
        if trip is None or (not fresh and (loc["lat"], loc["lon"]) == (trip.end_lat, trip.end_lon)):
            return
        zone_geo = await self.ha.get_zones(self._zone_ids)
        self.storage.update_trip(
            trip_id,
            end_lat=loc["lat"],
            end_lon=loc["lon"],
            end_zone=pick_zone(loc, self._zone_ids, zone_geo),
            end_city=await city_for(loc["lat"], loc["lon"]),
            updated_at=_now_iso(),
        )
        log.info("Trip %s: eindpositie bijgewerkt (%s)", trip_id,
                 "nieuw na uitzetten" if fresh else "laatst bekende")

    def _charging_sources(self) -> list[tuple[str, Callable[[Optional[str]], bool]]]:
        """Configured charging entities with the predicate for their raw state."""
        sources = [
            (self.config.charging_active_entity, is_charging_active_state),
            (self.config.charge_coupler_entity, is_coupler_plugged_state),
            (self.config.charging_entity, is_charging_state),
        ]
        return [(entity, check) for entity, check in sources if entity]

    async def _charged(self, trip_id: int, ended_at: datetime) -> bool:
        """Was the car charging or plugged in shortly before the start or after the end?

        Any configured source counts: charging active ``on``, coupler plugged, or
        the (legacy) charging power sensor > 0.
        """
        sources = self._charging_sources()
        trip = self.storage.get_trip(trip_id)
        if not sources or trip is None:
            return False
        before = timedelta(minutes=self.config.charging_before_start_minutes)
        after = timedelta(minutes=self.config.charging_after_end_minutes)
        started_at = _parse_time(trip.start_time) or ended_at
        at_start = {}
        for entity, _check in sources:
            at_start[entity] = await self.ha.get_history_states(
                entity, started_at - before, started_at
            )
        # Charging "at the end" starts after ignition-off: wait for the window to pass.
        remaining = (ended_at + after - self._clock()).total_seconds()
        if remaining > 0:
            await self._sleep(remaining)
        start_hit = end_hit = False
        for entity, check in sources:
            at_end = await self.ha.get_history_states(entity, ended_at, ended_at + after)
            if at_start[entity] is None or at_end is None:
                log.warning("Trip %s: laadhistorie van %s niet (volledig) leesbaar",
                            trip_id, entity)
            hit_s = any(check(s) for s in at_start[entity] or [])
            hit_e = any(check(s) for s in at_end or [])
            if hit_s or hit_e:
                log.info("Trip %s: %s wijst op laden (start=%s, einde=%s)",
                         trip_id, entity, hit_s, hit_e)
            start_hit, end_hit = start_hit or hit_s, end_hit or hit_e
        log.info("Trip %s: laden bij start=%s, bij einde=%s", trip_id, start_hit, end_hit)
        return start_hit or end_hit

    def _classify(self, trip_id: int, zone_geo: Mapping, charging: bool) -> str:
        """Store the auto classification (and charging note); returns the reason."""
        trip = self.storage.get_trip(trip_id)
        previous = self.storage.previous_auto_trip(trip)
        start_work, end_work = work_zone_matches(
            trip, previous, list(self.config.work_zones), zone_geo
        )
        if self.config.charging_zones:
            at_charger = work_zone_matches(
                trip, previous, list(self.config.charging_zones), zone_geo
            )
            if any(at_charger):
                charging = True
        auto, reason = classify_trip(start_work, end_work, charging)
        fields = {"auto_classification": auto, "updated_at": _now_iso()}
        if trip.overridden:
            reason = f"{auto} ({reason}); handmatig {trip.classification} blijft leidend"
        else:
            fields["classification"] = auto
            if charging:
                fields["note"] = merge_note(trip.note, CHARGING_NOTE)
            reason = f"{auto} ({reason})"
        self.storage.update_trip(trip_id, **fields)
        return reason

    async def run(self) -> None:
        """Main loop: stream ignition events forever."""
        log.info("TripTracker running; watching %s", self.config.ignition_entity)
        async for event in self.ha.listen_ignition():
            try:
                await self.handle_event(event)
            except Exception:  # noqa: BLE001 - never let one event kill the loop
                log.exception("Error handling ignition event")
