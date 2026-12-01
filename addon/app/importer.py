"""Import trips from Excel kilometerregistratie workbooks.

Columns are found by their header text, not by position, so two layouts work:

* The original ritregistratie workbook, sheet ``Kilometer Registratie``:
  B1 license plate (``Kenteken``), B2 year (``Periode``), header row 6, data from
  row 7 with e.g. ``Datum``, ``Beginstand KM``, ``Eindstand KM``, ``Van - Naar``,
  ``Karakter Rit (Z/P)``, ``Opmerkingen``.
* The app's own tax-year export (``Ritten <jaar>``): header row 1 with ``Datum``,
  ``Kenteken``, ``Van``, ``Naar``, ``Beginstand``, ``Eindstand``, ``Km``, ``Type``,
  ``Notitie``.

Odometer readings (begin-/eindstand) are read when such a column exists and are
``None`` otherwise. km is ``eindstand - beginstand`` when both readings are present,
else the value of a ``Km`` column; a row with neither is skipped.

The parser tolerates messy Van-Naar formats (stray dots, trailing spaces,
missing separators).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict, field
from datetime import datetime
from io import BytesIO
from typing import Optional

import openpyxl

from .storage import BUSINESS, PRIVATE

LEGACY_SHEET = "Kilometer Registratie"
_HEADER_SCAN_ROWS = 10

# Column positions (1-indexed) of the legacy workbook, used only when its header
# row cannot be recognised.
_LEGACY_COLUMNS = {
    "date": 1, "start_odo": 3, "end_odo": 4, "van_naar": 5,
    "classification": 8, "note": 9,
}
_LEGACY_HEADER_ROW = 6


@dataclass
class ParsedTrip:
    date: str  # ISO-8601 date, e.g. "2026-04-24"
    km: float
    start_city: str
    end_city: str
    classification: str  # BUSINESS or PRIVATE
    license_plate: str
    note: Optional[str] = None
    start_odo: Optional[float] = None
    end_odo: Optional[float] = None
    raw_row: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ImportResult:
    plate: str
    year: int
    trips: list[ParsedTrip] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped: int = 0


def _norm(value) -> str:
    """Lower-case header text with punctuation folded to single spaces."""
    text = str(value or "").lower().replace("é", "e")
    return " ".join(re.sub(r"[^a-z0-9/]+", " ", text).split())


def _column_role(header) -> Optional[str]:
    """Map a header cell to the field it holds, or None when it is not used."""
    h = _norm(header)
    if not h:
        return None
    words = set(h.replace("/", " ").split())
    is_reading = "stand" in h or "teller" in h
    if "beginstand" in h or (is_reading and words & {"begin", "vertrek", "start"}):
        return "start_odo"
    if "eindstand" in h or (is_reading and words & {"eind", "aankomst", "einde"}):
        return "end_odo"
    if h == "datum":
        return "date"
    if h in ("km", "kilometers", "gereden km", "gereden kilometers", "aantal km", "afstand"):
        return "km"
    if h in ("van naar", "van/naar"):
        return "van_naar"
    if h == "van":
        return "van"
    if h == "naar":
        return "naar"
    if h.startswith("karakter") or h in ("type", "zakelijk/prive"):
        return "classification"
    if h == "kenteken":
        return "plate"
    if h in ("opmerkingen", "opmerking", "notitie", "notities"):
        return "note"
    return None


def _find_header(ws) -> Optional[tuple[int, dict[str, int]]]:
    """Locate the header row (the one with a ``Datum`` column) in the first rows."""
    for row_idx in range(1, min(ws.max_row, _HEADER_SCAN_ROWS) + 1):
        columns: dict[str, int] = {}
        for col_idx in range(1, ws.max_column + 1):
            role = _column_role(ws.cell(row_idx, col_idx).value)
            if role and role not in columns:
                columns[role] = col_idx
        if "date" in columns and (
            {"km", "end_odo"} & columns.keys()
        ):
            return row_idx, columns
    return None


def _split_van_naar(value: Optional[str]) -> tuple[str, str]:
    """Split 'City - City' into (start_city, end_city), handling stray dots and spaces."""
    if not value or not str(value).strip():
        return ("onbekend", "onbekend")

    cleaned = str(value).strip()
    # Remove stray dots before/after the separator (e.g. "Zwolle.- Enschede")
    cleaned = re.sub(r"\.\s*-\s*", " - ", cleaned)
    cleaned = re.sub(r"\s*-\.\s*", " - ", cleaned)

    parts = [p.strip() for p in cleaned.split("-", maxsplit=1)]
    if len(parts) == 2 and parts[0] and parts[1]:
        return (parts[0], parts[1])
    elif len(parts) == 1 and parts[0]:
        return (parts[0], parts[0])
    return ("onbekend", "onbekend")


def _parse_classification(value: Optional[str]) -> str:
    if isinstance(value, str) and value.strip().lower() in ("z", "zakelijk", "business"):
        return BUSINESS
    return PRIVATE


def _to_number(value) -> Optional[float]:
    """Cell value as float; None when empty. Accepts Dutch text like '45.312' or '12,5'.

    Raises ValueError for text that is not a number.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(" ", "")
    if not text:
        return None
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", text):
        text = text.replace(".", "")
    return float(text.replace(",", "."))


