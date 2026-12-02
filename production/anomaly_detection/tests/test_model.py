"""Mathematical, numerical, security, and serialization tests for OneClassRBFSVM."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from anomaly_detection.config import TrainingConfig
from anomaly_detection.model import ModelArtifact, OneClassRBFSVM, RobustStandardScaler
from anomaly_detection.schemas import ModelIntegrityError, ValidationError


class TestOneClassRBFSVM(unittest.TestCase):
    def test_kkt_optimality_and_outlier_separation(self) -> None:
        rng = np.random.default_rng(7)
        inliers = rng.normal(loc=50.0, scale=2.0, size=(200, 1))
        scaler = RobustStandardScaler().fit(inliers)
        z_in = scaler.transform(inliers)

        svm = OneClassRBFSVM(nu=0.05, gamma="scale", max_iter=5000, tol=1e-5, seed=7).fit(z_in)
        self.assertIsNotNone(svm.kkt_violation_)
        self.assertLessEqual(svm.kkt_violation_, 1e-4)

        preds_in = svm.predict(z_in)
        inlier_rate = float(np.mean(preds_in == 0))
        self.assertGreaterEqual(inlier_rate, 0.90)
        self.assertLessEqual(inlier_rate, 0.99)

        outliers = np.array([[10.0], [90.0], [120.0], [-20.0]], dtype=np.float64)
        preds_out = svm.predict(scaler.transform(outliers))
        self.assertTrue(np.all(preds_out == 1))

    def test_constant_feature_stability_and_non_finite_rejection(self) -> None:
        const_x = np.full((30, 1), 42.0, dtype=np.float64)
        scaler = RobustStandardScaler().fit(const_x)
        z = scaler.transform(const_x)
        self.assertTrue(np.all(np.isfinite(z)))
        self.assertTrue(np.allclose(z, 0.0))

        svm = OneClassRBFSVM(nu=0.05, max_iter=1000).fit(z)
        scores = svm.anomaly_score(z)
        self.assertTrue(np.all(np.isfinite(scores)))

        bad_x = np.array([[1.0], [np.nan], [2.0], [3.0], [4.0]], dtype=np.float64)
        with self.assertRaises(ValidationError):
            RobustStandardScaler().fit(bad_x)
        with self.assertRaises(ValidationError):
            svm.predict(np.array([[np.inf]], dtype=np.float64))

    def test_json_roundtrip_and_sha256_tamper_detection(self) -> None:
        rng = np.random.default_rng(123)
        values = rng.normal(loc=12.5, scale=1.4, size=120)
        artifact = ModelArtifact.fit_sensor(device=1, sensor=1, values=values, config=TrainingConfig(nu=0.05))

        probe = np.array([10.0, 12.5, 15.0, 40.0], dtype=np.float64)
        orig_scores, orig_preds = artifact.score_values(probe)

        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "model_1_1.json"
            digest = artifact.save(model_path)
            self.assertEqual(len(digest), 64)

            loaded = ModelArtifact.load(model_path)
            loaded_scores, loaded_preds = loaded.score_values(probe)
            self.assertTrue(np.allclose(orig_scores, loaded_scores, atol=1e-12, rtol=1e-12))
            self.assertTrue(np.array_equal(orig_preds, loaded_preds))

            raw = json.loads(model_path.read_text(encoding="utf-8"))
            raw["payload"]["svm"]["rho"] += 0.5
            model_path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(ModelIntegrityError):
                ModelArtifact.load(model_path)

    def test_artifact_rejects_unsupported_schema_model_type_and_nan_json(self) -> None:
        rng = np.random.default_rng(124)
        values = rng.normal(loc=25.0, scale=2.0, size=100)
        artifact = ModelArtifact.fit_sensor(device=2, sensor=3, values=values, config=TrainingConfig(nu=0.05))

        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "model_2_3.json"
            artifact.save(base_path)
            raw = json.loads(base_path.read_text(encoding="utf-8"))

            for field, bad_value in (("schema_version", "9.9.9"), ("model_type", "OtherModel")):
                tampered = json.loads(json.dumps(raw))
                tampered["payload"][field] = bad_value
                canonical = json.dumps(
                    tampered["payload"], sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
                tampered["sha256"] = hashlib.sha256(canonical).hexdigest()
                bad_path = Path(tmp) / f"bad_{field}.json"
                bad_path.write_text(json.dumps(tampered), encoding="utf-8")
                with self.assertRaises(ModelIntegrityError):
                    ModelArtifact.load(bad_path)

            nan_path = Path(tmp) / "nan_rho.json"
            rho_val = repr(raw["payload"]["svm"]["rho"])
            nan_text = base_path.read_text(encoding="utf-8").replace(f'"rho": {rho_val}', '"rho": NaN', 1)
            self.assertIn(": NaN", nan_text)
            nan_path.write_text(nan_text, encoding="utf-8")
            with self.assertRaises(ModelIntegrityError):
                ModelArtifact.load(nan_path)

    def test_zero_pickle_imports_in_package(self) -> None:
        for py_file in SRC_DIR.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn("pickle", alias.name, f"Forbidden pickle import in {py_file}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn("pickle", node.module, f"Forbidden pickle import in {py_file}")


if __name__ == "__main__":
    unittest.main()
