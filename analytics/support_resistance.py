#!/usr/bin/env python3
"""Уровни поддержки/сопротивления по candles_1d (+объёмный профиль из 1m).

Метод (классика TA, без магии):
  1. Фрактальные пивоты: локальный максимум/минимум в окне ±W дней
     (W=5) — свинги, где цена разворачивалась.
  2. Кластеризация пивотов: близкие уровни (в пределах 1% или 0.5*ATR14)
     сливаются; уровень тем сильнее, чем больше касаний и чем он свежее.
  3. 52-недельные хай/лоу — всегда значимые уровни.
  4. POC (price of control) из минуток за 3 месяца — цена с максимальным
     суммарным объёмом: зона, где рынок «жил» дольше всего.

Выход: печать таблицы уровней (топ-3 поддержки под ценой, топ-3 сопротивления
над ценой) + JSON со всеми уровнями.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

PIVOT_W = 5          # окно фрактала ±5 торговых дней
CLUSTER_PCT = 0.01   # пивоты ближе 1% сливаются в один уровень
TOP_LEVELS = 4       # сколько уровней показывать с каждой стороны (json-выгрузка)
FIB_RETRACEMENTS = [0.236, 0.382, 0.5, 0.618, 0.786]
FIB_EXTENSIONS = [1.272, 1.618]

# Отбор ключевых уровней (ивент-стат на 6 годах дневок, 2026-12-31):
# отскок от уровня ~ монетка (47-50%), число касаний и «пережитые тесты»
# не предсказывают разворот; единственный устойчивый паттерн — возраст
# (свежие <30д отбивают 38-45%, старые >90д — 47-51%). Поэтому ключевой
# уровень = ближайший СТАРЫЙ непробитый, по одному на сторону + POC.
AGE_MIN_BARS = 90    # «старый»: первый пивот кластера >= 90 баров назад
BREAK_TOL = 0.0025   # close за уровнем глубже 0.25% = уровень пробит
TL_TOL = 0.001       # валидность трендовой: close не ниже линии на 0.1%
TL_MIN_BARS = 10     # минимальная дистанция пивотов трендовой
TL_MAX_BARS = 120    # максимальная дистанция пивотов трендовой
LEVEL_WINDOW = 60    # окно построения уровней: 60 торговых дней (решено 2027-01)

# Touch-count зоны (2027-01): уровни = ценовые зоны с максимальным числом
# дней-касаний (диапазон бара пересекает полосу ±1%). Ловят flip-зоны
# (уровень, трогавшийся с обеих сторон), которые фрактальные пивоты ±5д
# пропускают: кейс SBER 2022-10, уровень 135 (13 дней касаний в окне,
# из них подходы снизу в авг + тест сверху в сен) — пивоты дали 129.6.
ZONE_BAND = 0.01       # полоса касания зоны ±1%
ZONE_MIN_TOUCHES = 3   # минимум дней-касаний, чтобы зона стала уровнем
ZONE_STEP = 1.005      # шаг сетки: +0.5% (локализация центра зоны)
KEY_SIDE_GAP = 0.005   # зона должна отстоять от цены минимум на 0.5%
KEY_DIST_CAP = 0.20    # радиус поиска значимой зоны: ±20% от цены


def load() -> tuple[pd.DataFrame, pd.DataFrame]:
    from mdgrabber.ch import get_client
    from mdgrabber.config import Settings

    ch = get_client(Settings.load())
    d1 = ch.query_df(
        "SELECT instrument_uid, bar_date, open, high, low, close, volume "
        "FROM market_data.candles_1d ORDER BY instrument_uid, bar_date"
    )
    dm = ch.query_df(
        "SELECT instrument_uid, toHour(bar_time) h, close, volume "
        "FROM market_data.candles_1m WHERE bar_time >= now() - INTERVAL 3 MONTH"
    )
    return d1, dm


def atr14(g: pd.DataFrame) -> float:
    tr = np.maximum(g["high"] - g["low"],
                    np.maximum((g["high"] - g["close"].shift()).abs(),
                               (g["low"] - g["close"].shift()).abs()))
    return float(tr.rolling(14).mean().iloc[-1])


def pivots(g: pd.DataFrame) -> pd.DataFrame:
    """Фрактальные экстремумы: high/low — максимум/минимум в окне ±W дней."""
    vals_h = g["high"].values
    vals_l = g["low"].values
    dates = g["bar_date"].values
    n = len(g)
    highs, lows = [], []
    for i in range(PIVOT_W, n - PIVOT_W):
        w_h = vals_h[i - PIVOT_W: i + PIVOT_W + 1]
        w_l = vals_l[i - PIVOT_W: i + PIVOT_W + 1]
        if vals_h[i] == w_h.max():
            highs.append((dates[i], vals_h[i]))
        if vals_l[i] == w_l.min():
            lows.append((dates[i], vals_l[i]))
    return pd.DataFrame(highs, columns=["date", "level"]), pd.DataFrame(lows, columns=["date", "level"])


def pivot_indices(g: pd.DataFrame) -> tuple[list[int], list[int]]:
    """Индексы фрактальных максимумов/минимумов (тем же правилом, что pivots())."""
    vals_h, vals_l = g["high"].values, g["low"].values
    n = len(g)
    hi = [i for i in range(PIVOT_W, n - PIVOT_W) if vals_h[i] == vals_h[i - PIVOT_W:i + PIVOT_W + 1].max()]
    lo = [i for i in range(PIVOT_W, n - PIVOT_W) if vals_l[i] == vals_l[i - PIVOT_W:i + PIVOT_W + 1].min()]
    return hi, lo


def atr_series(g: pd.DataFrame, n: int = 14) -> np.ndarray:
    tr = np.maximum(g["high"] - g["low"],
                    np.maximum((g["high"] - g["close"].shift()).abs(),
                               (g["low"] - g["close"].shift()).abs()))
    return tr.rolling(n).mean().values


def _clusters(values: np.ndarray, idxs: list[int], atr_arr: np.ndarray) -> list[dict]:
    """Кластеризация пивотов по индексам: level/touches/first_i/last_i."""
    out: list[dict] = []
    cur: list[tuple[float, int]] = []
    for v, i in zip(values, idxs):
        a = atr_arr[i] if i < len(atr_arr) and not np.isnan(atr_arr[i]) else 0.01 * v
        tol = max(CLUSTER_PCT * v, 0.5 * a)
        if cur and abs(v - np.mean([c for c, _ in cur])) <= tol:
            cur.append((v, i))
        else:
            if cur:
                out.append({"level": float(np.mean([c for c, _ in cur])),
                            "touches": len(cur), "first_i": cur[0][1], "last_i": cur[-1][1]})
            cur = [(v, i)]
    if cur:
        out.append({"level": float(np.mean([c for c, _ in cur])),
                    "touches": len(cur), "first_i": cur[0][1], "last_i": cur[-1][1]})
    return out


def touch_zones(gp: pd.DataFrame, min_touches: int = ZONE_MIN_TOUCHES) -> list[dict]:
    """Зоны поддержки/сопротивления по числу дней-касаний.

    Сетка уровней с шагом +1% от минимума окна; касание = диапазон бара
    пересекает полосу ±1% вокруг уровня. Зоны с касаниями < min_touches
    отбрасываются, близкие (в пределах 2 зон) прореживаются NMS по максимуму
    касаний. Возвращает [{level, touches, first_i, last_i}].
    """
    lows, highs = gp["low"].values, gp["high"].values
    n = len(gp)
    grid: list[dict] = []
    lvl = float(np.min(lows))
    while lvl <= float(np.max(highs)):
        band_lo, band_hi = lvl * (1 - ZONE_BAND), lvl * (1 + ZONE_BAND)
        mask = (highs >= band_lo) & (lows <= band_hi)
        t = int(mask.sum())
        if t >= min_touches:
            first = int(np.argmax(mask))
            last = n - 1 - int(np.argmax(mask[::-1]))
            grid.append({"level": float(lvl), "touches": t,
                         "first_i": first, "last_i": last})
        lvl *= ZONE_STEP
    # NMS: сильнейшая зона подавляет соседей в радиусе двух полос
    grid.sort(key=lambda z: (-z["touches"], z["level"]))
    zones: list[dict] = []
    for z in grid:
        if all(abs(z["level"] / a["level"] - 1) >= 2 * ZONE_BAND for a in zones):
            zones.append(z)
    return zones


def select_key_levels(gp: pd.DataFrame) -> tuple[dict | None, dict | None]:
    """Ключевые уровни: насыщенная touch-count зона в радиусе ±20% от цены.

    Уровни = ценовые зоны с наибольшим числом дней-касаний в окне
    (см. touch_zones); на каждой стороне цены берётся зона с МАКСИМУМОМ
    касаний в радиусе KEY_DIST_CAP (ничья — ближайшая к цене).
    Возвращает (support, resistance) в формате
    {level, touches, first_i, last_i} или None.
    """
    px = float(gp["close"].iloc[-1])
    zones = touch_zones(gp)
    lo_cap, hi_cap = px * (1 - KEY_DIST_CAP), px * (1 + KEY_DIST_CAP)
    below = [z for z in zones if lo_cap <= z["level"] < px * (1 - KEY_SIDE_GAP)]
    above = [z for z in zones if px * (1 + KEY_SIDE_GAP) < z["level"] <= hi_cap]
    sup = max(below, key=lambda z: (z["touches"], z["level"])) if below else None
    res = min(above, key=lambda z: (-z["touches"], z["level"])) if above else None
    return sup, res


def trendlines(gp: pd.DataFrame) -> dict:
    """Наклонные трендовые линии (2-точечные, валидные, не пробитые).

    Поддержка: линия через два последних пивота-минимума, растущая, все close
    между пивотами и после них — не ниже линии (допуск TL_TOL).
    Сопротивление — зеркально по пивотам-максимумам (падающая).
    {'sup': {...} | None, 'res': {...} | None}, где
      level     — значение линии на последнем баре,
      slope_cal — наклон в ценах за КАЛЕНДАРНЫЙ день,
      touches   — 2,
      last      — дата второго (свежего) пивота,
      start     — дата первого пивота (откуда рисовать).
    """
    closes = gp["close"].values
    lows = gp["low"].values
    highs = gp["high"].values
    dates = pd.to_datetime(gp["bar_date"])
    n = len(gp)
    span_days = max((dates.iloc[-1] - dates.iloc[0]).days, 1)
    bars_per_day = max(n - 1, 1) / span_days  # торговых баров на календарный день
    hi_i, lo_i = pivot_indices(gp)

    def build(piv_idx: list[int], vals: np.ndarray, up: bool) -> dict | None:
        for j in range(len(piv_idx) - 1, 0, -1):
            p2 = piv_idx[j]
            for i in range(j - 1, -1, -1):
                p1 = piv_idx[i]
                if not (TL_MIN_BARS <= p2 - p1 <= TL_MAX_BARS):
                    continue
                k = (vals[p2] - vals[p1]) / (p2 - p1)          # цена за бар
                if (k <= 0) if up else (k >= 0):
                    continue
                b = vals[p1] - k * p1
                line = k * np.arange(n) + b
                seg_ok = (closes[p1:p2 + 1] >= line[p1:p2 + 1] * (1 - TL_TOL)).all() if up \
                    else (closes[p1:p2 + 1] <= line[p1:p2 + 1] * (1 + TL_TOL)).all()
                if not seg_ok:
                    continue
                held = (closes[p2:] >= line[p2:] * (1 - TL_TOL)).all() if up \
                    else (closes[p2:] <= line[p2:] * (1 + TL_TOL)).all()
                if not held:
                    continue
                return {
                    "level": float(line[-1]),
                    "slope_cal": float(k / bars_per_day),
                    "touches": 2,
                    "last": dates.iloc[p2].date(),
                    "start": dates.iloc[p1].date(),
                }
        return None

    return {"sup": build(lo_i, lows, up=True), "res": build(hi_i, highs, up=False)}


def trend_features_series(gp: pd.DataFrame) -> pd.DataFrame:
    """Point-in-time трендовые фичи для ML: по барам окна.

    На каждый бар t: линия через два последних пивота, подтверждённых К ДАТЕ t
    (пивот с индексом i известен с бара i+PIVOT_W — look-ahead нет), валидная и
    не пробитая до t. Колонки: tl_sup_dist (close/line-1), tl_sup_slope
    (наклон за бар, доля цены), tl_res_dist, tl_res_slope; нет линии — NaN.
    """
    closes = gp["close"].values
    lows = gp["low"].values
    highs = gp["high"].values
    n = len(gp)
    hi_i, lo_i = pivot_indices(gp)
    out = pd.DataFrame({"tl_sup_dist": np.full(n, np.nan),
                        "tl_sup_slope": np.full(n, np.nan),
                        "tl_res_dist": np.full(n, np.nan),
                        "tl_res_slope": np.full(n, np.nan)})
    if n < 3 * PIVOT_W + 1:
        return out

    def feats(piv_idx: list[int], vals: np.ndarray, up: bool) -> tuple[np.ndarray, np.ndarray]:
        dist = np.full(n, np.nan)
        slope = np.full(n, np.nan)
        confirmed = [i for i in piv_idx if i + PIVOT_W <= n - 1]
        if len(confirmed) < 2:
            return dist, slope
        for t in range(2 * PIVOT_W + 1, n):
            cand = [i for i in confirmed if i + PIVOT_W <= t]
            if len(cand) < 2:
                continue
            # перебираем пары (свежий p2, более старые p1) — как в trendlines():
            # если свежая пара не валидна (падает/пробита), пробуем старые
            for p2 in reversed(cand[-4:]):
                if t - p2 > TL_MAX_BARS:
                    break  # линия от слишком старого пивота — дальше только старее
                older = [i for i in cand if i < p2]
                for p1 in reversed(older):
                    if p2 - p1 > TL_MAX_BARS:
                        break  # старше p1 — только дальше
                    if p2 - p1 < TL_MIN_BARS:
                        continue
                    k = (vals[p2] - vals[p1]) / (p2 - p1)
                    if (k <= 0) if up else (k >= 0):
                        continue
                    line_t = vals[p2] + k * (t - p2)
                    if line_t <= 0:
                        continue
                    seg = closes[p1:t + 1]
                    line = vals[p2] + k * (np.arange(p1, t + 1) - p2)
                    ok = (seg >= line * (1 - TL_TOL)).all() if up else (seg <= line * (1 + TL_TOL)).all()
                    if not ok:
                        continue
                    dist[t] = closes[t] / line_t - 1
                    slope[t] = k / float(np.mean(line))
                    break
                else:
                    continue
                break
        return dist, slope

    out["tl_sup_dist"], out["tl_sup_slope"] = feats(lo_i, lows, up=True)
    out["tl_res_dist"], out["tl_res_slope"] = feats(hi_i, highs, up=False)
    return out


def cluster(pl: pd.DataFrame, tol: float) -> pd.DataFrame:
    """Слить близкие пивоты: уровень = среднее, вес = касания * свежесть."""
    if pl.empty:
        return pl.assign(level=[], touches=[], last=[], weight=[])
    pl = pl.sort_values("date")
    out = []
    cur = [pl.iloc[0]]
    for _, row in pl.iloc[1:].iterrows():
        if abs(row["level"] - np.mean([c["level"] for c in cur])) <= tol:
            cur.append(row)
        else:
            out.append(cur)
            cur = [row]
    out.append(cur)
    last_date = pl["date"].max()
    rows = []
    for grp in out:
        lv = float(np.mean([c["level"] for c in grp]))
        touches = len(grp)
        fresh = (pd.to_datetime(grp[-1]["date"]) - pd.to_datetime(last_date)).days
        weight = touches / (1 + abs(fresh) / 90.0)
        rows.append({"level": lv, "touches": touches,
                     "last": pd.to_datetime(grp[-1]["date"]).date(), "weight": weight})
    return pd.DataFrame(rows)


def poc_1m(dm: pd.DataFrame, uid: str) -> float | None:
    """POC: цена (округлённая до шага ~0.2%) с максимальным объёмом за 3 мес."""
    g = dm[dm["instrument_uid"] == uid]
    if g.empty:
        return None
    mid = g["close"].median()
    step = max(mid * 0.002, 1e-6)
    b = (g["close"] / step).astype(int) * step
    return float(b.groupby(b).sum().groupby(level=0).first().sort_values(ascending=False).index[0]
                 if False else (g.assign(b=b).groupby("b")["volume"].sum().idxmax()))


def fib_levels(g: pd.DataFrame) -> list[dict]:
    """Фибо-сетка от глобального свинга окна (252 дня).

    Свинг: min(low) и max(high) окна; направление — по порядку дат.
    Ретрейсменты: уровни коррекции хода D = |H-L|; расширения — проекция
    хода за его границу (1.272, 1.618). Возвращает [{level, ratio}].
    """
    gp = g.iloc[-252:]
    if len(gp) < 60:
        return []
    hi_row = gp.loc[gp["high"].idxmax()]
    lo_row = gp.loc[gp["low"].idxmin()]
    hi, lo = float(hi_row["high"]), float(lo_row["low"])
    if hi <= lo:
        return []
    swing = hi - lo
    uptrend = hi_row["bar_date"] >= lo_row["bar_date"]
    out = []
    for r in FIB_RETRACEMENTS:
        level = (hi - swing * r) if uptrend else (lo + swing * r)
        out.append({"level": float(level), "ratio": r})
    for e in FIB_EXTENSIONS:
        level = (lo + swing * e) if uptrend else (hi - swing * e)
        out.append({"level": float(level), "ratio": e})
    return out


def levels_for(uid: str, d1: pd.DataFrame, dm: pd.DataFrame) -> dict:
    g = d1[d1["instrument_uid"] == uid].reset_index(drop=True)
    px = float(g["close"].iloc[-1])
    atr = atr14(g)
    gp = g.iloc[-LEVEL_WINDOW:]  # окно уровней 60 дней (решено 2027-01, см. sr-evidence)
    tol = max(CLUSTER_PCT * px, 0.5 * atr)
    ph, pl = pivots(gp)
    ph_c, pl_c = cluster(ph, tol), cluster(pl, tol)
    hi52 = float(g["high"].iloc[-252:].max()) if len(g) > 60 else float(g["high"].max())
    lo52 = float(g["low"].iloc[-252:].min()) if len(g) > 60 else float(g["low"].min())
    poc = poc_1m(dm, uid)

    sup_key, res_key = select_key_levels(gp)
    tl = trendlines(gp)

    def _rec(c: dict | None) -> dict | None:
        if c is None:
            return None
        return {"level": c["level"], "touches": c["touches"],
                "last": pd.to_datetime(gp["bar_date"].iloc[c["last_i"]]).date(),
                "kind": "pivot"}

    res = [r for r in [_rec(res_key)] if r]
    sup = [r for r in [_rec(sup_key)] if r]

    return {
        "price": px, "atr14": atr, "poc_3m": poc,
        "hi_52w": hi52, "lo_52w": lo52,
        "fib": fib_levels(g),
        "resistance": res,
        "support": sup,
        "trend_sup": tl["sup"],
        "trend_res": tl["res"],
    }


def main() -> int:
    d1, dm = load()
    d1["bar_date"] = pd.to_datetime(d1["bar_date"])
    uids = d1["instrument_uid"].unique()
    out = {}
    for uid in sorted(uids):
        out[uid] = levels_for(uid, d1, dm)
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    dest = ROOT / "workspace" / "sr_levels.json"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    print(f"\nsaved: {dest}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
