"""Диспетчер уведомлений Telegram.

Категории (по SPEC):
- ops    — технические алерты, ТОЛЬКО админу (ADMIN_CHAT_ID), мимо подписок;
- market — рыночные сигналы/дайджесты, пока тоже админу;
          в P3 появится таблица подписок и per-user фильтры.
Прямые вызовы Telegram API из коллекторов запрещены — всё через этот модуль.
"""
from __future__ import annotations

import json

import httpx

from .config import Settings

API = "https://api.telegram.org"


def send_telegram(
    settings: Settings,
    text: str,
    category: str = "ops",
    chat_id: str | None = None,
    parse_mode: str | None = None,
    reply_markup: dict | None = None,
) -> dict:
    """Отправить сообщение. ops — всегда админу (chat_id игнорируется).

    parse_mode='HTML' — для текстов с разметкой (<b>, <i>); обычные алерты
    оставляй без parse_mode, чтобы спецсимволы (<, >, &) не ломали отправку.
    
    reply_markup — inline клавиатура для inline-кнопок (dict с inline_keyboard).
    """
    if category not in ("ops", "market"):
        raise ValueError(f"неизвестная категория: {category}")
    target = settings.admin_chat_id if (category == "ops" or chat_id is None) else chat_id
    payload: dict = {"chat_id": target, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    with httpx.Client(
        verify=settings.tls_verify, proxy=settings.telegram_proxy, timeout=30.0
    ) as http:
        r = http.post(
            f"{API}/bot{settings.telegram_bot_token}/sendMessage",
            json=payload,
        )
        r.raise_for_status()
        return r.json()


def send_media_group(
    settings: Settings,
    images: list[str],
    caption: str | None = None,
    category: str = "ops",
    chat_id: str | None = None,
) -> dict:
    """Отправить альбом (до 10 фото) через sendMediaGroup.

    images — пути к PNG/JPG; caption вешается на первое фото (лимит 1024).
    """
    if not images:
        raise ValueError("пустой список изображений")
    if len(images) > 10:
        raise ValueError("Telegram ограничивает альбом 10 медиа")
    if category not in ("ops", "market"):
        raise ValueError(f"неизвестная категория: {category}")
    target = settings.admin_chat_id if (category == "ops" or chat_id is None) else chat_id
    media = []
    files: dict[str, tuple] = {}
    for i, path in enumerate(images):
        attach = f"media{i}"
        media.append({"type": "photo", "media": f"attach://{attach}",
                      **({"caption": caption} if i == 0 and caption else {})})
        files[attach] = (path.rsplit("/", 1)[-1], open(path, "rb"))
    data = {"chat_id": target,
            "media": json.dumps(media, ensure_ascii=False)}
    with httpx.Client(
        verify=settings.tls_verify, proxy=settings.telegram_proxy, timeout=60.0
    ) as http:
        r = http.post(f"{API}/bot{settings.telegram_bot_token}/sendMediaGroup",
                      data=data, files=files)
        r.raise_for_status()
        return r.json()