"""Карточка уровней S/R: годовой график цены + линии поддержки/сопротивления.

Данные: candles_1d (год) + mart_sr_levels (последний снапшот).
Используется weekly_report (карточки в Telegram-альбоме); matplotlib Agg.
"""
from __future__ import annotations

import matplotlib

matplotlib.use("Agg")

import pandas as pd  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

from .ch import get_client  # noqa: E402
from .config import Settings  # noqa: E402

_RC = {
    "figure.facecolor": "#11151c", "axes.facecolor": "#11151c",
    "axes.edgecolor": "#444", "text.color": "#ddd", "axes.labelcolor": "#ddd",
    "xtick.color": "#aaa", "ytick.color": "#aaa", "grid.color": "#2a2f3a",
    "font.size": 8.5,
}

_LEVELS_SQL = """
SELECT side, rank, level, ratio, distance_pct, slope, last_touch
FROM market_data_gold.mart_sr_levels FINAL
WHERE instrument_uid = %(uid)s
"""

_CANDLES_SQL = """
SELECT bar_date, close, high, low
FROM market_data.candles_1d
WHERE instrument_uid = %(uid)s AND bar_date >= today() - 365
ORDER BY bar_date
"""


def render_levels_card(client, uid: str, ticker: str, out_path: str, days: int = 365) -> str:
    """Нарисовать карточку уровней и сохранить PNG. Возвращает путь."""
    g = client.query(_CANDLES_SQL, parameters={"uid": uid}).named_results()
    g = pd.DataFrame(list(g))
    lv = pd.DataFrame(list(client.query(_LEVELS_SQL, parameters={"uid": uid}).named_results()))
    if g.empty:
        raise ValueError(f"{ticker}: нет свечей")
    g["bar_date"] = pd.to_datetime(g["bar_date"])
    px = float(g["close"].iloc[-1])

    plt.rcParams.update(_RC)
    fig, ax = plt.subplots(figsize=(12, 6.5), dpi=140)
    ax.plot(g["bar_date"], g["close"], color="#5794f2", lw=1.5, label=f"{ticker} close")
    ax.fill_between(g["bar_date"], g["low"], g["high"], color="#5794f2", alpha=0.15)

    xs = g["bar_date"].iloc[min(5, len(g) - 1)]
    if not lv.empty:
        sup = lv[lv["side"] == "support"].sort_values("level", ascending=False)
        for _, r in sup.iterrows():
            tag = f"FIB {r['ratio']:.3g}" if r["ratio"] > 0 else f"S{int(r['rank'])}"
            ax.axhline(r["level"], color="#73bf69", lw=1.2, ls="--")
            ax.annotate(f"{tag}: {r['level']:.4g}", (xs, r["level"]), color="#73bf69",
                        fontsize=8, va="bottom", fontweight="bold")
        poc = lv[lv["side"] == "poc"]
        if not poc.empty:
            p = float(poc["level"].iloc[0])
            ax.axhline(p, color="#f2cc0c", lw=1.3, ls=":")
            ax.annotate(f"POC: {p:.4g}", (xs, p), color="#f2cc0c",
                        fontsize=8, va="bottom", fontweight="bold")
        res = lv[lv["side"] == "resistance"].sort_values("level")
        for _, r in res.iterrows():
            tag = f"FIB {r['ratio']:.3g}" if r["ratio"] > 0 else f"R{int(r['rank'])}"
            ax.axhline(r["level"], color="#ff7383", lw=1.0, ls="--", alpha=0.75)
            ax.annotate(f"{tag}: {r['level']:.4g}", (xs, r["level"]), color="#ff7383",
                        fontsize=8, va="bottom")

    # наклонные трендовые: level = значение на последнем баре, slope — цена/кал.день
    last_date = g["bar_date"].iloc[-1]
    x_end = last_date + pd.Timedelta(days=21)
    for side, color, lab in (("trend_sup", "#73bf69", "тренд. поддержка"),
                             ("trend_res", "#ff7383", "тренд. сопротивление")):
        tl = lv[lv["side"] == side]
        if tl.empty:
            continue
        r = tl.iloc[0]
        slope = float(r["slope"]) if r["slope"] is not None else 0.0
        start = max(pd.to_datetime(r["last_touch"]), g["bar_date"].iloc[0])
        xs_tl = pd.date_range(start, x_end, periods=2)
        ys_tl = [float(r["level"]) + slope * (d - last_date).days for d in xs_tl]
        ax.plot(xs_tl, ys_tl, color=color, lw=1.8)
        ax.annotate(f"{lab}: {ys_tl[-1]:.4g}", (xs_tl[-1], ys_tl[-1]), color=color,
                    fontsize=8, va="center", fontweight="bold")

    ax.set_title(f"{ticker} — {days}д: S/R + фибо + трендовые (зелёный — поддержки, "
                 f"красный — сопротивления, жёлтый — POC), цена {px:.4g}",
                 fontsize=10, pad=10)
    ax.grid(alpha=0.4)
    fig.autofmt_xdate(rotation=30)
    fig.tight_layout()
    fig.savefig(out_path, facecolor=fig.get_facecolor())
    plt.close(fig)
    return out_path


def render_all_cards(settings: Settings, out_dir: str) -> list[tuple[str, str]]:
    """Карточка на каждый инструмент из config/instruments.json.

    Возвращает [(ticker, path)] — только инструменты со свечами.
    """
    import json
    from pathlib import Path

    from .config import REPO_ROOT

    Path(out_dir).mkdir(parents=True, exist_ok=True)
    client = get_client(settings)
    inv = json.loads((REPO_ROOT / "config" / "instruments.json").read_text())
    out = []
    for ticker, cfg in sorted(inv.items()):
        if not cfg.get("uid"):
            continue
        path = str(Path(out_dir) / f"levels_{ticker}.png")
        try:
            render_levels_card(client, cfg["uid"], ticker, path)
            out.append((ticker, path))
        except ValueError:  # нет свечей (новый инструмент) — пропускаем
            continue
    return out
