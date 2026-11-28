"""Hardened HTTP inference server for real-time IoT sensor anomaly detection."""

from __future__ import annotations

from collections import defaultdict, deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from typing import Any
import uuid

import numpy as np

from anomaly_detection.config import ServerConfig
from anomaly_detection.pipeline import ModelRegistry, configure_logging
from anomaly_detection.schemas import ModelNotFoundError, ScoreRecord, ValidationError, validate_score_payload


def _reject_non_standard_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed")


class ServiceMetrics:
    """Thread-safe in-memory counters and bounded latency percentiles."""

    def __init__(self, window_size: int = 1000) -> None:
        self._lock = threading.Lock()
        self._requests_total = 0
        self._errors_total = 0
        self._records_scored_total = 0
        self._anomalies_detected_total = 0
        self._latencies_ms: deque[float] = deque(maxlen=window_size)

    def record_request(self, latency_ms: float, is_error: bool, records: int = 0, anomalies: int = 0) -> None:
        with self._lock:
            self._requests_total += 1
            if is_error:
                self._errors_total += 1
            self._records_scored_total += records
            self._anomalies_detected_total += anomalies
            self._latencies_ms.append(float(latency_ms))

    def snapshot(self, models_loaded: int) -> dict[str, Any]:
        with self._lock:
            lat = list(self._latencies_ms)
            if lat:
                p50 = float(np.percentile(lat, 50))
                p95 = float(np.percentile(lat, 95))
            else:
                p50 = 0.0
                p95 = 0.0
            return {
                "models_loaded": int(models_loaded),
                "requests_total": self._requests_total,
                "errors_total": self._errors_total,
                "records_scored_total": self._records_scored_total,
                "anomalies_detected_total": self._anomalies_detected_total,
                "latency_ms_p50": round(p50, 3),
                "latency_ms_p95": round(p95, 3),
            }


class AnomalyHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying the verified ModelRegistry, config, and metrics."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        registry: ModelRegistry,
        config: ServerConfig,
    ) -> None:
        self.registry = registry
        self.config = config
        self.metrics = ServiceMetrics()
        self.logger = configure_logging()
        super().__init__(server_address, AnomalyRequestHandler)


class AnomalyRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler exposing health, readiness, metrics, and vectorized scoring."""

    server: AnomalyHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: HTTPStatus, body: dict[str, Any], request_id: str | None = None) -> None:
        encoded = json.dumps(body, allow_nan=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        if request_id:
            self.send_header("X-Request-ID", request_id)
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        req_id = uuid.uuid4().hex[:12]
        start_t = time.perf_counter()
        path = self.path.split("?", 1)[0]

        if path == "/health":
            self._send_json(HTTPStatus.OK, {"status": "ok"}, req_id)
            self.server.metrics.record_request((time.perf_counter() - start_t) * 1000.0, is_error=False)
            return

        if path == "/ready":
            count = len(self.server.registry)
            if count > 0:
                self._send_json(HTTPStatus.OK, {"status": "ready", "models_loaded": count}, req_id)
                self.server.metrics.record_request((time.perf_counter() - start_t) * 1000.0, is_error=False)
            else:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"status": "not_ready", "models_loaded": 0}, req_id)
                self.server.metrics.record_request((time.perf_counter() - start_t) * 1000.0, is_error=True)
            return

        if path == "/metrics":
            snap = self.server.metrics.snapshot(len(self.server.registry))
            self._send_json(HTTPStatus.OK, snap, req_id)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found", "request_id": req_id}, req_id)
        self.server.metrics.record_request((time.perf_counter() - start_t) * 1000.0, is_error=True)

    def do_POST(self) -> None:  # noqa: N802
        req_id = uuid.uuid4().hex[:12]
        start_t = time.perf_counter()
        path = self.path.split("?", 1)[0]

        if path != "/v1/score":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found", "request_id": req_id}, req_id)
            self.server.metrics.record_request((time.perf_counter() - start_t) * 1000.0, is_error=True)
            return

        status = HTTPStatus.INTERNAL_SERVER_ERROR
        records_count = 0
        anomalies_count = 0

        try:
            content_len_hdr = self.headers.get("Content-Length")
            if content_len_hdr is None:
                status = HTTPStatus.LENGTH_REQUIRED
                self._send_json(status, {"error": "Content-Length header is required", "request_id": req_id}, req_id)
                return

            try:
                content_len = int(content_len_hdr)
            except ValueError:
                status = HTTPStatus.BAD_REQUEST
                self._send_json(status, {"error": "Invalid Content-Length header", "request_id": req_id}, req_id)
                return

            if content_len < 0:
                status = HTTPStatus.BAD_REQUEST
                self._send_json(status, {"error": "Invalid negative Content-Length", "request_id": req_id}, req_id)
                return

            if content_len > self.server.config.max_request_bytes:
                status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                self._send_json(
                    status,
                    {
                        "error": f"Payload size {content_len} exceeds limit {self.server.config.max_request_bytes} bytes",
                        "request_id": req_id,
                    },
                    req_id,
                )
                return

            raw_body = self.rfile.read(content_len)
            try:
                payload = json.loads(
                    raw_body.decode("utf-8"),
                    parse_constant=_reject_non_standard_json_constant,
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                status = HTTPStatus.BAD_REQUEST
                self._send_json(status, {"error": f"Invalid JSON payload: {exc}", "request_id": req_id}, req_id)
                return

            records: list[ScoreRecord] = validate_score_payload(
                payload, max_batch_size=self.server.config.max_batch_size
            )
            predictions = self._score_records(records)
            records_count = len(predictions)
            anomalies_count = sum(1 for item in predictions if item["prediction"] == 1)

            latency_ms = round((time.perf_counter() - start_t) * 1000.0, 3)
            status = HTTPStatus.OK
            self._send_json(
                status,
                {
                    "request_id": req_id,
                    "predictions": predictions,
                    "summary": {
                        "count": records_count,
                        "anomalies": anomalies_count,
                        "latency_ms": latency_ms,
                    },
                },
                req_id,
            )
        except ValidationError as exc:
            status = HTTPStatus.UNPROCESSABLE_ENTITY
            self._send_json(status, {"error": str(exc), "request_id": req_id}, req_id)
        except ModelNotFoundError as exc:
            status = HTTPStatus.NOT_FOUND
            self._send_json(status, {"error": str(exc), "request_id": req_id}, req_id)
        except Exception:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            self._send_json(
                status,
                {"error": "Internal scoring failure", "request_id": req_id},
                req_id,
            )
            self.server.logger.exception(
                "Unhandled scoring exception",
                extra={"extra_fields": {"request_id": req_id}},
            )
        finally:
            elapsed_ms = (time.perf_counter() - start_t) * 1000.0
            is_err = int(status) >= 400
            self.server.metrics.record_request(
                elapsed_ms, is_error=is_err, records=records_count, anomalies=anomalies_count
            )
            self.server.logger.info(
                "HTTP request handled",
                extra={
                    "extra_fields": {
                        "request_id": req_id,
                        "method": "POST",
                        "path": path,
                        "status": int(status),
                        "records": records_count,
                        "anomalies": anomalies_count,
                        "latency_ms": round(elapsed_ms, 3),
                    }
                },
            )

    def _score_records(self, records: list[ScoreRecord]) -> list[dict[str, Any]]:
        """Group records by (device, sensor) for vectorized inference while preserving input order."""
        grouped: dict[tuple[int, int], list[tuple[int, ScoreRecord]]] = defaultdict(list)
        for idx, rec in enumerate(records):
            grouped[(rec.device, rec.sensor)].append((idx, rec))

        for key in grouped:
            self.server.registry.get(key[0], key[1])

        ordered: list[dict[str, Any] | None] = [None] * len(records)
        for (dev, sen), items in grouped.items():
            artifact = self.server.registry.get(dev, sen)
            vals = np.array([rec.value for _, rec in items], dtype=np.float64)
            scores, preds = artifact.score_values(vals)
            for (orig_idx, rec), score, pred in zip(items, scores, preds):
                entry: dict[str, Any] = {
                    "device": rec.device,
                    "sensor": rec.sensor,
                    "value": rec.value,
                    "anomaly_score": round(float(score), 8),
                    "prediction": int(pred),
                }
                if rec.ts is not None:
                    entry["ts"] = rec.ts
                ordered[orig_idx] = entry

        return [item for item in ordered if item is not None]


def create_server(models_dir: str, config: ServerConfig | None = None) -> AnomalyHTTPServer:
    """Load and verify all model artifacts and instantiate AnomalyHTTPServer."""
    cfg = config or ServerConfig()
    registry = ModelRegistry.from_directory(models_dir)
    return AnomalyHTTPServer((cfg.host, cfg.port), registry=registry, config=cfg)
