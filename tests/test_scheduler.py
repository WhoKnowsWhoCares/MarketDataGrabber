"""Тесты внутреннего планировщика mdg-jobs (scripts/scheduler.py).

Только чистая логика (cron-мэтчинг и is_due), без запуска subprocess.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from scheduler import Job, cron_matches, is_due, last_scheduled  # noqa: E402

MSK = datetime(2026, 12, 31, 18, 0)  # четверг

DAILY = Job("daily", "35 0 * * 1-6", ("x.py",))
WEEKLY_SUN = Job("weekly", "0 4 * * 0", ("x.py",))


class TestCronMatches:
    def test_exact_time(self):
        assert cron_matches("35 0 * * 1-6", datetime(2026, 12, 30, 0, 35))  # ср

    def test_not_exact_minute(self):
        assert not cron_matches("35 0 * * 1-6", datetime(2026, 12, 30, 0, 36))

    def test_weekday_range_saturday(self):
        assert cron_matches("35 0 * * 1-6", datetime(2026, 12, 26, 0, 35))  # сб

    def test_weekday_range_sunday_excluded(self):
        assert not cron_matches("35 0 * * 1-6", datetime(2026, 12, 27, 0, 35))  # вс

    def test_dow_zero_is_sunday(self):
        assert cron_matches("0 4 * * 0", datetime(2027, 1, 3, 4, 0))  # вс

    def test_dow_seven_is_sunday(self):
        assert cron_matches("0 4 * * 7", datetime(2027, 1, 3, 4, 0))  # вс

    def test_dow_one_is_monday(self):
        assert cron_matches("10 9 * * 1", datetime(2026, 12, 28, 9, 10))  # пн

    def test_step_every_10_minutes(self):
        assert cron_matches("*/10 * * * *", datetime(2026, 12, 31, 18, 20))
        assert not cron_matches("*/10 * * * *", datetime(2026, 12, 31, 18, 21))

    def test_hour_range(self):
        assert cron_matches("0 10-19 * * 1-6", datetime(2026, 12, 31, 14, 0))
        assert not cron_matches("0 10-19 * * 1-6", datetime(2026, 12, 31, 9, 0))

    def test_list(self):
        assert cron_matches("0 4 * * 0,3", datetime(2027, 1, 6, 4, 0))  # ср
        assert not cron_matches("0 4 * * 0,3", datetime(2027, 1, 7, 4, 0))  # чт


class TestLastScheduled:
    def test_same_slot(self):
        t = datetime(2026, 12, 30, 0, 35)  # ср
        assert last_scheduled(DAILY.cron, t) == t

    def test_yesterday_when_before_today_slot(self):
        t = datetime(2026, 12, 30, 0, 34)  # ср, за минуту до слота
        assert last_scheduled(DAILY.cron, t) == datetime(2026, 12, 29, 0, 35)  # вт

    def test_skips_weekend_for_weekday_job(self):
        t = datetime(2026, 12, 28, 0, 0)  # пн, за 35 мин до слота понедельника
        assert last_scheduled(DAILY.cron, t) == datetime(2026, 12, 26, 0, 35)  # сб

    def test_weekly_job_looks_back_a_week(self):
        t = datetime(2027, 1, 6, 10, 0)  # ср
        assert last_scheduled(WEEKLY_SUN.cron, t) == datetime(2027, 1, 3, 4, 0)

    def test_lookback_always_covers_weekly_job(self):
        # В 10-дневном окне всегда есть воскресенье — None невозможен,
        # найденный слот обязан быть вс 04:00
        t = MSK - timedelta(days=11)
        found = last_scheduled(WEEKLY_SUN.cron, t)
        assert found is not None and found.weekday() == 6 and found.hour == 4


class TestIsDue:
    def test_adopted_entry_not_due_after_run(self):
        entry = {"last_success": "2026-12-31T18:00:00", "last_status": "ok"}
        assert not is_due(DAILY, entry, MSK)  # слот 00:35 сегодня уже покрыт

    def test_missed_run_is_due(self):
        entry = {"last_success": "2026-12-29T01:00:00", "last_status": "ok"}
        assert is_due(DAILY, entry, MSK)  # слот 00:35 30-го и 31-го пропущены

    def test_no_entry_is_due(self):
        assert is_due(DAILY, None, MSK)

    def test_fail_entry_backs_off(self):
        entry = {
            "last_success": "2026-12-29T01:00:00",
            "last_attempt": "2026-12-31T17:45:00",
            "last_status": "fail",
        }
        assert not is_due(DAILY, entry, MSK)  # 15 мин назад падал — бэкофф

    def test_fail_entry_retries_after_backoff(self):
        entry = {
            "last_success": "2026-12-29T01:00:00",
            "last_attempt": "2026-12-31T17:00:00",
            "last_status": "fail",
        }
        assert is_due(DAILY, entry, MSK)  # час назад падал — пора повторить