def _parse_date(value) -> Optional[str]:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, str):
        text = value.strip()
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return None


def _clean_text(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_workbook(file_bytes: bytes) -> ImportResult:
    """Parse an Excel kilometerregistratie workbook and return structured trip data."""
    wb = openpyxl.load_workbook(BytesIO(file_bytes), data_only=True)

    # Prefer the legacy sheet, then any sheet whose header row we recognise.
    sheets = sorted(wb.worksheets, key=lambda s: s.title != LEGACY_SHEET)
    ws, header = None, None
    for candidate in sheets:
        header = _find_header(candidate)
        if header:
            ws = candidate
            break
    if ws is None and LEGACY_SHEET in wb.sheetnames:
        ws, header = wb[LEGACY_SHEET], (_LEGACY_HEADER_ROW, dict(_LEGACY_COLUMNS))
    if ws is None:
        return ImportResult(
            plate="",
            year=0,
            warnings=[
                "Geen werkblad met een ritregistratie gevonden "
                "(verwacht een kopregel met Datum en Km of Eindstand)."
            ],
        )
    header_row, cols = header

    def cell(row_idx: int, role: str):
        col = cols.get(role)
        return ws.cell(row_idx, col).value if col else None

    # Workbook-level metadata (legacy layout): B1 plate, B2 year.
    sheet_plate, year = "", None
    if header_row > 2:
        if _norm(ws.cell(1, 1).value) == "kenteken":
            sheet_plate = str(ws.cell(1, 2).value or "").strip()
        try:
            year_raw = ws.cell(2, 2).value
            year = int(float(year_raw)) if year_raw else None
        except (ValueError, TypeError):
            year = None

    result = ImportResult(plate=sheet_plate, year=year or 0)

    for row_idx in range(header_row + 1, ws.max_row + 1):
        datum = cell(row_idx, "date")
        if datum is None:
            continue  # empty row or formula-only row

        date_str = _parse_date(datum)
        if date_str is None:
            if isinstance(datum, str) and not re.search(r"\d", datum):
                continue  # a label such as the export's "Totaal privé (km)" footer
            result.warnings.append(f"Rij {row_idx}: ongeldig datumformaat '{datum}', overgeslagen.")
            result.skipped += 1
            continue

        try:
            start_odo = _to_number(cell(row_idx, "start_odo"))
            end_odo = _to_number(cell(row_idx, "end_odo"))
            km_value = _to_number(cell(row_idx, "km"))
        except (ValueError, TypeError):
            result.warnings.append(f"Rij {row_idx}: ongeldige km of km-tellerstand, overgeslagen.")
            result.skipped += 1
            continue

        if start_odo is not None and end_odo is not None:
            km = round(end_odo - start_odo, 1)
            if km <= 0:
                result.warnings.append(
                    f"Rij {row_idx}: eindstand niet hoger dan beginstand ({km} km), overgeslagen."
                )
                result.skipped += 1
                continue
        elif km_value is not None:
            km = round(km_value, 1)
        else:
            result.warnings.append(
                f"Rij {row_idx}: geen eindstand of km, overgeslagen."
            )
            result.skipped += 1
            continue

        if "van_naar" in cols:
            start_city, end_city = _split_van_naar(cell(row_idx, "van_naar"))
        else:
            start_city = _clean_text(cell(row_idx, "van")) or "onbekend"
            end_city = _clean_text(cell(row_idx, "naar")) or "onbekend"

        result.trips.append(ParsedTrip(
            date=date_str,
            km=km,
            start_city=start_city,
            end_city=end_city,
            classification=_parse_classification(cell(row_idx, "classification")),
            license_plate=_clean_text(cell(row_idx, "plate")) or sheet_plate,
            note=_clean_text(cell(row_idx, "note")),
            start_odo=start_odo,
            end_odo=end_odo,
            raw_row=row_idx,
        ))

    if not result.year:
        result.year = int(result.trips[0].date[:4]) if result.trips else datetime.now().year
    if not result.plate and result.trips:
        result.plate = result.trips[0].license_plate
    return result
