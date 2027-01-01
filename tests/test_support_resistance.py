"""Юнит-тесты чистых функций analytics/support_resistance.py (без ClickHouse)."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from analytics.support_resistance import cluster, pivots, select_key_levels  # noqa: E402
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


class TestFibLevels:
    def _uptrend_df(self) -> pd.DataFrame:
        """Рост с 100 до 200 за год (по high), low = close-1 стиль _df."""
        n = 130
        closes = [100 + i * (100 / n) for i in range(n)]
        return _df(closes)

    def test_uptrend_retracement_levels(self):
        from analytics.support_resistance import fib_levels
        g = self._uptrend_df()
        fibs = {fl["ratio"]: fl["level"] for fl in fib_levels(g)}
        # свинг ~ 99..201 (с учётом high=close+1): проверяем формулу от фактических H/L
        hi = g["high"].max()
        lo = g["low"].min()
        assert abs(fibs[0.618] - (hi - (hi - lo) * 0.618)) < 0.01
        assert abs(fibs[0.5] - (hi - (hi - lo) * 0.5)) < 0.01
        # коррекции: в ап-тренде уровни убывают с ростом доли коррекции
        assert fibs[0.236] > fibs[0.382] > fibs[0.618] > fibs[0.786]
        assert max(fibs[1.272], fibs[1.618]) > hi

    def test_downtrend_mirrors_levels(self):
        from analytics.support_resistance import fib_levels
        n = 130
        closes = [200 - i * (100 / n) for i in range(n)]
        g = _df(closes)
        fibs = fib_levels(g)
        hi, lo = g["high"].max(), g["low"].min()
        by_ratio = {fl["ratio"]: fl["level"] for fl in fibs}
        assert abs(by_ratio[0.618] - (lo + (hi - lo) * 0.618)) < 0.01
        # расширения вниз — ниже лоу
        assert max(by_ratio[1.272], by_ratio[1.618]) < lo

    def test_short_series_returns_empty(self):
        from analytics.support_resistance import fib_levels
        g = _df([100.0] * 30)  # < 60 дней — недостаточно истории
        assert fib_levels(g) == []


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


class TestSelectKeyLevels:
    """select_key_levels: ближайшая насыщенная touch-count зона с каждой стороны."""

    def _series(self, prices: list[float]) -> pd.DataFrame:
        n = len(prices)
        return pd.DataFrame({
            "bar_date": pd.date_range("2026-01-01", periods=n, freq="D"),
            "open": prices,
            "high": [p + 1 for p in prices],
            "low": [p - 1 for p in prices],
            "close": prices,
        })

    def test_saturated_zone_beats_thin_closer_zone(self):
        # тонкая зона 105 (2 касания) ближе к цене, чем насыщенная 100 (5 касаний):
        # зона с < 3 касаний не должна стать уровнем
        prices = [100.0] * 60            # зона 100, много касаний
        prices += list(range(103, 108))  # транзит
        prices += [105.0] * 2            # 2 касания зоны 105 — мало
        prices += [110.0] * 40
        g = self._series(prices)
        sup, _ = select_key_levels(g)
        assert sup is not None
        assert abs(sup["level"] - 100.0) < 3.0   # насыщенная зона (сетка квантует)

    def test_returns_none_when_no_saturated_zone_below(self):
        prices = list(range(100, 400, 6))   # быстрый рост: каждую зону проходят 1-2 дня
        g = self._series(prices)
        sup, _ = select_key_levels(g)
        assert sup is None

    def test_max_touches_wins_within_distance_cap(self):
        # две насыщенные зоны под ценой: выбирается зона с бОльшим числом касаний,
        # даже если другая ближе
        prices = [100.0] * 70            # зона 100: 70 касаний
        prices += [105.0] * 30           # зона 105: 30 касаний (ближе)
        prices += [110.0] * 20           # цена ушла выше
        g = self._series(prices)
        sup, _ = select_key_levels(g)
        assert sup is not None
        assert abs(sup["level"] - 100.0) < 2.0   # 70 касаний > 30


class TestTrendlines:
    """trendlines: 2-точечные валидные линии, не пробитые до последнего бара."""

    def _series(self, prices: list[float]) -> pd.DataFrame:
        n = len(prices)
        return pd.DataFrame({
            "bar_date": pd.date_range("2026-01-01", periods=n, freq="D"),
            "open": prices,
            "high": [p + 0.5 for p in prices],
            "low": [p - 0.5 for p in prices],
            "close": prices,
        })

    def test_rising_support_found_in_uptrend_with_pullbacks(self):
        # пилообразный рост: минимумы повышаются -> восходящая линия поддержки
        prices = []
        base = 100.0
        for step in range(6):
            dip = base - 2.0
            prices += [dip + 0.2 * k for k in range(8)]      # спад к dip
            prices += [dip + 3.0 + 1.5 * k for k in range(8)]  # отскок вверх
            base += 3.0
        g = self._series(prices)
        from analytics.support_resistance import trendlines
        tl = trendlines(g)
        assert tl["sup"] is not None
        assert tl["sup"]["slope_cal"] > 0

    def test_no_trendline_in_flat_market(self):
        prices = [100.0 + (0.3 if i % 10 < 5 else -0.3) for i in range(200)]
        g = self._series(prices)
        from analytics.support_resistance import trendlines
        tl = trendlines(g)
        # плоский рынок: растущей линии поддержки не должно быть
        assert tl["sup"] is None


class TestTrendFeaturesSeries:
    def test_features_are_null_without_pivots(self):
        from analytics.support_resistance import trend_features_series
        prices = list(range(100, 160))
        g = pd.DataFrame({
            "bar_date": pd.date_range("2026-01-01", periods=len(prices), freq="D"),
            "high": [p + 1 for p in prices],
            "low": [p - 1 for p in prices],
            "close": prices,
        })
        f = trend_features_series(g)
        assert f["tl_sup_dist"].isna().all()

    def test_no_lookahead_early_bars_are_nan(self):
        # до подтверждения двух пивотов (2*PIVOT_W+1 баров) фичи обязаны быть NaN
        from analytics.support_resistance import PIVOT_W, trend_features_series
        prices = []
        base = 100.0
        for step in range(6):
            dip = base - 2.0
            prices += [dip + 0.2 * k for k in range(8)]
            prices += [dip + 3.0 + 1.5 * k for k in range(8)]
            base += 3.0
        g = pd.DataFrame({
            "bar_date": pd.date_range("2026-01-01", periods=len(prices), freq="D"),
            "high": [p + 0.5 for p in prices],
            "low": [p - 0.5 for p in prices],
            "close": prices,
        })
        f = trend_features_series(g)
        assert f["tl_sup_dist"].iloc[: 2 * PIVOT_W + 1].isna().all()
