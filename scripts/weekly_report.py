#!/usr/bin/env python3
"""Еженедельный отчёт: сводка + альбом карточек уровней в Telegram.

Содержимое:
  1. Текст: изменение за неделю, ближайшие S/R (ранг-1 + ближайшие фибо),
     число сигналов за 7 дней по типам.
  2. Альбом: карточка уровней по каждому инструменту (levels_card).

Запуск: пн 09:20 МСК (host crontab, deploy/crontab.local.md).
    set -a; source .env; set +a
    unset ALL_PROXY HTTP_PROXY HTTPS_PROXY  # локальный CH напрямую
    PYTHONPATH=src .venv/bin/python scripts/weekly_report.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

for _k in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy",
           "http_proxy", "FTP_PROXY", "ftp_proxy"):
    os.environ.pop(_k, None)

from mdgrabber.config import REPO_ROOT, Settings  # noqa: E402
from mdgrabber.levels_card import render_all_cards  # noqa: E402
from mdgrabber.notify import send_media_group, send_telegram  # noqa: E402

SIGNALS_SQL = """
SELECT signal_type, count() c
FROM market_data_aux.signals
WHERE bar_date >= today() - 7
GROUP BY signal_type
ORDER BY c DESC
"""


def week_summary(client, instruments: dict[str, dict]) -> str:
    """Текстовая сводка: неделя по каждому инструменту + сигналы за 7 дней."""
    uids = [cfg["uid"] for cfg in instruments.values() if cfg.get("uid")]
    uid_list = ", ".join(f"'{u}'" for u in uids)
    metrics = client.query(
        "SELECT instrument_uid, close, ret_5d, rsi14 "
        "FROM market_data_gold.mart_daily_metrics FINAL "
        f"WHERE instrument_uid IN ({uid_list}) "
        "AND bar_date = (SELECT max(bar_date) FROM market_data_gold.mart_daily_metrics)"
    ).named_results()
    by_uid = {r["instrument_uid"]: r for r in metrics}
    levels = client.query(
        "SELECT instrument_uid, side, rank, level, ratio, distance_pct "
        f"FROM market_data_gold.mart_sr_levels FINAL "
        f"WHERE instrument_uid IN ({uid_list}) AND rank <= 3"
    ).named_results()
    lv_by_uid: dict[str, list] = {}
    for r in levels:
        lv_by_uid.setdefault(r["instrument_uid"], []).append(r)
    week_signals = list(client.query(SIGNALS_SQL).named_results())

    lines = ["📊 <b>Еженедельный отчёт по уровням</b>", ""]
    for ticker, cfg in sorted(instruments.items()):
        uid = cfg.get("uid")
        m = by_uid.get(uid)
        if not m:
            continue
        close, ret5 = m["close"], m["ret_5d"]
        lvs = lv_by_uid.get(uid, [])
        piv_sup = [l["level"] for l in lvs if l["side"] == "support" and l["ratio"] == 0]
        piv_res = [l["level"] for l in lvs if l["side"] == "resistance" and l["ratio"] == 0]
        nsup = max(piv_sup) if piv_sup else None
        nres = min(piv_res) if piv_res else None
        sup_s = f"{nsup:.4g}" if nsup else "—"
        res_s = f"{nres:.4g}" if nres else "—"
        ret_s = f"{ret5:+.2f}%" if ret5 is not None else "—"
        lines.append(f"<b>{ticker}</b>: {close:.4g} ({ret_s} за 5д) | S {sup_s} → R {res_s}")

    lines.append("")
    if week_signals:
        sig = ", ".join(f"{r['signal_type']}: {r['c']}" for r in week_signals)
        lines.append(f"🔔 Сигналы за 7 дней: {sig}")
    else:
        lines.append("🔔 Сигналов за 7 дней не было.")
    lines.append("") 
    lines.append("Карточки уровней — в альбоме ниже (зоны 60д: зелёный — поддержка, красный — сопротивление, POC — жёлтый).")
    return "\n".join(lines)


def main() -> int:
    settings = Settings.load()
    import json

    instruments = json.loads(
        (REPO_ROOT / "config" / "instruments.json").read_text())

    week_iso = datetime.now(timezone.utc).isocalendar()
    out_dir = ROOT / "workspace" / "reports" / f"{week_iso[0]}-W{week_iso[1]:02d}"
    cards = render_all_cards(settings, str(out_dir))
    if not cards:
        print("нет карточек — отчёт не отправлен", file=sys.stderr)
        return 1

    from mdgrabber.ch import get_client
    text = week_summary(get_client(settings), instruments)

    send_telegram(settings, text, category="market", parse_mode="HTML")
    send_media_group(settings, [p for _, p in cards],
                     caption=f"Уровни S/R, неделя {week_iso[0]}-W{week_iso[1]:02d}",
                     category="market")
    print(f"отчёт отправлен: {len(cards)} карточек, {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
