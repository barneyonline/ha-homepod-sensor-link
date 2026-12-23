"""Optional HomeKit accessory metadata from the same authenticated climate sample."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal

from aiohomekit.model.characteristics import CharacteristicsTypes as Characteristic
from aiohomekit.model.services import ServicesTypes as Service
from aiohomekit.uuid import normalize_uuid

from .models import Data

_SENSOR_TYPES = {
    Characteristic.RELATIVE_HUMIDITY_CURRENT: "humidity",
    Characteristic.TEMPERATURE_CURRENT: "temperature",
}
type _Field = Literal["firmware", "hardware", "temperature_active", "humidity_active"]
_FIELDS: dict[tuple[str, str], tuple[_Field, str | None]] = {
    (Service.ACCESSORY_INFORMATION, Characteristic.FIRMWARE_REVISION): ("firmware", None),
    (Service.ACCESSORY_INFORMATION, Characteristic.HARDWARE_REVISION): ("hardware", None),
    (Service.TEMPERATURE_SENSOR, Characteristic.STATUS_ACTIVE): ("temperature_active", "temperature"),
    (Service.HUMIDITY_SENSOR, Characteristic.STATUS_ACTIVE): ("humidity_active", "humidity"),
}
_REVISION = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,5}){0,3}")


@dataclass(frozen=True)
class AccessoryInfo:
    firmware: str | None = None
    hardware: str | None = None
    temperature_active: bool | None = None
    humidity_active: bool | None = None

    @property
    def activity(self) -> dict[str, bool | None]:
        return {"temperature_active": self.temperature_active, "humidity_active": self.humidity_active}


class ClimateSample(dict[str, float]):
    """Keep optional diagnostics outside the two mandatory measurement keys."""

    def __init__(self, values: dict[str, float], info: AccessoryInfo) -> None:
        super().__init__(values)
        self.info = info


def _revision(value: object) -> str | None:
    return value if isinstance(value, str) and _REVISION.fullmatch(value) else None


def _active(value: object) -> bool | None:
    return bool(value) if type(value) in (bool, int) and value in (0, 1) else None


def parse_inventory(accessories: list[Data]) -> tuple[dict[tuple[int, int], str], AccessoryInfo]:
    """Find required measurements and optional metadata in the same inventory pass."""
    measurements = {}
    candidates: dict[_Field, list[Data]] = {}
    for accessory in accessories:
        aid = accessory.get("aid")
        has_measurements = False
        accessory_fields: list[tuple[_Field, Data]] = []
        for service in accessory["services"]:
            try:
                service_type = normalize_uuid(service.get("type") or "")
            except (ValueError, TypeError, AttributeError):
                # Missing service metadata must not hide required characteristics.
                service_type = ""
            service_measurements = set()
            service_fields: list[tuple[_Field, str | None, Data]] = []
            for row in service["characteristics"]:
                characteristic = normalize_uuid(row["type"])
                kind = _SENSOR_TYPES.get(characteristic)
                if kind is not None and "pr" in row.get("perms", []):
                    measurements[(accessory["aid"], row["iid"])] = kind
                    service_measurements.add(kind)
                    has_measurements = True
                match = _FIELDS.get((service_type, characteristic))
                if match and isinstance(row.get("perms"), list) and "pr" in row["perms"]:
                    service_fields.append((*match, row))
            for field, measurement, row in service_fields:
                if measurement is None or measurement in service_measurements:
                    accessory_fields.append((field, row))
        if type(aid) is not int or not has_measurements:
            continue
        for field, row in accessory_fields:
            iid = row.get("iid")
            if type(iid) is int and iid > 0 and (aid, iid) not in measurements:
                candidates.setdefault(field, []).append(row)
    values = {
        field: matches[0].get("value")
        for field, matches in candidates.items()
        if len(matches) == 1 and matches[0].get("status", 0) == 0
    }
    return measurements, AccessoryInfo(
        firmware=_revision(values.get("firmware")),
        hardware=_revision(values.get("hardware")),
        temperature_active=_active(values.get("temperature_active")),
        humidity_active=_active(values.get("humidity_active")),
    )
