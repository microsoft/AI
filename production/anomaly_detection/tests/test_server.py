"""HTTP server contract, adversarial payload, concurrency, and metrics SQA tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import numpy as np

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from anomaly_detection.config import ServerConfig, TrainingConfig  # noqa: E402
from anomaly_detection.model import ModelArtifact  # noqa: E402
from anomaly_detection.server import create_server  # noqa: E402

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_request(
    url: str,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, method=method)
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    try:
        with _DIRECT_OPENER.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            raw = err.read().decode("utf-8")
            return err.code, json.loads(raw) if raw else {}
        finally:
            err.close()


class TestHTTPServer(unittest.TestCase):
    def test_ready_returns_503_when_no_models_loaded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(tmp, config=ServerConfig(host="127.0.0.1", port=0))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                status, data = _http_request(f"http://127.0.0.1:{port}/ready")
                self.assertEqual(status, 503)
                self.assertEqual(data["status"], "not_ready")
                self.assertEqual(data["models_loaded"], 0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_health_ready_score_validation_and_metrics(self) -> None:
        rng = np.random.default_rng(99)
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            ModelArtifact.fit_sensor(
                device=1,
                sensor=1,
                values=rng.normal(loc=12.5, scale=1.3, size=150),
                config=TrainingConfig(nu=0.05),
            ).save(models_dir / "model_1_1.json")
            ModelArtifact.fit_sensor(
                device=1,
                sensor=4,
                values=rng.normal(loc=82.5, scale=1.3, size=150),
                config=TrainingConfig(nu=0.05),
            ).save(models_dir / "model_1_4.json")

            server = create_server(
                str(models_dir),
                config=ServerConfig(host="127.0.0.1", port=0, max_request_bytes=1024, max_batch_size=10),
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"

            try:
                status, data = _http_request(f"{base_url}/health")
                self.assertEqual(status, 200)
                self.assertEqual(data["status"], "ok")

                status, data = _http_request(f"{base_url}/ready")
                self.assertEqual(status, 200)
                self.assertEqual(data["models_loaded"], 2)

                batch_payload = json.dumps(
                    {
                        "records": [
                            {"device": 1, "sensor": 1, "value": 12.6, "ts": "2026-01-01T00:00:00Z"},
                            {"device": 1, "sensor": 4, "value": 250.0, "ts": "2026-01-01T00:00:05Z"},
                            {"device": 1, "sensor": 1, "value": -40.0},
                        ]
                    }
                ).encode("utf-8")
                status, data = _http_request(
                    f"{base_url}/v1/score",
                    method="POST",
                    body=batch_payload,
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(status, 200)
                preds = data["predictions"]
                self.assertEqual(len(preds), 3)
                self.assertEqual([p["prediction"] for p in preds], [0, 1, 1])
                self.assertEqual([p["sensor"] for p in preds], [1, 4, 1])
                self.assertEqual(data["summary"]["anomalies"], 2)

                status, err_data = _http_request(
                    f"{base_url}/v1/score",
                    method="POST",
                    body=json.dumps({"device": 99, "sensor": 1, "value": 10.0}).encode("utf-8"),
                )
                self.assertEqual(status, 404)
                self.assertNotIn("Traceback", json.dumps(err_data))

                status, _ = _http_request(
                    f"{base_url}/v1/score",
                    method="POST",
                    body=b'{"device": 1, "sensor": 1, "value": NaN}',
                )
                self.assertEqual(status, 400)

                status, _ = _http_request(
                    f"{base_url}/v1/score",
                    method="POST",
                    body=json.dumps({"device": True, "sensor": 1, "value": 12.0}).encode("utf-8"),
                )
                self.assertEqual(status, 422)

                big_payload = json.dumps({"records": [{"device": 1, "sensor": 1, "value": 12.0}] * 40}).encode("utf-8")
                self.assertGreater(len(big_payload), 1024)
                status, _ = _http_request(
                    f"{base_url}/v1/score",
                    method="POST",
                    body=big_payload,
                )
                self.assertEqual(status, 413)

                status, metrics = _http_request(f"{base_url}/metrics")
                self.assertEqual(status, 200)
                self.assertEqual(metrics["models_loaded"], 2)
                self.assertEqual(metrics["records_scored_total"], 3)
                self.assertEqual(metrics["anomalies_detected_total"], 2)
                self.assertGreaterEqual(metrics["errors_total"], 4)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_adversarial_payloads_and_error_contracts(self) -> None:
        rng = np.random.default_rng(101)
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            ModelArtifact.fit_sensor(
                device=1,
                sensor=1,
                values=rng.normal(loc=12.5, scale=1.3, size=150),
                config=TrainingConfig(nu=0.05),
            ).save(models_dir / "model_1_1.json")

            server = create_server(
                str(models_dir),
                config=ServerConfig(host="127.0.0.1", port=0, max_request_bytes=4096, max_batch_size=3),
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"

            try:
                cases: list[tuple[str, str, bytes | None, int]] = [
                    ("GET", "/unknown", None, 404),
                    ("POST", "/unknown", b"{}", 404),
                    ("POST", "/v1/score", b'{"records": []}', 422),
                    ("POST", "/v1/score", b"[]", 422),
                    ("POST", "/v1/score", b'{"device": 1, "sensor": 1}', 422),
                    ("POST", "/v1/score", b'{"device": 1, "sensor": 1, "value": 12.0, "ts": ""}', 422),
                    ("POST", "/v1/score", b'{"device": 1, "sensor": 1, "value": Infinity}', 400),
                    ("POST", "/v1/score", b'{"device": 1, "sensor": 1, "value": -Infinity}', 400),
                    ("POST", "/v1/score", b"\xff\xfe\xfd", 400),
                    (
                        "POST",
                        "/v1/score",
                        json.dumps({"records": [{"device": 1, "sensor": 1, "value": 12.0}] * 4}).encode("utf-8"),
                        422,
                    ),
                    (
                        "POST",
                        "/v1/score",
                        json.dumps(
                            {
                                "records": [
                                    {"device": 1, "sensor": 1, "value": 12.5},
                                    {"device": 7, "sensor": 9, "value": 12.5},
                                ]
                            }
                        ).encode("utf-8"),
                        404,
                    ),
                ]
                for method, path, body, expected_status in cases:
                    status, resp_body = _http_request(f"{base_url}{path}", method=method, body=body)
                    self.assertEqual(status, expected_status, f"Failed for {method} {path} body={body!r}")
                    self.assertNotIn("Traceback", json.dumps(resp_body))

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.putrequest("POST", "/v1/score")
                    conn.endheaders()
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 411)
                    resp.read()
                finally:
                    conn.close()

                conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn2.putrequest("POST", "/v1/score")
                    conn2.putheader("Content-Length", "-5")
                    conn2.endheaders()
                    resp2 = conn2.getresponse()
                    self.assertEqual(resp2.status, 400)
                    resp2.read()
                finally:
                    conn2.close()

                status, metrics = _http_request(f"{base_url}/metrics")
                self.assertEqual(status, 200)
                self.assertEqual(metrics["records_scored_total"], 0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_concurrent_load_and_metrics_integrity(self) -> None:
        rng = np.random.default_rng(202)
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            ModelArtifact.fit_sensor(
                device=1,
                sensor=1,
                values=rng.normal(loc=12.5, scale=1.3, size=150),
                config=TrainingConfig(nu=0.05),
            ).save(models_dir / "model_1_1.json")

            server = create_server(str(models_dir), config=ServerConfig(host="127.0.0.1", port=0))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"

            try:
                def worker(worker_id: int) -> tuple[int, int]:
                    scored = 0
                    anomalies = 0
                    for step in range(20):
                        if step % 5 == 0:
                            st, _ = _http_request(f"{base_url}/health")
                            self.assertEqual(st, 200)
                        elif step % 5 == 1:
                            st, _ = _http_request(f"{base_url}/ready")
                            self.assertEqual(st, 200)
                        else:
                            payload = {
                                "records": [
                                    {"device": 1, "sensor": 1, "value": 12.5},
                                    {"device": 1, "sensor": 1, "value": 95.0 + worker_id},
                                ]
                            }
                            st, body = _http_request(
                                f"{base_url}/v1/score",
                                method="POST",
                                body=json.dumps(payload).encode("utf-8"),
                            )
                            self.assertEqual(st, 200)
                            self.assertEqual([p["prediction"] for p in body["predictions"]], [0, 1])
                            scored += 2
                            anomalies += 1
                    return scored, anomalies

                with ThreadPoolExecutor(max_workers=8) as pool:
                    results = list(pool.map(worker, range(8)))

                expected_scored = sum(r[0] for r in results)
                expected_anomalies = sum(r[1] for r in results)
                st, metrics = _http_request(f"{base_url}/metrics")
                self.assertEqual(st, 200)
                self.assertEqual(metrics["errors_total"], 0)
                self.assertEqual(metrics["records_scored_total"], expected_scored)
                self.assertEqual(metrics["anomalies_detected_total"], expected_anomalies)
                self.assertEqual(metrics["requests_total"], 160)
                self.assertLess(metrics["latency_ms_p95"], 500.0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
