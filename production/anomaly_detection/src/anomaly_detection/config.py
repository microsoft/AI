"""Validated configuration dataclasses for training, drift monitoring, and serving."""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class TrainingConfig:
    """Hyperparameters and convergence bounds for One-Class RBF-SVM training."""

    nu: float = 0.05
    gamma: float | str = "scale"
    max_train_samples: int = 500
    max_iter: int = 5000
    tol: float = 1e-5
    seed: int = 42
    min_samples: int = 20

    def __post_init__(self) -> None:
        if isinstance(self.nu, bool) or not (0.0 < float(self.nu) < 1.0):
            raise ValueError(f"nu must be strictly between 0 and 1, got {self.nu!r}")
        if isinstance(self.gamma, str):
            if self.gamma != "scale":
                raise ValueError(f"gamma string must be 'scale', got {self.gamma!r}")
        elif isinstance(self.gamma, bool) or not (
            isinstance(self.gamma, (int, float))
            and math.isfinite(float(self.gamma))
            and float(self.gamma) > 0.0
        ):
            raise ValueError(f"gamma must be 'scale' or a positive finite float, got {self.gamma!r}")
        if self.min_samples < 5:
            raise ValueError(f"min_samples must be >= 5, got {self.min_samples!r}")
        if self.max_train_samples < self.min_samples:
            raise ValueError(
                f"max_train_samples ({self.max_train_samples}) must be >= min_samples ({self.min_samples})"
            )
        if self.max_iter < 100:
            raise ValueError(f"max_iter must be >= 100, got {self.max_iter!r}")
        if self.tol <= 0.0 or not math.isfinite(self.tol):
            raise ValueError(f"tol must be a positive finite float, got {self.tol!r}")


@dataclass(frozen=True)
class DriftConfig:
    """Thresholds for PSI and Kolmogorov-Smirnov distribution drift detection."""

    psi_threshold: float = 0.2
    ks_alpha: float = 0.01
    n_bins: int = 10

    def __post_init__(self) -> None:
        if self.psi_threshold <= 0.0 or not math.isfinite(self.psi_threshold):
            raise ValueError(f"psi_threshold must be > 0, got {self.psi_threshold!r}")
        if not (0.0 < self.ks_alpha < 1.0):
            raise ValueError(f"ks_alpha must be in (0, 1), got {self.ks_alpha!r}")
        if self.n_bins < 2:
            raise ValueError(f"n_bins must be >= 2, got {self.n_bins!r}")


@dataclass(frozen=True)
class ServerConfig:
    """Runtime limits and network binding for the real-time scoring HTTP server."""

    host: str = "127.0.0.1"
    port: int = 8080
    max_request_bytes: int = 1_048_576
    max_batch_size: int = 10_000

    def __post_init__(self) -> None:
        if not self.host or not isinstance(self.host, str):
            raise ValueError(f"host must be a non-empty string, got {self.host!r}")
        if isinstance(self.port, bool) or not (0 <= int(self.port) <= 65535):
            raise ValueError(f"port must be in [0, 65535], got {self.port!r}")
        if self.max_request_bytes < 256:
            raise ValueError(f"max_request_bytes must be >= 256, got {self.max_request_bytes!r}")
        if self.max_batch_size < 1:
            raise ValueError(f"max_batch_size must be >= 1, got {self.max_batch_size!r}")
