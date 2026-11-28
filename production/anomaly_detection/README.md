# IoT Sensor Anomaly Detection Service

Production-ready modernization of the `ai200-architectures/DeployMLModelPipelines` One-Class SVM anomaly detection architecture.

## Key Engineering & AI Guarantees

- **Zero-Pickle Serialization & Integrity Verification:** Models are stored as canonical JSON artifacts containing only numeric parameters (scaler mean/scale, RBF support vectors, dual coefficients, offset $\rho$, and reference distribution statistics) protected by a SHA-256 checksum. Tampered or malformed artifacts are rejected with `ModelIntegrityError`.
- **Exact Schölkopf One-Class RBF-SVM:** Dual quadratic program solved via Working-Set Selection SMO (`OneClassRBFSVM`) with explicit KKT optimality tracking, deterministic subsampling/initialization, and constant-feature scaling guards.
- **Distribution Drift Detection:** Batch scoring computes Population Stability Index (PSI) and two-sample Kolmogorov-Smirnov statistics against each sensor's training reference distribution.
- **Hardened HTTP Scoring Server:** `ThreadingHTTPServer` providing `GET /health`, `GET /ready`, `GET /metrics`, and `POST /v1/score` with payload size caps, strict JSON `NaN`/`Infinity` rejection, vectorized per-sensor inference, thread-safe latency percentile tracking, and structured JSON logs without stack-trace leakage.
- **Atomic File Writes & Empty-Slice Safety:** All model artifacts, manifests, and prediction CSVs write atomically via `os.replace`, and empty `(Device, Sensor)` slices produce valid header-only outputs.

## Mathematical Formulation

Given standardized training vectors $z_i \in \mathbb{R}^d$ and RBF kernel $K(z_i, z_j) = \exp(-\gamma \|z_i - z_j\|_2^2)$, the One-Class SVM solves the dual problem:

$$\min_{\alpha \in \mathbb{R}^n} \frac{1}{2} \alpha^\top K \alpha \quad \text{s.t.} \quad 0 \le \alpha_i \le \frac{1}{\nu n}, \quad \sum_{i=1}^n \alpha_i = 1$$

Scoring evaluates $f(x) = \sum_{s \in \text{SV}} \alpha_s K(z(x), z_s) - \rho$, predicting anomaly (`1`) when $f(x) < 0$ and normal (`0`) when $f(x) \ge 0$, with continuous `AnomalyScore = -f(x)`.

## CLI Usage

```bash
# Train all (Device, Sensor) models from sensor CSV
PYTHONPATH=production/anomaly_detection/src python -m anomaly_detection.cli train \
  --data ai200-architectures/DeployMLModelPipelines/data/sensor_data.csv \
  --models-dir ./artifacts/models

# Verify SHA-256 integrity of all saved model artifacts
PYTHONPATH=production/anomaly_detection/src python -m anomaly_detection.cli verify-models \
  --models-dir ./artifacts/models

# Run batch scoring with drift detection
PYTHONPATH=production/anomaly_detection/src python -m anomaly_detection.cli score-batch \
  --data ai200-architectures/DeployMLModelPipelines/data/sensor_data.csv \
  --models-dir ./artifacts/models \
  --output-dir ./artifacts/predictions

# Start real-time scoring server
PYTHONPATH=production/anomaly_detection/src python -m anomaly_detection.cli serve \
  --models-dir ./artifacts/models --host 127.0.0.1 --port 8080
```

## HTTP Endpoints

- `GET /health` — liveness probe (`200 {"status": "ok"}`)
- `GET /ready` — readiness probe (`200` when models loaded, `503` otherwise)
- `GET /metrics` — request, error, record, anomaly, and p50/p95 latency metrics
- `POST /v1/score` — scores either `{"device": 1, "sensor": 1, "value": 12.5}` or `{"records": [{"device": 1, "sensor": 1, "value": 12.5, "ts": "2026-01-01T00:00:00Z"}]}`

## Running Tests

```bash
PYTHONPATH=production/anomaly_detection/src python -m unittest discover -s production/anomaly_detection/tests -v
```
