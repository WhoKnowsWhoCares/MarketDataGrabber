#!/usr/bin/env python3
"""Аналитическая витрина под ML: market_data_gold.mart_ml_features.

Зерно = (instrument_uid, bar_date). Собирает features из bronze/gold:

- цена/объём и интрадей-структура из candles_1d: close_pos (позиция close
  в дневном диапазоне), ret_oc (open -> close);
- микроструктура из candles_1m: active_minutes, realized_vol_1m
  (stddev лог-доходностей минут), ret_first_hour / ret_last_hour
  (UTC-окна 07:00-08:00 и 14:00-... соответствуют началу/концу сессии МСК);
- технические rolling-фичи: ma_spread_pct, vol_20d, dist_52w_hi/lo,
  rsi14 (из mart_daily_metrics) и rsi_delta_5;
- событийные: days_to/since_* из mart_events_features, div_yield_next
  (доходность ближайшей будущей отсечки дивиденда, point-in-time через
  ASOF-join), expiry_near (экспирация <= 3 дней);
- календарные: day_of_week, month, last_day_of_month;
- таргеты (ТОЛЬКО для обучения, в фичи не включать): ret_fwd_1d, ret_fwd_5d.

Все фичи point-in-time: на bar_date используются только известные к этой
дате данные. Идемпотентно: ReplacingMergeTree, повторный прогон безопасен.

Использование:
    set -a; source .env; set +a
    PYTHONPATH=src .venv/bin/python analytics/build_ml_mart.py [--window-days 600]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# системный ALL_PROXY/HTTP_PROXY гнал бы запросы к 127.0.0.1 через SOCKS (503)
for _k in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy",
           "HTTPS_PROXY", "https_proxy", "FTP_PROXY", "ftp_proxy"):
    os.environ.pop(_k, None)

from mdgrabber.ch import get_client
from mdgrabber.config import Settings
from mdgrabber.logging import get_logger, setup_logging

log = get_logger("build_ml_mart")

TABLE = "market_data_gold.mart_ml_features"
ETL_RUNS_TABLE = "market_data_aux.etl_runs"

DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE}
(
    instrument_uid      LowCardinality(String),
    bar_date            Date,
    open                Float64,
    high                Float64,
    low                 Float64,
    close               Float64,
    volume              Float64,
    close_pos           Float64,
    ret_oc              Float64,
    active_minutes      UInt32,
    realized_vol_1m     Nullable(Float64),
    ret_first_hour      Nullable(Float64),
    ret_last_hour       Nullable(Float64),
    ma_spread_pct       Float64,
    vol_20d             Nullable(Float64),
    dist_52w_hi         Nullable(Float64),
    dist_52w_lo         Nullable(Float64),
    rsi14               Nullable(Float64),
    rsi_delta_5         Nullable(Float64),
    days_to_dividend    Nullable(Int32),
    days_to_report      Nullable(Int32),
    days_to_expiry      Nullable(Int32),
    days_to_cbr         Nullable(Int32),
    days_to_fomc        Nullable(Int32),
    days_since_dividend Nullable(Int32),
    days_since_report   Nullable(Int32),
    days_since_expiry   Nullable(Int32),
    days_since_cbr      Nullable(Int32),
    days_since_fomc     Nullable(Int32),
    div_yield_next      Nullable(Float64),
    expiry_near         UInt8,
    day_of_week         UInt8,
    month               UInt8,
    last_day_of_month   UInt8,
    tl_sup_dist         Nullable(Float64),
    tl_sup_slope        Nullable(Float64),
    tl_res_dist         Nullable(Float64),
    tl_res_slope        Nullable(Float64),
    ret_fwd_1d          Nullable(Float64),
    ret_fwd_5d          Nullable(Float64),
    computed_at         DateTime('UTC') DEFAULT now()
)
ENGINE = ReplacingMergeTree(computed_at)
PARTITION BY toYYYYMM(bar_date)
ORDER BY (instrument_uid, bar_date)
"""

# Трендовые фичи (tl_*) заполняются ПИТОН-проходом add_trend_features
# (point-in-time линии по подтверждённым пивотам); SQL-INSERT оставляет NULL.
TL_COLUMNS = ["tl_sup_dist", "tl_sup_slope", "tl_res_dist", "tl_res_slope"]
TL_ALTERS = [f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {c} Nullable(Float64)"
             for c in TL_COLUMNS]

