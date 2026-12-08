"""Контроль доступу: запити, схвалення адміном, терміни, перевірка дозволу.

Правила терміну (за специфікацією користувача):
- дата не підтверджена  → доступ +6 місяців;
- дата < 6 місяців       → +6 місяців (мінімум);
- дата ≥ 6 місяців       → до дати іспиту.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from datetime import date, timedelta

from redis.asyncio import Redis
from sqlalchemy import select

from app.config import settings
from app.db.base import session_factory
from app.db.models import User
from app.services import clock

logger = logging.getLogger(__name__)

SIX_MONTHS_DAYS = 182

_anchor_redis: Redis | None = None


def _anchor_r() -> Redis:
    global _anchor_redis
    if _anchor_redis is None:
        _anchor_redis = Redis.from_url(settings.redis_url, decode_responses=True)
    return _anchor_redis


async def anchor_trial(user_id: int) -> bool:
    """Переставити trial-відлік на день ПЕРШОЇ справжньої вправи (одноразово, чесніше).

    Тільки для trial-юзерів (approved, скінченний access_until, без оплат): referred_by=0 →
    organic_trial_days (14), від викладача → trial_days (30). НЕ вкорочує наявне вікно.
    Прапорець `trial:anchored:{uid}` у Redis → спрацьовує РАЗ. True — якщо дату переставлено."""
    r = _anchor_r()
    flag = f"trial:anchored:{user_id}"
    if await r.get(flag):
        return False
    from app.services import billing

    if await billing.has_payments(user_id):  # платник — фіксований період, не чіпаємо
        await r.set(flag, "1")
        return False
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None or u.access_status != "approved" or not u.access_until:
            return False  # немає рядка / не approved / безстроковий (unlimited) → не наш кейс
        days = settings.trial_days if u.referred_by else settings.organic_trial_days
        new_until = (clock.today_local() + timedelta(days=days)).isoformat()
        anchored = new_until > u.access_until  # тільки продовжуємо
        if anchored:
            u.access_until = new_until
            await s.commit()
    await r.set(flag, "1")
    return anchored


# --- Trial — РАЗ на людину (анти-абʼюз) ---
# Redis SET HMAC-відбитків id тих, хто вже мав trial (або кому адмін відмовив). Сирий
# Telegram id НЕ зберігаємо. Свідомо ПЕРЕЖИВАЄ /zapomnij (gdpr._delete_redis її не чистить):
# законний інтерес — запобігання зловживанням (інакше «видалив дані → новий trial»).
TRIAL_USED_KEY = "trial:used"


def trial_fingerprint(user_id: int) -> str:
    """HMAC-SHA256(id) на секреті: TRIAL_MARKER_SECRET, інакше BOT_TOKEN.
    Зміна секрету (або ротація токена без окремого секрету) «забуває» всі маркери."""
    secret = (settings.trial_marker_secret or settings.bot_token).encode()
    return hmac.new(secret, str(user_id).encode(), hashlib.sha256).hexdigest()


async def trial_used(user_id: int) -> bool:
    return bool(await _anchor_r().sismember(TRIAL_USED_KEY, trial_fingerprint(user_id)))


async def mark_trial_used(user_id: int) -> bool:
    """Позначити trial використаним (ідемпотентно). True — якщо позначено ВПЕРШЕ:
    SADD атомарний, тож це й claim проти подвійного тапу/гонки."""
    return bool(await _anchor_r().sadd(TRIAL_USED_KEY, trial_fingerprint(user_id)))


async def mark_trials_used(user_ids: list[int]) -> None:
    """Пакетно позначити (один SADD) — для фонової чистки (gdpr.purge_stale)."""
    if user_ids:
        await _anchor_r().sadd(TRIAL_USED_KEY, *(trial_fingerprint(u) for u in user_ids))


def had_access_decision(status: str, until: str, decided_at: str) -> bool:
    """Доступ уже видавався (trial/оплата/викладач) або адмін уже вирішував (denied).
    Такій людині self-serve trial більше не належить — навіть після /zapomnij."""
    return status in ("approved", "denied") or bool(until) or bool(decided_at)


TEACHER_ACCESS_DAYS = 365  # викладачу — довгий доступ (поновлюваний; MVP — рік)


def compute_access_until(exam_date: str, confirmed: bool, today: date) -> date:
    """Кінцева дата доступу за правилами."""
    six = today + timedelta(days=SIX_MONTHS_DAYS)
    if not confirmed or not exam_date:
        return six
    try:
        exam = date.fromisoformat(exam_date)
    except ValueError:
        return six
    return exam if exam > six else six


def extend_until(current_until: str, exam_date: str) -> str:
    """Подовжити доступ до дати іспиту, якщо вона ПІЗНІШЕ за поточний кінець.

    Сценарій: доступ дали на 6 міс (дата не підтв.); користувач зареєструвався й
    дав реальну дату — якщо вона за межами поточного вікна, продовжуємо до неї.
    """
    if not exam_date:
        return current_until
    if not current_until:
        return exam_date
    return max(current_until, exam_date)


@dataclass
class AccessInfo:
    status: str  # new / pending / approved / denied
    until: str
    exam_date: str
    confirmed: bool
    username: str
    role: str = "student"  # student / teacher / admin
    referred_by: int = 0
    exam_result: str = ""  # '' / pending / passed / failed


async def info(user_id: int) -> AccessInfo:
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            return AccessInfo("new", "", "", False, "")
        status = u.access_status
        # «привид»: рядок створено побічно (state.save/goals/година нагадувань) з дефолтним
        # pending, але доступу ніхто не просив і не вирішував → для доступу це досі «new»
        if status == "pending" and not u.requested_at and not had_access_decision(
            status, u.access_until or "", u.decided_at or ""
        ):
            status = "new"
        return AccessInfo(
            status, u.access_until, u.exam_date, u.exam_date_confirmed,
            u.username, u.role, u.referred_by, u.exam_result,
        )


def is_expired(inf: AccessInfo, today: date) -> bool:
    """Доступ був схвалений, але термін (trial/вікно) уже минув."""
    return inf.status == "approved" and bool(inf.until) and inf.until < today.isoformat()


def parse_referral(payload: str) -> int | None:
    """Розібрати deep-link payload 't<teacher_id>' → id викладача (або None)."""
    p = (payload or "").strip()
    if p.startswith("t") and p[1:].isdigit():
        return int(p[1:])
    return None


def parse_group(payload: str) -> int | None:
    """Розібрати deep-link payload 'g<group_id>' → id групи (або None)."""
    p = (payload or "").strip()
    if p.startswith("g") and p[1:].isdigit():
        return int(p[1:])
    return None


async def ensure_admin(admin_id: int) -> None:
    """Нормалізувати рядок адміна: role=admin + approved (щоб не показувавсь як
    pending-учень і не потрапляв у статистику учнів). Викликається на старті."""
    if not admin_id:
        return
    async with session_factory()() as s:
        u = await s.get(User, admin_id)
        if u is None:
            u = User(id=admin_id)
            s.add(u)
        u.role = "admin"
        u.access_status = "approved"
        await s.commit()


async def is_teacher(user_id: int) -> bool:
    """Чи це схвалений викладач (для валідації реферального посилання)."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        return bool(u and u.role == "teacher" and u.access_status == "approved")


