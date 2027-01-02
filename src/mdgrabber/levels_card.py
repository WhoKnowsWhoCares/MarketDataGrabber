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
SELECT side, rank, level, ratio, distance_pct, slope, last_touch, touches
FROM market_data_gold.mart_sr_levels FINAL
WHERE instrument_uid = %(uid)s
"""

_CANDLES_SQL = """
SELECT bar_date, close, high, low
FROM market_data.candles_1d
WHERE instrument_uid = %(uid)s AND bar_date >= today() - 90
ORDER BY bar_date
"""

# События календаря за период карточки: события инструмента (дивиденд,
# отчёт, экспирация) + рыночные макро (ЦБ РФ, FOMC). trading_day — шум.
_EVENTS_SQL = """
SELECT expected_date, event_type, JSONExtractString(payload, 'name') AS name
FROM market_data.events FINAL
WHERE expected_date >= today() - 90 AND expected_date <= today()
  AND event_type != 'trading_day'
  AND (instrument_uid = %(uid)s OR instrument_uid IN ('macro:ru:cbr', 'macro:us:fomc'))
ORDER BY expected_date
"""

_EV_LABEL = {"dividend": "див", "report": "отчёт", "expiry": "эксп"}


def render_levels_card(client, uid: str, ticker: str, out_path: str, days: int = 90) -> str:
    """Нарисовать карточку уровней и сохранить PNG. Возвращает путь."""
    g = client.query(_CANDLES_SQL, parameters={"uid": uid}).named_results()
    g = pd.DataFrame(list(g))
    lv = pd.DataFrame(list(client.query(_LEVELS_SQL, parameters={"uid": uid}).named_results()))
    ev = pd.DataFrame(list(client.query(_EVENTS_SQL, parameters={"uid": uid}).named_results()))
    if g.empty:
        raise ValueError(f"{ticker}: нет свечей")
    g["bar_date"] = pd.to_datetime(g["bar_date"])
    px = float(g["close"].iloc[-1])
    d0, d1 = g["bar_date"].iloc[0], g["bar_date"].iloc[-1]

    # события календаря в периоде карточки: тип -> вертикальный пунктир
    ev_labels: dict = {}
    if not ev.empty:
        for _, r in ev.iterrows():
            dt = pd.to_datetime(r["expected_date"])
            if not (d0 <= dt <= d1):
                continue
            lab = _EV_LABEL.get(r["event_type"])
            if lab is None and r["event_type"] == "macro":
                nm = str(r.get("name") or "")
                lab = "ЦБ РФ" if "ЦБ" in nm else ("ФРС" if "FOMC" in nm else "макро")
            if lab:
                ev_labels.setdefault(dt, [])
                if lab not in ev_labels[dt]:
                    ev_labels[dt].append(lab)

    plt.rcParams.update(_RC)
    fig, ax = plt.subplots(figsize=(12, 6.5), dpi=140)
    ax.plot(g["bar_date"], g["close"], color="#5794f2", lw=1.5, label=f"{ticker} close")
    ax.fill_between(g["bar_date"], g["low"], g["high"], color="#5794f2", alpha=0.15)

    xs = g["bar_date"].iloc[min(5, len(g) - 1)]
    if not lv.empty:
        sup = lv[(lv["side"] == "support") & (lv["ratio"] == 0)].sort_values("level", ascending=False)
        for _, r in sup.iterrows():
            ax.axhline(r["level"], color="#73bf69", lw=1.2, ls="--")
            ax.annotate(f"S{int(r['rank'])}: {r['level']:.4g} ({int(r['touches'])} дн)",
                        (xs, r["level"]), color="#73bf69",
                        fontsize=8, va="bottom", fontweight="bold")
        poc = lv[lv["side"] == "poc"]
        if not poc.empty:
            p = float(poc["level"].iloc[0])
            ax.axhline(p, color="#f2cc0c", lw=1.3, ls=":")
            ax.annotate(f"POC: {p:.4g}", (xs, p), color="#f2cc0c",
                        fontsize=8, va="bottom", fontweight="bold")
        res = lv[(lv["side"] == "resistance") & (lv["ratio"] == 0)].sort_values("level")
        for _, r in res.iterrows():
            ax.axhline(r["level"], color="#ff7383", lw=1.2, ls="--")
            ax.annotate(f"R{int(r['rank'])}: {r['level']:.4g} ({int(r['touches'])} дн)",
                        (xs, r["level"]), color="#ff7383",
                        fontsize=8, va="bottom", fontweight="bold")

    ax.set_title(f"{ticker} — {days}д: уровни (touch-зоны 60д, зелёный — поддержка, "
                 f"красный — сопротивление, жёлтый — POC), цена {px:.4g}",
                 fontsize=10, pad=10)

    # события календаря: вертикальный пунктир с подписью типа (разные высоты при наложении)
    if ev_labels:
        ax.plot([], [], color="#c792ea", lw=1.0, ls="--", label="события календаря")
        heights = [0.97, 0.92, 0.87, 0.82, 0.77]
        for k, (dt, labs) in enumerate(sorted(ev_labels.items())):
            ax.axvline(dt, color="#c792ea", lw=1.0, ls="--", alpha=0.9)
            lab = "+".join(labs)
            xt = dt  # get_xaxis_transform: x в координатах данных, y — в долях оси
            ax.text(xt, heights[k % len(heights)], lab, transform=ax.get_xaxis_transform(),
                    color="#c792ea", fontsize=7.5, ha="center", va="top", rotation=90,
                    fontweight="bold",
                    bbox=dict(facecolor="#11151c", alpha=0.85, lw=0))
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
