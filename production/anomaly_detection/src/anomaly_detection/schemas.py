"""Strict input validation and domain exceptions."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

import numpy as np
import pandas as pd

REQUIRED_COLUMNS = ("TS", "Device", "Sensor", "Value")


class ValidationError(ValueError):
    """Raised when input data or scoring payloads violate schema constraints."""


class ModelNotFoundError(LookupError):
    """Raised when no model artifact exists for a requested (device, sensor) pair."""


class ModelIntegrityError(RuntimeError):
    """Raised when a serialized model artifact fails SHA-256 or structural verification."""


@dataclass(frozen=True)
class ScoreRecord:
    """Validated single sensor measurement for real-time scoring."""

    device: int
    sensor: int
    value: float
    ts: str | None = None


def _require_strict_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"Field '{field_name}' must be an integer, got {type(value).__name__}")
    return int(value)


def _require_strict_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"Field '{field_name}' must be numeric, got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValidationError(f"Field '{field_name}' must be finite (no NaN/Inf)")
    return fval


def validate_sensor_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Validate and normalize an input sensor DataFrame for training or batch scoring."""
    if not isinstance(df, pd.DataFrame):
        raise ValidationError("Input must be a pandas DataFrame")

    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        raise ValidationError(f"Missing required columns: {missing}")

    if df.empty:
        return df.copy()

    out = df.copy()

    ts_series = out["TS"]
    if ts_series.isna().any() or (ts_series.astype(str).str.strip() == "").any():
        raise ValidationError("Column 'TS' must not contain null or empty values")

    for col in ("Device", "Sensor"):
        series = out[col]
        if series.isna().any():
            raise ValidationError(f"Column '{col}' must not contain null values")
        if series.dtype == bool:
            raise ValidationError(f"Column '{col}' must contain integer IDs, not booleans")
        numeric = pd.to_numeric(series, errors="coerce")
        if numeric.isna().any() or not np.isfinite(numeric.to_numpy(dtype=np.float64)).all():
            raise ValidationError(f"Column '{col}' must contain finite integers")
        if not np.all(numeric.to_numpy(dtype=np.float64) == np.floor(numeric.to_numpy(dtype=np.float64))):
            raise ValidationError(f"Column '{col}' must contain integer values")
        out[col] = numeric.astype(np.int64)

    values = pd.to_numeric(out["Value"], errors="coerce")
    if values.isna().any():
        raise ValidationError("Column 'Value' must contain valid non-null numeric values")
    val_arr = values.to_numpy(dtype=np.float64)
    if not np.isfinite(val_arr).all():
        raise ValidationError("Column 'Value' must contain only finite numbers (no NaN/Inf)")
    out["Value"] = val_arr

    return out


def validate_score_payload(payload: Any, max_batch_size: int = 10_000) -> list[ScoreRecord]:
    """Validate a single-record or batch JSON payload for POST /v1/score."""
    if not isinstance(payload, dict):
        raise ValidationError("JSON body must be an object")

    if "records" in payload:
        raw_records = payload["records"]
        if not isinstance(raw_records, list):
            raise ValidationError("Field 'records' must be a JSON array")
    else:
        raw_records = [payload]

    if len(raw_records) == 0:
        raise ValidationError("At least one record must be provided")
    if len(raw_records) > max_batch_size:
        raise ValidationError(
            f"Batch size {len(raw_records)} exceeds max_batch_size ({max_batch_size})"
        )

    validated: list[ScoreRecord] = []
    for idx, item in enumerate(raw_records):
        if not isinstance(item, dict):
            raise ValidationError(f"Record at index {idx} must be a JSON object")
        for req in ("device", "sensor", "value"):
            if req not in item:
                raise ValidationError(f"Record at index {idx} is missing required field '{req}'")
        device = _require_strict_int(item["device"], "device")
        sensor = _require_strict_int(item["sensor"], "sensor")
        value = _require_strict_float(item["value"], "value")

        ts_val = item.get("ts")
        if ts_val is not None:
            if not isinstance(ts_val, str) or not ts_val.strip():
                raise ValidationError(f"Record at index {idx} field 'ts' must be a non-empty string")
            ts_val = ts_val.strip()

        validated.append(ScoreRecord(device=device, sensor=sensor, value=value, ts=ts_val))

    return validated
