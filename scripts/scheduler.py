#!/usr/bin/env python3
"""Внутриконтейнерный планировщик mdg-jobs с догоном пропущенных запусков.

Замена хостового crontab для ЛОКАЛЬНОГО стека. Живёт как главный процесс
контейнера mdg-jobs (restart: unless-stopped => стартует при загрузке хоста).

Ключевое поведение:
- расписание задаётся cron-выражениями (мин час * * день_недели, TZ контейнера);
- состояние в logs/scheduler_state.json (bind-mount ./ => переживает пересоздание
  контейнера);
- если время запуска было пропущено (машина спала/выключена), при старте
  контейнера или на ближайшем тике цикла job считается должным и выполняется:
  должным = было запланировано время позже последнего успешного запуска;
- упавший job повторяется не чаще RETRY_DELAY;
- вывод каждого job дописывается в logs/<name>.log (те же файлы, что были
  у хостового cron); собственный лог планировщика — в stdout (docker logs).

При ПЕРВОМ старте (нет файла состояния) все job помечаются выполненными
«как есть» — чтобы миграция с хостового cron не вызвала лавину повторов.
Новый job при добавлении в JOBS получает ту же семантику усыновления.

Добавление job: запись в JOBS (cron, команда) — контейнер пересоздавать не
нужно, достаточно docker compose restart jobs (файл смонтирован).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STATE_FILE = REPO_ROOT / "logs" / "scheduler_state.json"
TICK_SECONDS = 30
RETRY_DELAY = timedelta(minutes=30)
# Как далеко назад искать последний запланированный слот (хватило бы
# на недельные job при простое машины дольше недели)
LOOKBACK_DAYS = 10


@dataclass(frozen=True)
class Job:
    name: str
    cron: str  # "мин час * * дн_нд" (0/7 = воскресенье), TZ контейнера
    args: tuple[str, ...]
    env_extra: dict[str, str] | None = None

    @property
    def logfile(self) -> Path:
        return REPO_ROOT / "logs" / f"{self.name}.log"


# Порядок списка = порядок исполнения при догоне: свечи -> витрины -> уровни
# -> ML -> сигналы. Времена повторяют deploy/crontab.local.md (MSK, пн-сб).
JOBS: list[Job] = [
    Job("increment_candles", "35 0 * * 1-6", ("scripts/increment_candles.py",)),
    Job("run_marts", "5 1 * * 1-6", ("scripts/run_marts.py",)),
    Job("build_ml_mart", "35 1 * * 1-6", ("analytics/build_ml_mart.py",),
        {"PYTHONPATH": "src"}),
    Job("run_signals", "40 1 * * 1-6", ("scripts/run_signals.py",)),
    Job("collect_events", "0 4 * * 0", ("scripts/collect_events.py",)),
    # Уровни перестраиваются РАЗ В НЕДЕЛЮ на выходных (решено 2027-01):
    # пересборка витрины + альбом карточек в Telegram; сигналы 01:40
    # работают по последнему снапшоту.
    Job("weekly_levels", "0 10 * * 6", ("scripts/weekly_levels.py",),
        {"PYTHONPATH": "src"}),
    Job("weekly_report", "10 9 * * 1", ("scripts/weekly_report.py",),
        {"PYTHONPATH": "src"}),
]


# --- cron-мэтчинг (минуты/часы/дни недели; дом и месяц не используем) -------

def _match_field(field: str, value: int) -> bool:
    for part in field.split(","):
        if part == "*":
            return True
        if part.startswith("*/"):
            if value % int(part[2:]) == 0:
                return True
        elif "-" in part:
            lo, hi = part.split("-")
            if int(lo) <= value <= int(hi):
                return True
        elif int(part) == value:
            return True
    return False


def cron_matches(spec: str, dt: datetime) -> bool:
    minute_f, hour_f, _dom, _mon, dow_f = spec.split()
    # cron: 0/7 = вс; python: пн=0..вс=6
    py_dow = dt.weekday()
    cron_dow = (py_dow + 1) % 7
    dow_hit = _match_field(dow_f, cron_dow)
    if not dow_hit and cron_dow == 0 and "7" in dow_f.replace("*/", ""):
        dow_hit = True
    return _match_field(minute_f, dt.minute) and _match_field(hour_f, dt.hour) and dow_hit


def last_scheduled(spec: str, now: datetime) -> datetime | None:
    """Последний слот расписания <= now (с точностью до минуты)."""
    slot = now.replace(second=0, microsecond=0)
    for minutes_back in range(LOOKBACK_DAYS * 24 * 60 + 1):
        t = slot - timedelta(minutes=minutes_back)
        if cron_matches(spec, t):
            return t
    return None


# --- состояние --------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            pass  # битый файл — считаем, что состояния нет
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    tmp.replace(STATE_FILE)


def adopt_state(state: dict, now: datetime) -> bool:
    """Усыновить job без записи в состоянии (первый старт / новый job)."""
    changed = False
    for job in JOBS:
        if job.name not in state:
            state[job.name] = {
                "last_success": now.isoformat(),
                "last_attempt": now.isoformat(),
                "last_status": "adopted",
            }
            changed = True
    return changed


def is_due(job: Job, entry: dict | None, now: datetime) -> bool:
    """Должен ли job исполняться прямо сейчас.

    Должен, если с последнего УСПЕШНОГО запуска прошло запланированное время
    (в т.ч. пропущенное, пока контейнер/машина были выключены).
    """
    scheduled = last_scheduled(job.cron, now)
    if scheduled is None:
        return False
    if entry is None:
        return True
    if entry.get("last_status") == "fail":
        attempted = _parse_iso(entry.get("last_attempt"))
        if attempted is not None and now - attempted < RETRY_DELAY:
            return False
    succeeded = _parse_iso(entry.get("last_success"))
    return succeeded is None or succeeded < scheduled


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


# --- исполнение -------------------------------------------------------------

def run_job(job: Job) -> bool:
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", "src")
    if job.env_extra:
        env.update(job.env_extra)
    with open(job.logfile, "ab") as log:
        log.write(f"\n===== scheduler: {datetime.now().isoformat()} =====\n".encode())
        log.flush()
        proc = subprocess.run(
            [sys.executable, *job.args],
            cwd=REPO_ROOT, env=env,
            stdout=log, stderr=subprocess.STDOUT,
        )
    return proc.returncode == 0


def log(msg: str) -> None:
    print(f"{datetime.now().isoformat(timespec='seconds')} scheduler: {msg}", flush=True)


def tick(state: dict, now: datetime) -> bool:
    """Один проход по job в порядке зависимостей. True — было исполнение."""
    ran = False
    for job in JOBS:
        if not is_due(job, state.get(job.name), now):
            continue
        log(f"запуск {job.name} (cron: {job.cron})")
        ok = run_job(job)
        state[job.name] = {
            "last_success": now.isoformat() if ok else state.get(job.name, {}).get("last_success"),
            "last_attempt": now.isoformat(),
            "last_status": "ok" if ok else "fail",
        }
        save_state(state)
        log(f"{job.name}: {'ok' if ok else f'ОШИБКА (повтор не раньше +{RETRY_DELAY})'}")
        ran = True
        now = datetime.now()  # долгие job сдвигают «сейчас» для следующих
    return ran


def main() -> None:
    log("старт внутриконтейнерного планировщика")
    state = load_state()
    if adopt_state(state, datetime.now()):
        save_state(state)
        log(f"состояние усыновлено ({len(JOBS)} job) — пропущенные до старта не догоняем")
    while True:
        try:
            tick(state, datetime.now())
        except Exception as exc:  # noqa: BLE001 — планировщик не должен умирать
            log(f"ошибка тика: {exc!r}")
        time.sleep(TICK_SECONDS)


if __name__ == "__main__":
    main()
