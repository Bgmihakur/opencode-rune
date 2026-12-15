"""Statistical summaries with sample counts and deterministic bootstrap uncertainty (ATH-ELIA-ECON-01).

Percentiles use linear interpolation between closest ranks (the 'inclusive' method). Confidence
intervals for the mean use a deterministic bootstrap over the observed sample (fixed seed, 1000
resamples, percentile method). Small samples produce unstable/wide intervals and must be reported
alongside the sample count; no statistical-significance claims are made from tiny samples.
"""
from __future__ import annotations

import math
import random
from typing import Any, Iterable

BOOTSTRAP_SEED = 20261216
BOOTSTRAP_SAMPLES = 1000
BOOTSTRAP_METHOD = "deterministic percentile bootstrap of the mean (1000 resamples, seed=20261216, linear interpolation)"


def percentile(sorted_values: list[float], q: float) -> float | None:
    if not sorted_values:
        return None
    if q <= 0:
        return sorted_values[0]
    if q >= 1:
        return sorted_values[-1]
    pos = (len(sorted_values) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def summary_stats(values: Iterable[Any], *, seed: int = BOOTSTRAP_SEED, samples: int = BOOTSTRAP_SAMPLES) -> dict[str, Any]:
    vals: list[float] = []
    for v in values:
        if v is None or isinstance(v, bool):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            vals.append(f)
    n = len(vals)
    if n == 0:
        return {
            "status": "unavailable", "reason": "no_samples", "count": 0,
            "mean": None, "median": None, "p75": None, "p90": None, "p95": None, "max": None, "min": None,
            "stdev": None, "sem": None, "ci95_low": None, "ci95_high": None,
            "uncertainty": {"status": "unavailable", "method": BOOTSTRAP_METHOD, "resamples": samples, "seed": seed},
        }
    sv = sorted(vals)
    mean = sum(sv) / n
    median = percentile(sv, 0.5)
    p75 = percentile(sv, 0.75)
    p90 = percentile(sv, 0.90)
    p95 = percentile(sv, 0.95)
    if n >= 2:
        var = sum((x - mean) ** 2 for x in sv) / (n - 1)
        stdev = math.sqrt(var)
        sem = stdev / math.sqrt(n)
        rng = random.Random(seed)
        means = []
        for _ in range(max(100, int(samples))):
            draw = [sv[rng.randrange(n)] for _ in range(n)]
            means.append(sum(draw) / n)
        means.sort()
        ci_low = percentile(means, 0.025)
        ci_high = percentile(means, 0.975)
        unc = {"status": "estimated", "method": BOOTSTRAP_METHOD, "resamples": int(samples), "seed": seed, "note": "bootstrap uncertainty; small n yields unstable intervals"}
    else:
        stdev = None
        sem = None
        ci_low = None
        ci_high = None
        unc = {"status": "unavailable", "reason": "n_lt_2_cannot_estimate_uncertainty", "method": BOOTSTRAP_METHOD, "resamples": int(samples), "seed": seed}
    return {
        "status": "ok", "count": n,
        "mean": mean, "median": median, "p75": p75, "p90": p90, "p95": p95, "max": max(sv), "min": min(sv),
        "stdev": stdev, "sem": sem, "ci95_low": ci_low, "ci95_high": ci_high,
        "sample_count": n, "uncertainty": unc,
    }


def ratio_metric(numerator: float | None, denominator: float | int | None, *, name: str = "metric", zero_reason: str | None = None) -> dict[str, Any]:
    """Return a ratio with explicit undefined state when the denominator is zero/unavailable."""
    if numerator is None or denominator is None:
        return {"value": None, "status": "unavailable", "reason": "numerator_or_denominator_unavailable", "numerator": numerator, "denominator": denominator}
    if denominator == 0:
        return {"value": None, "status": "undefined", "reason": zero_reason or f"{name}: zero denominator", "numerator": numerator, "denominator": denominator}
    return {"value": numerator / denominator, "status": "defined", "numerator": numerator, "denominator": denominator}
