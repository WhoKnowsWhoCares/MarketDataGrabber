#!/usr/bin/env python3
"""Еженедельная пересборка уровней + альбом карточек в Telegram (сб 10:00).

Уровни (touch-count зоны 60д + POC + фибо + трендовые) по решению
2027-01 перестраиваются РАЗ В НЕДЕЛЮ на выходных; сигналы (пн-сб 01:40)
работают по последнему снапшоту витрины. Заменяет ежедневный daily_cards.

Запуск: внутри mdg-jobs (scheduler JOBS, сб 10:00):
    PYTHONPATH=src python scripts/weekly_levels.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT))

for _k in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy",
           "http_proxy", "FTP_PROXY", "ftp_proxy"):
    os.environ.pop(_k, None)

from mdgrabber.config import Settings  # noqa: E402
from mdgrabber.levels_card import render_all_cards  # noqa: E402
from mdgrabber.notify import send_media_group  # noqa: E402


def main() -> int:
    settings = Settings.load()

    # 1. пересборка витрины уровней
    import analytics.build_sr_mart as bsm
    rc = bsm.main()
    if rc != 0:
        print("build_sr_mart завершился с ошибкой — альбом не отправлен", file=sys.stderr)
        return rc

    # 2. альбом карточек по каждому инструменту
    import json
    week = datetime.now(timezone.utc).isocalendar()
    out_dir = ROOT / "workspace" / "reports" / "weekly_levels" / f"{week[0]}-W{week[1]:02d}"
    cards = render_all_cards(settings, str(out_dir))
    if not cards:
        print("нет карточек — альбом не отправлен", file=sys.stderr)
        return 1
    send_media_group(settings, [p for _, p in cards],
                     caption=f"Уровни (зоны 60д), неделя {week[0]}-W{week[1]:02d}",
                     category="market")
    print(f"недельные уровни перестроены и отправлены: {len(cards)} карточек, {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
