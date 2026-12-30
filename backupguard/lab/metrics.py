"""Detection figures from finished trials.

"Positive" means damaged. A check that could not reach an answer is counted as
inconclusive and is never added to the healthy or the detected ones. A figure
whose divisor is zero is None, shown as "undefined".
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from typing import Any

from .scoring import CORRECTLY_HEALTHY, DETECTED, FALSE_ALARM, INCONCLUSIVE, MISSED


def summarise(trials: Sequence[dict[str, Any]], method: str) -> dict[str, Any]:
    """Summarise one method over ``trials`` that ended without an error."""
    results = [(t["fault"] is not None, t["methods"][method]) for t in trials]
    outcomes = Counter(r["outcome"] for _, r in results)
    tp, tn = outcomes[DETECTED], outcomes[CORRECTLY_HEALTHY]
    fp, fn = outcomes[FALSE_ALARM], outcomes[MISSED]
    damaged = sum(is_damaged for is_damaged, _ in results)
    precision, recall = _ratio(tp, tp + fp), _ratio(tp, tp + fn)
    named = [r["exact"] for _, r in results if r["exact"] is not None]
    seconds = [r["seconds"] for _, r in results]
    read = sum(r["bytes_read"] for _, r in results)
    memory = [r["peak_memory"] for _, r in results if r["peak_memory"] is not None]
    return {
        "trials": len(results),
        "damaged": damaged,
        "healthy": len(results) - damaged,
        "true_positives": tp,
        "true_negatives": tn,
        "false_positives": fp,
        "false_negatives": fn,
        "inconclusive": outcomes[INCONCLUSIVE],
        # Of all damaged backups, also those with no answer.
        "detection_rate": _ratio(tp, damaged),
        "detection_interval": wilson(tp, damaged),
        "false_alarm_rate": _ratio(fp, len(results) - damaged),
        "precision": precision,
        "recall": recall,  # of the damaged backups with an answer
        "f1": _ratio(2 * tp, 2 * tp + fp + fn),
        # Exactly the right status. Only L3 names what is wrong.
        "classification_accuracy": _ratio(sum(named), len(named)),
        "median_seconds": percentile(seconds, 50),
        "p95_seconds": percentile(seconds, 95),
        "peak_memory": max(memory, default=None),
        "bytes_read": read,
        "bytes_per_second": _ratio(read, sum(seconds)) or None,
    }


def by_fault(trials: Sequence[dict[str, Any]], methods: Sequence[str]) -> list[dict[str, Any]]:
    """Count detections of every kind of fault, in the order they first appear."""
    rows: dict[str, dict[str, Any]] = {}
    for trial in trials:
        if trial["fault"] is None:
            continue
        row = rows.setdefault(trial["fault"], {
            "fault": trial["fault"], "class": trial["class"], "description": trial["description"],
            "trials": 0, "detected": dict.fromkeys(methods, 0),
        })
        row["trials"] += 1
        for method in methods:
            row["detected"][method] += trial["methods"][method]["outcome"] == DETECTED
    return list(rows.values())


def confusion(trials: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Count expected against reported statuses of L3."""
    counts = Counter(
        (t["expected"], " + ".join(t["methods"]["l3"]["reported"]) or "no answer") for t in trials
    )
    return [
        {"expected": expected, "reported": reported, "trials": count}
        for (expected, reported), count in sorted(counts.items())
    ]


def percentile(values: Sequence[float], percent: float) -> float | None:
    """The median averages the middle two; others are the nearest rank."""
    if not values:
        return None
    ordered = sorted(values)
    if percent == 50 and len(ordered) % 2 == 0:
        middle = len(ordered) // 2
        return (ordered[middle - 1] + ordered[middle]) / 2
    return ordered[max(0, math.ceil(percent / 100 * len(ordered)) - 1)]


def wilson(successes: int, total: int) -> tuple[float, float] | None:
    """95% confidence interval of a share."""
    if not total:
        return None
    z, share = 1.959964, successes / total
    middle = share + z * z / (2 * total)
    spread = z * math.sqrt(share * (1 - share) / total + z * z / (4 * total * total))
    divisor = 1 + z * z / total
    low = (middle - spread) / divisor if successes else 0.0
    high = (middle + spread) / divisor if successes < total else 1.0
    return low, high


def _ratio(part: float, whole: float) -> float | None:
    return part / whole if whole else None