COLUMNS = """(
    instrument_uid, bar_date,
    open, high, low, close, volume, close_pos, ret_oc,
    active_minutes, realized_vol_1m, ret_first_hour, ret_last_hour,
    ma_spread_pct, vol_20d, dist_52w_hi, dist_52w_lo, rsi14, rsi_delta_5,
    days_to_dividend, days_to_report, days_to_expiry, days_to_cbr, days_to_fomc,
    days_since_dividend, days_since_report, days_since_expiry, days_since_cbr, days_since_fomc,
    div_yield_next, expiry_near,
    day_of_week, month, last_day_of_month,
    ret_fwd_1d, ret_fwd_5d
)"""

# {window} — основное окно дат (последние N дней от max(bar_date)),
# {lookback} — запас истории до окна для rolling-окон (52w и пр.).
# Шаблон с плейсхолдерами {table}/{columns}/{window}/{lookback};
# фигурных скобок в самом SQL больше нет — форматирование безопасно.
INSERT_SQL_TEMPLATE = """
INSERT INTO {table} {columns}
WITH
    bounds AS (
        SELECT max(bar_date) - INTERVAL {window} DAY AS min_date
        FROM market_data.candles_1d
    ),
    -- Дневные свечи с запасом истории под rolling-окна
    daily AS (
        SELECT instrument_uid, bar_date, open, high, low, close, volume
        FROM market_data.candles_1d FINAL
        CROSS JOIN bounds
        WHERE bar_date >= bounds.min_date - INTERVAL {lookback} DAY
    ),
    -- prev_close / fwd-close (таргеты)
    daily_seq AS (
        SELECT *,
            lagInFrame(close, 1, close) OVER w_base AS prev_close,
            leadInFrame(close, 1, close) OVER w_fwd1 AS next_close,
            leadInFrame(bar_date, 1, toDate('1970-01-01')) OVER w_fwd1 AS next_date,
            leadInFrame(close, 5, close) OVER w_fwd5 AS close_fwd5,
            leadInFrame(bar_date, 5, toDate('1970-01-01')) OVER w_fwd5 AS date_fwd5,
            max(bar_date) OVER w_month = bar_date AS is_last_day_of_month
        FROM daily
        WINDOW
            w_base AS (PARTITION BY instrument_uid ORDER BY bar_date
                       ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW),
            w_fwd1 AS (PARTITION BY instrument_uid ORDER BY bar_date
                       ROWS BETWEEN CURRENT ROW AND 1 FOLLOWING),
            w_fwd5 AS (PARTITION BY instrument_uid ORDER BY bar_date
                       ROWS BETWEEN CURRENT ROW AND 5 FOLLOWING),
            w_month AS (PARTITION BY instrument_uid, toYYYYMM(bar_date)
                        ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
    ),
    -- rolling-фичи поверх ret_1d
    daily_roll AS (
        SELECT
            instrument_uid, bar_date, open, high, low, close, volume,
            is_last_day_of_month,
            close / prev_close - 1 AS ret_1d,
            if(next_date > bar_date, close / next_close - 1, NULL) AS ret_fwd_1d,
            if(date_fwd5 > bar_date, close / close_fwd5 - 1, NULL) AS ret_fwd_5d,
            stddevPop(close / prev_close - 1) OVER w20 AS vol_20d,
            avg(close) OVER w20 AS ma20_r,
            avg(close) OVER w50 AS ma50_r,
            max(close) OVER w252 AS hi_252,
            min(close) OVER w252 AS lo_252
        FROM daily_seq
        WINDOW
            w20 AS (PARTITION BY instrument_uid ORDER BY bar_date
                    ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
            w50 AS (PARTITION BY instrument_uid ORDER BY bar_date
                    ROWS BETWEEN 49 PRECEDING AND CURRENT ROW),
            w252 AS (PARTITION BY instrument_uid ORDER BY bar_date
                     ROWS BETWEEN 251 PRECEDING AND CURRENT ROW)
    ),
    -- rsi14 и его дельта за 5 дней (rsi уже посчитан в mart_daily_metrics)
    rsi AS (
        SELECT instrument_uid, bar_date, rsi14,
            rsi14 - lagInFrame(rsi14, 5, rsi14) OVER w AS rsi_delta_5
        FROM market_data_gold.mart_daily_metrics FINAL
        CROSS JOIN bounds
        WHERE bar_date >= bounds.min_date - INTERVAL {lookback} DAY
        WINDOW w AS (PARTITION BY instrument_uid ORDER BY bar_date
                     ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
    ),
    -- минутная микроструктура за день (сессия МСК 10:00-18:45 = UTC 07:00-15:45)
    minute_lag AS (
        SELECT instrument_uid, toDate(bar_time) AS d, bar_time, close,
            lagInFrame(close, 1, 0) OVER w AS prev_m
        FROM market_data.candles_1m
        CROSS JOIN bounds
        WHERE bar_time >= toDateTime(bounds.min_date - INTERVAL {lookback} DAY)
        WINDOW w AS (PARTITION BY instrument_uid ORDER BY bar_time
                     ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
    ),
    minute_agg AS (
        SELECT
            instrument_uid, d,
            count() AS active_minutes,
            stddevPopIf(ln(close / prev_m), prev_m > 0) AS realized_vol_1m,
            argMaxIf(close, bar_time, bar_time >= d + INTERVAL 7 HOUR AND bar_time < d + INTERVAL 8 HOUR) AS close_h1,
            argMaxIf(close, bar_time, bar_time >= d + INTERVAL 14 HOUR + INTERVAL 45 MINUTE) AS close_last
        FROM minute_lag
        GROUP BY instrument_uid, d
    ),
    -- ближайший будущий дивиденд (point-in-time: ASOF берёт min(expected_date) >= bar_date)
    divs AS (
        SELECT instrument_uid, expected_date, toNullable(div_yield) AS div_yield
        FROM (
            SELECT instrument_uid, expected_date,
                JSONExtractFloat(payload, 'yieldValue', 'units')
                + JSONExtractFloat(payload, 'yieldValue', 'nano') / 1e9 AS div_yield
            FROM market_data.events FINAL
            WHERE event_type = 'dividend' AND expected_date IS NOT NULL
              AND payload != ''
        )
        WHERE div_yield > 0
    )
SELECT
    d.instrument_uid,
    d.bar_date,
    d.open, d.high, d.low, d.close, d.volume,
    if(d.high > d.low, (d.close - d.low) / (d.high - d.low), 0.5) AS close_pos,
    d.close / d.open - 1 AS ret_oc,
    m.active_minutes,
    m.realized_vol_1m,
    if(m.close_h1 > 0, m.close_h1 / d.open - 1, NULL) AS ret_first_hour,
    if(m.close_last > 0, d.close / m.close_last - 1, NULL) AS ret_last_hour,
    (d.ma20_r / d.ma50_r - 1) * 100 AS ma_spread_pct,
    d.vol_20d,
    (d.close / d.hi_252 - 1) AS dist_52w_hi,
    (d.close / d.lo_252 - 1) AS dist_52w_lo,
    r.rsi14,
    r.rsi_delta_5,
    ef.days_to_dividend, ef.days_to_report, ef.days_to_expiry,
    ef.days_to_cbr, ef.days_to_fomc,
    ef.days_since_dividend, ef.days_since_report, ef.days_since_expiry,
    ef.days_since_cbr, ef.days_since_fomc,
    dv.div_yield AS div_yield_next,
    if(ef.days_to_expiry IS NOT NULL AND ef.days_to_expiry <= 3, toUInt8(1), toUInt8(0)) AS expiry_near,
    toUInt8(toDayOfWeek(d.bar_date)) AS day_of_week,
    toUInt8(toMonth(d.bar_date)) AS month,
    toUInt8(d.is_last_day_of_month) AS last_day_of_month,
    d.ret_fwd_1d,
    d.ret_fwd_5d
FROM daily_roll AS d
INNER JOIN minute_agg AS m
    ON m.instrument_uid = d.instrument_uid AND m.d = d.bar_date
INNER JOIN rsi AS r
    ON r.instrument_uid = d.instrument_uid AND r.bar_date = d.bar_date
INNER JOIN market_data_gold.mart_events_features AS ef FINAL
    ON ef.instrument_uid = d.instrument_uid AND ef.bar_date = d.bar_date
ASOF LEFT JOIN divs AS dv
    ON dv.instrument_uid = d.instrument_uid AND dv.expected_date >= d.bar_date
CROSS JOIN bounds
WHERE d.bar_date >= bounds.min_date
"""



