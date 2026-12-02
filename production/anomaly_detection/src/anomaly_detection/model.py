"""Numerically stable One-Class RBF-SVM and zero-pickle SHA-256 artifact serialization."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any, ClassVar

import numpy as np

from anomaly_detection.config import TrainingConfig
from anomaly_detection.drift import build_reference_distribution
from anomaly_detection.schemas import ModelIntegrityError, ValidationError


def _validate_2d_finite(X: np.ndarray, name: str = "X") -> np.ndarray:
    arr = np.asarray(X, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    if arr.ndim != 2 or arr.shape[0] == 0 or arr.shape[1] == 0:
        raise ValidationError(f"{name} must be a non-empty 2D array, got shape {arr.shape}")
    if not np.isfinite(arr).all():
        raise ValidationError(f"{name} contains non-finite values (NaN or Inf)")
    return arr


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant is not allowed: {token}")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class RobustStandardScaler:
    """Feature-wise standardization with zero-variance guard."""

    def __init__(self, mean: np.ndarray | None = None, scale: np.ndarray | None = None) -> None:
        self.mean_: np.ndarray | None = None if mean is None else np.asarray(mean, dtype=np.float64)
        self.scale_: np.ndarray | None = None if scale is None else np.asarray(scale, dtype=np.float64)

    def fit(self, X: np.ndarray) -> "RobustStandardScaler":
        arr = _validate_2d_finite(X, "X")
        mean = np.mean(arr, axis=0)
        std = np.std(arr, axis=0)
        scale = np.where(std < 1e-12, 1.0, std)
        self.mean_ = mean
        self.scale_ = scale
        return self

    def transform(self, X: np.ndarray) -> np.ndarray:
        if self.mean_ is None or self.scale_ is None:
            raise RuntimeError("Scaler must be fitted before calling transform")
        arr = _validate_2d_finite(X, "X")
        if arr.shape[1] != self.mean_.shape[0]:
            raise ValidationError(
                f"Expected {self.mean_.shape[0]} features, got {arr.shape[1]}"
            )
        return (arr - self.mean_) / self.scale_

    def fit_transform(self, X: np.ndarray) -> np.ndarray:
        return self.fit(X).transform(X)

    def to_dict(self) -> dict[str, Any]:
        if self.mean_ is None or self.scale_ is None:
            raise RuntimeError("Scaler is not fitted")
        return {
            "mean": [float(v) for v in self.mean_],
            "scale": [float(v) for v in self.scale_],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RobustStandardScaler":
        mean = np.asarray(data["mean"], dtype=np.float64)
        scale = np.asarray(data["scale"], dtype=np.float64)
        if mean.ndim != 1 or scale.ndim != 1 or mean.shape != scale.shape or mean.size == 0:
            raise ModelIntegrityError("Invalid scaler dimensions in model artifact")
        if not np.isfinite(mean).all() or not np.isfinite(scale).all() or np.any(scale <= 0.0):
            raise ModelIntegrityError("Invalid non-finite or non-positive scaler parameters")
        return cls(mean=mean, scale=scale)


def _rbf_kernel(A: np.ndarray, B: np.ndarray, gamma: float) -> np.ndarray:
    a_sq = np.sum(A * A, axis=1, keepdims=True)
    b_sq = np.sum(B * B, axis=1, keepdims=True).T
    sq_dist = np.maximum(a_sq + b_sq - 2.0 * (A @ B.T), 0.0)
    return np.exp(-gamma * sq_dist)


class OneClassRBFSVM:
    """Scholkopf One-Class SVM with RBF kernel solved via Working-Set Selection SMO."""

    def __init__(
        self,
        nu: float = 0.05,
        gamma: float | str = "scale",
        max_iter: int = 5000,
        tol: float = 1e-5,
        seed: int = 42,
    ) -> None:
        if isinstance(nu, bool) or not (0.0 < float(nu) < 1.0):
            raise ValueError(f"nu must be in (0, 1), got {nu!r}")
        self.nu = float(nu)
        self.gamma = gamma
        self.max_iter = int(max_iter)
        self.tol = float(tol)
        self.seed = int(seed)

        self.gamma_: float | None = None
        self.rho_: float | None = None
        self.support_vectors_: np.ndarray | None = None
        self.dual_coef_: np.ndarray | None = None
        self.kkt_violation_: float | None = None
        self.n_iter_: int = 0

    def fit(self, X: np.ndarray) -> "OneClassRBFSVM":
        Z = _validate_2d_finite(X, "X")
        n_samples, n_features = Z.shape
        if n_samples < 5:
            raise ValidationError(f"Need at least 5 samples to fit OneClassRBFSVM, got {n_samples}")

        if self.gamma == "scale":
            var = float(np.var(Z))
            gamma_val = 1.0 / (float(n_features) * max(var, 1e-12))
        else:
            gamma_val = float(self.gamma)
        self.gamma_ = gamma_val

        K = _rbf_kernel(Z, Z, gamma_val)
        c_bound = 1.0 / (self.nu * float(n_samples))

        alpha = np.zeros(n_samples, dtype=np.float64)
        rng = np.random.default_rng(self.seed)
        perm = rng.permutation(n_samples)
        if c_bound >= 1.0:
            alpha[perm[0]] = 1.0
        else:
            n_full = int(math.floor(1.0 / c_bound))
            n_full = min(n_full, n_samples)
            if n_full > 0:
                alpha[perm[:n_full]] = c_bound
            rem = 1.0 - float(n_full) * c_bound
            if rem > 0.0 and n_full < n_samples:
                alpha[perm[n_full]] = rem

        g = K @ alpha
        diag_K = np.diag(K)
        eps_bound = 1e-12
        kkt_violation = float("inf")
        iters = 0

        for iters in range(1, self.max_iter + 1):
            up_mask = alpha < (c_bound - eps_bound)
            down_mask = alpha > eps_bound
            if not np.any(up_mask) or not np.any(down_mask):
                kkt_violation = 0.0
                break

            j_idx = int(np.argmax(np.where(down_mask, g, -np.inf)))
            g_max = float(g[j_idx])
            g_min = float(np.min(np.where(up_mask, g, np.inf)))
            kkt_violation = g_max - g_min
            if kkt_violation <= self.tol:
                break

            cand_mask = up_mask & (g < g_max)
            if not np.any(cand_mask):
                break
            b_vec = g_max - g
            a_vec = np.maximum(diag_K[j_idx] + diag_K - 2.0 * K[:, j_idx], 1e-12)
            obj_gain = np.where(cand_mask, (b_vec * b_vec) / a_vec, -np.inf)
            i_idx = int(np.argmax(obj_gain))
            if i_idx == j_idx:
                break

            eta = float(K[i_idx, i_idx] + K[j_idx, j_idx] - 2.0 * K[i_idx, j_idx])
            max_step = min(c_bound - float(alpha[i_idx]), float(alpha[j_idx]))
            min_step = max(-float(alpha[i_idx]), float(alpha[j_idx]) - c_bound)

            if eta > 1e-12:
                delta = (float(g[j_idx]) - float(g[i_idx])) / eta
                delta = min(max(delta, min_step), max_step)
            else:
                delta = max_step

            if abs(delta) <= 1e-15:
                break

            alpha[i_idx] += delta
            alpha[j_idx] -= delta
            g += delta * (K[:, i_idx] - K[:, j_idx])

        g = K @ alpha
        free_mask = (alpha > 1e-9) & (alpha < (c_bound - 1e-9))
        if np.any(free_mask):
            rho = float(np.median(g[free_mask]))
        else:
            up_mask = alpha < (c_bound - 1e-9)
            down_mask = alpha > 1e-9
            g_low = float(np.min(g[up_mask])) if np.any(up_mask) else float(np.mean(g))
            g_high = float(np.max(g[down_mask])) if np.any(down_mask) else float(np.mean(g))
            rho = 0.5 * (g_low + g_high)

        sv_mask = alpha > 1e-9
        if not np.any(sv_mask):
            sv_mask = np.argmax(alpha)
            self.support_vectors_ = Z[sv_mask : sv_mask + 1].copy()
            self.dual_coef_ = np.array([1.0], dtype=np.float64)
        else:
            self.support_vectors_ = Z[sv_mask].copy()
            self.dual_coef_ = alpha[sv_mask].copy()

        self.rho_ = rho
        self.kkt_violation_ = max(0.0, float(kkt_violation))
        self.n_iter_ = iters
        return self

    def decision_function(self, X: np.ndarray) -> np.ndarray:
        """Signed distance to separating hyperplane (>= 0 inlier, < 0 anomaly)."""
        if (
            self.support_vectors_ is None
            or self.dual_coef_ is None
            or self.gamma_ is None
            or self.rho_ is None
        ):
            raise RuntimeError("OneClassRBFSVM must be fitted before calling decision_function")
        Z = _validate_2d_finite(X, "X")
        if Z.shape[1] != self.support_vectors_.shape[1]:
            raise ValidationError(
                f"Expected {self.support_vectors_.shape[1]} features, got {Z.shape[1]}"
            )
        K_eval = _rbf_kernel(Z, self.support_vectors_, self.gamma_)
        return K_eval @ self.dual_coef_ - self.rho_

    def anomaly_score(self, X: np.ndarray) -> np.ndarray:
        """Continuous anomaly score where higher values indicate stronger anomalies."""
        return -self.decision_function(X)

    def predict(self, X: np.ndarray) -> np.ndarray:
        """Binary anomaly prediction: 1 for anomaly, 0 for normal."""
        return np.where(self.decision_function(X) < 0.0, 1, 0).astype(np.int64)

    def to_dict(self) -> dict[str, Any]:
        if (
            self.support_vectors_ is None
            or self.dual_coef_ is None
            or self.gamma_ is None
            or self.rho_ is None
        ):
            raise RuntimeError("OneClassRBFSVM is not fitted")
        return {
            "gamma": float(self.gamma_),
            "rho": float(self.rho_),
            "support_vectors": [[float(v) for v in row] for row in self.support_vectors_],
            "dual_coef": [float(v) for v in self.dual_coef_],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], nu: float = 0.05) -> "OneClassRBFSVM":
        gamma = float(data["gamma"])
        rho = float(data["rho"])
        sv = np.asarray(data["support_vectors"], dtype=np.float64)
        dual = np.asarray(data["dual_coef"], dtype=np.float64)
        if not math.isfinite(gamma) or gamma <= 0.0 or not math.isfinite(rho):
            raise ModelIntegrityError("Invalid gamma or rho in model artifact")
        if sv.ndim != 2 or sv.shape[0] == 0 or sv.shape[1] == 0 or not np.isfinite(sv).all():
            raise ModelIntegrityError("Invalid support_vectors in model artifact")
        if dual.ndim != 1 or dual.shape[0] != sv.shape[0] or not np.isfinite(dual).all():
            raise ModelIntegrityError("Invalid dual_coef in model artifact")
        model = cls(nu=nu, gamma=gamma)
        model.gamma_ = gamma
        model.rho_ = rho
        model.support_vectors_ = sv
        model.dual_coef_ = dual
        return model


@dataclass
class ModelArtifact:
    """Self-contained, integrity-checked model bundle for one (Device, Sensor) stream."""

    SUPPORTED_SCHEMA_VERSION: ClassVar[str] = "1.0.0"
    EXPECTED_MODEL_TYPE: ClassVar[str] = "OneClassRBFSVM"

    device: int
    sensor: int
    scaler: RobustStandardScaler
    svm: OneClassRBFSVM
    training_config: dict[str, Any]
    training_metrics: dict[str, Any]
    reference_distribution: dict[str, Any]
    trained_at_utc: str
    schema_version: str = "1.0.0"

    @classmethod
    def fit_sensor(
        cls,
        device: int,
        sensor: int,
        values: np.ndarray,
        config: TrainingConfig | None = None,
    ) -> "ModelArtifact":
        cfg = config or TrainingConfig()
        raw = np.asarray(values, dtype=np.float64).reshape(-1)
        if raw.size < cfg.min_samples:
            raise ValidationError(
                f"Device={device} Sensor={sensor} has {raw.size} samples, minimum required is {cfg.min_samples}"
            )
        if not np.isfinite(raw).all():
            raise ValidationError(f"Device={device} Sensor={sensor} contains non-finite values")

        if raw.size > cfg.max_train_samples:
            rng = np.random.default_rng(cfg.seed)
            idx = np.sort(rng.choice(raw.size, size=cfg.max_train_samples, replace=False))
            train_vals = raw[idx]
        else:
            train_vals = raw

        X_train = train_vals.reshape(-1, 1)
        scaler = RobustStandardScaler().fit(X_train)
        Z_train = scaler.transform(X_train)

        svm = OneClassRBFSVM(
            nu=cfg.nu,
            gamma=cfg.gamma,
            max_iter=cfg.max_iter,
            tol=cfg.tol,
            seed=cfg.seed,
        ).fit(Z_train)

        preds = svm.predict(Z_train)
        ref_dist = build_reference_distribution(raw, seed=cfg.seed)

        metrics = {
            "n_train_total": int(raw.size),
            "n_train_used": int(train_vals.size),
            "n_support_vectors": int(svm.support_vectors_.shape[0]),
            "kkt_violation": float(svm.kkt_violation_ or 0.0),
            "n_iter": int(svm.n_iter_),
            "train_anomaly_rate": float(np.mean(preds)),
        }
        cfg_dict = {
            "nu": float(cfg.nu),
            "gamma": cfg.gamma if isinstance(cfg.gamma, str) else float(cfg.gamma),
            "max_train_samples": int(cfg.max_train_samples),
            "max_iter": int(cfg.max_iter),
            "tol": float(cfg.tol),
            "seed": int(cfg.seed),
            "min_samples": int(cfg.min_samples),
        }
        return cls(
            device=int(device),
            sensor=int(sensor),
            scaler=scaler,
            svm=svm,
            training_config=cfg_dict,
            training_metrics=metrics,
            reference_distribution=ref_dist,
            trained_at_utc=datetime.now(timezone.utc).isoformat(),
        )

    def score_values(self, values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Return (anomaly_scores, binary_predictions) for a 1D array of sensor readings."""
        arr = np.asarray(values, dtype=np.float64).reshape(-1, 1)
        Z = self.scaler.transform(arr)
        scores = self.svm.anomaly_score(Z)
        preds = np.where(scores > 0.0, 1, 0).astype(np.int64)
        return scores, preds

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "model_type": self.EXPECTED_MODEL_TYPE,
            "device": int(self.device),
            "sensor": int(self.sensor),
            "trained_at_utc": self.trained_at_utc,
            "training_config": self.training_config,
            "training_metrics": self.training_metrics,
            "reference_distribution": self.reference_distribution,
            "scaler": self.scaler.to_dict(),
            "svm": self.svm.to_dict(),
        }

    def save(self, path: str | Path) -> str:
        """Atomically serialize artifact with SHA-256 digest and return the hex digest."""
        payload = self.to_payload()
        digest = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
        envelope = {"payload": payload, "sha256": digest}
        _atomic_write_text(Path(path), json.dumps(envelope, indent=2, sort_keys=True, allow_nan=False) + "\n")
        return digest

    @classmethod
    def load(cls, path: str | Path) -> "ModelArtifact":
        """Load and SHA-256-verify a JSON model artifact without pickle."""
        file_path = Path(path)
        try:
            raw_obj = json.loads(file_path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
        except Exception as exc:
            raise ModelIntegrityError(f"Failed to read JSON model artifact {file_path}: {exc}") from exc

        if not isinstance(raw_obj, dict) or "payload" not in raw_obj or "sha256" not in raw_obj:
            raise ModelIntegrityError(f"Malformed artifact envelope in {file_path}")

        payload = raw_obj["payload"]
        expected_sha = raw_obj["sha256"]
        if not isinstance(payload, dict) or not isinstance(expected_sha, str):
            raise ModelIntegrityError(f"Invalid envelope field types in {file_path}")

        actual_sha = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise ModelIntegrityError(
                f"SHA-256 checksum mismatch for {file_path}: expected {expected_sha}, got {actual_sha}"
            )

        schema_version = payload.get("schema_version")
        if schema_version != cls.SUPPORTED_SCHEMA_VERSION:
            raise ModelIntegrityError(
                f"Unsupported artifact schema_version {schema_version!r} in {file_path}; "
                f"expected {cls.SUPPORTED_SCHEMA_VERSION!r}"
            )

        model_type = payload.get("model_type")
        if model_type != cls.EXPECTED_MODEL_TYPE:
            raise ModelIntegrityError(
                f"Unexpected model_type {model_type!r} in {file_path}; "
                f"expected {cls.EXPECTED_MODEL_TYPE!r}"
            )

        try:
            scaler = RobustStandardScaler.from_dict(payload["scaler"])
            nu = float(payload["training_config"]["nu"])
            svm = OneClassRBFSVM.from_dict(payload["svm"], nu=nu)
            return cls(
                device=int(payload["device"]),
                sensor=int(payload["sensor"]),
                scaler=scaler,
                svm=svm,
                training_config=dict(payload["training_config"]),
                training_metrics=dict(payload["training_metrics"]),
                reference_distribution=dict(payload["reference_distribution"]),
                trained_at_utc=str(payload["trained_at_utc"]),
                schema_version=str(payload["schema_version"]),
            )
        except ModelIntegrityError:
            raise
        except Exception as exc:
            raise ModelIntegrityError(f"Invalid payload structure in {file_path}: {exc}") from exc
