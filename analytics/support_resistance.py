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
TOP_LEVELS = 4       # сколько уровней показывать с каждой стороны
FIB_RETRACEMENTS = [0.236, 0.382, 0.5, 0.618, 0.786]
FIB_EXTENSIONS = [1.272, 1.618]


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
    gp = g.iloc[-252:]  # пивоты только за последний год: уровни должны быть живыми
    tol = max(CLUSTER_PCT * px, 0.5 * atr)
    ph, pl = pivots(gp)
    ph_c, pl_c = cluster(ph, tol), cluster(pl, tol)
    hi52 = float(g["high"].iloc[-252:].max()) if len(g) > 60 else float(g["high"].max())
    lo52 = float(g["low"].iloc[-252:].min()) if len(g) > 60 else float(g["low"].min())
    poc = poc_1m(dm, uid)

    res = pd.concat([ph_c.assign(kind="pivot_hi"), pl_c.assign(kind="pivot_lo")])
    res = res[res["level"] > px * 1.005].sort_values("weight", ascending=False).head(TOP_LEVELS)
    sup = pd.concat([ph_c.assign(kind="pivot_hi"), pl_c.assign(kind="pivot_lo")])
    sup = sup[sup["level"] < px * 0.995].sort_values("weight", ascending=False).head(TOP_LEVELS)

    return {
        "price": px, "atr14": atr, "poc_3m": poc,
        "hi_52w": hi52, "lo_52w": lo52,
        "fib": fib_levels(g),
        "resistance": res[["level", "touches", "last", "kind"]].to_dict("records"),
        "support": sup[["level", "touches", "last", "kind"]].to_dict("records"),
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
