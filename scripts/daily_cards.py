#!/usr/bin/env python3
"""Ежедневный альбом карточек уровней+трендовых в Telegram (пн-сб 09:30).

Лёгкая альтернатива weekly_report: только альбом (render_all_cards), без
текстовой сводки. Карточки — candlestick-free линия close за год + ключевые
уровни mart_sr_levels (POC, старый непробитый S/R, фибо) + наклонные
трендовые, если есть.

Запуск: внутри mdg-jobs (scheduler JOBS):
    PYTHONPATH=src python scripts/daily_cards.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

for _k in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy",
           "http_proxy", "FTP_PROXY", "ftp_proxy"):
    os.environ.pop(_k, None)

from mdgrabber.config import REPO_ROOT, Settings  # noqa: E402
from mdgrabber.levels_card import render_all_cards  # noqa: E402
from mdgrabber.notify import send_media_group  # noqa: E402


def main() -> int:
    settings = Settings.load()
    import json
    from datetime import datetime, timezone

    out_dir = ROOT / "workspace" / "reports" / "daily" / datetime.now().strftime("%Y-%m-%d")
    cards = render_all_cards(settings, str(out_dir))
    if not cards:
        print("нет карточек — альбом не отправлен", file=sys.stderr)
        return 1
    send_media_group(settings, [p for _, p in cards],
                     caption=f"Уровни и тренды, {datetime.now(timezone.utc):%d.%m.%Y}",
                     category="market")
    print(f"ежедневный альбом отправлен: {len(cards)} карточек, {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
