"""GDPR: експорт і видалення персональних даних користувача.

Дані користувача: рядок users + історія sessions (Postgres) + словник/лічильники
та FSM-стан (Redis). Право на доступ і видалення — обов'язкове для EU-сервісу.
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import delete, select, update

from app.config import settings
from app.db.base import session_factory
from app.db.models import Assignment, AssignmentDone, Group, Session, User
from app.services import access

# Що лишається навіть після /zapomnij (див. access.TRIAL_USED_KEY) — одне джерело тексту
_MARKER_LINE = (
    "• Псевдонімізований відбиток ID (HMAC): позначка «безкоштовний період уже використано» — "
    "без імені й прогресу; законний інтерес — запобігання зловживанням"
)


async def export_data(user_id: int) -> str:
    """Читабельний дамп усіх даних користувача (право на доступ, ст. 15)."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        rows = (
            await s.execute(
                select(Session.module, Session.score, Session.created_at)
                .where(Session.user_id == user_id)
                .order_by(Session.created_at.desc())
                .limit(50)
            )
        ).all()
    marker = await access.trial_used(user_id)
    if u is None:
        if marker:  # після /zapomnij лишається лише відбиток — чесно кажемо про нього (ст. 15)
            return f"🗂 <b>Твої дані</b>\n{_MARKER_LINE}\n\nБільше жодних даних про тебе немає."
        return "У нас немає збережених даних про тебе."

    from app.services import vocab

    words = await vocab.count(user_id)
    lines = [
        "🗂 <b>Твої дані</b>",
        f"• ID: <code>{u.id}</code>" + (f" · @{u.username}" if u.username else ""),
        f"• Рівень: {u.level} · стрік: {u.streak}",
        f"• Готовність: {u.readiness or {}}",
        f"• Дата іспиту: {u.exam_date or '—'} (підтв.: {'так' if u.exam_date_confirmed else 'ні'})",
        f"• Доступ: {u.access_status}" + (f" до {u.access_until}" if u.access_until else ""),
        f"• Слів у повтореннях (SRS): {words}",
        f"• Створено: {u.created_at}",
    ]
    if marker:
        lines.append(_MARKER_LINE)
    if rows:
        lines.append(f"\n<b>Останні вправи ({len(rows)}):</b>")
        lines += [f"• {m} — {sc}% ({ts})" for m, sc, ts in rows]
    lines.append("\nВидалити всі дані: /zapomnij")
    return "\n".join(lines)


async def _delete_redis(user_id: int) -> None:
    """Прибрати ВСІ Redis-сліди користувача (ст.17): словник/AI/нудж/FSM + гейміфікація +
    тікети + реферали + churn + A/B-членство + запит на reset."""
    from app.services import experiments, goals, league, support

    await goals.reset(user_id)  # polski:min/act/goalmet/celeb/xp/goal/freeze/streak
    await league.forget(user_id)  # прибрати з sorted-set тижневої ліги (uid=member, не ключ)
    await support.delete_user_tickets(user_id)

    from redis.asyncio import Redis

    uid = str(user_id)
    r = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        # реферали: спершу зняти себе з множин запрошувача, тоді власні ключі
        referrer = str(await r.get(f"ref:by:{user_id}") or "")
        if referrer:
            await r.srem(f"ref:inv:{referrer}", uid)
            await r.srem(f"ref:rewok:{referrer}", uid)
        await r.delete(
            f"polski:vocab:{user_id}",
            f"ref:by:{user_id}",
            f"ref:inv:{user_id}",
            f"ref:rewok:{user_id}",
            f"polski:churn:reoffered:{user_id}",
            # тренажер дієслів (SRS-стан + легасі-лічильники) — БЕЗ TTL, тож інакше
            # осиротіли б назавжди після ст.17-видалення (аудит canary 2026-08)
            f"verbs:srs:forms:{user_id}",
            f"verbs:srs:rekcja:{user_id}",
            f"verbs:wrong:forms:{user_id}",
            f"verbs:wrong:rekcja:{user_id}",
            f"polski:mist:{user_id}",  # колода помилок — теж БЕЗ TTL, персональні дані (ст.17)
            f"trial:anchored:{user_id}",  # прапорець «trial-відлік прив'язано до 1-ї вправи»
        )
        await r.srem("polski:users", user_id)
        await r.hdel("reset:reqs", uid)
        for test_key in experiments.TESTS:  # членство у A/B-множинах (версіоновані ключі)
            pref = experiments.key_prefix(test_key)
            for i in range(len(experiments.TESTS[test_key]["variants"])):
                await r.srem(f"{pref}:exp:{i}", uid)
                await r.srem(f"{pref}:conv:{i}", uid)
        for pattern in (
            f"polski:ai:{user_id}:*", f"polski:nudge:{user_id}:*",
            f"polski:catchup:{user_id}:*", f"fsm:*:{user_id}:*",
        ):
            async for key in r.scan_iter(pattern):
                await r.delete(key)
    finally:
        await r.aclose()


