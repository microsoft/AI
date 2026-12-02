"""Production-ready IoT sensor anomaly detection package."""

from anomaly_detection.config import DriftConfig, ServerConfig, TrainingConfig
from anomaly_detection.model import ModelArtifact, OneClassRBFSVM, RobustStandardScaler
from anomaly_detection.pipeline import ModelRegistry, score_batch, train_all_models
from anomaly_detection.schemas import (
    ModelIntegrityError,
    ModelNotFoundError,
    ValidationError,
)
from anomaly_detection.server import create_server

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "DriftConfig",
    "ModelArtifact",
    "ModelIntegrityError",
    "ModelNotFoundError",
    "ModelRegistry",
    "OneClassRBFSVM",
    "RobustStandardScaler",
    "ServerConfig",
    "TrainingConfig",
    "ValidationError",
    "create_server",
    "score_batch",
    "train_all_models",
]
