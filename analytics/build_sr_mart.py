#!/usr/bin/env python3
"""Сборка витрины уровней mart_sr_levels (POC + топ-3 S/R по инструменту).

Зерно: (instrument_uid, side, rank). Уровни считает
analytics/support_resistance.py (фрактальные пивоты за год, кластеры
±max(1%, 0.5*ATR14), вес = касания * свежесть; POC из минуток за 3 мес).
Витрина — СНАПШОТ: уровни не «ключуются» датой, поэтому после вставки
текущего батча строки прошлых прогонов удаляются мутацией (sync).
Потребителю достаточно FINAL — таблица всегда содержит только последний снапшот.

Использование (host-side, как build_ml_mart):
    set -a; source .env; set +a
    unset ALL_PROXY HTTP_PROXY HTTPS_PROXY  # локальный CH напрямую
    PYTHONPATH=src .venv/bin/python analytics/build_sr_mart.py
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

for _k in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy",
           "http_proxy", "FTP_PROXY", "ftp_proxy"):
    os.environ.pop(_k, None)

from mdgrabber.ch import get_client  # noqa: E402
from mdgrabber.config import Settings  # noqa: E402

import analytics.support_resistance as sr  # noqa: E402

TABLE = "market_data_gold.mart_sr_levels"
ETL_RUNS_TABLE = "market_data_aux.etl_runs"
TOP_N = 3  # уровней с каждой стороны

DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE}
(
    instrument_uid LowCardinality(String),
    side           Enum8('support' = 1, 'resistance' = 2, 'poc' = 3,
                         'trend_sup' = 4, 'trend_res' = 5),
    rank           UInt8,
    level          Float64,
    touches        UInt32,
    last_touch     Date,
    distance_pct   Float64,
    ratio          Float64 DEFAULT 0,
    slope          Float64 DEFAULT 0,
    computed_at    DateTime('UTC') DEFAULT now()
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY (instrument_uid, side, rank)
"""

# ratio > 0 — фибо-уровень (доля коррекции/расширения от свинга);
# pivot/POC-строки имеют ratio = 0. Трендовые: slope = цена/календарный день,
# level = значение линии на последнем баре, last_touch = дата свежего пивота.
FIB_ALTER = f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS ratio Float64 DEFAULT 0"
SLOPE_ALTER = f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS slope Float64 DEFAULT 0"
# расширение Enum8 side трендовыми сторонами (идемпотентно)
SIDE_ALTER = (f"ALTER TABLE {TABLE} MODIFY COLUMN side "
              "Enum8('support' = 1, 'resistance' = 2, 'poc' = 3, "
              "'trend_sup' = 4, 'trend_res' = 5)")

COLUMNS = """(
    instrument_uid, side, rank, level, touches, last_touch, distance_pct, ratio, slope
)"""


def _code_version() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT, capture_output=True, text=True, timeout=5, check=True,
        )
        return out.stdout.strip()
    except Exception:  # noqa: BLE001 — версию не нашли, не критично
        return ""


def record_run(client, started_at: datetime, status: str, rows: int) -> None:
    finished = datetime.now(timezone.utc).replace(microsecond=0)
    client.command(
        f"""
        INSERT INTO {ETL_RUNS_TABLE}
            (transform, date_from, date_to, rows_in, rows_out, errors,
             status, started_at, finished_at, code_version)
        VALUES
            ('sr_levels', NULL, NULL, 0, {rows}, 0,
             '{status}', '{started_at:%Y-%m-%d %H:%M:%S}',
             '{finished:%Y-%m-%d %H:%M:%S}', '{_code_version()}')
        """
    )


def rows_for(uid: str, d1: pd.DataFrame, dm: pd.DataFrame, batch_ts: datetime) -> list[tuple]:
    """POC + ключевой уровень с каждой стороны (старый непробитый) + фибо + трендовые."""
    r = sr.levels_for(uid, d1, dm)
    px = r["price"]
    out = []
    if r["poc_3m"]:
        out.append((uid, "poc", 0, float(r["poc_3m"]), 0,
                    batch_ts.date(), round((r["poc_3m"] / px - 1) * 100, 3), 0.0, 0.0))
    for side, key in (("resistance", "resistance"), ("support", "support")):
        for i, lv in enumerate(r[key][:TOP_N], start=1):
            out.append((uid, side, i, float(lv["level"]), int(lv["touches"]),
                        lv["last"], round((lv["level"] / px - 1) * 100, 3), 0.0, 0.0))
    # фибо: rank 10.. — после ключевых уровней; side — по положению к текущей цене
    for i, fl in enumerate(r.get("fib", []), start=10):
        side = "resistance" if fl["level"] > px else "support"
        out.append((uid, side, i, float(fl["level"]), 0,
                    batch_ts.date(), round((fl["level"] / px - 1) * 100, 3),
                    float(fl["ratio"]), 0.0))
    # трендовые: rank 20.., level = линия на последнем баре, slope = цена/кал.день
    for side, key in (("trend_sup", "trend_sup"), ("trend_res", "trend_res")):
        tl = r.get(key)
        if tl:
            lvl_at_last = float(tl["level"])
            out.append((uid, side, 20, lvl_at_last, int(tl["touches"]),
                        tl["last"], round((lvl_at_last / px - 1) * 100, 3),
                        0.0, float(tl["slope_cal"])))
    return out


def main() -> int:
    client = get_client(Settings.load())
    client.command(DDL)  # self-heal свежего стека (конвенция transforms)
    started_at = datetime.now(timezone.utc).replace(microsecond=0)
    batch_ts = datetime.now(timezone.utc).replace(microsecond=0)

    d1, dm = sr.load()
    d1["bar_date"] = pd.to_datetime(d1["bar_date"])

    rows: list[tuple] = []
    for uid in sorted(d1["instrument_uid"].unique()):
        rows.extend(rows_for(uid, d1, dm, batch_ts))

    data = pd.DataFrame(rows, columns=[
        "instrument_uid", "side", "rank", "level", "touches", "last_touch",
        "distance_pct", "ratio", "slope"])
    data["last_touch"] = pd.to_datetime(data["last_touch"]).dt.date
    client.command(DDL)
    client.command(FIB_ALTER)  # миграция живой таблицы без пересоздания
    client.command(SLOPE_ALTER)
    client.command(SIDE_ALTER)
    client.insert(TABLE, data,
                  column_names=["instrument_uid", "side", "rank", "level",
                                "touches", "last_touch", "distance_pct",
                                "ratio", "slope"])

    # снапшот: убираем строки прошлых прогонов (sync — потребители видят сразу)
    client.command(
        f"ALTER TABLE {TABLE} DELETE WHERE computed_at < '{batch_ts:%Y-%m-%d %H:%M:%S}'",
        settings={"mutations_sync": 1},
    )

    cnt = client.query(f"SELECT count() FROM {TABLE} FINAL").result_rows[0][0]
    print(f"{{\"rows\": {cnt}, \"instruments\": {len(data['instrument_uid'].unique())}, "
          f"\"event\": \"sr_mart_done\"}}")
    record_run(client, started_at, "ok", int(cnt))
    return 0


if __name__ == "__main__":
    sys.exit(main())
