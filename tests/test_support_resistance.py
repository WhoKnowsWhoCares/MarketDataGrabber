"""Юнит-тесты чистых функций analytics/support_resistance.py (без ClickHouse)."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from analytics.support_resistance import cluster, pivots  # noqa: E402
from analytics.support_resistance import PIVOT_W  # noqa: E402


def _df(closes: list[float]) -> pd.DataFrame:
    """Синтетические дневные свечи: high = close+1, low = close-1."""
    n = len(closes)
    return pd.DataFrame({
        "bar_date": pd.date_range("2026-01-01", periods=n, freq="D"),
        "high": [c + 1 for c in closes],
        "low": [c - 1 for c in closes],
        "close": closes,
    })


class TestPivots:
    def test_triangle_shaped_series_finds_both_extrema(self):
        # V-образная форма: минимум в середине, максимумы по краям окна
        closes = [100] * PIVOT_W + list(range(100, 80, -2)) + [80] + list(range(80, 100, 2)) + [100] * PIVOT_W
        g = _df(closes)
        ph, pl = pivots(g)
        assert not pl.empty
        assert pl["level"].min() == 79  # low = 80 - 1
        assert not ph.empty

    def test_monotonic_series_has_no_pivots_inside(self):
        # строго монотонный рост: локальных минимумов внутри нет
        closes = list(range(100, 200, 1))
        g = _df(closes)
        ph, pl = pivots(g)
        assert pl.empty  # каждое low меньше соседей с обеих сторон не бывает

    def test_short_series_returns_empty(self):
        g = _df([100, 101, 102])
        ph, pl = pivots(g)
        assert ph.empty and pl.empty


class TestCluster:
    def test_levels_within_tol_merge(self):
        pl = pd.DataFrame({
            "date": pd.date_range("2026-01-01", periods=3, freq="D"),
            "level": [100.0, 100.5, 200.0],
        })
        out = cluster(pl, tol=1.5)
        assert len(out) == 2
        strong = out.sort_values("touches", ascending=False).iloc[0]
        assert strong["touches"] == 2
        assert abs(strong["level"] - 100.25) < 0.3

    def test_tol_is_absolute_price_units_not_fraction(self):
        # регрессия: tol сравнивается как разность цен, не как доля
        pl = pd.DataFrame({
            "date": pd.date_range("2026-01-01", periods=2, freq="D"),
            "level": [100.0, 150.0],
        })
        out = cluster(pl, tol=2.0)  # 2 денежных единицы: 100 и 150 не сливаются
        assert len(out) == 2

    def test_fresh_cluster_has_higher_weight_than_old(self):
        pl = pd.DataFrame({
            "date": [pd.Timestamp("2026-01-01"), pd.Timestamp("2026-05-30")],
            "level": [100.0, 200.0],
        })
        out = cluster(pl, tol=1.0)
        w_old = out[out["level"] < 150]["weight"].iloc[0]
        w_new = out[out["level"] > 150]["weight"].iloc[0]
        # вес = касания / (1 + |дней от последнего касания| / 90):
        # старый кластер дальше от последней даты -> вес меньше
        assert w_old < w_new


class TestQuintileSpread:
    def test_positive_when_top_beats_bottom(self):
        import numpy as np

        from analytics.train_baseline import quintile_spread

        rng = np.random.default_rng(0)
        scores = rng.random(100)
        target = scores + rng.normal(0, 0.1, 100)
        d = pd.DataFrame({"score": scores, "ret": target})
        spread = quintile_spread(d, "score", "ret")
        assert spread > 0
