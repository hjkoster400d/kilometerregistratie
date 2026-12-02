"""Home Assistant client.

Two responsibilities:
  * `get_state` / `get_zone_for_tracker` — REST reads used to snapshot the car's
    odometer and location at each trip boundary.
  * `listen_ignition` — a resilient WebSocket subscription that yields the raw
    ignition-state values as they change, so the trip tracker can detect
    start (0 -> non-zero) and end (non-zero -> 0) transitions.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import AsyncIterator, Iterable, Optional
from urllib.parse import quote

import httpx
import websockets

from .config import Config

log = logging.getLogger(__name__)


class HAClient:
    def __init__(self, config: Config):
        self.config = config
        self._headers = {"Authorization": f"Bearer {config.ha_token}"}

    # ----------------------------------------------------------------- REST
    async def get_state(self, entity_id: str) -> Optional[dict]:
        url = f"{self.config.ha_url}/api/states/{entity_id}"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=self._headers)
            if resp.status_code == 200:
                return resp.json()
            log.warning("get_state %s -> HTTP %s", entity_id, resp.status_code)
            return None

    async def get_odometer(self) -> Optional[float]:
        state = await self.get_state(self.config.odometer_entity)
        if state is None:
            return None
        try:
            return float(state["state"])
        except (ValueError, KeyError, TypeError):
            return None

    async def get_location(self) -> dict:
        """Snapshot of the tracker: {lat, lon, zone, in_zones, updated}.

        ``zone`` is the zone shown for the trip (first of ``in_zones``),
        ``in_zones`` every zone HA reports the tracker in, and ``updated`` the
        tracker's ``last_updated`` timestamp (ISO string) so callers can tell a
        stale position from a fresh one.
        """
        state = await self.get_state(self.config.tracker_entity)
        if state is None:
            return {"lat": None, "lon": None, "zone": None, "in_zones": [], "updated": None}
        attrs = state.get("attributes", {})
        in_zones = self._zones_from_state(state)
        return {
            "lat": attrs.get("latitude"),
            "lon": attrs.get("longitude"),
            "zone": in_zones[0] if in_zones else None,
            "in_zones": in_zones,
            "updated": state.get("last_updated"),
        }

    @staticmethod
    def _zones_from_state(state: dict) -> list[str]:
        """Every zone entity_id HA reports a device_tracker in.

        HA exposes ``in_zones`` (list of zone entity_ids, smallest zone first). Only
        taking the first one loses a work zone that overlaps a smaller zone, so the
        whole list is returned. Without ``in_zones`` the state 'home' maps to
        zone.home; other friendly names cannot be mapped reliably, so the caller
        falls back to the coordinates.
        """
        attrs = state.get("attributes", {})
        in_zones = attrs.get("in_zones")
        if isinstance(in_zones, list) and in_zones:
            return [z for z in in_zones if isinstance(z, str)]
        if state.get("state") == "home":
            return ["zone.home"]
        return []

    async def get_zones(self, zone_ids: Iterable[str]) -> dict[str, dict]:
        """{zone_id: {latitude, longitude, radius}} for the zones HA knows."""
        zones: dict[str, dict] = {}
        for zone_id in dict.fromkeys(zone_ids):
            state = await self.get_state(zone_id)
            attrs = (state or {}).get("attributes", {})
            if attrs.get("latitude") is None or attrs.get("longitude") is None:
                log.warning("Zone %s not found or has no coordinates", zone_id)
                continue
            zones[zone_id] = {
                "latitude": attrs["latitude"],
                "longitude": attrs["longitude"],
                "radius": attrs.get("radius", 0),
            }
        return zones

    async def get_history_states(
        self, entity_id: str, start: datetime, end: datetime
    ) -> Optional[list[str]]:
        """States of ``entity_id`` in [start, end] from HA's recorder.

        Includes the state that was current at ``start``. Returns None when the
        history could not be read (so callers can tell "no data" from "not charging").
        """
        url = f"{self.config.ha_url}/api/history/period/{quote(start.isoformat())}"
        params = {
            "filter_entity_id": entity_id,
            "end_time": end.isoformat(),
            "minimal_response": "",
            "no_attributes": "",
        }
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(url, headers=self._headers, params=params)
        except httpx.HTTPError as exc:
            log.warning("History %s unavailable: %s", entity_id, exc)
            return None
        if resp.status_code != 200:
            log.warning("History %s -> HTTP %s", entity_id, resp.status_code)
            return None
        series = resp.json()
        if not series:
            return []
        return [item.get("state") for item in series[0]]

    # ------------------------------------------------------------- WebSocket
    async def listen_ignition(self) -> AsyncIterator[dict]:
        """Yield state_changed events for the ignition entity.

        Reconnects with backoff on any disconnect. Each yielded item is the HA
        event `data` dict: {entity_id, old_state, new_state}.
        """
        backoff = 1
        while True:
            try:
                async for event in self._subscribe():
                    backoff = 1
                    yield event
            except Exception as exc:  # noqa: BLE001 - resilience loop
                log.warning("WS listener error: %s; reconnecting in %ss", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _subscribe(self) -> AsyncIterator[dict]:
        async with websockets.connect(self.config.ws_url, max_size=None) as ws:
            # 1. auth handshake
            await ws.recv()  # auth_required
            await ws.send(json.dumps({"type": "auth", "access_token": self.config.ha_token}))
            auth_result = json.loads(await ws.recv())
            if auth_result.get("type") != "auth_ok":
                raise RuntimeError(f"HA auth failed: {auth_result}")

            # 2. subscribe to state_changed events
            await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
            await ws.recv()  # subscription result

            log.info("Subscribed to HA state_changed events")

            # 3. stream, filtering to the ignition entity
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") != "event":
                    continue
                data = msg["event"]["data"]
                if data.get("entity_id") == self.config.ignition_entity:
                    yield data
