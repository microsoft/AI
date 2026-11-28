"""Metamorphic, mathematical, statistical, config, schema, drift, and CLI SQA tests."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PACKAGE_ROOT / "src"
REPO_ROOT = PACKAGE_ROOT.parents[1]
REAL_SENSOR_CSV = REPO_ROOT / "ai200-architectures" / "DeployMLModelPipelines" / "data" / "sensor_data.csv"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from anomaly_detection.cli import main as cli_main  # noqa: E402
from anomaly_detection.config import DriftConfig, ServerConfig, TrainingConfig  # noqa: E402
from anomaly_detection.drift import build_reference_distribution, compute_drift_report  # noqa: E402
from anomaly_detection.model import ModelArtifact, OneClassRBFSVM, RobustStandardScaler  # noqa: E402
from anomaly_detection.pipeline import ModelRegistry, score_batch, train_all_models  # noqa: E402
from anomaly_detection.schemas import (  # noqa: E402
    ModelIntegrityError,
    ModelNotFoundError,
    ValidationError,
    validate_sensor_dataframe,
)


class TestAISQAProperties(unittest.TestCase):
    def test_metamorphic_affine_invariance(self) -> None:
        rng = np.random.default_rng(11)
        x = rng.normal(loc=10.0, scale=2.5, size=180)
        probe = np.array([5.0, 10.0, 14.0, 40.0, -20.0], dtype=np.float64)

        scale_factor = 7.5
        shift = -123.4
        x_affine = scale_factor * x + shift
        probe_affine = scale_factor * probe + shift

        cfg = TrainingConfig(nu=0.05, gamma="scale", tol=1e-6, seed=11)
        art1 = ModelArtifact.fit_sensor(device=1, sensor=1, values=x, config=cfg)
        art2 = ModelArtifact.fit_sensor(device=1, sensor=1, values=x_affine, config=cfg)

        scores1, preds1 = art1.score_values(probe)
        scores2, preds2 = art2.score_values(probe_affine)
        self.assertTrue(np.array_equal(preds1, preds2))
        self.assertTrue(np.allclose(scores1, scores2, atol=1e-5, rtol=1e-5))

    def test_deterministic_reproducibility(self) -> None:
        rng = np.random.default_rng(77)
        x = rng.normal(loc=60.0, scale=1.5, size=250)
        cfg = TrainingConfig(nu=0.05, max_train_samples=150, seed=99)

        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "m1.json"
            p2 = Path(tmp) / "m2.json"
            art1 = ModelArtifact.fit_sensor(1, 3, x, config=cfg)
            art2 = ModelArtifact.fit_sensor(1, 3, x, config=cfg)
            d1 = art1.save(p1)
            d2 = art2.save(p2)
            self.assertEqual(art1.svm.to_dict(), art2.svm.to_dict())
            self.assertEqual(art1.scaler.to_dict(), art2.scaler.to_dict())
            self.assertEqual(len(d1), 64)
            self.assertEqual(len(d2), 64)
            s1, y1 = art1.score_values(x)
            s2, y2 = art2.score_values(x)
            self.assertTrue(np.array_equal(s1, s2))
            self.assertTrue(np.array_equal(y1, y2))

    def test_nonlinear_bimodal_center_hole_detection(self) -> None:
        rng = np.random.default_rng(5)
        cluster_a = rng.normal(loc=-10.0, scale=0.5, size=120)
        cluster_b = rng.normal(loc=10.0, scale=0.5, size=120)
        bimodal = np.concatenate([cluster_a, cluster_b])

        art = ModelArtifact.fit_sensor(
            device=1,
            sensor=2,
            values=bimodal,
            config=TrainingConfig(nu=0.05, gamma=5.0, max_train_samples=240, seed=5),
        )
        _, preds = art.score_values(np.array([-10.0, 10.0, 0.0, -30.0, 30.0]))
        self.assertEqual(preds.tolist(), [0, 0, 1, 1, 1])

    def test_nu_monotonicity_and_multidimensional_support(self) -> None:
        rng = np.random.default_rng(31)
        x = rng.normal(loc=0.0, scale=1.0, size=(200, 1))
        z = RobustStandardScaler().fit_transform(x)

        rates = []
        for nu in (0.01, 0.05, 0.20):
            svm = OneClassRBFSVM(nu=nu, tol=1e-6, seed=31).fit(z)
            rates.append(float(np.mean(svm.predict(z))))
        self.assertLess(rates[0], rates[1])
        self.assertLess(rates[1], rates[2])

        x3 = rng.normal(size=(80, 3))
        scaler3 = RobustStandardScaler().fit(x3)
        svm3 = OneClassRBFSVM(nu=0.05, tol=1e-5).fit(scaler3.transform(x3))
        preds3 = svm3.predict(scaler3.transform(np.zeros((2, 3))))
        self.assertEqual(preds3.shape, (2,))
        with self.assertRaises(ValidationError):
            svm3.predict(np.zeros((2, 2)))

    def test_extreme_scales_and_heavy_ties(self) -> None:
        for values in (
            np.linspace(1e9, 1e9 + 10.0, 50),
            np.linspace(-1e-9, 1e-9, 50),
            np.array([5.0] * 40 + [5.0001] * 10, dtype=np.float64),
        ):
            art = ModelArtifact.fit_sensor(1, 1, values, config=TrainingConfig(nu=0.05))
            scores, preds = art.score_values(values)
            self.assertTrue(np.all(np.isfinite(scores)))
            self.assertTrue(set(preds.tolist()).issubset({0, 1}))

    def test_config_and_dataframe_rejection_matrix(self) -> None:
        bad_training_kwargs = [
            {"nu": 0.0},
            {"nu": 1.0},
            {"nu": True},
            {"gamma": "auto"},
            {"gamma": -1.0},
            {"gamma": True},
            {"min_samples": 2},
            {"min_samples": 30, "max_train_samples": 20},
            {"max_iter": 10},
            {"tol": 0.0},
        ]
        for kw in bad_training_kwargs:
            with self.assertRaises(ValueError, msg=f"Accepted invalid TrainingConfig: {kw}"):
                TrainingConfig(**kw)

        for kw in ({"psi_threshold": 0.0}, {"ks_alpha": 1.0}, {"n_bins": 1}):
            with self.assertRaises(ValueError, msg=f"Accepted invalid DriftConfig: {kw}"):
                DriftConfig(**kw)

        for kw in ({"host": ""}, {"port": -1}, {"port": 70000}, {"port": True}, {"max_request_bytes": 10}, {"max_batch_size": 0}):
            with self.assertRaises(ValueError, msg=f"Accepted invalid ServerConfig: {kw}"):
                ServerConfig(**kw)

        bad_dfs = [
            pd.DataFrame({"TS": ["t1"], "Device": [1], "Sensor": [1]}),
            pd.DataFrame({"TS": [None], "Device": [1], "Sensor": [1], "Value": [1.0]}),
            pd.DataFrame({"TS": ["  "], "Device": [1], "Sensor": [1], "Value": [1.0]}),
            pd.DataFrame({"TS": ["t1"], "Device": [1.5], "Sensor": [1], "Value": [1.0]}),
            pd.DataFrame({"TS": ["t1"], "Device": [True], "Sensor": [1], "Value": [1.0]}),
            pd.DataFrame({"TS": ["t1"], "Device": [1], "Sensor": [1], "Value": [np.nan]}),
            pd.DataFrame({"TS": ["t1"], "Device": [1], "Sensor": [1], "Value": [np.inf]}),
        ]
        for bad_df in bad_dfs:
            with self.assertRaises(ValidationError):
                validate_sensor_dataframe(bad_df)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            empty_csv = tmp_path / "empty.csv"
            pd.DataFrame(columns=["TS", "Device", "Sensor", "Value"]).to_csv(empty_csv, index=False)
            with self.assertRaises(ValidationError):
                train_all_models(empty_csv, tmp_path / "models")

            rng = np.random.default_rng(1)
            models_dir = tmp_path / "mismatch_models"
            models_dir.mkdir()
            ModelArtifact.fit_sensor(1, 1, rng.normal(size=40)).save(models_dir / "model_1_2.json")
            with self.assertRaises(ModelIntegrityError):
                ModelRegistry.from_directory(models_dir)

            with self.assertRaises(ValidationError):
                score_batch(REAL_SENSOR_CSV, models_dir, tmp_path / "out", device=1, sensor=None)

            empty_models = tmp_path / "empty_models"
            empty_models.mkdir()
            with self.assertRaises(ModelNotFoundError):
                score_batch(REAL_SENSOR_CSV, empty_models, tmp_path / "out")

    def test_drift_edge_cases(self) -> None:
        rng = np.random.default_rng(42)
        ref = rng.normal(loc=20.0, scale=2.0, size=400)
        ref_meta = build_reference_distribution(ref, n_bins=10, seed=42)

        same = rng.normal(loc=20.0, scale=2.0, size=400)
        rep_same = compute_drift_report(ref_meta["sample"], ref_meta["bin_edges"], ref_meta["bin_probs"], same)
        self.assertFalse(rep_same["drift_detected"])
        self.assertLess(rep_same["psi"], 0.1)

        wide = rng.normal(loc=20.0, scale=12.0, size=400)
        rep_wide = compute_drift_report(ref_meta["sample"], ref_meta["bin_edges"], ref_meta["bin_probs"], wide)
        self.assertTrue(rep_wide["drift_detected"])

        const_ref = np.full(50, 7.0)
        const_meta = build_reference_distribution(const_ref, n_bins=10)
        rep_empty = compute_drift_report(const_meta["sample"], const_meta["bin_edges"], const_meta["bin_probs"], np.array([]))
        self.assertFalse(rep_empty["drift_detected"])
        self.assertEqual(rep_empty["n_current"], 0)

    def test_cli_end_to_end_and_tamper_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            models_dir = tmp_path / "models"
            preds_dir = tmp_path / "preds"

            rc = cli_main([
                "train",
                "--data", str(REAL_SENSOR_CSV),
                "--models-dir", str(models_dir),
                "--max-train-samples", "250",
            ])
            self.assertEqual(rc, 0)

            rc = cli_main(["verify-models", "--models-dir", str(models_dir)])
            self.assertEqual(rc, 0)

            rc = cli_main([
                "score-batch",
                "--data", str(REAL_SENSOR_CSV),
                "--models-dir", str(models_dir),
                "--output-dir", str(preds_dir),
                "--device", "2",
                "--sensor", "3",
            ])
            self.assertEqual(rc, 0)

            target = models_dir / "model_2_3.json"
            payload = json.loads(target.read_text(encoding="utf-8"))
            payload["payload"]["svm"]["gamma"] += 1.0
            target.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ModelIntegrityError):
                cli_main(["verify-models", "--models-dir", str(models_dir)])

            with self.assertRaises(SystemExit):
                cli_main(["unknown-cmd"])


if __name__ == "__main__":
    unittest.main()
