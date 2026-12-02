"""Zone matching on coordinates, delayed end position, and the charging rule.

All coordinates, zones and plates here are fictitious.
"""
import asyncio

import pytest

from app.classify import (
    CHARGING_NOTE,
    haversine_m,
    in_zone,
    is_charging_active_state,
    is_charging_state,
    is_coupler_plugged_state,
    match_zone,
    merge_note,
)
from app.storage import BUSINESS, PRIVATE, Storage
from app.tracker import TripTracker

# Fictitious zones: "werk" and "thuis" ~5.5 km apart, a public charger elsewhere.
WERK = {"latitude": 10.0, "longitude": 20.0, "radius": 200}
THUIS = {"latitude": 10.05, "longitude": 20.0, "radius": 100}
LAADPAAL = {"latitude": 10.1, "longitude": 20.1, "radius": 50}
ZONES = {"zone.werk": WERK, "zone.thuis": THUIS, "zone.laadpaal": LAADPAAL}

AT_WERK = (10.0005, 20.0005)      # ~78 m from the werk centre
AT_THUIS = (10.05, 20.0)
ON_ROAD = (10.03, 20.0)            # between the two, in no zone
AT_LAADPAAL = (10.1, 20.1)

OLD = "2000-01-01T00:00:00+00:00"   # tracker not updated since before the trip end
NEW = "2999-01-01T00:00:00+00:00"   # tracker updated after the trip end


# ----------------------------------------------------------- pure geometry
def test_haversine_one_degree_latitude():
    assert haversine_m(10.0, 20.0, 11.0, 20.0) == pytest.approx(111_195, rel=1e-3)


def test_in_zone_inside_outside_and_edge():
    assert in_zone(*AT_WERK, WERK)
    assert not in_zone(*ON_ROAD, WERK)
    edge = haversine_m(*AT_WERK, WERK["latitude"], WERK["longitude"])
    assert in_zone(*AT_WERK, {**WERK, "radius": edge})            # on the edge: inside
    assert not in_zone(*AT_WERK, {**WERK, "radius": edge - 0.01})  # just outside


def test_in_zone_without_coordinates_is_false():
    assert not in_zone(None, None, WERK)
    assert not in_zone(*AT_WERK, {"radius": 100})


def test_match_zone_uses_coordinates_and_reported_zones():
    # Coordinates inside, while HA reported no / another zone.
    assert match_zone(*AT_WERK, [], ["zone.werk"], ZONES) == "zone.werk"
    assert match_zone(*AT_WERK, ["zone.thuis"], ["zone.werk"], ZONES) == "zone.werk"
    # HA listed werk as second in_zones entry, coordinates unknown.
    assert match_zone(None, None, ["zone.klein", "zone.werk"], ["zone.werk"], {}) == "zone.werk"
    assert match_zone(*ON_ROAD, ["zone.thuis"], ["zone.werk"], ZONES) is None


# ------------------------------------------------------------ pure rules
@pytest.mark.parametrize(
    "note,expected",
    [
        (None, "bij laden"),
        ("", "bij laden"),
        ("klant A", "klant A; bij laden"),
        ("Bij laden", "Bij laden"),          # no duplicate
        ("klant A; bij laden", "klant A; bij laden"),
    ],
)
def test_merge_note(note, expected):
    assert merge_note(note, CHARGING_NOTE) == expected


@pytest.mark.parametrize(
    "state,expected",
    [("on", True), ("off", False), ("7.4", True), ("0", False), ("0.0", False),
     ("charging", True), ("unknown", False), ("unavailable", False), (None, False)],
)
def test_is_charging_state(state, expected):
    assert is_charging_state(state) is expected


