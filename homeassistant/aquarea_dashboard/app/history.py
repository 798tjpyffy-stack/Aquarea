"""CSV history of key heat pump values."""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import io
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Iterator

_LOGGER = logging.getLogger("aquarea_web.history")

FIELDS = [
    "timestamp",
    "device_id",
    "device_name",
    "operation_status",
    "pump_duty",
    "direction",
    "defrost",
    "outdoor_temperature",
    "zone1_water_temperature",
    "zone1_target_temperature",
    "zone1_heat_shift",
    "energy_today_kwh",
    "source",
    "quiet_mode",
    "outdoor_humidity",
]
NUMERIC_FIELDS = {
    "outdoor_temperature",
    "zone1_water_temperature",
    "zone1_target_temperature",
    "zone1_heat_shift",
    "energy_today_kwh",
    "quiet_mode",
    "outdoor_humidity",
}
# Home Assistant sensors are stored in extra columns named "ha:<entity_id>".
HA_PREFIX = "ha:"
TEMPERATURE_UNITS = ("°C", "°F")


def _enum_name(value: Any) -> Any:
    if isinstance(value, dict) and "name" in value:
        return value["name"]
    return value


def _on_off(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, int):
        return value
    return {0: "OFF", 1: "ON"}.get(value, value)


def _usable(block: Any) -> dict | None:
    return block if isinstance(block, dict) and block and "error" not in block else None


