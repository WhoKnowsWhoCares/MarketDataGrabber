# MarketDataGrabber LOCAL stack scheduled jobs (host = эта машина, TZ = MSK)
# Клон прод-расписания deploy/crontab.mdg. Локальный стек: repo dir + docker compose.
# run_signals здесь НЕТ сознательно — сигналы доставляет прод-стек, чтобы не дублировать Telegram.
35 0 * * 1-6  cd /home/alexander/Documents/Programming/MarketDataGrabber && docker compose --profile jobs up -d jobs >/dev/null 2>&1 && docker compose --profile jobs exec -T jobs python scripts/increment_candles.py >> logs/increment_candles.log 2>&1  # MDG:auto
5 1 * * 1-6   cd /home/alexander/Documents/Programming/MarketDataGrabber && docker compose --profile jobs up -d jobs >/dev/null 2>&1 && docker compose --profile jobs exec -T jobs python scripts/run_marts.py >> logs/run_marts.log 2>&1  # MDG:auto
35 1 * * 1-6  cd /home/alexander/Documents/Programming/MarketDataGrabber && bash -c 'set -a; source .env; set +a; unset ALL_PROXY HTTP_PROXY HTTPS_PROXY all_proxy http_proxy https_proxy; PYTHONPATH=src .venv/bin/python analytics/build_ml_mart.py >> logs/build_ml_mart.log 2>&1'  # MDG:auto
0 4 * * 0     cd /home/alexander/Documents/Programming/MarketDataGrabber && docker compose --profile jobs up -d jobs >/dev/null 2>&1 && docker compose --profile jobs exec -T jobs python scripts/collect_events.py >> logs/collect_events.log 2>&1  # MDG:auto