# ------------------------------------------------------------ tracker flow
class Cfg:
    work_zones = ["zone.werk"]
    charging_zones: list = []
    # Default fixture = only the legacy power sensor (old behaviour); the new
    # sources are switched on per test.
    charging_active_entity = ""
    charge_coupler_entity = ""
    charging_entity = "sensor.test_01_charging_power"
    charging_before_start_minutes = 15
    charging_after_end_minutes = 10
    position_wait_seconds = 60
    min_trip_km = 0.5
    ignition_entity = "sensor.ign"
    license_plate = "TEST-01"


class FakeHA:
    """locations: successive tracker reads; charging: (start-window, end-window) states."""

    def __init__(self, locations, charging=((), ()), odo=(100.0, 120.0)):
        self.locations = list(locations)
        self.charging = charging if isinstance(charging, dict) else list(charging)
        self.odo = list(odo)
        self.history_calls = []

    async def get_odometer(self):
        return self.odo.pop(0) if len(self.odo) > 1 else self.odo[0]

    async def get_location(self):
        lat_lon, updated, *rest = self.locations.pop(0) if len(self.locations) > 1 \
            else self.locations[0]
        return {"lat": lat_lon[0], "lon": lat_lon[1], "zone": None,
                "in_zones": rest[0] if rest else [], "updated": updated}

    async def get_zones(self, zone_ids):
        return {z: ZONES[z] for z in zone_ids if z in ZONES}

    async def get_history_states(self, entity_id, start, end):
        self.history_calls.append((entity_id, start, end))
        if isinstance(self.charging, dict):
            # Per entity: (start-window, end-window); its 1st call is start, 2nd end.
            seen = sum(1 for call in self.history_calls if call[0] == entity_id)
            states = self.charging.get(entity_id, ((), ()))[seen - 1]
            return None if states is None else list(states)
        return list(self.charging[len(self.history_calls) - 1])


def _tracker(ha, storage, **cfg):
    config = Cfg()
    for key, value in cfg.items():
        setattr(config, key, value)
    tracker = TripTracker(config, ha, storage)

    async def _no_sleep(_seconds):
        return None

    tracker._sleep = _no_sleep
    return tracker


ON = {"old_state": {"state": "0"}, "new_state": {"state": "4"}}
OFF = {"old_state": {"state": "4"}, "new_state": {"state": "0"}}


def _drive(tracker, between=None):
    async def run():
        await tracker.handle_event(ON)
        await tracker.handle_event(OFF)
        if between:
            between()
        await tracker.drain()
    asyncio.run(run())
    [trip] = tracker.storage.list_trips()
    return trip


def test_delayed_end_position_makes_home_to_work_business():
    """At ignition-off the tracker still shows the road; the parked position follows."""
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (ON_ROAD, OLD), (ON_ROAD, OLD), (AT_WERK, NEW)])
    trip = _drive(_tracker(ha, s, charging_entity=""), )
    assert trip.classification == BUSINESS
    assert trip.end_zone == "zone.werk"
    assert (trip.end_lat, trip.end_lon) == AT_WERK


def test_end_position_never_refreshed_stays_private():
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (ON_ROAD, OLD)])
    trip = _drive(_tracker(ha, s, charging_entity="", position_wait_seconds=0))
    assert trip.classification == PRIVATE
    assert trip.note is None


def test_work_to_home_business_by_coordinates_without_zone_state():
    s = Storage(":memory:")
    ha = FakeHA([(AT_WERK, OLD), (AT_THUIS, NEW)])
    trip = _drive(_tracker(ha, s, charging_entity=""))
    assert trip.classification == BUSINESS
    assert trip.start_zone == "zone.werk"


def test_work_zone_reported_as_second_in_zones_entry():
    s = Storage(":memory:")
    ha = FakeHA([((None, None), OLD, ["zone.klein", "zone.werk"]), (ON_ROAD, NEW)])
    trip = _drive(_tracker(ha, s, charging_entity=""))
    assert trip.classification == BUSINESS