async def is_allowed(user_id: int, admin_id: int) -> bool:
    """Чи має користувач активний доступ (адмін — завжди)."""
    if admin_id and user_id == admin_id:
        return True
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None or u.access_status != "approved":
            return False
        if not u.access_until:
            return True
        return u.access_until >= clock.today_local().isoformat()


async def request_access(user_id: int, username: str, exam_date: str, confirmed: bool) -> None:
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            u = User(id=user_id)
            s.add(u)
        u.username = username or ""
        u.exam_date = exam_date or ""
        u.exam_date_confirmed = confirmed
        u.access_status = "pending"
        u.requested_at = clock.now_local().isoformat(timespec="minutes")
        await s.commit()


async def request_teacher(user_id: int, username: str) -> None:
    """Заявка на роль викладача — у чергу до адміна (role лишається student до схвалення)."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            u = User(id=user_id)
            s.add(u)
        u.username = username or ""
        u.access_status = "pending"
        u.requested_at = clock.now_local().isoformat(timespec="minutes")
        await s.commit()


async def approve_teacher(user_id: int) -> str:
    """Схвалити як ВИКЛАДАЧА: role=teacher + довгий доступ. Повертає until (ISO)."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            return ""
        until = (clock.today_local() + timedelta(days=TEACHER_ACCESS_DAYS)).isoformat()
        u.role = "teacher"
        u.access_status = "approved"
        u.access_until = until
        u.decided_at = clock.now_local().isoformat(timespec="minutes")
        await s.commit()
        return until