def _code_version() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT, capture_output=True, text=True, timeout=5, check=True,
        )
        return out.stdout.strip()
    except Exception:  # noqa: BLE001 — версию не нашли, не критично
        return ""


def add_trend_features(client, window_days: int, lookback_days: int) -> int:
    """Заполнить tl_* фичи point-in-time трендовых линий (питон-проход по окну).

    Фичи считаются на расширенной истории (окно + lookback), чтобы пивоты были
    подтверждены корректно; записываются только строки основного окна.
    Идемпотентно: ReplacingMergeTree, строка с новым computed_at замещает старую.
    """
    import pandas as pd

    sys.path.insert(0, str(ROOT))  # analytics/ лежит рядом с src/
    import analytics.support_resistance as sr

    all_cols = [c.strip() for c in COLUMNS.strip("()").split(",")] + TL_COLUMNS
    sel_cols = ", ".join(all_cols)

    min_date = client.query(
        f"SELECT max(bar_date) - INTERVAL {int(window_days)} DAY FROM market_data.candles_1d"
    ).result_rows[0][0]
    ext_min = min_date - pd.Timedelta(days=int(lookback_days))

    candles = client.query_df(
        "SELECT instrument_uid, bar_date, high, low, close "
        f"FROM market_data.candles_1d FINAL WHERE bar_date >= '{ext_min:%Y-%m-%d}' "
        "ORDER BY instrument_uid, bar_date")
    candles["bar_date"] = pd.to_datetime(candles["bar_date"])

    feats_by_uid: dict[str, pd.DataFrame] = {}
    for uid, g in candles.groupby("instrument_uid"):
        g = g.reset_index(drop=True)
        feats_by_uid[uid] = sr.trend_features_series(g)

    rows = client.query(
        f"SELECT {sel_cols} FROM {TABLE} FINAL WHERE bar_date >= '{min_date:%Y-%m-%d}'"
    ).result_rows
    df = pd.DataFrame(rows, columns=all_cols)
    df["bar_date"] = pd.to_datetime(df["bar_date"])

    # features выровнены по bar_date -> merge по ключу
    tl_frames = []
    for uid, f in feats_by_uid.items():
        f = f.copy()
        f.insert(0, "instrument_uid", uid)
        f.insert(1, "bar_date", candles.loc[candles["instrument_uid"] == uid, "bar_date"].values)
        tl_frames.append(f[(f["bar_date"] >= pd.Timestamp(min_date))])
    tl = pd.concat(tl_frames, ignore_index=True) if tl_frames else pd.DataFrame(
        columns=["instrument_uid", "bar_date", *TL_COLUMNS])

    df = df.drop(columns=TL_COLUMNS).merge(
        tl, on=["instrument_uid", "bar_date"], how="left")
    df = df[all_cols]
    df = df.where(pd.notna(df), None)

    client.insert(TABLE, df, column_names=all_cols)
    log.info("trend_features_done", rows=len(df))
    return len(df)


