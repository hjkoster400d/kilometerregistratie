"""Tests for odometer readings (begin-/eindstand) per trip. All data is fake."""
import asyncio
import csv
import io
import os
import sqlite3
import tempfile
from datetime import datetime as dt

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import Config
from app.importer import parse_workbook
from app.main import format_odo, odometer_gaps
from app.storage import BUSINESS, PRIVATE, Storage, Trip, km_from_odometer
from app.tracker import TripTracker

PLATE = "AA-00-BB"
OTHER_PLATE = "XX-99-YY"


def _config(**overrides) -> Config:
    values = dict(
        ha_url="http://ha.invalid", ha_token="test", ignition_entity="sensor.ign",
        odometer_entity="sensor.odo", tracker_entity="device_tracker.car",
        work_zones=["zone.werk"], private_km_budget=500.0, min_trip_km=1.0,
        license_plate=PLATE, db_path=":memory:",
    )
    values.update(overrides)
    return Config(**values)


@pytest.fixture
def client():
    """App client with an in-memory DB; the lifespan (HA tracker) is not started."""
    main.app.state.storage = Storage(":memory:")
    main.app.state.config = _config()
    yield TestClient(main.app)
    main.app.state.storage.close()


def _trip(start_time, start_odo=None, end_odo=None, km=None, plate=PLATE, **kw):
    return Trip(start_time=start_time, start_odo=start_odo, end_odo=end_odo, km=km,
                license_plate=plate, created_at="x", updated_at="x", **kw)


# ----------------------------------------------------------------- migration
def _old_db(path, with_odo: bool):
    odo = "start_odo REAL, end_odo REAL," if with_odo else ""
    disk = sqlite3.connect(path)
    disk.execute(
        f"""CREATE TABLE trips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_time TEXT NOT NULL, end_time TEXT, {odo} km REAL,
            classification TEXT NOT NULL DEFAULT 'private',
            auto_classification TEXT NOT NULL DEFAULT 'private',
            overridden INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )"""
    )
    disk.execute(
        "INSERT INTO trips (start_time, km, created_at, updated_at) "
        "VALUES ('2026-01-01T08:00:00', 12.5, 'x', 'x')"
    )
    disk.commit()
    disk.close()


@pytest.mark.parametrize("with_odo", [False, True])
def test_migration_adds_odometer_columns_and_keeps_rows(with_odo):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        _old_db(path, with_odo)
        # Open twice: the migration must be idempotent on every start.
        Storage(path).close()
        s = Storage(path)
        cols = {r["name"] for r in s._conn.execute("PRAGMA table_info(trips)")}
        assert {"start_odo", "end_odo"} <= cols
        [trip] = s.list_trips()
        assert trip.km == 12.5
        assert trip.start_odo is None and trip.end_odo is None
        s.close()
    finally:
        os.remove(path)


# ------------------------------------------------------- km from odometer
def test_km_from_odometer():
    assert km_from_odometer(45312, 45342.4, None) == 30.4
    assert km_from_odometer(45312, 45342, 99) == 30  # readings win over a typed km
    assert km_from_odometer(None, 45342, 7.5) == 7.5
    assert km_from_odometer(None, None, 7.5) == 7.5
    assert km_from_odometer(None, None, None) is None


def test_km_from_odometer_rejects_end_below_start():
    with pytest.raises(ValueError, match="lager dan beginstand"):
        km_from_odometer(45312, 45300, None)


def test_tracker_stores_both_readings():
    class FakeHA:
        def __init__(self):
            self.snaps = [{"odo": 1000.0, "zone": "zone.home"},
                          {"odo": 1025.0, "zone": "zone.werk"}]

        async def get_odometer(self):
            return self.snaps[0]["odo"]

        async def get_location(self):
            snap = self.snaps.pop(0)
            return {"lat": None, "lon": None, "zone": snap["zone"]}

        async def get_zones(self, zone_ids):
            return {}

    s = Storage(":memory:")
    tracker = TripTracker(_config(), FakeHA(), s)
    asyncio.run(tracker.handle_event({"old_state": {"state": "0"}, "new_state": {"state": "4"}}))
    asyncio.run(tracker.handle_event({"old_state": {"state": "4"}, "new_state": {"state": "0"}}))
    [trip] = s.list_trips()
    assert (trip.start_odo, trip.end_odo, trip.km) == (1000.0, 1025.0, 25.0)


