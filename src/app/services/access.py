"""Контроль доступу: запити, схвалення адміном, терміни, перевірка дозволу.

Правила терміну admin-схвалення `approve()` (за специфікацією користувача):
- дата не підтверджена  → доступ +6 місяців;
- дата < 6 місяців       → +6 місяців (мінімум);
- дата ≥ 6 місяців       → до дати іспиту.
Self-serve trial, Stars-підписка, winback і викладачі мають ФІКСОВАНІ терміни: вибір дати
іспиту (`set_exam_date`) їх НЕ продовжує — інакше це був би безкоштовний доступ до найдальшої сесії.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from redis.asyncio import Redis
from sqlalchemy import select

from app.config import settings
from app.db.base import session_factory
from app.db.models import User
from app.services import clock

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

    Сценарій (ЛИШЕ admin-вікно, див. `set_exam_date`): адмін дав 6 міс (дата не підтв.);
    користувач зареєструвався й дав реальну дату — якщо вона за межами вікна, продовжуємо до неї.
    Чиста функція без перевірок права — НЕ викликай її для trial/підписки/протермінованих.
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
        return AccessInfo(
            u.access_status, u.access_until, u.exam_date, u.exam_date_confirmed,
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


def admin_window_key(user_id: int) -> str:
    """Маркер «чинне admin-вікно»: значення = until, який видав `approve()`.

    Лише таке вікно має право (за специфікацією) дотягнутись до дати іспиту. Маркер
    самоанулюється: щойно until змінить будь-хто інший (оплата, winback, викладач,
    саме продовження) — значення вже не збігається і права немає."""
    return f"access:admin_window:{user_id}"


async def _remember_admin_window(user_id: int, until: date) -> None:
    """Позначити вікно, щойно видане адміном. TTL — до кінця вікна (+1 день запасу)."""
    ttl_days = max(1, (until - clock.today_local()).days + 1)
    try:
        await _anchor_r().set(admin_window_key(user_id), until.isoformat(), ex=ttl_days * 86400)
    except Exception:
        pass  # fail-closed: без маркера лише не буде авто-продовження до іспиту; схвалення діє


async def _is_admin_window(u: User) -> bool:
    """Чи поточний until — досі те саме, ще не протерміноване admin-вікно."""
    until = u.access_until or ""
    if not until or until < clock.today_local().isoformat():
        return False  # '' — безстроково (не вкорочуємо); минуле вікно — не воскрешаємо
    try:
        marker = await _anchor_r().get(admin_window_key(u.id))
    except Exception:
        return False  # Redis недоступний → не продовжуємо (fail-closed)
    if marker is not None:
        return bool(marker == until)
    return await _is_legacy_admin_window(u, until)


async def _is_legacy_admin_window(u: User, until: str) -> bool:
    """Admin-вікно БЕЗ маркера: видане `approve()` до появи маркерів (або маркер загублено).

    Лише approve() дає until рівно decided_at + 6 міс (trial/winback ≤30 дн від decided_at,
    викладач — рік). Оплата теж рухає until (без зміни decided_at), тож платників виключаємо —
    інакше підібрані за датами оплати могли б «влучити» в цю форму."""
    try:
        decided = date.fromisoformat((u.decided_at or "")[:10])
    except ValueError:
        return False
    if until != (decided + timedelta(days=SIX_MONTHS_DAYS)).isoformat():
        return False
    from app.services import billing

    return not await billing.has_payments(u.id)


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
    await _remember_admin_window(user_id, until)
    return until.isoformat()


async def set_exam_date(user_id: int, exam_date: str) -> str:
    """Зберегти підтверджену дату іспиту (ціль навчання). Доступ зазвичай НЕ змінюється.

    Виклик поза AccessMiddleware (`onb:exam`, підроблюваний callback), тож дата іспиту НЕ є
    платіжним інструментом: trial / підписку / winback / протермінованих не продовжуємо.
    Виняток — чинне admin-вікно з `approve()` (маркер `admin_window_key`, для вікон до появи
    маркерів — `_is_legacy_admin_window`): якщо іспит пізніше за його кінець, тягнемо доступ
    до іспиту РАЗ. Повертає новий until (ISO), якщо доступ продовжено, інакше ''."""
    async with session_factory()() as s:
        u = await s.get(User, user_id)
        if u is None:
            return ""
        u.exam_date = exam_date
        u.exam_date_confirmed = True
        u.exam_result = ""  # нова ціль → результат старого іспиту скидаємо (перецілення)
        until = u.access_until or ""
        extended = ""
        if u.access_status == "approved" and await _is_admin_window(u):
            new_until = extend_until(until, exam_date)
            if new_until != until:
                u.access_until = extended = new_until
        await s.commit()
    if extended:
        try:  # маркер і так не збігається з новим until; прибираємо для гігієни
            await _anchor_r().delete(admin_window_key(user_id))
        except Exception:
            pass
    return extended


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
    try:  # відмова скасовує й право admin-вікна (на випадок подальшої реактивації)
        await _anchor_r().delete(admin_window_key(user_id))
    except Exception:
        pass
