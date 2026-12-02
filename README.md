# Kilometerregistratie — werk/privé rittenregistratie

Service that tracks the mileage of lease cars by listening to Home Assistant
ignition-state events, and classifies each trip as **business** (zakelijk) or
**private** (privé). Keeps a running total of private kilometers against a yearly
budget (default 500 km/year, combined across all cars) and offers a web UI to
review, correct, import, and manually add trips.

## Features

- **Auto-capture**: subscribes to HA ignition events via WebSocket, snapshots
  odometer + GPS at trip start/end, computes km, classifies.
- **City names**: reverse-geocodes lat/lon via OSM Nominatim for auto-captured
  trips; imported/manual trips carry cities directly.
- **Excel import**: upload existing ritregistratie workbooks (.xlsx) to bulk-import
  historical trips from previous cars. Dedup guards prevent double-imports.
- **Manual add/remove**: add past trips by hand, delete any trip from the UI.
- **Odometer readings (begin-/eindstand)**: every trip shows the odometer at
  departure and arrival (`start_odo` / `end_odo`, `-` when unknown). Auto trips fill
  them from the odometer snapshots, imports read Beginstand/Eindstand columns when
  present, and manual/inline edits accept them; with both readings km is
  `eind − begin` (an end below the start is refused). A reading that does not match
  the previous trip's end reading for the same plate is flagged as a gap. The
  tax-year export includes both columns.
- **License plate per trip**: each trip records which car it belongs to. The plate
  comes from the import file or the current config setting for auto/manual trips.
- **Per-plate breakdown**: the private-km gauge shows a combined total across all
  cars, with a per-plate breakdown underneath.
- **Work zones on coordinates**: whether a trip starts or ends at work is decided
  from the GPS coordinates against each zone's latitude/longitude/radius in HA
  (haversine), plus every zone HA lists in the tracker's `in_zones`. After
  ignition-off the tracker is polled (up to `position_wait_seconds`) until it
  reports the parked position, because the Mercedes cloud updates GPS later than
  the ignition. When the start snapshot is already on the road, the end position
  of the previous trip (where the car was parked) counts for the start.
- **Charging rule**: a trip is also business ("bij laden") when, shortly before the
  start (`charging_before_start_minutes`) or shortly after the end
  (`charging_after_end_minutes`), HA's history shows **charging active** OR the
  **charging cable plugged in** (so a charger where the battery was already full
  also counts). Sources, each optional (empty = off):
  - `charging_active_entity` (mbapi2020 `chargingactive` binary_sensor): raw state
    `on` counts; `off` / `unavailable` / `unknown` do not. The HA UI shows these
    translated ("Opladen" / "Niet aan het opladen" / "Niet beschikbaar").
  - `charge_coupler_entity` (mbapi2020 `chargeinletcoupler` sensor): raw states
    `plugged` and `vehicle plugged` count (case-insensitive); `vehicle not plugged`,
    `defect`, `unknown`, `unavailable` do not. Source: mbapi2020
    `custom_components/mbapi2020/client.py`, `_get_car_values_handle_chargeinletcoupler`.
  - `charging_entity` (optional, legacy): a charging power sensor (> 0 counts) or a
    binary_sensor (`on`).

  Such a trip gets the note `bij laden`, appended to an existing note.
  Alternatively list fixed charger zones in `charging_zones`.
- **Re-check work zones**: the button "Werkzones opnieuw controleren" (or
  `POST /api/trips/reclassify`) re-checks private auto trips without manual
  override against the work zones using their stored coordinates. It only turns
  private into business and never touches existing trips on its own.
- **Classification override**: one-click toggle between Zakelijk / Privé; manual
  override always wins over the auto-classifier.
- **JSON API**: `GET /api/trips`, `GET /api/summary`, `PATCH /api/trips/{id}`,
  `DELETE /api/trips/{id}`, `POST /api/trips`, `POST /api/import`,
  `POST /api/trips/reclassify`. Trips carry
  `start_odo` / `end_odo` (km, nullable); `POST` and `PATCH` accept them.

## How it works

1. The car is integrated into Home Assistant via the
   [mbapi2020](https://github.com/ReneNulschDE/mbapi2020) custom component.
2. This service subscribes to HA's WebSocket event stream and watches the
   configured ignition entity.
   - `0 → non-zero` = **trip start** → snapshot odometer + location + zone + city.
   - `non-zero → 0` = **trip end** → snapshot again, compute km, store a
     provisional classification. A background step then waits for the parked
     position and the charging window and classifies definitively.
3. **Classification rule**: a trip is `business` if the **start OR end point lies
   in a work zone**, or if the car was **charging** around the start or end (note
   `bij laden`). Everything else is `private`. Manual override always wins. The
   log (INFO) says per trip why it became business or private, without coordinates.
4. The web UI lists trips, shows a private-km-vs-budget gauge (with per-plate
   breakdown), and lets you flip the classification, edit notes, add/delete trips,
   and import Excel files.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `IGNITION_ENTITY` | `sensor.kzb_38_l_ignition_state` | trip trigger |
| `ODOMETER_ENTITY` | `sensor.kzb_38_l_odometer` | mileage source |
| `TRACKER_ENTITY` | `device_tracker.kzb_38_l_device_tracker` | location source |
| `WORK_ZONES` | `zone.werk` | comma-separated zones treated as "work" |
| `PRIVATE_KM_BUDGET` | `500` | yearly private-km limit |
| `LICENSE_PLATE` | `KZB-38-L` | current car's plate (for auto/manual trips) |
| `MIN_TRIP_KM` | `0.5` | ignore odometer deltas below this (noise) |
| `CHARGING_ACTIVE_ENTITY` | `binary_sensor.kzb_38_l_charging_active` | charging active (`on` counts); empty = off |
| `CHARGE_COUPLER_ENTITY` | `sensor.kzb_38_l_charge_inlet_coupler` | charge inlet coupler (`plugged` / `vehicle plugged` count); empty = off |
| `CHARGING_ENTITY` | (empty) | optional extra source: charging power sensor (> 0) or binary_sensor `on`; empty = off |
| `CHARGING_BEFORE_START_MINUTES` | `15` | charging up to this long before the start counts |
| `CHARGING_AFTER_END_MINUTES` | `10` | charging starting within this long after the end counts |
| `CHARGING_ZONES` | (empty) | comma-separated zones of fixed chargers, counted as charging |
| `POSITION_WAIT_SECONDS` | `120` | max wait after ignition-off for a fresh tracker position |
| `DB_PATH` | `./data/kilometers.db` | SQLite database path |

When running as a HA add-on, these are set via the add-on options in HA.

## Hosting

### As a Home Assistant add-on (recommended)

#### Install via Git repository

1. Push this repo to GitHub.
2. In HA: **Settings → Add-ons → Add-on Store → ⋮ → Repositories**, paste the
   repo URL, **Add**.
3. "Kilometerregistratie" appears → **Install** → **Start** → open from sidebar.

Updates: bump `version:` in `addon/config.yaml`, push, then **Update** in HA.

#### Install via local folder

Copy `addon/` to `/addons/kilometerregistratie/` on your HA host, then
**Store → ⋮ → Check for updates**.

### As a standalone container

```bash
cd addon && docker compose up -d --build
```

### Local dev

```bash
cd addon
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
uvicorn app.main:app --host 0.0.0.0 --port 8080
pytest
```
