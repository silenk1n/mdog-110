import numpy as np
from cleaner.vol_stats import calc_vol_zscore


def test_zscore_normal():
    history = [100.0] * 72
    current = 300.0
    z = calc_vol_zscore(current, history)
    assert z >= 5.0


def test_zscore_with_variance():
    rng = np.random.default_rng(42)
    history = list(rng.normal(100, 20, 72))
    current = 160.0
    z = calc_vol_zscore(current, history)
    assert 2.5 < z < 4.0


def test_zscore_insufficient_data():
    history = [100.0, 200.0]
    z = calc_vol_zscore(150.0, history)
    assert z == 0.0


def test_zscore_uses_sample_std_ddof_1():
    """Z-score should use sample std (ddof=1), not population std (ddof=0).

    For a small window where the difference matters: history of 10 values
    with known mean and variance. Population std (ddof=0) divides by N=10,
    sample std (ddof=1) divides by N-1=9. The ratio is sqrt(10/9) ≈ 1.0541,
    so the z-score under ddof=1 is ~5% smaller than under ddof=0.

    Hand-computed expected values for history=[1,2,3,4,5,6,7,8,9,10],
    current=20:
        mean = 5.5
        sum of squared deviations = 82.5
        sample_std (ddof=1) = sqrt(82.5 / 9) ≈ 3.0277
        z (ddof=1) = (20 - 5.5) / 3.0277 ≈ 4.7889
        pop_std (ddof=0) = sqrt(82.5 / 10) ≈ 2.8723
        z (ddof=0) = (20 - 5.5) / 2.8723 ≈ 5.0484  → would be capped to 5.0

    The ddof=1 result must be < 5.0 (not capped) and ≈ 4.789.
    """
    history = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    z = calc_vol_zscore(20.0, history)
    # Tight bounds that ddof=0 would fail (would return 5.0 cap)
    assert 4.78 < z < 4.80, f"Expected ddof=1 z≈4.789, got {z}"


def test_zscore_zero_std_returns_cap():
    """When all history values are identical (std=0), spike returns MAX cap."""
    history = [50.0] * 12
    z_high = calc_vol_zscore(100.0, history)
    z_low = calc_vol_zscore(50.0, history)
    assert z_high == 5.0
    assert z_low == 0.0