def test_start_falls_back_to_previous_trip_end():
    """Start snapshot already on the road; the car was parked where the last trip ended."""
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (AT_WERK, NEW)], odo=(100.0, 120.0))
    _drive(_tracker(ha, s, charging_entity=""))
    ha2 = FakeHA([(ON_ROAD, NEW), (AT_THUIS, NEW)], odo=(120.0, 140.0))
    tracker = _tracker(ha2, s, charging_entity="")

    async def run():
        await tracker.handle_event(ON)
        await tracker.handle_event(OFF)
        await tracker.drain()
    asyncio.run(run())
    second = s.list_trips()[0]
    assert second.start_odo == 120.0
    assert second.classification == BUSINESS


@pytest.mark.parametrize(
    "charging,expected_class,expected_note",
    [
        ((["0", "7.4"], ["0"]), BUSINESS, CHARGING_NOTE),        # laden bij start
        ((["0"], ["0", "11.0"]), BUSINESS, CHARGING_NOTE),       # laden bij einde
        ((["7.4"], ["3.7"]), BUSINESS, CHARGING_NOTE),           # beide
        ((["0", "unknown"], ["0"]), PRIVATE, None),              # niet geladen
    ],
)
def test_charging_rule(charging, expected_class, expected_note):
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (ON_ROAD, NEW)], charging=charging)
    trip = _drive(_tracker(ha, s))
    assert trip.classification == expected_class
    assert trip.note == expected_note
    # Start window ends at the trip start, end window starts at the trip end.
    (_, s1, e1), (_, s2, e2) = ha.history_calls
    assert (e1 - s1).total_seconds() == 15 * 60
    assert (e2 - s2).total_seconds() == 10 * 60
    assert e1.isoformat() == trip.start_time and s2.isoformat() == trip.end_time


def test_charging_appends_to_existing_note_and_work_trip():
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (AT_WERK, NEW)], charging=(["0"], ["on"]))
    tracker = _tracker(ha, s)

    def add_note():
        trip = s.open_trip() or s.list_trips()[0]
        s.update_trip(trip.id, note="klant A")
    trip = _drive(tracker, between=add_note)
    assert trip.classification == BUSINESS
    assert trip.note == "klant A; bij laden"


def test_charging_zone_counts_as_charging():
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (AT_LAADPAAL, NEW)])
    trip = _drive(_tracker(ha, s, charging_entity="", charging_zones=["zone.laadpaal"]))
    assert trip.classification == BUSINESS
    assert trip.note == CHARGING_NOTE


def test_manual_override_wins_over_finalisation():
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (AT_WERK, NEW)], charging=(["7.4"], ["0"]))
    tracker = _tracker(ha, s)

    def override():
        trip = s.list_trips()[0]
        s.update_trip(trip.id, classification=PRIVATE, overridden=1)
    trip = _drive(tracker, between=override)
    assert trip.classification == PRIVATE
    assert trip.auto_classification == BUSINESS
    assert trip.note is None


def test_unreadable_charging_history_is_not_charging():
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (ON_ROAD, NEW)])

    async def broken(*_args):
        return None
    ha.get_history_states = broken
    trip = _drive(_tracker(ha, s))
    assert trip.classification == PRIVATE


# ---------------------------------------- charging active + charge inlet coupler
ACTIVE = "binary_sensor.test_01_charging_active"
COUPLER = "sensor.test_01_charge_inlet_coupler"


@pytest.mark.parametrize(
    "state,expected",
    [("on", True), ("ON", True), ("off", False), ("unavailable", False),
     ("unknown", False), ("Opladen", False), (None, False)],
)
def test_is_charging_active_state(state, expected):
    assert is_charging_active_state(state) is expected


@pytest.mark.parametrize(
    "state,expected",
    [("plugged", True), ("Plugged", True), ("vehicle plugged", True),
     ("vehicle not plugged", False), ("defect", False), ("unknown", False),
     ("unavailable", False), ("off", False), ("", False), (None, False)],
)
def test_is_coupler_plugged_state(state, expected):
    assert is_coupler_plugged_state(state) is expected


