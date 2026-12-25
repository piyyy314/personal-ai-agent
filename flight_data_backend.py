#!/usr/bin/env python3
"""
Flight data ingestion, normalization, and analytics backend.

Architecture note
-----------------
This module uses a **process-local, in-memory** store.  In a multi-replica
deployment (e.g. Kubernetes with >1 pod) data written to one pod is NOT visible
to other pods.  This is intentional for the current single-node / dev topology;
switch to a shared-storage backend (Redis, database) before scaling out.
"""
import hashlib
import hmac
import json
import math
from datetime import datetime, timezone
from threading import Lock
from typing import Dict, Iterable, List, Optional


# ---------------------------------------------------------------------------
# Limits (bounded in-memory growth)
# ---------------------------------------------------------------------------

MAX_FLIGHTS = 10_000          # maximum number of distinct flight records kept
MAX_POINTS_PER_FLIGHT = 5_000 # maximum normalised telemetry points per flight


# ---------------------------------------------------------------------------
# Unit-conversion constants
# ---------------------------------------------------------------------------

EARTH_RADIUS_NM = 3440.065
FEET_PER_METER = 3.28084
KNOTS_PER_KMH = 0.539957
KNOTS_PER_MPH = 0.868976
FPM_PER_MPS = 196.850394
LOW_OBSERVABILITY_INDEX = 0.35
NORMAL_OBSERVABILITY_INDEX = 0.8
HIGH_SPEED_THRESHOLD_KTS = 450
LOW_ALTITUDE_THRESHOLD_FT = 10000


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _parse_timestamp(value: str) -> datetime:
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _isoformat_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _convert_altitude(value: float, unit: str) -> float:
    if unit == "m":
        return value * FEET_PER_METER
    return value


def _convert_speed(value: float, unit: str) -> float:
    if unit == "kmh":
        return value * KNOTS_PER_KMH
    if unit == "mph":
        return value * KNOTS_PER_MPH
    return value


def _convert_vertical_rate(value: float, unit: str) -> float:
    if unit == "mps":
        return value * FPM_PER_MPS
    return value


