"""Small-sample statistics for eval reporting. No scipy: these are a few lines each."""
from __future__ import annotations

import math


def wilson(hits: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson score interval for a proportion. Unlike the normal approximation it stays inside [0, 1]
    and behaves at 0/n and n/n, which is exactly where small eval sets live (e.g. 50/50 escalations caught)."""
    if n == 0:
        return None
    p = hits / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


def cohen_kappa(a: list[bool], b: list[bool]) -> float | None:
    """Agreement between two raters beyond chance. 1 = perfect, 0 = chance level, < 0 = worse than chance.
    Raw % agreement is misleading when one label dominates: if 90% of replies are faithful, a judge that
    always says 'faithful' agrees 90% of the time and has kappa 0."""
    n = len(a)
    if n == 0 or n != len(b):
        return None
    observed = sum(x == y for x, y in zip(a, b)) / n
    pa, pb = sum(a) / n, sum(b) / n
    expected = pa * pb + (1 - pa) * (1 - pb)
    if expected == 1:
        return 1.0 if observed == 1 else 0.0
    return round((observed - expected) / (1 - expected), 4)