@pytest.mark.parametrize(
    "history,expected_class",
    [
        ({ACTIVE: (["off", "on"], ["off"])}, BUSINESS),              # active bij start
        ({ACTIVE: (["off"], ["on"])}, BUSINESS),                     # active bij einde
        ({ACTIVE: (["off"], ["off"])}, PRIVATE),
        ({ACTIVE: (["unavailable"], ["unavailable"])}, PRIVATE),
        ({COUPLER: (["vehicle not plugged"], ["plugged"])}, BUSINESS),
        ({COUPLER: (["vehicle not plugged"], ["vehicle not plugged"])}, PRIVATE),
        ({COUPLER: (["unavailable"], ["unknown"])}, PRIVATE),
        # Battery already full: not charging, but the cable is in -> laden.
        ({ACTIVE: (["off"], ["off"]), COUPLER: (["plugged"], ["plugged"])}, BUSINESS),
        ({ACTIVE: (["off"], ["off"]),
          COUPLER: (["vehicle not plugged"], ["vehicle not plugged"])}, PRIVATE),
        # One source unreadable, the other says plugged -> still laden.
        ({ACTIVE: (None, None), COUPLER: (["plugged"], ["plugged"])}, BUSINESS),
    ],
)
def test_charging_active_and_coupler(history, expected_class):
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (ON_ROAD, NEW)], charging=history)
    trip = _drive(_tracker(ha, s, charging_active_entity=ACTIVE,
                           charge_coupler_entity=COUPLER, charging_entity=""))
    assert trip.classification == expected_class
    assert trip.note == (CHARGING_NOTE if expected_class == BUSINESS else None)
    # Both sources are read for both windows, the power sensor not at all.
    assert sorted(e for e, *_ in ha.history_calls) == [ACTIVE, ACTIVE, COUPLER, COUPLER]


def test_all_charging_entities_empty_reads_no_history():
    s = Storage(":memory:")
    ha = FakeHA([(AT_THUIS, OLD), (ON_ROAD, NEW)])
    trip = _drive(_tracker(ha, s, charging_entity=""))
    assert trip.classification == PRIVATE
    assert ha.history_calls == []


def test_legacy_power_sensor_still_counts_next_to_new_sources():
    s = Storage(":memory:")
    power = Cfg.charging_entity
    ha = FakeHA([(AT_THUIS, OLD), (ON_ROAD, NEW)], charging={
        ACTIVE: (["off"], ["off"]),
        COUPLER: (["vehicle not plugged"], ["vehicle not plugged"]),
        power: (["0"], ["7.4"]),
    })
    trip = _drive(_tracker(ha, s, charging_active_entity=ACTIVE,
                           charge_coupler_entity=COUPLER))
    assert trip.classification == BUSINESS
    assert trip.note == CHARGING_NOTE


def test_config_defaults_use_charging_active_and_coupler(monkeypatch):
    from app.config import Config

    monkeypatch.setenv("HA_URL", "http://ha.invalid:8123")
    monkeypatch.setenv("HA_TOKEN", "test-token")
    for var in ("CHARGING_ACTIVE_ENTITY", "CHARGE_COUPLER_ENTITY", "CHARGING_ENTITY"):
        monkeypatch.delenv(var, raising=False)
    cfg = Config.load()
    assert cfg.charging_active_entity == "binary_sensor.kzb_38_l_charging_active"
    assert cfg.charge_coupler_entity == "sensor.kzb_38_l_charge_inlet_coupler"
    assert cfg.charging_entity == ""
    monkeypatch.setenv("CHARGE_COUPLER_ENTITY", "")  # empty option = off
    assert Config.load().charge_coupler_entity == ""