# ---------------------------------------------------------------- API
def test_api_post_computes_km_from_readings(client):
    r = client.post("/api/trips", json={"date": "2026-03-02", "start_odo": 45312,
                                        "end_odo": 45342, "classification": BUSINESS})
    assert r.status_code == 200
    body = r.json()
    assert (body["start_odo"], body["end_odo"], body["km"]) == (45312, 45342, 30)
    listed = client.get("/api/trips").json()
    assert listed[0]["start_odo"] == 45312 and listed[0]["end_odo"] == 45342


def test_api_post_km_only_leaves_readings_empty(client):
    body = client.post("/api/trips", json={"date": "2026-03-02", "km": 12}).json()
    assert body["km"] == 12
    assert body["start_odo"] is None and body["end_odo"] is None


def test_api_rejects_end_below_start(client):
    r = client.post("/api/trips", json={"date": "2026-03-02", "start_odo": 500, "end_odo": 400})
    assert r.status_code == 400
    tid = client.post("/api/trips", json={"date": "2026-03-02", "km": 5}).json()["id"]
    r = client.patch(f"/api/trips/{tid}", json={"start_odo": 500, "end_odo": 400})
    assert r.status_code == 400
    assert client.get("/api/trips").json()[0]["start_odo"] is None  # nothing written


def test_api_patch_readings_recompute_km(client):
    tid = client.post("/api/trips", json={"date": "2026-03-02", "km": 5}).json()["id"]
    body = client.patch(f"/api/trips/{tid}", json={"start_odo": 100}).json()
    assert body["start_odo"] == 100 and body["km"] == 5  # one reading: km unchanged
    body = client.patch(f"/api/trips/{tid}", json={"end_odo": 142}).json()
    assert body["km"] == 42
    body = client.patch(f"/api/trips/{tid}", json={"end_odo": None, "km": 7}).json()
    assert body["end_odo"] is None and body["km"] == 7