async def _delete_pg(s, user_id: int) -> None:
    """Повне PG-видалення сутностей користувача. Якщо це викладач — прибрати його
    групи/завдання й від'єднати його учнів (осиротіння зв'язків неприпустиме)."""
    u = await s.get(User, user_id)
    if u is not None and u.role == "teacher":
        gids = (
            await s.execute(select(Group.id).where(Group.teacher_id == user_id))
        ).scalars().all()
        aids = (
            await s.execute(select(Assignment.id).where(Assignment.teacher_id == user_id))
        ).scalars().all()
        if aids:
            await s.execute(delete(AssignmentDone).where(AssignmentDone.assignment_id.in_(aids)))
        await s.execute(delete(Assignment).where(Assignment.teacher_id == user_id))
        if gids:
            await s.execute(delete(Group).where(Group.id.in_(gids)))
        # від'єднати учнів цього викладача (щоб не лишалися биті referred_by/group_id)
        await s.execute(
            update(User).where(User.referred_by == user_id).values(referred_by=0, group_id=0)
        )
    # власні виконання завдань учня (нема FK на users → чистимо явно)
    await s.execute(delete(AssignmentDone).where(AssignmentDone.user_id == user_id))
    await s.execute(delete(Session).where(Session.user_id == user_id))
    if u is not None:
        await s.delete(u)  # payments підуть каскадом (FK ondelete=CASCADE)


async def delete_data(user_id: int) -> bool:
    """Повне видалення даних користувача (право на забуття, ст. 17).

    Лишається ЛИШЕ HMAC-відбиток id у `trial:used` (якщо доступ уже видавався чи адмін
    відмовив) — законний інтерес: щоб /zapomnij не відкривав новий trial. Ставимо ДО
    видалення: якщо Redis недоступний — краще не видалити (повтор), ніж видалити без маркера.
    Повертає True, якщо відбиток лишився (для чесного тексту користувачу)."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is not None and access.had_access_decision(
            u.access_status, u.access_until or "", u.decided_at or ""
        ):
            await access.mark_trial_used(user_id)  # trial, виданий ДО цього маркера (легасі)
        await _delete_pg(s, user_id)
        await s.commit()
    await _delete_redis(user_id)
    return await access.trial_used(user_id)


async def purge_stale(today: date, denied_days: int = 30) -> int:
    """Storage limitation (ст. 5 GDPR): видаляє denied-користувачів, рішення по яких
    старше denied_days. Повертає к-сть видалених. Викликається щодня зі scheduler.

    PG-видалення — ОДНИМ bulk-запитом (не N раундтрипів → не блокує цикл надовго),
    Redis-прибирання — по кожному (denied-юзери майже не мають Redis-слідів).

    Чиста відмова (доступу ніколи не було) після чистки «згасає», як і задумано. Хто ж
    уже мав доступ (trial/оплату) і потім отримав відмову — лишає відбиток `trial:used`,
    щоб чистка не стала шляхом до нового trial (ставимо ДО видалення)."""
    cutoff = (today - timedelta(days=denied_days)).isoformat()
    async with session_factory()() as s:
        rows = (
            await s.execute(
                select(User.id, User.access_until).where(
                    User.access_status == "denied",
                    User.decided_at != "",
                    User.decided_at < cutoff,
                )
            )
        ).all()
        ids = [uid for uid, _ in rows]
        if ids:
            await access.mark_trials_used([uid for uid, until in rows if until])
            await s.execute(delete(AssignmentDone).where(AssignmentDone.user_id.in_(ids)))
            await s.execute(delete(Session).where(Session.user_id.in_(ids)))
            await s.execute(delete(User).where(User.id.in_(ids)))
            await s.commit()
    for uid in ids:
        await _delete_redis(uid)
    return len(ids)
