"""Distribution drift monitoring using Population Stability Index (PSI) and KS test."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy import stats

from anomaly_detection.config import DriftConfig

_EPS = 1e-6


def build_reference_distribution(values: np.ndarray, n_bins: int = 10, max_sample: int = 500, seed: int = 42) -> dict[str, Any]:
    """Summarize a 1D training array into quantile bin edges, proportions, and a bounded sample."""
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size == 0 or not np.isfinite(arr).all():
        raise ValueError("Reference values must be non-empty and finite")

    quantiles = np.linspace(0.0, 1.0, n_bins + 1)
    edges = np.quantile(arr, quantiles)
    unique_edges = np.unique(edges)
    if unique_edges.size < 2:
        center = float(arr[0])
        unique_edges = np.array([center - 0.5, center + 0.5], dtype=np.float64)

    counts, _ = np.histogram(arr, bins=unique_edges)
    probs = (counts.astype(np.float64) / float(arr.size)).tolist()

    if arr.size > max_sample:
        rng = np.random.default_rng(seed)
        sample_idx = np.sort(rng.choice(arr.size, size=max_sample, replace=False))
        sample = arr[sample_idx]
    else:
        sample = arr

    return {
        "n_reference": int(arr.size),
        "mean": float(np.mean(arr)),
        "std": float(np.std(arr)),
        "min": float(np.min(arr)),
        "max": float(np.max(arr)),
        "quantiles": {
            "p05": float(np.quantile(arr, 0.05)),
            "p50": float(np.quantile(arr, 0.50)),
            "p95": float(np.quantile(arr, 0.95)),
        },
        "bin_edges": [float(x) for x in unique_edges],
        "bin_probs": [float(p) for p in probs],
        "sample": [float(x) for x in sample],
    }


def compute_drift_report(
    reference_values: np.ndarray,
    reference_bin_edges: list[float],
    reference_bin_probs: list[float],
    current_values: np.ndarray,
    config: DriftConfig | None = None,
) -> dict[str, Any]:
    """Compute PSI and two-sample KS drift metrics between training reference and current data."""
    cfg = config or DriftConfig()
    curr = np.asarray(current_values, dtype=np.float64).reshape(-1)
    ref = np.asarray(reference_values, dtype=np.float64).reshape(-1)

    if curr.size == 0 or ref.size == 0:
        return {
            "n_current": int(curr.size),
            "psi": 0.0,
            "ks_statistic": 0.0,
            "ks_pvalue": 1.0,
            "drift_detected": False,
        }

    edges = np.asarray(reference_bin_edges, dtype=np.float64)
    if edges.size >= 2:
        bounded_edges = edges.copy()
        bounded_edges[0] = -np.inf
        bounded_edges[-1] = np.inf
        curr_counts, _ = np.histogram(curr, bins=bounded_edges)
        curr_probs = curr_counts.astype(np.float64) / float(curr.size)
        ref_probs = np.asarray(reference_bin_probs, dtype=np.float64)
        p_ref = np.clip(ref_probs, _EPS, 1.0)
        p_cur = np.clip(curr_probs, _EPS, 1.0)
        p_ref = p_ref / p_ref.sum()
        p_cur = p_cur / p_cur.sum()
        psi = float(np.sum((p_cur - p_ref) * np.log(p_cur / p_ref)))
    else:
        psi = 0.0

    ks_res = stats.ks_2samp(ref, curr)
    ks_stat = float(ks_res.statistic) if math.isfinite(float(ks_res.statistic)) else 0.0
    ks_pval = float(ks_res.pvalue) if math.isfinite(float(ks_res.pvalue)) else 1.0

    drift_detected = bool((psi >= cfg.psi_threshold) or (ks_pval < cfg.ks_alpha))
    return {
        "n_current": int(curr.size),
        "psi": psi,
        "ks_statistic": ks_stat,
        "ks_pvalue": ks_pval,
        "drift_detected": drift_detected,
    }