async def grant_trial(
    user_id: int,
    username: str,
    referred_by: int,
    days: int,
    exam_date: str = "",
    confirmed: bool = False,
    group_id: int = 0,
) -> str:
    """Авто-доступ учню на `days` днів БЕЗ черги до адміна (self-serve / реферал).

    referred_by = id викладача (0 — органічний); group_id — клас (0 — без групи).
    Повертає until (ISO)."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            u = User(id=user_id)
            s.add(u)
        trial_until = (clock.today_local() + timedelta(days=days)).isoformat()
        u.username = username or ""
        if u.role != "teacher":  # не перетворюємо викладача назад на учня
            u.role = "student"
        if referred_by and not u.referred_by:  # не перезатираємо наявну атрибуцію
            u.referred_by = referred_by
        if group_id:
            u.group_id = group_id
        if exam_date:
            u.exam_date = exam_date
            u.exam_date_confirmed = confirmed
        # безстроковий доступ (approved + '') НЕ демоутимо до trial-вікна: '' семантично =
        # «нескінченно», але в max('', дата) '' — найменше, тож без цього гейту вкоротився б
        was_unlimited = u.access_status == "approved" and not (u.access_until or "")
        u.access_status = "approved"
        # НЕ вкорочуємо наявний доступ; `or ""` — у старих рядках БД буває NULL (TypeError у max)
        if not was_unlimited:
            u.access_until = max(u.access_until or "", trial_until)
        u.requested_at = clock.now_local().isoformat(timespec="minutes")
        u.decided_at = clock.now_local().isoformat(timespec="minutes")
        await s.commit()
        return u.access_until


async def start_trial(
    user_id: int,
    username: str,
    referred_by: int,
    days: int,
    exam_date: str = "",
    confirmed: bool = False,
    group_id: int = 0,
) -> str | None:
    """Self-serve / реферальний trial — РАЗ на людину. Єдиний вхід для хендлерів
    (онбординг поза AccessMiddleware, тож перевірка має бути ТУТ).

    Видає лише статусу «new» (рядка немає / «привид») і якщо маркер `trial:used` ще не стоїть.
    None — trial НЕ видано (уже мав доступ, pending/denied, використав до /zapomnij або гонка);
    інакше until (ISO). `grant_trial` лишається сирим примітивом (тести/canary)."""
    if (await info(user_id)).status != "new":
        return None
    if not await mark_trial_used(user_id):  # атомарний claim: повтор після /zapomnij, подвійний тап
        return None
    try:
        return await grant_trial(
            user_id, username, referred_by, days, exam_date, confirmed, group_id
        )
    except BaseException:
        # збій БД — не «спалюємо» trial: знімаємо маркер, щоб людина могла спробувати ще раз.
        # Відкат best-effort: його власна помилка НЕ має підмінити первинну (її й піднімаємо)
        try:
            await _anchor_r().srem(TRIAL_USED_KEY, trial_fingerprint(user_id))
        except Exception:
            logger.exception("trial:used — не вдалось зняти маркер після збою grant_trial")
        raise


async def extend_days(user_id: int, days: int) -> str:
    """Разове реактиваційне продовження доступу на `days` від сьогодні (churn save-offer).
    Не чіпає роль/реферала/дату іспиту. Повертає новий until (ISO) або '' якщо юзера немає."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            return ""
        until = (clock.today_local() + timedelta(days=days)).isoformat()
        was_unlimited = u.access_status == "approved" and not (u.access_until or "")
        u.access_status = "approved"
        if not was_unlimited:  # безстроковий доступ не вкорочуємо (див. grant_trial)
            u.access_until = max(u.access_until or "", until)  # НЕ вкорочуємо; NULL-safe
        u.decided_at = clock.now_local().isoformat(timespec="minutes")
        await s.commit()
        return u.access_until


async def students_of(teacher_id: int) -> list[int]:
    """Id учнів, приведених цим викладачем (для майбутнього дашборду)."""
    async with session_factory()() as s:
        rows = await s.execute(select(User.id).where(User.referred_by == teacher_id))
        return [r[0] for r in rows.all()]


async def approve(user_id: int) -> str:
    """Схвалити; повертає дату кінця доступу (ISO) або '' якщо користувача немає."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            return ""
        until = compute_access_until(u.exam_date, u.exam_date_confirmed, clock.today_local())
        u.access_status = "approved"
        u.access_until = until.isoformat()
        u.decided_at = clock.now_local().isoformat(timespec="minutes")
        await s.commit()
        return until.isoformat()


async def set_exam_date(user_id: int, exam_date: str) -> str:
    """Підтвердити дату іспиту; подовжити доступ до неї, якщо треба. Повертає новий until."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            return ""
        u.exam_date = exam_date
        u.exam_date_confirmed = True
        u.exam_result = ""  # нова ціль → результат старого іспиту скидаємо (перецілення)
        if u.access_status == "approved":
            u.access_until = extend_until(u.access_until, exam_date)
        await s.commit()
        return u.access_until


async def set_exam_result(user_id: int, result: str) -> None:
    """Зафіксувати результат іспиту: pending / passed / failed."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is not None:
            u.exam_result = result
            await s.commit()


async def deny(user_id: int) -> None:
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            u = User(id=user_id)
            s.add(u)
        u.access_status = "denied"
        u.decided_at = clock.now_local().isoformat(timespec="minutes")
        await s.commit()
