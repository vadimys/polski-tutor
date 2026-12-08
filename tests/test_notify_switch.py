"""🔕 Глобальний вимикач сповіщень: при NOTIFICATIONS_ENABLED=false бот нікому нічого не шле
сам (ні учням, ні адміну), а ретеншн-очищення працює як і раніше."""

from datetime import datetime

import pytest

from app import scheduler
from app.config import settings
from app.services import alerts, notify


class _Bot:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


def test_default_is_off():
    # дефолт у коді — тиша (деплой без .env-правок уже нікого не спамить)
    assert type(settings).model_fields["notifications_enabled"].default is False


async def test_notify_send_suppressed_when_off(monkeypatch):
    monkeypatch.setattr(settings, "notifications_enabled", False)
    bot = _Bot()
    assert await notify.send(bot, 42, "hi") is False
    assert bot.sent == []
    assert notify.enabled() is False


async def test_notify_send_delivers_when_on(monkeypatch):
    monkeypatch.setattr(settings, "notifications_enabled", True)
    bot = _Bot()
    assert await notify.send(bot, 42, "hi", reply_markup=None) is True
    assert bot.sent == [(42, "hi")]


async def test_alerts_suppressed_when_off(monkeypatch):
    monkeypatch.setattr(settings, "notifications_enabled", False)
    monkeypatch.setattr(settings, "admin_id", 1)
    monkeypatch.setattr(settings, "alert_bot_token", "")
    bot = _Bot()
    await alerts.send("boom", fallback_bot=bot)
    assert bot.sent == []


async def test_alerts_fallback_to_admin_when_on(monkeypatch):
    monkeypatch.setattr(settings, "notifications_enabled", True)
    monkeypatch.setattr(settings, "admin_id", 1)
    monkeypatch.setattr(settings, "alert_bot_token", "")
    bot = _Bot()
    await alerts.send("boom", fallback_bot=bot)
    assert [c for c, _ in bot.sent] == [1]


@pytest.fixture
def at_hour(monkeypatch):
    """Зафіксувати «зараз» на заданій годині + підмінити push/purge лічильниками."""
    calls = {"push": 0, "purge": 0}

    async def fake_push(bot, hour, today):
        calls["push"] += 1

    async def fake_purge(today, denied_days=30):
        calls["purge"] += 1
        return 0

    monkeypatch.setattr(scheduler, "_push_hour", fake_push)
    monkeypatch.setattr(scheduler.gdpr, "purge_stale", fake_purge)

    def _set(hour: int):
        now = datetime(2026, 12, 8, hour, 0, 0)
        monkeypatch.setattr(scheduler.clock, "now_local", lambda: now)
        monkeypatch.setattr(scheduler.clock, "today_local", lambda: now.date())

    return calls, _set


async def test_scheduler_silent_but_purges_when_off(monkeypatch, at_hour):
    calls, set_hour = at_hour
    monkeypatch.setattr(settings, "notifications_enabled", False)
    set_hour(scheduler._PURGE_HOUR)
    await scheduler._run_hour(_Bot(), None)
    assert calls == {"push": 0, "purge": 1}


async def test_scheduler_pushes_when_on(monkeypatch, at_hour):
    calls, set_hour = at_hour
    monkeypatch.setattr(settings, "notifications_enabled", True)
    set_hour(scheduler._EXAM_HOUR)
    await scheduler._run_hour(_Bot(), None)
    assert calls == {"push": 1, "purge": 0}


async def test_scheduler_real_push_sends_nothing_when_off(monkeypatch):
    """Інтеграційно: справжній _run_hour (без підміни _push_hour) у годину нуджа —
    жодного send_message, навіть якщо учні «мали б» отримати нагадування."""
    monkeypatch.setattr(settings, "notifications_enabled", False)
    now = datetime(2026, 12, 8, scheduler._EXAM_HOUR, 0, 0)
    monkeypatch.setattr(scheduler.clock, "now_local", lambda: now)
    monkeypatch.setattr(scheduler.clock, "today_local", lambda: now.date())

    async def boom(*a, **k):  # будь-яке звернення до списку юзерів = спроба розсилки
        raise AssertionError("scheduler tried to enumerate users while notifications are off")

    monkeypatch.setattr(scheduler.state, "all_user_ids", boom)
    bot = _Bot()
    await scheduler._run_hour(bot, None)
    assert bot.sent == []