def _haversine_nm(
    start_lat: float, start_lon: float, end_lat: float, end_lon: float
) -> float:
    start_lat_rad = math.radians(start_lat)
    start_lon_rad = math.radians(start_lon)
    end_lat_rad = math.radians(end_lat)
    end_lon_rad = math.radians(end_lon)
    delta_lat = end_lat_rad - start_lat_rad
    delta_lon = end_lon_rad - start_lon_rad
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(start_lat_rad)
        * math.cos(end_lat_rad)
        * math.sin(delta_lon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_NM * math.asin(math.sqrt(haversine))


def _mask_identifier(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    if len(value) <= 3:
        return "*" * len(value)
    return "*" * (len(value) - 3) + value[-3:]


def _normalize_point(point: Dict[str, object], previous: Optional[Dict[str, object]]) -> Dict[str, object]:
    timestamp = _parse_timestamp(str(point["timestamp"]))
    latitude = float(point["latitude"])
    longitude = float(point["longitude"])
    altitude_ft = _convert_altitude(
        float(point["altitude"]), str(point.get("altitude_unit", "ft")).lower()
    )
    speed_kts = _convert_speed(
        float(point["speed"]), str(point.get("speed_unit", "kts")).lower()
    )
    heading_deg = float(point["heading"]) % 360
    transponder = str(point.get("transponder", "unknown")).lower()
    signature = point.get("signature")
    signature_score = None if signature is None else min(max(float(signature), 0.0), 1.0)

    vertical_rate = point.get("vertical_rate")
    if vertical_rate is not None:
        vertical_rate_fpm = _convert_vertical_rate(
            float(vertical_rate), str(point.get("vertical_rate_unit", "fpm")).lower()
        )
    elif previous:
        previous_timestamp = _parse_timestamp(str(previous["timestamp"]))
        elapsed_seconds = (timestamp - previous_timestamp).total_seconds()
        if elapsed_seconds > 0:
            vertical_rate_fpm = (
                (altitude_ft - float(previous["altitude_ft"])) / elapsed_seconds
            ) * 60
        else:
            vertical_rate_fpm = 0.0
    else:
        vertical_rate_fpm = 0.0

    return {
        "timestamp": _isoformat_utc(timestamp),
        "latitude": round(latitude, 6),
        "longitude": round(longitude, 6),
        "altitude_ft": round(altitude_ft, 2),
        "speed_kts": round(speed_kts, 2),
        "heading_deg": round(heading_deg, 2),
        "vertical_rate_fpm": round(vertical_rate_fpm, 2),
        "transponder": transponder,
        "signature_score": signature_score,
        "source": str(point.get("source", "unknown")),
    }


def _visibility_profile(points: Iterable[Dict[str, object]], stealth_mode: bool) -> Dict[str, object]:
    signatures = [
        float(point["signature_score"])
        for point in points
        if point.get("signature_score") is not None
    ]
    average_signature = round(sum(signatures) / len(signatures), 3) if signatures else None
    transponder_silent = any(point["transponder"] == "off" for point in points)
    observability_index = average_signature if average_signature is not None else (
        LOW_OBSERVABILITY_INDEX
        if stealth_mode or transponder_silent
        else NORMAL_OBSERVABILITY_INDEX
    )
    return {
        "stealth_mode": stealth_mode,
        "average_signature_score": average_signature,
        "observability_index": round(observability_index, 3),
        "transponder_silent": transponder_silent,
        "identifier_redacted": stealth_mode,
    }


def _build_analytics(points: List[Dict[str, object]], stealth_mode: bool) -> Dict[str, object]:
    total_distance_nm = 0.0
    for current, following in zip(points, points[1:]):
        total_distance_nm += _haversine_nm(
            float(current["latitude"]),
            float(current["longitude"]),
            float(following["latitude"]),
            float(following["longitude"]),
        )

    average_speed = sum(float(point["speed_kts"]) for point in points) / len(points)
    min_altitude = min(float(point["altitude_ft"]) for point in points)
    max_altitude = max(float(point["altitude_ft"]) for point in points)
    max_climb = max(float(point["vertical_rate_fpm"]) for point in points)
    min_climb = min(float(point["vertical_rate_fpm"]) for point in points)
    alert_flags = []

    if any(
        float(point["speed_kts"]) > HIGH_SPEED_THRESHOLD_KTS
        and float(point["altitude_ft"]) < LOW_ALTITUDE_THRESHOLD_FT
        for point in points
    ):
        alert_flags.append("high_speed_low_altitude")
    if any(point["transponder"] == "off" for point in points):
        alert_flags.append("transponder_silent")

    visibility = _visibility_profile(points, stealth_mode)
    if visibility["observability_index"] <= LOW_OBSERVABILITY_INDEX:
        alert_flags.append("low_observability_profile")

    return {
        "trajectory_overlay": {
            "samples": len(points),
            "total_distance_nm": round(total_distance_nm, 3),
            "bounding_box": {
                "min_latitude": min(float(point["latitude"]) for point in points),
                "max_latitude": max(float(point["latitude"]) for point in points),
                "min_longitude": min(float(point["longitude"]) for point in points),
                "max_longitude": max(float(point["longitude"]) for point in points),
            },
        },
        "performance_overlay": {
            "average_speed_kts": round(average_speed, 2),
            "min_altitude_ft": round(min_altitude, 2),
            "max_altitude_ft": round(max_altitude, 2),
            "max_climb_rate_fpm": round(max_climb, 2),
            "max_descent_rate_fpm": round(min_climb, 2),
        },
        "observability_overlay": visibility,
        "alert_overlay": alert_flags,
    }


def _serialize_point(point: Dict[str, object], stealth_mode: bool) -> Dict[str, object]:
    serialized = dict(point)
    if stealth_mode:
        serialized["latitude"] = round(float(serialized["latitude"]), 2)
        serialized["longitude"] = round(float(serialized["longitude"]), 2)
    return serialized


class FlightDataService:
    """Thread-safe, bounded in-memory flight data store with HMAC integrity."""

    def __init__(self, signing_key: str) -> None:
        if not signing_key:
            raise ValueError(
                "signing_key is required; set FLIGHT_DATA_SIGNING_KEY in the environment."
            )
        self._signing_key = signing_key.encode("utf-8")
        self._store: Dict[str, Dict[str, object]] = {}
        self._lock = Lock()

    def _integrity_hash(self, payload: Dict[str, object]) -> str:
        """Return an HMAC-SHA256 digest for the public snapshot."""
        serialized = json.dumps(
            payload, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hmac.new(self._signing_key, serialized, hashlib.sha256).hexdigest()

    def ingest(self, payload: Dict[str, object]) -> Dict[str, object]:
        """Normalize and store telemetry, returning a privacy-safe snapshot."""
        raw_points = list(payload.get("points") or [])
        if not raw_points:
            raise ValueError("points must include at least one sample")

        raw_points.sort(key=lambda point: _parse_timestamp(str(point["timestamp"])))
        stealth_mode = bool(payload.get("stealth_mode", False))
        normalized_points: List[Dict[str, object]] = []
        previous_point: Optional[Dict[str, object]] = None
        for point in raw_points:
            normalized = _normalize_point(point, previous_point)
            normalized_points.append(normalized)
            previous_point = normalized

        flight_id = str(payload["flight_id"])
        with self._lock:
            existing = self._store.get(flight_id)
            prior_points = (
                list(existing.get("normalized_points", [])) if existing else []
            )
            combined_points = (prior_points + normalized_points)[
                -MAX_POINTS_PER_FLIGHT:
            ]

            def value_or_existing(key: str) -> Optional[str]:
                value = payload.get(key)
                if value is None and existing is not None:
                    value = existing.get(key)
                return str(value) if value else None

            metadata_source = payload.get(
                "metadata", existing.get("metadata", {}) if existing else {}
            )
            metadata = {} if stealth_mode else dict(metadata_source or {})
            analytics = _build_analytics(combined_points, stealth_mode)
            latest_state = _serialize_point(combined_points[-1], stealth_mode)

            snapshot: Dict[str, object] = {
                "flight_id": flight_id,
                "callsign": value_or_existing("callsign"),
                "tail_number": value_or_existing("tail_number"),
                "aircraft_type": value_or_existing("aircraft_type"),
                "operator": value_or_existing("operator"),
                "stealth_mode": stealth_mode,
                "records_ingested": len(normalized_points),
                "latest_state": latest_state,
                "recent_track": [
                    _serialize_point(point, stealth_mode)
                    for point in combined_points[-10:]
                ],
                "analytics": analytics,
                "metadata": metadata,
            }

            # Redact identifiers before computing the integrity digest.
            if stealth_mode:
                snapshot["callsign"] = _mask_identifier(snapshot["callsign"])
                snapshot["tail_number"] = _mask_identifier(snapshot["tail_number"])

            snapshot["security"] = {
                "data_classification": "restricted" if stealth_mode else "internal",
                "integrity_hash": self._integrity_hash(snapshot),
                "identifier_redacted": stealth_mode,
            }

            if existing is None and len(self._store) >= MAX_FLIGHTS:
                oldest_key = next(iter(self._store))
                del self._store[oldest_key]

            stored_snapshot = dict(snapshot)
            stored_snapshot["normalized_points"] = combined_points
            self._store[flight_id] = stored_snapshot
            public_snapshot = dict(stored_snapshot)
            public_snapshot.pop("normalized_points", None)
            return public_snapshot

    def get_flight(self, flight_id: str) -> Dict[str, object]:
        """Return a public snapshot without internal normalized point history."""
        with self._lock:
            if flight_id not in self._store:
                raise KeyError(flight_id)
            snapshot = dict(self._store[flight_id])
        snapshot.pop("normalized_points", None)
        return snapshot

    def list_flights(self) -> List[Dict[str, object]]:
        """Return all stored flights in stable flight-ID order."""
        with self._lock:
            flight_ids = sorted(self._store)
        return [self.get_flight(flight_id) for flight_id in flight_ids]

    def _build_public_view(self, flight_id: str) -> Dict[str, object]:
        """Backward-compatible alias for the public flight view."""
        return self.get_flight(flight_id)