# ------------------------------------------------------- reclassify endpoint
def test_reclassify_endpoint_only_upgrades_auto_trips_without_override():
    from fastapi.testclient import TestClient

    from app import main
    from app.config import Config
    from app.storage import SOURCE_IMPORT, Trip

    s = Storage(":memory:")
    common = dict(end_time="x", created_at="x", updated_at="x")
    werk = s.create_trip(Trip(start_time="2026-03-02T08:00:00", start_lat=AT_THUIS[0],
                              start_lon=AT_THUIS[1], end_lat=AT_WERK[0],
                              end_lon=AT_WERK[1], **common))
    road = s.create_trip(Trip(start_time="2026-03-01T17:00:00", start_lat=ON_ROAD[0],
                              start_lon=ON_ROAD[1], end_lat=AT_THUIS[0],
                              end_lon=AT_THUIS[1], **common))
    manual = s.create_trip(Trip(start_time="2026-03-03T08:00:00", end_lat=AT_WERK[0],
                                end_lon=AT_WERK[1], overridden=1, **common))
    imported = s.create_trip(Trip(start_time="2026-03-04T08:00:00", end_lat=AT_WERK[0],
                                  end_lon=AT_WERK[1], source=SOURCE_IMPORT, **common))
    main.app.state.storage = s
    main.app.state.config = Config(
        ha_url="http://ha.invalid", ha_token="test", ignition_entity="sensor.ign",
        odometer_entity="sensor.odo", tracker_entity="device_tracker.car",
        work_zones=["zone.werk"], private_km_budget=500.0, min_trip_km=1.0,
        license_plate="TEST-01", db_path=":memory:",
    )
    main.app.state.ha = FakeHA([(AT_THUIS, OLD)])
    r = TestClient(main.app).post("/api/trips/reclassify")
    assert r.status_code == 200
    assert r.json() == {"checked": 2, "changed": [werk]}
    assert s.get_trip(werk).classification == BUSINESS
    assert s.get_trip(road).classification == PRIVATE   # no work zone, no earlier trip
    assert s.get_trip(manual).classification == PRIVATE
    assert s.get_trip(imported).classification == PRIVATE


# ------------------------------------------------------------- HA client
def _ha_client():
    from app.config import Config
    from app.ha_client import HAClient
    return HAClient(Config(
        ha_url="http://ha.invalid", ha_token="test", ignition_entity="sensor.ign",
        odometer_entity="sensor.odo", tracker_entity="device_tracker.car",
        work_zones=["zone.werk"], private_km_budget=500.0, min_trip_km=1.0,
        license_plate="TEST-01", db_path=":memory:",
    ))


def test_get_location_keeps_all_zones_and_timestamp(monkeypatch):
    ha = _ha_client()

    async def state(_entity):
        return {"state": "Klein", "last_updated": NEW,
                "attributes": {"latitude": 1.0, "longitude": 2.0,
                               "in_zones": ["zone.klein", "zone.werk"]}}
    monkeypatch.setattr(ha, "get_state", state)
    loc = asyncio.run(ha.get_location())
    assert loc == {"lat": 1.0, "lon": 2.0, "zone": "zone.klein",
                   "in_zones": ["zone.klein", "zone.werk"], "updated": NEW}


def test_get_history_states_requests_window(monkeypatch):
    import httpx
    from datetime import datetime, timezone

    seen = {}

    def handler(request):
        seen["url"] = request.url
        return httpx.Response(200, json=[[{"state": "0"}, {"state": "7.4"}]])

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    ha = _ha_client()
    start = datetime(2026, 3, 2, 8, 0, tzinfo=timezone.utc)
    end = datetime(2026, 3, 2, 8, 15, tzinfo=timezone.utc)
    states = asyncio.run(ha.get_history_states("sensor.test_01_charging_power", start, end))
    assert states == ["0", "7.4"]
    url = seen["url"]
    assert url.path == "/api/history/period/2026-03-02T08:00:00+00:00"
    assert url.params["filter_entity_id"] == "sensor.test_01_charging_power"
    assert url.params["end_time"] == "2026-03-02T08:15:00+00:00"
    assert "minimal_response" in url.params and "no_attributes" in url.params
