"""Command-line interface for training, verification, batch scoring, and serving."""

from __future__ import annotations

import argparse
import json
import signal
import sys
from typing import Sequence

from anomaly_detection.config import DriftConfig, ServerConfig, TrainingConfig
from anomaly_detection.pipeline import ModelRegistry, score_batch, train_all_models
from anomaly_detection.server import create_server


def _parse_gamma(raw: str) -> float | str:
    if raw == "scale":
        return "scale"
    return float(raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iot-anomaly",
        description="Production IoT sensor anomaly detection CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_train = sub.add_parser("train", help="Train per-(Device, Sensor) One-Class SVM models")
    p_train.add_argument("--data", required=True, help="Path to input CSV (TS,Device,Sensor,Value)")
    p_train.add_argument("--models-dir", required=True, help="Directory to write JSON model artifacts")
    p_train.add_argument("--nu", type=float, default=0.05, help="Upper bound on training anomaly fraction")
    p_train.add_argument("--gamma", type=_parse_gamma, default="scale", help="'scale' or positive float")
    p_train.add_argument("--max-train-samples", type=int, default=500)
    p_train.add_argument("--max-iter", type=int, default=5000)
    p_train.add_argument("--tol", type=float, default=1e-5)
    p_train.add_argument("--seed", type=int, default=42)
    p_train.add_argument("--min-samples", type=int, default=20)

    p_verify = sub.add_parser("verify-models", help="Verify SHA-256 integrity of all model artifacts")
    p_verify.add_argument("--models-dir", required=True, help="Directory containing model_*.json files")

    p_score = sub.add_parser("score-batch", help="Run batch scoring and drift analysis")
    p_score.add_argument("--data", required=True, help="Path to input CSV")
    p_score.add_argument("--models-dir", required=True, help="Directory containing verified model artifacts")
    p_score.add_argument("--output-dir", required=True, help="Directory to write prediction CSV files")
    p_score.add_argument("--device", type=int, default=None, help="Optional single device ID")
    p_score.add_argument("--sensor", type=int, default=None, help="Optional single sensor ID")
    p_score.add_argument("--psi-threshold", type=float, default=0.2)
    p_score.add_argument("--ks-alpha", type=float, default=0.01)

    p_serve = sub.add_parser("serve", help="Start real-time HTTP scoring server")
    p_serve.add_argument("--models-dir", required=True, help="Directory containing verified model artifacts")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)
    p_serve.add_argument("--max-request-bytes", type=int, default=1_048_576)
    p_serve.add_argument("--max-batch-size", type=int, default=10_000)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "train":
        cfg = TrainingConfig(
            nu=args.nu,
            gamma=args.gamma,
            max_train_samples=args.max_train_samples,
            max_iter=args.max_iter,
            tol=args.tol,
            seed=args.seed,
            min_samples=args.min_samples,
        )
        manifest = train_all_models(args.data, args.models_dir, config=cfg)
        print(json.dumps(manifest, indent=2))
        return 0

    if args.command == "verify-models":
        registry = ModelRegistry.from_directory(args.models_dir)
        out = {
            "status": "verified",
            "models_loaded": len(registry),
            "pairs": [{"device": d, "sensor": s} for d, s in registry.keys()],
        }
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "score-batch":
        d_cfg = DriftConfig(psi_threshold=args.psi_threshold, ks_alpha=args.ks_alpha)
        summary = score_batch(
            data_csv_path=args.data,
            models_dir=args.models_dir,
            output_dir=args.output_dir,
            device=args.device,
            sensor=args.sensor,
            drift_config=d_cfg,
        )
        print(json.dumps(summary, indent=2))
        return 0

    if args.command == "serve":
        s_cfg = ServerConfig(
            host=args.host,
            port=args.port,
            max_request_bytes=args.max_request_bytes,
            max_batch_size=args.max_batch_size,
        )
        server = create_server(args.models_dir, config=s_cfg)

        def _handle_sig(_signum: int, _frame: object) -> None:
            server.shutdown()

        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)
        try:
            server.serve_forever()
        finally:
            server.server_close()
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