# ----------------------------------------------------------------- UI forms
def test_ui_manual_add_with_readings(client):
    r = client.post("/trips/manual", data={"year": "2026", "date": "2026-03-02",
                                           "start_odo": "200", "end_odo": "260", "km": ""},
                    follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    [trip] = main.app.state.storage.list_trips()
    assert (trip.start_odo, trip.end_odo, trip.km) == (200, 260, 60)


def test_ui_manual_add_end_below_start_is_refused(client):
    r = client.post("/trips/manual", data={"year": "2026", "date": "2026-03-02",
                                           "start_odo": "300", "end_odo": "260"},
                    follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert main.app.state.storage.list_trips() == []
    page = client.get(r.headers["location"])
    assert "lager dan beginstand" in page.text


def test_ui_inline_edit_sets_and_clears_readings(client):
    storage = main.app.state.storage
    tid = storage.create_trip(_trip("2026-03-02T08:00:00", km=5))
    client.post(f"/trips/{tid}/edit", data={"year": "2026", "km": "5",
                                            "start_odo": "1000", "end_odo": "1033"})
    t = storage.get_trip(tid)
    assert (t.start_odo, t.end_odo, t.km) == (1000, 1033, 33)
    client.post(f"/trips/{tid}/edit", data={"year": "2026", "km": "33",
                                            "start_odo": "", "end_odo": ""})
    t = storage.get_trip(tid)
    assert (t.start_odo, t.end_odo, t.km) == (None, None, 33)


def test_ui_table_shows_readings_in_dutch_notation(client):
    storage = main.app.state.storage
    storage.create_trip(_trip("2026-03-02T08:00:00", 45312, 45342, 30))
    storage.create_trip(_trip("2026-03-03T08:00:00", km=4))
    html = client.get("/?year=2026").text
    assert "Beginstand" in html and "Eindstand" in html
    assert "45.312" in html and "45.342" in html


def test_format_odo():
    assert format_odo(45312) == "45.312"
    assert format_odo(1234567.6) == "1.234.568"
    assert format_odo(980) == "980"
    assert format_odo(None) == "-"


# --------------------------------------------------------------- gap check
def test_odometer_gaps_per_plate():
    trips = [
        _trip("2026-03-01T08:00:00", 100, 150, id=1),
        _trip("2026-03-01T09:00:00", 5000, 5010, plate=OTHER_PLATE, id=2),
        _trip("2026-03-02T08:00:00", 150, 180, id=3),   # aansluitend
        _trip("2026-03-03T08:00:00", 200, 230, id=4),   # gat: 180 -> 200
        _trip("2026-03-04T08:00:00", None, None, km=9, id=5),
        _trip("2026-03-05T08:00:00", 240, 250, id=6),   # vorige stand onbekend
    ]
    assert odometer_gaps(trips) == {4: 180}


# ------------------------------------------------------------------ import
def _legacy_workbook(headers, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Kilometer Registratie"
    ws.cell(1, 1, "Kenteken"); ws.cell(1, 2, PLATE)
    ws.cell(2, 1, "Periode"); ws.cell(2, 2, 2026)
    for c, h in enumerate(headers, start=1):
        ws.cell(6, c, h)
    for r, row in enumerate(rows, start=7):
        for c, v in enumerate(row, start=1):
            ws.cell(r, c, v)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _export_style_workbook(headers, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Ritten 2026"
    ws.append(headers)
    for row in rows:
        ws.append(row)
    ws.append([])
    ws.append(["Totaal privé (km)", 7])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.parametrize("begin,end", [
    ("Beginstand", "Eindstand"),
    ("km-stand begin", "km-stand eind"),
    ("Kilometerstand vertrek", "Kilometerstand aankomst"),
    ("Tellerstand start", "Tellerstand einde"),
])
def test_import_reads_dutch_odometer_headers(begin, end):
    data = _legacy_workbook(
        ["Datum", "Van - Naar", end, "Karakter Rit (Z/P)", begin],  # order shuffled
        [[dt(2026, 2, 1), "Teststad - Voorbeelddorp", "45.342", "Z", 45312]],
    )
    result = parse_workbook(data)
    [trip] = result.trips
    assert (trip.start_odo, trip.end_odo, trip.km) == (45312, 45342, 30)
    assert trip.classification == BUSINESS and trip.license_plate == PLATE


def test_import_without_odometer_columns_uses_km():
    data = _export_style_workbook(
        ["Datum", "Kenteken", "Van", "Naar", "Km", "Type", "Bron", "Notitie"],
        [["2026-02-01", OTHER_PLATE, "Teststad", "Voorbeelddorp", 7, "Privé", "manual", None]],
    )
    result = parse_workbook(data)
    assert result.warnings == [] and result.skipped == 0
    [trip] = result.trips
    assert trip.km == 7 and trip.start_odo is None and trip.end_odo is None
    assert trip.license_plate == OTHER_PLATE and trip.classification == PRIVATE
    assert (trip.start_city, trip.end_city) == ("Teststad", "Voorbeelddorp")
    assert result.year == 2026


def test_import_skips_end_below_start_and_missing_values():
    data = _legacy_workbook(
        ["Datum", "Beginstand KM", "Eindstand KM", "Van - Naar"],
        [[dt(2026, 2, 1), 500, 400, "A - B"],      # eind < begin
         [dt(2026, 2, 2), 500, None, "A - B"],     # geen eindstand en geen km-kolom
         [dt(2026, 2, 3), 500, 510, "A - B"]],
    )
    result = parse_workbook(data)
    assert len(result.trips) == 1 and result.skipped == 2
    assert result.trips[0].km == 10


def test_import_stores_readings():
    from app.main import _store_import
    s = Storage(":memory:")
    data = _legacy_workbook(["Datum", "Beginstand", "Eindstand"],
                            [[dt(2026, 2, 1), 100, 130]])
    _store_import(s, parse_workbook(data).trips)
    [trip] = s.list_trips()
    assert (trip.start_odo, trip.end_odo, trip.km, trip.source) == (100, 130, 30, "import")


# ------------------------------------------------------------------ export
def test_export_csv_and_xlsx_include_readings(client):
    storage = main.app.state.storage
    storage.create_trip(_trip("2026-03-02T08:00:00", 45312, 45342, 30, classification=BUSINESS))
    storage.create_trip(_trip("2026-03-03T08:00:00", km=4))

    text = client.get("/export.csv?year=2026").content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    header = rows[0]
    assert header[4:7] == ["Beginstand", "Eindstand", "Km"]
    assert rows[1][4:7] == ["45312", "45342", "30.0"]
    assert rows[2][4:6] == ["", ""]

    wb = openpyxl.load_workbook(io.BytesIO(client.get("/export.xlsx?year=2026").content))
    ws = wb.active
    assert [c.value for c in ws[1]][4:6] == ["Beginstand", "Eindstand"]
    assert [c.value for c in ws[2]][4:6] == [45312, 45342]


def test_export_reimports_with_readings(client):
    """The tax-year export is itself importable, odometer readings included."""
    storage = main.app.state.storage
    storage.create_trip(_trip("2026-03-02T08:00:00", 45312, 45342, 30, classification=BUSINESS,
                              start_city="Teststad", end_city="Voorbeelddorp"))
    result = parse_workbook(client.get("/export.xlsx?year=2026").content)
    [trip] = result.trips
    assert (trip.start_odo, trip.end_odo, trip.km) == (45312, 45342, 30)
    assert trip.classification == BUSINESS and trip.license_plate == PLATE
