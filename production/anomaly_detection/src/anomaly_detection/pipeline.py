"""Batch training, artifact verification, and drift-aware scoring pipeline."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

import numpy as np
import pandas as pd

from anomaly_detection.config import DriftConfig, TrainingConfig
from anomaly_detection.drift import compute_drift_report
from anomaly_detection.model import ModelArtifact, _atomic_write_text
from anomaly_detection.schemas import (
    ModelIntegrityError,
    ModelNotFoundError,
    ValidationError,
    validate_sensor_dataframe,
)

_MODEL_FILENAME_RE = re.compile(r"^model_(-?\d+)_(-?\d+)\.json$")
OUTPUT_COLUMNS = ["TS", "Device", "Sensor", "Value", "AnomalyScore", "Prediction"]


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        return json.dumps(payload, default=str)


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """Configure structured JSON logging for the anomaly_detection namespace."""
    logger = logging.getLogger("anomaly_detection")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(_JsonLogFormatter())
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return logger


def model_filename(device: int, sensor: int) -> str:
    return f"model_{int(device)}_{int(sensor)}.json"


class ModelRegistry:
    """In-memory registry of SHA-256 verified per-(device, sensor) model artifacts."""

    def __init__(self, models: dict[tuple[int, int], ModelArtifact] | None = None) -> None:
        self._models: dict[tuple[int, int], ModelArtifact] = dict(models or {})

    @classmethod
    def from_directory(cls, models_dir: str | Path) -> "ModelRegistry":
        directory = Path(models_dir)
        if not directory.is_dir():
            raise ValidationError(f"Models directory does not exist: {directory}")

        loaded: dict[tuple[int, int], ModelArtifact] = {}
        for entry in sorted(directory.iterdir()):
            match = _MODEL_FILENAME_RE.match(entry.name)
            if not match or not entry.is_file():
                continue
            artifact = ModelArtifact.load(entry)
            expected_key = (int(match.group(1)), int(match.group(2)))
            if (artifact.device, artifact.sensor) != expected_key:
                raise ModelIntegrityError(
                    f"Filename key {expected_key} does not match artifact key {(artifact.device, artifact.sensor)}"
                )
            loaded[expected_key] = artifact
        return cls(loaded)

    def get(self, device: int, sensor: int) -> ModelArtifact:
        key = (int(device), int(sensor))
        if key not in self._models:
            raise ModelNotFoundError(f"No model registered for device={device}, sensor={sensor}")
        return self._models[key]

    def keys(self) -> list[tuple[int, int]]:
        return sorted(self._models.keys())

    def __len__(self) -> int:
        return len(self._models)


def _atomic_write_csv(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            df.to_csv(fh, index=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def train_all_models(
    data_csv_path: str | Path,
    models_dir: str | Path,
    config: TrainingConfig | None = None,
) -> dict[str, Any]:
    """Train and atomically persist one OneClassRBFSVM artifact per (Device, Sensor) pair."""
    logger = configure_logging()
    cfg = config or TrainingConfig()
    raw_df = pd.read_csv(data_csv_path)
    df = validate_sensor_dataframe(raw_df)
    if df.empty:
        raise ValidationError("Training CSV contains zero rows")

    out_dir = Path(models_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    trained_entries: list[dict[str, Any]] = []
    start_t = time.perf_counter()

    for (device_id, sensor_id), group in df.groupby(["Device", "Sensor"], sort=True):
        dev = int(device_id)
        sen = int(sensor_id)
        artifact = ModelArtifact.fit_sensor(
            device=dev,
            sensor=sen,
            values=group["Value"].to_numpy(dtype=np.float64),
            config=cfg,
        )
        filename = model_filename(dev, sen)
        sha256 = artifact.save(out_dir / filename)
        entry = {
            "device": dev,
            "sensor": sen,
            "filename": filename,
            "sha256": sha256,
            "metrics": artifact.training_metrics,
        }
        trained_entries.append(entry)

    manifest = {
        "schema_version": "1.0.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_data": str(data_csv_path),
        "model_count": len(trained_entries),
        "duration_ms": round((time.perf_counter() - start_t) * 1000.0, 2),
        "models": trained_entries,
    }
    _atomic_write_text(out_dir / "manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    logger.info(
        "Training completed",
        extra={"extra_fields": {"model_count": len(trained_entries), "duration_ms": manifest["duration_ms"]}},
    )
    return manifest


def score_batch(
    data_csv_path: str | Path,
    models_dir: str | Path,
    output_dir: str | Path,
    device: int | None = None,
    sensor: int | None = None,
    drift_config: DriftConfig | None = None,
) -> dict[str, Any]:
    """Score sensor records in batch, write atomic CSVs, and compute per-sensor drift reports."""
    logger = configure_logging()
    if (device is None) != (sensor is None):
        raise ValidationError("Provide both 'device' and 'sensor', or neither to score all pairs")

    registry = ModelRegistry.from_directory(models_dir)
    if len(registry) == 0:
        raise ModelNotFoundError(f"No verified model artifacts found in {models_dir}")

    raw_df = pd.read_csv(data_csv_path)
    df = validate_sensor_dataframe(raw_df)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    d_cfg = drift_config or DriftConfig()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    start_t = time.perf_counter()

    if device is not None and sensor is not None:
        pairs = [(int(device), int(sensor))]
    else:
        pairs = sorted({(int(r.Device), int(r.Sensor)) for r in df[["Device", "Sensor"]].itertuples(index=False)})

    results: list[dict[str, Any]] = []
    total_records = 0
    total_anomalies = 0

    for dev, sen in pairs:
        artifact = registry.get(dev, sen)
        subset = df[(df["Device"] == dev) & (df["Sensor"] == sen)]
        out_path = out_dir / f"preds_{dev}_{sen}_{stamp}.csv"

        if subset.empty:
            empty_out = pd.DataFrame(columns=OUTPUT_COLUMNS)
            _atomic_write_csv(empty_out, out_path)
            logger.warning(
                "Empty sensor slice in batch scoring",
                extra={"extra_fields": {"device": dev, "sensor": sen}},
            )
            results.append(
                {
                    "device": dev,
                    "sensor": sen,
                    "output_file": str(out_path),
                    "records": 0,
                    "anomalies": 0,
                    "anomaly_rate": 0.0,
                    "drift": compute_drift_report(
                        np.asarray(artifact.reference_distribution["sample"], dtype=np.float64),
                        artifact.reference_distribution["bin_edges"],
                        artifact.reference_distribution["bin_probs"],
                        np.array([], dtype=np.float64),
                        config=d_cfg,
                    ),
                }
            )
            continue

        values = subset["Value"].to_numpy(dtype=np.float64)
        scores, preds = artifact.score_values(values)

        out_df = pd.DataFrame(
            {
                "TS": subset["TS"].to_numpy(),
                "Device": np.full(len(subset), dev, dtype=np.int64),
                "Sensor": np.full(len(subset), sen, dtype=np.int64),
                "Value": values,
                "AnomalyScore": np.round(scores, 8),
                "Prediction": preds,
            }
        )
        _atomic_write_csv(out_df, out_path)

        drift = compute_drift_report(
            np.asarray(artifact.reference_distribution["sample"], dtype=np.float64),
            artifact.reference_distribution["bin_edges"],
            artifact.reference_distribution["bin_probs"],
            values,
            config=d_cfg,
        )
        n_anom = int(np.sum(preds))
        total_records += len(subset)
        total_anomalies += n_anom
        results.append(
            {
                "device": dev,
                "sensor": sen,
                "output_file": str(out_path),
                "records": int(len(subset)),
                "anomalies": n_anom,
                "anomaly_rate": float(n_anom / len(subset)),
                "drift": drift,
            }
        )

    summary = {
        "scored_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_pairs": len(results),
        "total_records": total_records,
        "total_anomalies": total_anomalies,
        "duration_ms": round((time.perf_counter() - start_t) * 1000.0, 2),
        "results": results,
    }
    logger.info(
        "Batch scoring completed",
        extra={
            "extra_fields": {
                "total_pairs": len(results),
                "total_records": total_records,
                "total_anomalies": total_anomalies,
                "duration_ms": summary["duration_ms"],
            }
        },
    )
    return summary
