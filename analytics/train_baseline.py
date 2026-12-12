#!/usr/bin/env python3
"""Baseline-модели направления движения на mart_ml_features (research, не прод).

Что делает:
  1. Выгружает market_data_gold.mart_ml_features в pandas.
  2. Walk-forward валидация по месяцам (expanding window, сплит только по
     времени): наивный baseline → логистическая регрессия → CatBoost.
  3. Метрики по фолдам: Spearman IC (pred proba vs ret_fwd_1d),
     directional accuracy, long-short спред по квинтилям предсказаний.
  4. Печатает сводный отчёт и сохраняет предсказания в CSV
     (путь: $ML_PRED_OUT, по умолчанию workspace/ml_predictions_1d.csv).

Использование:
    set -a; source .env; set +a
    unset ALL_PROXY HTTP_PROXY HTTPS_PROXY  # локальный CH напрямую
    PYTHONPATH=src .venv/bin/python analytics/train_baseline.py [--target fwd_1d|fwd_5d]

Ограничения (сознательно): без издержек, без позиционирования, pooled-модель
по всем инструментам (uid — категориальная фича).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

TARGETS = {"fwd_1d": "ret_fwd_1d", "fwd_5d": "ret_fwd_5d"}

FEATURES_NUM = [
    # интрадей-микроструктура (1m)
    "close_pos", "ret_oc", "active_minutes", "realized_vol_1m",
    "ret_first_hour", "ret_last_hour",
    # технические (1d)
    "ma_spread_pct", "vol_20d", "dist_52w_hi", "dist_52w_lo",
    "rsi14", "rsi_delta_5",
    # календарь событий (point-in-time)
    "days_to_dividend", "days_to_report", "days_to_expiry",
    "days_to_cbr", "days_to_fomc",
    "days_since_dividend", "days_since_report",
    "days_since_cbr", "days_since_fomc",
    "div_yield_next", "expiry_near",
    # календарные флаги
    "day_of_week", "month", "last_day_of_month",
]
FEATURE_CAT = ["instrument_uid"]


def load_mart() -> pd.DataFrame:
    """Витрина → pandas (без прокси: локальный CH)."""
    from mdgrabber.ch import get_client
    from mdgrabber.config import Settings

    client = get_client(Settings.load())
    df = client.query_df(
        "SELECT * FROM market_data_gold.mart_ml_features ORDER BY instrument_uid, bar_date"
    )
    df["bar_date"] = pd.to_datetime(df["bar_date"])
    return df


def add_naive_features(df: pd.DataFrame) -> pd.DataFrame:
    """ret прошлых дней для наивного baseline (без утечки: shift(1))."""
    df = df.sort_values(["instrument_uid", "bar_date"]).copy()
    df["ret_lag1"] = df.groupby("instrument_uid")["close"].pct_change().shift(1)
    df["dir_naive"] = (df["ret_lag1"] > 0).astype(float)
    return df


def prepare(df: pd.DataFrame, target: str) -> pd.DataFrame:
    df = add_naive_features(df)
    df = df.dropna(subset=[target]).copy()
    df["y"] = (df[target] > 0).astype(int)
    return df


def fold_months(dates: pd.Series, min_test: str = "2025-04", min_train_rows: int = 400) -> list[str]:
    """Месяцы теста: от max(min_test, второй месяц данных) до последнего."""
    last = dates.max().strftime("%Y-%m")
    first = max(dates.min().strftime("%Y-%m"), min_test)
    months = pd.period_range(first, last, freq="M").strftime("%Y-%m").tolist()
    out = []
    for m in months:
        cutoff = pd.Period(m, freq="M").start_time
        if (dates < cutoff).sum() >= min_train_rows:
            out.append(m)
    return out


def ic(y_true_ret: pd.Series, y_score: pd.Series) -> float:
    if len(y_true_ret) < 10 or y_true_ret.nunique() < 2:
        return np.nan
    return float(spearmanr(y_score, y_true_ret).statistic)


def quintile_spread(df_fold: pd.DataFrame, score_col: str, target: str) -> float:
    """Средний ret тест-фолда топ-квинтиля минус нижняя квинтиля."""
    d = df_fold.dropna(subset=[score_col, target])
    if len(d) < 20:
        return np.nan
    q1, q5 = d[score_col].quantile(0.2), d[score_col].quantile(0.8)
    top = d.loc[d[score_col] >= q5, target].mean()
    bot = d.loc[d[score_col] <= q1, target].mean()
    return float(top - bot)


def walk_forward(df: pd.DataFrame, target: str, model_kind: str, verbose: bool = True):
    """Expanding-window walk-forward по календарным месяцам.

    model_kind: naive | linear | catboost
    Возвращает (fold_metrics DataFrame, predictions DataFrame).
    """
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    rows, preds = [], []
    for m in fold_months(df["bar_date"]):
        cutoff = pd.Period(m, freq="M").to_timestamp()
        train = df[df["bar_date"] < cutoff]
        test = df[df["bar_date"].dt.strftime("%Y-%m") == m]
        if len(test) == 0:
            continue

        if model_kind == "naive":
            score = test["dir_naive"]
        else:
            X_tr = train[FEATURES_NUM + FEATURE_CAT]
            X_te = test[FEATURES_NUM + FEATURE_CAT]
            if model_kind == "linear":
                pipe = Pipeline([
                    ("imp", SimpleImputer(strategy="median")),
                    ("sc", StandardScaler()),
                    ("clf", LogisticRegression(C=0.1, max_iter=2000)),
                ])
                # категориальный uid — one-hot вручную (объединяем, чтобы fit_transform согласовать)
                both = pd.concat([X_tr, X_te], keys=["tr", "te"])
                both = pd.get_dummies(both, columns=FEATURE_CAT)
                X_tr, X_te = both.xs("tr"), both.xs("te")
                pipe.fit(X_tr, train["y"])
                score = pd.Series(pipe.predict_proba(X_te)[:, 1], index=test.index)
            else:  # catboost
                from catboost import CatBoostClassifier, Pool

                model = CatBoostClassifier(
                    iterations=300, depth=4, learning_rate=0.05,
                    l2_leaf_reg=5.0, loss_function="Logloss", verbose=0,
                    random_seed=42, allow_writing_files=False,
                )
                pool_tr = Pool(X_tr, train["y"], cat_features=FEATURE_CAT)
                pool_te = Pool(X_te, cat_features=FEATURE_CAT)
                model.fit(pool_tr)
                score = pd.Series(model.predict_proba(pool_te)[:, 1], index=test.index)

        f = {
            "month": m,
            "n_test": len(test),
            "model": model_kind,
            "ic": ic(test[target], score),
            "dir_acc": float((score > 0.5).astype(int).eq(test["y"]).mean()),
            "qs_spread": quintile_spread(test.assign(score=score), "score", target),
        }
        rows.append(f)
        preds.append(test.assign(score=score, model=model_kind))
        if verbose:
            print(f"  {m}: n={f['n_test']:3d}  IC={f['ic']:+.3f}  dir={f['dir_acc']:.3f}  spread={f['qs_spread']:+.4f}")

    return pd.DataFrame(rows), pd.concat(preds, ignore_index=True)


def summarize(folds: pd.DataFrame) -> dict:
    return {
        "IC mean": folds["ic"].mean(),
        "IC > 0 (фолдов)": f"{(folds['ic'] > 0).mean() * 100:.0f}%",
        "Dir acc": folds["dir_acc"].mean(),
        "QS spread mean": folds["qs_spread"].mean(),
        "QS > 0 (фолдов)": f"{(folds['qs_spread'] > 0).mean() * 100:.0f}%",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Baseline walk-forward на mart_ml_features")
    parser.add_argument("--target", choices=TARGETS, default="fwd_1d")
    args = parser.parse_args(argv)
    target = TARGETS[args.target]

    df = prepare(load_mart(), target)
    print(f"строк с таргетом {target}: {len(df)}, "
          f"инструментов: {df['instrument_uid'].nunique()}, "
          f"период: {df['bar_date'].min().date()}..{df['bar_date'].max().date()}")

    all_folds, all_preds = [], []
    for kind in ("naive", "linear", "catboost"):
        print(f"\n=== walk-forward: {kind} (target={target}) ===")
        folds, preds = walk_forward(df, target, kind)
        folds["model"] = kind
        preds["model"] = kind
        all_folds.append(folds)
        all_preds.append(preds)

    folds = pd.concat(all_folds, ignore_index=True)
    preds = pd.concat(all_preds, ignore_index=True)

    print("\n=== сводка (среднее по фолдам) ===")
    summary = pd.DataFrame({k: summarize(folds[folds["model"] == k])
                            for k in ("naive", "linear", "catboost")})
    print(summary.round(4).to_string())

    print("\nIC по инструментам (pooled все фолды, catboost):")
    cb = preds[preds["model"] == "catboost"]
    for uid, g in cb.groupby("instrument_uid"):
        print(f"  {uid}: n={len(g):3d}  IC={ic(g[target], g['score']):+.3f}  "
              f"dir={float((g['score'] > 0.5).astype(int).eq(g['y']).mean()):.3f}")

    out = os.environ.get("ML_PRED_OUT", str(ROOT / "workspace" / "ml_predictions_1d.csv"))
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    cols = ["instrument_uid", "bar_date", target, "y", "score", "model"]
    preds[cols].to_csv(out, index=False)
    print(f"\nпредсказания: {out} ({len(preds)} строк)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
