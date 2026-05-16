from __future__ import annotations
import numpy as np

MIN_BARS = 10
MAX_ZSCORE = 5.0


def calc_vol_zscore(current: float, history: list[float]) -> float:
    if len(history) < MIN_BARS:
        return 0.0
    arr = np.array(history, dtype=np.float64)
    mean = arr.mean()
    std = arr.std(ddof=1)
    if std < 1e-9:
        if current > mean:
            return MAX_ZSCORE
        elif current < mean:
            return -MAX_ZSCORE
        return 0.0
    z = (current - mean) / std
    return min(max(z, -MAX_ZSCORE), MAX_ZSCORE)
