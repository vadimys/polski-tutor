"""Глобальний вимикач проактивних сповіщень (env NOTIFICATIONS_ENABLED, дефолт — вимкнено).

«Проактивне» = бот пише САМ або в ЧУЖИЙ чат, а не відповідає людині на її дію:
нагадування/catch-up/exam/дедлайни/кінець доступу/win-back (scheduler), інфра-алерти й
дайджест (alerts), службові пінги адміну/викладачу/запрошувачу (нові учні, оплати, заявки,
звернення) і масові розсилки. Поки вимикач вимкнено — нікому нічого не летить, і адміну теж.

НЕ гейтимо: відповіді на дію користувача в його ж чаті (`message.answer`, квізи) та
ручні адмінські дії 1:1 (/reply, схвалення/відмова) — їх ініціює сам адмін.
"""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot

from app.config import settings

logger = logging.getLogger(__name__)


def enabled() -> bool:
    return settings.notifications_enabled


async def send(bot: Bot, chat_id: int, text: str, **kwargs: Any) -> bool:
    """`bot.send_message`, якщо сповіщення увімкнені; інакше — тиха відмова з логом.

    Повертає True, якщо повідомлення надіслано. Помилки Telegram пробрасує як і раніше
    (місця виклику вже мають власну обробку)."""
    if not settings.notifications_enabled:
        logger.info("notification suppressed (NOTIFICATIONS_ENABLED=false) chat=%s", chat_id)
        return False
    await bot.send_message(chat_id, text, **kwargs)
    return True
