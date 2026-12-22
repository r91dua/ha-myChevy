"""Vehicle readings and their fetch times, with a local cache format."""

from dataclasses import asdict, dataclass, field
from typing import Any

from homeassistant.util import dt as dt_util

from .http import CloudError
from .telemetry import FIELD_NAME, Scalar, VehicleHealth, diagnostic_name, number, scalar
from .vehicle import Command, ControlSupport, Metrics


@dataclass
class Snapshot:
    metrics: Metrics | None = None
    health: VehicleHealth = field(default_factory=VehicleHealth)
    capability: ControlSupport = field(default_factory=ControlSupport)
    errors: dict[str, str] = field(default_factory=dict)
    completed_reads: int = 0
    fetched_at: dict[str, str] = field(default_factory=dict)
    cached_sources: set[str] = field(default_factory=set)
    ev_from_push: bool = False

    def freshness(self, source: str) -> dict[str, Scalar]:
        if source not in self.fetched_at:
            return {}
        attributes = {"fetched_at": self.fetched_at[source], "cached": source in self.cached_sources}
        if source == "charging" and self.ev_from_push:
            attributes["source"] = "push"
        return attributes

    def as_cache(self) -> dict[str, Any]:
        data: dict[str, Any] = {"fetched_at": self.fetched_at}
        if self.metrics is not None:
            record = dict(self.metrics.extra)
            if self.metrics.location is not None:
                record["lat"], record["lng"] = self.metrics.location
            data["charging"] = record
            if self.ev_from_push:
                data["ev_from_push"] = True
        if "health" in self.fetched_at:
            data["health"] = asdict(self.health)
        if "controls" in self.fetched_at:
            data["controls"] = asdict(self.capability)
        return data

    @classmethod
    def from_cache(cls, data: Any, *, include_ev: bool) -> "Snapshot | None":
        if not isinstance(data, dict) or not isinstance(timestamps := data.get("fetched_at"), dict):
            return None

        snapshot = cls()
        for source in ("charging", "health", "controls"):
            if source == "charging" and not include_ev:
                continue
            record, stamp = data.get(source), timestamps.get(source)
            if not isinstance(record, dict) or not isinstance(stamp, str):
                continue
            try:
                timestamp = dt_util.parse_datetime(stamp)
                if timestamp is None or timestamp.tzinfo is None:
                    continue
                if source == "charging":
                    snapshot.metrics = Metrics.from_record(record)
                    snapshot.ev_from_push = data.get("ev_from_push") is True
                elif source == "health":
                    if not all(isinstance(record.get(key), dict) for key in ("readings", "groups", "fields")):
                        continue
                    snapshot.health = VehicleHealth(
                        {key: value for key, raw in record["readings"].items() if (value := number(raw)) is not None},
                        _cached_diagnostics(record["groups"]),
                        _cached_diagnostics(record["fields"]),
                    )
                else:
                    controls, advertised = record.get("controls"), record.get("advertised")
                    if not isinstance(controls, dict) or not isinstance(advertised, dict):
                        continue
                    unsupported = record.get("unsupported_routes", [])
                    legacy = record.get("legacy_actions", [])
                    snapshot.capability = ControlSupport(
                        {command: status for command in Command if isinstance(status := controls.get(command.value), str)},
                        {name: status for name, status in advertised.items() if FIELD_NAME.fullmatch(name) and isinstance(status, str)},
                        tuple(name for name in unsupported if isinstance(name, str) and FIELD_NAME.fullmatch(name))
                        if isinstance(unsupported, (list, tuple)) else (),
                        tuple(command for command in Command if command.value in legacy)
                        if isinstance(legacy, (list, tuple)) else (),
                    )
            except (ValueError, CloudError):
                continue
            snapshot.fetched_at[source] = timestamp.isoformat()
        snapshot.cached_sources = set(snapshot.fetched_at)
        return snapshot if snapshot.cached_sources else None


def _cached_diagnostics(records: dict[str, Any]) -> dict[str, dict[str, Scalar]]:
    return {
        name: {
            key: value for key in ("value", "uom", "status", "statusColor", "cts")
            if (value := scalar(row.get(key))) is not None
        }
        for name, row in records.items()
        if isinstance(row, dict) and isinstance(name, str)
        and all(diagnostic_name(part) for part in name.split("/"))
    }
