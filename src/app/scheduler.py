"""Щоденне нагадування у ПЕРСОНАЛЬНУ годину кожного учня — простий in-process цикл.

Цикл прокидається на початку кожної години й нагадує тим, у кого `lesson_hour`
збігається з поточною годиною (локальний пояс). Дефолт години — `settings.lesson_hour`
(08:00); кожен може змінити свою через /przypomnienie. Ретеншн-очищення denied —
раз на добу. Для одного-кількох користувачів цього досить; воркер/cron не потрібен.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import date, timedelta

from aiogram import Bot
from redis.asyncio import Redis

from app.bot.keyboards import coach_kb, exam_result_kb, extend_request_kb
from app.config import settings
from app.domain.models import MODULE_LABELS
from app.services import access, assignments, clock, exam_dates, gdpr, goals, state

logger = logging.getLogger(__name__)

_PURGE_HOUR = 3  # ретеншн-очищення denied-користувачів — раз на добу вночі
_DIGEST_HOUR = 8  # добовий метрик-дайджест в alerts-канал (не юзерам) — раз на добу зранку
_EXAM_HOUR = 9  # exam-lifecycle (напередодні/день/post-exam) — раз на добу зранку
_NUDGE_TTL = 90_000  # ~25 год — дедуп-мітка нагадування самоскидається щодоби
_CATCHUP_HOUR = 20  # вечірній catch-up (loss-aversion на серію) — раз на добу, якщо ціль не закрита
_EXAM_TTL = 40 * 24 * 3600  # дедуп exam-повідомлень (довше за вікно до/після іспиту)

_redis: Redis | None = None


def _r() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(settings.redis_url, decode_responses=True)
    return _redis


async def _already_nudged(user_id: int, today: str) -> bool:
    """Чи вже слали нагадування сьогодні (Redis → переживає рестарт бота)."""
    return bool(await _r().exists(f"polski:nudge:{user_id}:{today}"))


async def _mark_nudged(user_id: int, today: str) -> None:
    await _r().set(f"polski:nudge:{user_id}:{today}", "1", ex=_NUDGE_TTL)


async def _already_catchup(user_id: int, today: str) -> bool:
    return bool(await _r().exists(f"polski:catchup:{user_id}:{today}"))


async def _mark_catchup(user_id: int, today: str) -> None:
    await _r().set(f"polski:catchup:{user_id}:{today}", "1", ex=_NUDGE_TTL)


async def _claim(key: str) -> bool:
    """Атомарно «займає» разову подію (exam-lifecycle) — True, якщо ще не було."""
    return bool(await _r().set(key, "1", nx=True, ex=_EXAM_TTL))


async def _exam_lifecycle(bot: Bot, today: date) -> None:
    """Раз на добу: напередодні іспиту — поради, у день — powodzenia, після — «як пройшло?»."""
    for uid in await state.all_user_ids():
        if uid == settings.admin_id or not await access.is_allowed(uid, settings.admin_id):
            continue
        inf = await access.info(uid)
        if inf.role == "teacher" or not (inf.confirmed and inf.exam_date):
            continue
        d = exam_dates.days_left(inf.exam_date, today)
        if d is None:
            continue
        try:
            if d == 1 and await _claim(f"exl:before:{uid}:{inf.exam_date}"):
                await bot.send_message(
                    uid,
                    "📅 <b>Завтра твій іспит B1!</b> Поради: сьогодні відпочинь і виспись, "
                    "звечора склади документи (паспорт), приходь на місце завчасно. "
                    "Ти готувався — вір у себе! 🍀",
                )
            elif d == 0 and await _claim(f"exl:day:{uid}:{inf.exam_date}"):
                await bot.send_message(uid, "🍀 <b>Powodzenia na egzaminie!</b> Ти впораєшся 💪")
            elif d < 0 and inf.exam_result == "":
                await access.set_exam_result(uid, "pending")  # питаємо один раз
                await bot.send_message(
                    uid, "📅 Твій іспит уже позаду. <b>Як пройшло?</b>", reply_markup=exam_result_kb()
                )
        except Exception:  # noqa: BLE001
            logger.exception("exam lifecycle failed uid=%s", uid)


async def _assignment_reminders(bot: Bot, today: date) -> None:
    """Раз на добу: нагадати учням про завдання з дедлайном завтра/сьогодні (лише невиконані)."""
    phases = {
        (today + timedelta(days=1)).isoformat(): ("завтра", "⏰ <b>Завтра дедлайн</b> завдання"),
        today.isoformat(): ("today", "⏰ <b>Сьогодні останній день</b> для завдання"),
    }
    for iso, (tag, head) in phases.items():
        for a in await assignments.due_on(iso):
            for uid in await assignments.pending_students(a):
                if not await _claim(f"asgn:rem:{a['id']}:{uid}:{tag}"):
                    continue
                try:
                    await bot.send_message(
                        uid,
                        f"{head}:\n<b>{html.escape(a['title'])}</b>\n\n"
                        "Відкрий меню «📝 Завдання», щоб позначити виконаним.",
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("assignment reminder failed uid=%s aid=%s", uid, a["id"])


def _expiry_phase(until: str, today: date) -> int | None:
    """Фаза попередження про кінець доступу: 3 (за 3 дні) · 0 (останній день) · None.
    Чиста функція (тестується)."""
    if not until:
        return None
    try:
        left = (date.fromisoformat(until) - today).days
    except ValueError:
        return None
    return left if left in (3, 0) else None


def _expiry_text(phase: int, until: str, paid: bool) -> str:
    """Текст попередження: trial vs підписка (paid). Тексти апрувнуто користувачем."""
    what = "підписка закінчується" if paid else "безкоштовний період закінчується"
    try:
        until_h = exam_dates.label(until)
    except ValueError:
        until_h = until
    if phase == 3:
        return (
            f"⏳ Нагадування: {what} <b>через 3 дні</b> (до {until_h}). Твій прогрес "
            "збережеться, але тренажери закриються. Щоб продовжити без пауз — 💎 підписка "
            f"{settings.sub_stars}⭐/{settings.sub_days} дн (без автосписань)."
        )
    what_last = "підписки" if paid else "безкоштовного доступу"
    return (
        f"⏳ Сьогодні <b>останній день</b> {what_last}. Завтра вправи закриються "
        "(весь прогрес збережеться)."
    )


async def _expiry_reminders(bot: Bot, today: date) -> None:
    """Раз на добу: попередити за 3 дні та в останній день доступу (trial чи підписка).
    Дедуп через _claim (переживає рестарт); викладачів не чіпаємо (доступ безкоштовний)."""
    from app.services import billing

    for uid in await state.all_user_ids():
        if uid == settings.admin_id:
            continue
        inf = await access.info(uid)
        if inf.role != "student" or inf.status != "approved" or not inf.until:
            continue
        phase = _expiry_phase(inf.until, today)
        if phase is None or not await _claim(f"expwarn:{uid}:{inf.until}:{phase}"):
            continue
        try:
            paid = await billing.has_payments(uid)
            await bot.send_message(
                uid, _expiry_text(phase, inf.until, paid), reply_markup=extend_request_kb()
            )
        except Exception:  # noqa: BLE001
            logger.exception("expiry reminder failed uid=%s", uid)


_WINBACK_DAYS = (3, 14)  # через скільки днів після завершення доступу слати win-back


def _winback_text(inf, today: date) -> str:  # noqa: ANN001
    d = exam_dates.days_left(inf.exam_date, today) if inf.confirmed and inf.exam_date else None
    tail = f" До іспиту B1 ще <b>{d} днів</b> — усе ще можна встигнути." if d is not None and d >= 0 else ""
    return (
        f"👋 <b>Скучили за тобою!</b> Твій прогрес у боті збережено.{tail}\n\n"
        f"Продовжимо підготовку? Повний доступ до всіх 5 модулів — від <b>{settings.sub_stars}⭐</b>."
    )


async def _winback(bot: Bot, today: date) -> None:
    """Win-back згаслим учням (через 3 і 14 днів після завершення доступу, раз на етап)."""
    for uid in await state.all_user_ids():
        if uid == settings.admin_id:
            continue
        inf = await access.info(uid)
        if inf.role != "student" or inf.status != "approved" or not inf.until:
            continue
        try:
            days_since = (today - date.fromisoformat(inf.until)).days
        except ValueError:
            continue
        # за різницею дат (не точною рівністю) — пропуск доби бота не губить когорту.
        # Перебираємо етапи ЗА ЗРОСТАННЯМ, шлемо перший ще не «зайнятий» (_claim) —
        # так обидва дотики (3 і 14 днів) спрацюють по черзі, без дублю в один прохід.
        for d in sorted(_WINBACK_DAYS):
            if days_since >= d and await _claim(f"winback:{uid}:{d}"):
                try:
                    await bot.send_message(
                        uid, _winback_text(inf, today), reply_markup=extend_request_kb()
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("winback failed uid=%s", uid)
                break


async def _daily_digest(bot: Bot, today: date) -> None:
    """Раз на добу: звести ключові метрики → alerts-канал (адмін, НЕ користувачі)."""
    if not await _claim(f"digest:{today.isoformat()}"):  # дедуп на добу (переживає рестарт)
        return
    try:
        from app.services import admin_stats, aicost, alerts, resets, support

        ov = await admin_stats.overview()
        text = admin_stats.render_digest(
            ov, await aicost.spent_today_usd(), await support.count_open(), len(await resets.pending())
        )
        await alerts.send(text, fallback_bot=bot)
    except Exception:  # noqa: BLE001
        logger.exception("daily digest failed")


async def _seconds_until_next_hour() -> float:
    now = clock.now_local()
    target = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return (target - now).total_seconds()


async def _personal_nudge(user_id: int) -> str:
    """Персональне нагадування: фокус на найслабший модуль + днів до іспиту."""
    st = await state.load(user_id)
    weakest = MODULE_LABELS[st.weakest_module()]
    inf = await access.info(user_id)
    tail = ""
    if inf.confirmed and inf.exam_date:
        try:
            days = max(0, (date.fromisoformat(inf.exam_date) - clock.today_local()).days)
            tail = f" До іспиту <b>{days}</b> днів."
        except ValueError:
            tail = ""
    froze = await goals.maybe_freeze(user_id)  # врятувати серію за вчора, якщо є заморозка
    g = await goals.status(user_id)
    goal_line = f"🎯 Ціль дня: <b>{g['goal']}</b> хв"
    if g["streak"]:
        goal_line += f" · 🔥 <b>{g['streak']}</b> дн поспіль — не гасимо серію!"
    freeze_line = "🧊 <i>Пропущений день врятовано заморозкою — серія жива!</i>\n" if froze else ""
    # делікатно: 1 рядок про доспілі дієслова (SRS) — лише якщо учень УЖЕ тренував їх
    verbs_line = ""
    try:
        from app.services import verbs as verbs_srs

        f_due, r_due = await verbs_srs.due_counts(user_id)
        if f_due + r_due:
            verbs_line = f"🔀 Дієслова на повторення: <b>{f_due + r_due}</b> (/czasowniki)\n"
    except Exception:  # noqa: BLE001 — нудж важливіший за додатковий рядок
        logger.debug("verbs due line failed", exc_info=True)
    return (
        f"🌅 <b>Dzień dobry!</b> Час для польської.{tail}\n"
        f"{freeze_line}{goal_line}\n"
        f"{verbs_line}"
        f"Сьогодні варто підтягнути: <b>{weakest}</b>.\n"
        "Тисни <b>⚡ Навчатись зараз</b> — сам підберу найкорисніше 👇"
    )


async def _nudge_due(bot: Bot, hour: int, today: str) -> int:
    """Нагадати всім, у кого персональна година = поточній (раз на добу, дедуп у Redis)."""
    sent = 0
    for uid in await state.all_user_ids():
        if uid <= 0:
            continue  # реальний Telegram user id завжди додатний; ≤0 = синтетичний (canary) — не шлемо
        if not await access.is_allowed(uid, settings.admin_id):
            continue  # не турбуємо не-схвалених
        st = await state.load(uid)
        if st.role == "teacher":
            continue  # викладач не готується до власного іспиту — особистий нудж не шлемо
        if st.lesson_hour != hour or await _already_nudged(uid, today):
            continue
        try:
            await bot.send_message(uid, await _personal_nudge(uid), reply_markup=coach_kb())
            await _mark_nudged(uid, today)
            sent += 1
        except Exception:
            logger.exception("nudge failed uid=%s", uid)
    return sent


async def _catchup_text(user_id: int) -> str:
    """Текст вечірнього catch-up. '' якщо ціль вже закрита АБО учень сьогодні не залучений
    (streak=0 і нічого не робив — ранковий нудж уже був, не нагадуємо вдруге)."""
    from app.services import goals

    goal = await goals.get_goal(user_id)
    done = await goals.today_minutes(user_id)
    if done >= goal:  # денну ціль закрито — не турбуємо
        return ""
    left = max(1, goal - done)
    streak = await goals.current_streak(user_id)
    if streak >= 1:  # головний важіль — страх втратити серію
        return (
            f"🔥 <b>Твоя серія — {streak} дн.</b> Шкода перервати!\n"
            f"Ще ~{left} хв сьогодні — і день зараховано. Тисни <b>⚡ Навчатись зараз</b> 👇"
        )
    if done > 0:  # почав, але не добив — заклик фінішувати
        return (
            f"Ти вже почав сьогодні 💪 Лишилось ~{left} хв до денної цілі.\n"
            f"Фінішуймо? Тисни <b>⚡ Навчатись зараз</b> 👇"
        )
    return ""


async def _catchup_due(bot: Bot, hour: int, today: str) -> int:
    """Вечірній catch-up о _CATCHUP_HOUR: делікатне «ще трохи», лише кому ціль не закрита."""
    if hour != _CATCHUP_HOUR:
        return 0
    sent = 0
    for uid in await state.all_user_ids():
        if uid <= 0:  # синтетичні (canary)
            continue
        if not await access.is_allowed(uid, settings.admin_id):
            continue
        st = await state.load(uid)
        if st.role == "teacher":
            continue
        if st.lesson_hour >= _CATCHUP_HOUR:  # їхнє основне нагадування вже вечірнє — не дублюємо
            continue
        if await _already_catchup(uid, today):
            continue
        text = await _catchup_text(uid)
        if not text:  # ціль закрита / не залучений сьогодні — мовчимо
            continue
        try:
            await bot.send_message(uid, text, reply_markup=coach_kb())
            await _mark_catchup(uid, today)
            sent += 1
        except Exception:
            logger.exception("catchup failed uid=%s", uid)
    return sent


async def _run_hour(bot: Bot, purged_on: str | None) -> str | None:
    """Робота однієї години: персональні нудж(і) + (раз/добу) ретеншн і exam/завдання.

    🔕 Усі розсилки — лише при NOTIFICATIONS_ENABLED=true; ретеншн-очищення (GDPR) працює
    завжди, бо це прибирання даних, а не сповіщення."""
    now = clock.now_local()
    today = clock.today_local().isoformat()
    if settings.notifications_enabled:
        await _push_hour(bot, now.hour, today)
    if now.hour == _PURGE_HOUR and purged_on != today:  # ретеншн — раз на добу
        purged_on = today
        try:
            purged = await gdpr.purge_stale(clock.today_local())
            if purged:
                logger.info("Retention: видалено %d denied-користувачів", purged)
        except Exception:
            logger.exception("retention purge failed")
    return purged_on


async def _push_hour(bot: Bot, hour: int, today: str) -> None:
    """Усі проактивні повідомлення години (користувачам і в alerts-канал)."""
    sent = await _nudge_due(bot, hour, today)
    if sent:
        logger.info("Nudge о %02d:00 → %d users", hour, sent)
    caught = await _catchup_due(bot, hour, today)
    if caught:
        logger.info("Catch-up о %02d:00 → %d users", hour, caught)
    try:  # бюджет-алерт AI — щогодини, спрацьовує раз/добу при перетині порогу
        from app.services import aicost, alerts

        usd = await aicost.budget_alert_due()
        if usd is not None:
            await alerts.send(
                f"💸 <b>AI-витрати за сьогодні: ${usd:.2f}</b> перетнули поріг "
                f"${settings.ai_daily_budget_usd:.0f}. Деталі: /admin → 💰 AI-витрати.",
                fallback_bot=bot,
            )
    except Exception:  # noqa: BLE001
        logger.exception("budget alert failed")
    if hour == _DIGEST_HOUR:  # метрик-дайджест в alerts-канал — раз на добу
        await _daily_digest(bot, clock.today_local())
    if hour == _EXAM_HOUR:  # exam-lifecycle + завдання + кінець доступу + win-back — раз/добу
        await _exam_lifecycle(bot, clock.today_local())
        await _assignment_reminders(bot, clock.today_local())
        await _expiry_reminders(bot, clock.today_local())
        await _winback(bot, clock.today_local())


async def daily_nudge_loop(bot: Bot) -> None:
    purged_on: str | None = None
    try:  # катч-ап поточної години при старті: рестарт у межах години не «з'їдає» роботу
        purged_on = await _run_hour(bot, purged_on)
    except Exception:
        logger.exception("initial hour run failed")
    while True:
        try:
            await asyncio.sleep(await _seconds_until_next_hour())
            purged_on = await _run_hour(bot, purged_on)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("nudge loop error; retry in 60s")
            await asyncio.sleep(60)
