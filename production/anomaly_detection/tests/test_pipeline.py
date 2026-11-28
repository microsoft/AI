"""End-to-end training, batch scoring, and drift detection tests on real IoT sensor data."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

import pandas as pd

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PACKAGE_ROOT / "src"
REPO_ROOT = PACKAGE_ROOT.parents[1]
REAL_SENSOR_CSV = REPO_ROOT / "ai200-architectures" / "DeployMLModelPipelines" / "data" / "sensor_data.csv"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from anomaly_detection.config import DriftConfig, TrainingConfig  # noqa: E402
from anomaly_detection.pipeline import ModelRegistry, score_batch, train_all_models  # noqa: E402


class TestPipelineEndToEnd(unittest.TestCase):
    def test_train_score_drift_and_empty_slice_on_real_sensor_data(self) -> None:
        self.assertTrue(REAL_SENSOR_CSV.is_file(), f"Missing dataset at {REAL_SENSOR_CSV}")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            models_dir = tmp_path / "models"
            preds_dir = tmp_path / "preds"

            cfg = TrainingConfig(nu=0.05, max_train_samples=300, max_iter=5000, tol=1e-5, seed=42)
            manifest = train_all_models(REAL_SENSOR_CSV, models_dir, config=cfg)

            self.assertEqual(manifest["model_count"], 15)
            self.assertTrue((models_dir / "manifest.json").is_file())
            for entry in manifest["models"]:
                self.assertLessEqual(entry["metrics"]["kkt_violation"], 1e-4)
                self.assertGreaterEqual(entry["metrics"]["train_anomaly_rate"], 0.01)
                self.assertLessEqual(entry["metrics"]["train_anomaly_rate"], 0.12)

            registry = ModelRegistry.from_directory(models_dir)
            self.assertEqual(len(registry), 15)

            summary = score_batch(
                REAL_SENSOR_CSV,
                models_dir,
                preds_dir,
                drift_config=DriftConfig(psi_threshold=0.2, ks_alpha=0.01),
            )
            self.assertEqual(summary["total_pairs"], 15)
            self.assertEqual(summary["total_records"], 17768)
            for item in summary["results"]:
                self.assertFalse(item["drift"]["drift_detected"])
                self.assertTrue(Path(item["output_file"]).is_file())

            single_summary = score_batch(REAL_SENSOR_CSV, models_dir, preds_dir, device=1, sensor=1)
            self.assertEqual(single_summary["total_pairs"], 1)

            empty_csv = tmp_path / "other_device.csv"
            pd.DataFrame(
                [{"TS": "2026-01-01 00:00:00", "Device": 2, "Sensor": 1, "Value": 12.5}]
            ).to_csv(empty_csv, index=False)
            empty_res = score_batch(empty_csv, models_dir, preds_dir, device=1, sensor=1)
            self.assertEqual(empty_res["results"][0]["records"], 0)
            out_df = pd.read_csv(empty_res["results"][0]["output_file"])
            self.assertEqual(list(out_df.columns), ["TS", "Device", "Sensor", "Value", "AnomalyScore", "Prediction"])
            self.assertTrue(out_df.empty)

            shifted_csv = tmp_path / "shifted.csv"
            shifted_rows = [
                {"TS": f"2026-01-01 00:00:{i:02d}", "Device": 1, "Sensor": 1, "Value": 75.0 + i * 0.1}
                for i in range(40)
            ]
            pd.DataFrame(shifted_rows).to_csv(shifted_csv, index=False)
            drift_res = score_batch(shifted_csv, models_dir, preds_dir, device=1, sensor=1)
            item = drift_res["results"][0]
            self.assertEqual(item["anomalies"], 40)
            self.assertTrue(item["drift"]["drift_detected"])
            self.assertGreater(item["drift"]["psi"], 0.2)

            manifest_disk = json.loads((models_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest_disk["model_count"], 15)


if __name__ == "__main__":
    unittest.main()