def record_run(client, started_at: datetime, status: str, window: int) -> None:
    finished = datetime.now(timezone.utc).replace(microsecond=0)
    client.command(
        f"""
        INSERT INTO {ETL_RUNS_TABLE}
            (transform, date_from, date_to, rows_in, rows_out, errors,
             status, started_at, finished_at, code_version)
        VALUES
            ('ml_features', NULL, NULL, 0, {window}, 0,
             '{status}', '{started_at:%Y-%m-%d %H:%M:%S}',
             '{finished:%Y-%m-%d %H:%M:%S}', '{_code_version()}')
        """
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сборка ML-витрины mart_ml_features")
    parser.add_argument("--window-days", type=int, default=600,
                        help="окно дат от max(bar_date) (по умолчанию 600)")
    parser.add_argument("--lookback-days", type=int, default=400,
                        help="запас истории до окна под rolling-окна (52w)")
    parser.add_argument("--dry-run", action="store_true",
                        help="показать SQL и не выполнять")
    args = parser.parse_args(argv)

    setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    sql = INSERT_SQL_TEMPLATE.format(
        table=TABLE, columns=COLUMNS,
        window=args.window_days, lookback=args.lookback_days)

    if args.dry_run:
        print(DDL)
        print(sql)
        return 0

    client = get_client(Settings.load())
    started_at = datetime.now(timezone.utc).replace(microsecond=0)
    log.info("ml_mart_start", window_days=args.window_days, lookback_days=args.lookback_days)

    try:
        client.command(DDL)
        for alter in TL_ALTERS:
            client.command(alter)
        client.command(sql)
        n_tl = add_trend_features(client, args.window_days, args.lookback_days)
        cnt = client.query(f"SELECT count(), max(bar_date) FROM {TABLE} FINAL").result_rows[0]
        log.info("ml_mart_done", rows=cnt[0], max_bar_date=str(cnt[1]), tl_rows=n_tl)
        record_run(client, started_at, "ok", int(cnt[0]))
        return 0
    except Exception as exc:  # noqa: BLE001 — фиксируем и падаем
        log.error("ml_mart_failed", error=str(exc))
        record_run(client, started_at, "failed", 0)
        return 1


if __name__ == "__main__":
    sys.exit(main())