def extract_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per device, from live status or (fallback) the raw device list."""
    rows = []
    ha_values = {
        f"{HA_PREFIX}{s['entity_id']}": s.get("value")
        for s in (report.get("ha_sensors") or {}).get("sensors") or []
        if isinstance(s, dict) and s.get("entity_id") and s.get("unit") in TEMPERATURE_UNITS
    }
    for dev in report.get("devices", []):
        info = dev.get("info", {})
        row = {
            "timestamp": report["generated_at"],
            "device_id": info.get("device_id"),
            "device_name": info.get("name"),
            "outdoor_humidity": report.get("outdoor_humidity"),
        }
        status = _usable(dev.get("status"))
        raw = _usable(dev.get("raw_device_list_entry"))
        if status:
            zones = status.get("zones") or []
            zone1 = next((z for z in zones if z.get("zone_id") == 1), {})
            zone0 = zones[0] if zones and isinstance(zones[0], dict) else {}
            extra = dev.get("status_extra") or {}
            defrost = _on_off(extra.get("defrost"))
            if defrost is None:
                mode_status = _enum_name(status.get("device_status"))
                defrost = {"DEFROST": "ON", "NORMAL": "OFF"}.get(mode_status)
            row |= {
                "operation_status": _enum_name(zone0.get("operation_status")),
                "pump_duty": _enum_name(status.get("pump_duty")),
                "direction": _enum_name(status.get("direction")),
                "defrost": defrost,
                "outdoor_temperature": status.get("temperature_outdoor"),
                "zone1_water_temperature": zone1.get("temperature"),
                "zone1_target_temperature": (dev.get("water_target") or {}).get("target"),
                "zone1_heat_shift": (dev.get("water_target") or {}).get("shift"),
                "source": "status",
                "quiet_mode": (status.get("quiet_mode") or {}).get("value"),
            }
        elif raw:
            zones = raw.get("zoneStatus") or []
            zone1 = next((z for z in zones if isinstance(z, dict) and z.get("zoneId") == 1), {})
            zone0 = zones[0] if zones and isinstance(zones[0], dict) else {}
            row |= {
                "operation_status": _on_off(zone0.get("operationStatus")),
                "pump_duty": _on_off(raw.get("pumpDuty")),
                "outdoor_temperature": raw.get("outdoorNow"),
                "zone1_water_temperature": zone1.get("temperatureNow"),
                "source": "device_list",
            }
        else:
            continue
        if row["outdoor_temperature"] is None:
            # Fallback: latest hourly outdoor value from today's energy data
            items = (dev.get("consumption") or {}).get("day", {}).get("items") or []
            temps = [i.get("outdoor_temp") for i in items if isinstance(i.get("outdoor_temp"), (int, float))]
            if temps:
                row["outdoor_temperature"] = temps[-1]
        day = (dev.get("consumption") or {}).get("day") or {}
        items = day.get("items") or []
        if items and not day.get("error"):
            # Sum of today's hourly values; the cloud updates it in steps (~15 min)
            row["energy_today_kwh"] = round(
                sum(v for i in items if isinstance(v := i.get("total_consumption"), (int, float))), 3
            )
        row |= ha_values
        rows.append(row)
    return rows


def _header(path: Path) -> list[str]:
    with path.open(newline="", encoding="utf-8") as fh:
        return next(csv.reader(fh), [])


def _csv_rows(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if None in row:
                raise ValueError("a row has more values than the header")
            yield row


def _fsync(path: Path) -> None:
    with path.open("rb+") as fh:
        os.fsync(fh.fileno())


def _migrate_header(path: Path, old_fields: list[str], fields: list[str]) -> None:
    """Rewrite an existing CSV with the columns fields (missing values stay empty).
    The old file is kept as <name>.bak-<time>; it is only replaced once every value
    has been read back from the new one. Raises with the old file untouched."""
    if len(set(old_fields)) != len(old_fields) or not set(old_fields) <= set(fields):
        raise ValueError("duplicate or unknown columns")
    backup = path.with_name(f"{path.name}.bak-{dt.datetime.now():%Y%m%d-%H%M%S}")
    if backup.exists():
        raise FileExistsError(f"{backup.name} exists")
    tmp, backup_tmp = path.with_name(path.name + ".tmp"), path.with_name(path.name + ".bak.tmp")
    try:
        shutil.copyfile(path, backup_tmp)
        _fsync(backup_tmp)
        if backup_tmp.stat().st_size != path.stat().st_size:
            raise ValueError("backup incomplete")
        backup_tmp.rename(backup)
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(_csv_rows(path))
        _fsync(tmp)
        for old, new in zip(_csv_rows(path), _csv_rows(tmp), strict=True):
            if any((old[f] or "") != new[f] for f in old_fields):
                raise ValueError("rewritten values differ")
        tmp.replace(path)
    except Exception:
        for leftover in (tmp, backup_tmp, backup):
            with contextlib.suppress(OSError):
                leftover.unlink(missing_ok=True)
        raise
    _LOGGER.warning("History columns changed, previous file kept as %s", backup.name)


# failed rewrites (path, columns), not tried again until a restart
_migration_failed: set[tuple[Path, tuple[str, ...]]] = set()


def append_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    """Append rows; columns this version does not know are kept. If new columns cannot
    be added, the rows are stored with the existing ones."""
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _header(path) if path.exists() else []
    new_file = not existing
    ha_fields = {k for k in [*existing, *(k for row in rows for k in row)] if k.startswith(HA_PREFIX)}
    other = [f for f in existing if f not in FIELDS and f not in ha_fields]
    fields = FIELDS + other + sorted(ha_fields)
    if not new_file and fields != existing:
        key = (path, tuple(fields))
        if key not in _migration_failed:
            try:
                _migrate_header(path, existing, fields)
            except (OSError, ValueError, csv.Error) as ex:
                _migration_failed.add(key)
                _LOGGER.error("Could not add history columns, keeping the existing ones: %s", ex)
        if key in _migration_failed:
            fields = existing
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new_file:
            writer.writeheader()
        writer.writerows({k: ("" if v is None else v) for k, v in row.items()} for row in rows)


def _to_float(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def count_rising_edges(rows: list[dict[str, Any]], key: str, on: str = "ON") -> int:
    """Count OFF->ON transitions of a column (rows in chronological order).
    Rows without a value keep the previous state."""
    count, previous = 0, False
    for row in rows:
        value = row.get(key)
        if value in (None, ""):
            continue
        current = str(value).upper() == on
        if current and not previous:
            count += 1
        previous = current
    return count


def _offset_near(path: Path, first: int, since: dt.datetime) -> int:
    """Byte offset of a row before since (rows are chronological; a day of margin for
    clock changes), so that recent rows are read without parsing the whole file."""
    since -= dt.timedelta(days=1)
    with path.open("rb") as fh:
        lo, hi = first, os.fstat(fh.fileno()).st_size
        while hi - lo > 65536:
            mid = (lo + hi) // 2
            fh.seek(mid)
            fh.readline()  # rest of a row
            ts = None
            while ts is None and (line := fh.readline()):
                with contextlib.suppress(ValueError):
                    ts = dt.datetime.fromisoformat(line.split(b",", 1)[0].decode("utf-8", "replace"))
            if ts is not None and ts < since:
                lo = mid
            else:
                hi = mid
        if lo == first:
            return first
        fh.seek(lo)
        fh.readline()
        return fh.tell()


def read_rows(
    path: Path, since: dt.datetime | None = None, device_id: str | None = None
) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    result = []
    with path.open("rb") as raw:
        fields = next(csv.reader([raw.readline().decode("utf-8")]), [])
        if since and fields[:1] == ["timestamp"]:
            raw.seek(_offset_near(path, raw.tell(), since))
        for row in csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", newline=""), fieldnames=fields):
            try:
                ts = dt.datetime.fromisoformat(row["timestamp"])
            except (KeyError, ValueError):
                continue
            if since and ts < since:
                continue
            if device_id and row.get("device_id") != device_id:
                continue
            for key in NUMERIC_FIELDS:
                row[key] = _to_float(row.get(key))
            for key in [k for k in row if k and k.startswith(HA_PREFIX)]:
                row[key] = _to_float(row[key])
            result.append(row)
    return result
