"""Дата іспиту ≠ безкоштовний доступ: `onb:exam` / access.set_exam_date (ревʼю 2026-12).

Було: cb_examdate (поза AccessMiddleware) → set_exam_date → access_until = max(until, exam_date)
для БУДЬ-якого approved. Наслідки, щойно в exam_dates зʼявляться сесії 2027:
trial (14/30 дн) обирав найдальшу сесію й отримував доступ до неї; протермінований тапав стару
кнопку / підробляв `onb:exam:<дата>` — доступ повертався; `exam:res:failed` давав посувати дату
вперед; платник за 30 днів продовжувався до іспиту.

Стало: set_exam_date зберігає лише exam_date / exam_date_confirmed / exam_result. Продовження
до дати іспиту — тільки для ЧИННОГО admin-вікна з approve() (маркер у Redis = until, який видав
адмін): раз, лише якщо until відтоді не змінювався і ще не минув.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db.base import session_factory
from app.db.models import Payment, User
from app.handlers import onboarding
from app.services import access, billing, clock, exam_dates

TODAY = date(2026, 12, 8)  # іспит 2026-12-05 уже минув; сесій 2027 у списку ще немає
TRIAL14 = (TODAY + timedelta(days=14)).isoformat()
ADMIN_SIX = (TODAY + timedelta(days=access.SIX_MONTHS_DAYS)).isoformat()  # 2027-06-08
# гіпотетичний розклад 2027 (суботи) — так, як його додадуть у exam_dates.OFFICIAL_SESSIONS
FEB, JUN, OCT, DEC = "2027-02-13", "2027-06-26", "2027-10-16", "2027-12-04"
SESSIONS_2027 = [FEB, JUN, OCT, DEC]


def _freeze(monkeypatch, day: date) -> None:
    """І today_local, і now_local (decided_at пишеться з now_local) — інакше легасі-форма
    «until = decided_at + 6 міс» залежала б від реальної дати прогону."""
    monkeypatch.setattr(clock, "today_local", lambda: day)
    monkeypatch.setattr(clock, "now_local", lambda: datetime(day.year, day.month, day.day, 12, tzinfo=clock.tz()))


@pytest.fixture(autouse=True)
def _frozen(monkeypatch):
    """Заморозити «сьогодні» й додати сесії 2027 — сценарій, у якому дірка відкривається."""
    _freeze(monkeypatch, TODAY)
    monkeypatch.setattr(exam_dates, "OFFICIAL_SESSIONS", [*exam_dates.OFFICIAL_SESSIONS, *SESSIONS_2027])


async def _row(
    uid: int, *, until: str, status: str = "approved", role: str = "student", decided_at: str = ""
) -> None:
    async with session_factory()() as s:
        s.add(User(id=uid, access_status=status, access_until=until, role=role, decided_at=decided_at))
        await s.commit()


async def _admin_approved(uid: int) -> str:
    """Старий admin-флоу: запит (дата не підтверджена) → адмін «✅ Схвалити» → 6 міс."""
    await access.request_access(uid, "u", "", False)
    return await access.approve(uid)


async def fake_redis_get(key: str):
    """Прочитати ключ у тому ж (fake) Redis, що й access."""
    return await access._anchor_r().get(key)


# ─────────────────────────── trial / платник / протермінований ───────────────────────────
async def test_organic_trial_far_exam_keeps_14_days(db, fake_redis):
    assert await access.grant_trial(-7101, "u", 0, 14) == TRIAL14
    assert await access.set_exam_date(-7101, DEC) == ""  # нічого не продовжено
    inf = await access.info(-7101)
    assert inf.until == TRIAL14
    assert (inf.exam_date, inf.confirmed) == (DEC, True)  # сама дата збережена


async def test_referral_trial_far_exam_keeps_30_days(db, fake_redis):
    until = await access.grant_trial(-7102, "u", 555, 30)
    await access.set_exam_date(-7102, DEC)
    assert (await access.info(-7102)).until == until


async def test_expired_user_not_revived(db, fake_redis):
    yesterday = (TODAY - timedelta(days=1)).isoformat()
    await _row(-7103, until=yesterday)
    assert await access.set_exam_date(-7103, DEC) == ""
    assert (await access.info(-7103)).until == yesterday
    assert await access.is_allowed(-7103, admin_id=0) is False


async def test_payer_not_extended_to_exam(db, fake_redis):
    paid = await billing.apply_subscription(-7104, 30, 300, "charge-7104")
    assert paid == (TODAY + timedelta(days=30)).isoformat()
    assert await access.set_exam_date(-7104, DEC) == ""
    assert (await access.info(-7104)).until == paid


async def test_unlimited_access_not_demoted_to_exam_date(db, fake_redis):
    """'' = безстроково; раніше extend_until('', exam) → вкорочувало до дати іспиту."""
    await _row(-7105, until="")
    await access.set_exam_date(-7105, DEC)
    assert (await access.info(-7105)).until == ""


async def test_absent_user_noop(db, fake_redis):
    assert await access.set_exam_date(-7106, DEC) == ""
    async with session_factory()() as s:
        assert await s.get(User, -7106) is None  # рядок не створюємо


async def test_retarget_resets_result_without_extension(db, fake_redis):
    """exam:res:failed → вибір наступної сесії: результат скидається, доступ — ні."""
    await access.grant_trial(-7107, "u", 0, 14)
    await access.set_exam_result(-7107, "failed")
    await access.set_exam_date(-7107, OCT)
    inf = await access.info(-7107)
    assert (inf.exam_result, inf.until) == ("", TRIAL14)


# ─────────────────────────── admin-approved 6-міс. вікно (як раніше) ───────────────────────────
async def test_admin_window_extends_to_later_exam(db, fake_redis):
    assert await _admin_approved(-7201) == ADMIN_SIX
    assert await access.set_exam_date(-7201, DEC) == DEC
    assert (await access.info(-7201)).until == DEC


async def test_admin_window_earlier_exam_keeps_window_then_later_extends(db, fake_redis):
    await _admin_approved(-7202)
    assert await access.set_exam_date(-7202, FEB) == ""  # іспит у межах вікна — не чіпаємо
    assert (await access.info(-7202)).until == ADMIN_SIX
    assert await access.set_exam_date(-7202, DEC) == DEC  # право на продовження не згоріло


async def test_admin_window_extends_only_once(db, fake_redis):
    """Не склав → обрав наступну сесію: посувати доступ далі вже не можна."""
    await _admin_approved(-7203)
    assert await access.set_exam_date(-7203, JUN) == JUN
    assert await access.set_exam_date(-7203, DEC) == ""
    assert (await access.info(-7203)).until == JUN


async def test_expired_admin_window_not_extended(db, fake_redis, monkeypatch):
    await _admin_approved(-7204)
    _freeze(monkeypatch, date.fromisoformat(ADMIN_SIX) + timedelta(days=1))  # вікно вже минуло
    assert await access.set_exam_date(-7204, DEC) == ""
    assert (await access.info(-7204)).until == ADMIN_SIX


async def test_admin_window_voided_by_subscription(db, fake_redis):
    """Після оплати until уже не адмінський → платний період до іспиту не розтягується."""
    await _admin_approved(-7205)
    paid = await billing.apply_subscription(-7205, 30, 300, "charge-7205")
    assert await access.set_exam_date(-7205, DEC) == ""
    assert (await access.info(-7205)).until == paid


async def test_trial_never_gets_admin_marker(db, fake_redis):
    await access.grant_trial(-7206, "u", 0, 14)
    await access.extend_days(-7206, 3)  # winback теж не адмінське вікно
    assert await fake_redis_get(access.admin_window_key(-7206)) is None


async def test_admin_marker_expires_with_window(db, fake_redis):
    until = await _admin_approved(-7207)
    r = access._anchor_r()
    assert await r.get(access.admin_window_key(-7207)) == until
    ttl = await r.ttl(access.admin_window_key(-7207))
    assert 0 < ttl <= (access.SIX_MONTHS_DAYS + 2) * 86400


async def test_deny_revokes_admin_window(db, fake_redis, monkeypatch):
    """Адмін відмовив → навіть якщо доступ згодом «ожив» (напр. бонусні дні), права нема."""
    await _admin_approved(-7208)
    _freeze(monkeypatch, TODAY + timedelta(days=1))
    await access.deny(-7208)
    assert await fake_redis_get(access.admin_window_key(-7208)) is None
    await access.extend_days(-7208, 30)  # реактивація: until лишається адмінським (max)
    assert (await access.info(-7208)).until == ADMIN_SIX
    assert await access.set_exam_date(-7208, DEC) == ""
    assert (await access.info(-7208)).until == ADMIN_SIX


# ─────────────────── легасі: admin-вікна, видані ДО маркерів (форма decided_at + 6 міс) ───────────────────
LEGACY_DECIDED = date(2026, 9, 1)
LEGACY_UNTIL = (LEGACY_DECIDED + timedelta(days=access.SIX_MONTHS_DAYS)).isoformat()  # 2027-03-02


async def test_legacy_admin_window_extends_once(db, fake_redis):
    await _row(-7601, until=LEGACY_UNTIL, decided_at="2026-09-01T10:15")
    assert await fake_redis_get(access.admin_window_key(-7601)) is None  # маркера немає
    assert await access.set_exam_date(-7601, JUN) == JUN
    assert await access.set_exam_date(-7601, DEC) == ""  # другий раз — ні
    assert (await access.info(-7601)).until == JUN


async def test_legacy_shape_but_payer_not_extended(db, fake_redis):
    """Оплати рухають until без зміни decided_at → платник міг би «влучити» в легасі-форму."""
    await _row(-7602, until=LEGACY_UNTIL, decided_at="2026-09-01T10:15")
    async with session_factory()() as s:
        s.add(Payment(user_id=-7602, teacher_id=0, stars=300, days=30, charge_id="c-7602"))
        await s.commit()
    assert await access.set_exam_date(-7602, DEC) == ""
    assert (await access.info(-7602)).until == LEGACY_UNTIL


async def test_legacy_other_shapes_not_extended(db, fake_redis):
    near = (LEGACY_DECIDED + timedelta(days=access.SIX_MONTHS_DAYS + 1)).isoformat()
    await _row(-7603, until=near, decided_at="2026-09-01T10:15")  # не рівно +6 міс
    await _row(-7604, until=LEGACY_UNTIL, decided_at="")  # рішення не зафіксоване
    await _row(-7605, until=LEGACY_UNTIL, decided_at="сміття")
    for uid in (-7603, -7604, -7605):
        assert await access.set_exam_date(uid, DEC) == ""


async def test_marker_mismatch_is_authoritative_over_legacy_shape(db, fake_redis):
    """Є маркер, але він не збігається → права нема, навіть якщо until має «легасі-форму»."""
    await _row(-7606, until=LEGACY_UNTIL, decided_at="2026-09-01T10:15")
    await access._anchor_r().set(access.admin_window_key(-7606), "2027-01-01")
    assert await access.set_exam_date(-7606, DEC) == ""


# ─────────────────────────── Redis недоступний → fail-closed ───────────────────────────
class _DeadRedis:
    async def get(self, *_a, **_kw):
        raise ConnectionError("redis down")

    async def set(self, *_a, **_kw):
        raise ConnectionError("redis down")

    async def delete(self, *_a, **_kw):
        raise ConnectionError("redis down")


async def test_redis_down_approve_still_works(db, fake_redis, monkeypatch):
    await access.request_access(-7301, "u", "", False)
    monkeypatch.setattr(access, "_anchor_r", lambda: _DeadRedis())
    assert await access.approve(-7301) == ADMIN_SIX  # схвалення не ламається
    assert await access.is_allowed(-7301, admin_id=0) is True


async def test_redis_down_saves_date_without_extension(db, fake_redis, monkeypatch):
    await _admin_approved(-7302)
    monkeypatch.setattr(access, "_anchor_r", lambda: _DeadRedis())
    assert await access.set_exam_date(-7302, DEC) == ""
    inf = await access.info(-7302)
    assert (inf.exam_date, inf.confirmed, inf.until) == (DEC, True, ADMIN_SIX)


# ─────────────────────────── GDPR: маркер прибирається /zapomnij ───────────────────────────
async def test_gdpr_delete_redis_drops_admin_marker(db, fake_redis, monkeypatch):
    from app.services import gdpr, goals, league, support

    for mod, fn in ((goals, "reset"), (league, "forget"), (support, "delete_user_tickets")):
        monkeypatch.setattr(mod, fn, AsyncMock())
    await _admin_approved(-7401)
    assert await fake_redis_get(access.admin_window_key(-7401)) == ADMIN_SIX
    await gdpr._delete_redis(-7401)
    assert await fake_redis_get(access.admin_window_key(-7401)) is None


# ─────────────────────────── хендлер `onb:exam` (поза AccessMiddleware) ───────────────────────────
def _cb(uid: int, data: str) -> SimpleNamespace:
    return SimpleNamespace(
        from_user=SimpleNamespace(id=uid, username="tester", full_name="Tester"),
        data=data,
        answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock()),
    )


def _sent(cb: SimpleNamespace) -> str:
    return "\n".join(str(c.args[0]) for c in cb.message.answer.await_args_list if c.args)


async def test_handler_setdate_offers_2027_but_trial_stays(db, fake_redis):
    """Trial: «📅 Вказати/змінити дату» → найдальша сесія → доступ НЕ продовжено."""
    await access.grant_trial(-7501, "u", 0, 14)
    menu = _cb(-7501, "onb:setdate")
    await onboarding.cb_setdate(menu)
    kb = menu.message.answer.await_args.kwargs["reply_markup"]
    offered = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert f"onb:exam:{DEC}" in offered  # дірка «відкрита» в цьому сценарії

    cb = _cb(-7501, f"onb:exam:{DEC}")
    await onboarding.cb_examdate(cb)
    text = _sent(cb)
    assert "Дату іспиту збережено" in text
    assert "Доступ" not in text  # жодних обіцянок/хибного «активний до»
    assert (await access.info(-7501)).until == TRIAL14


async def test_handler_forged_callback_does_not_revive_expired(db, fake_redis):
    yesterday = (TODAY - timedelta(days=1)).isoformat()
    await _row(-7502, until=yesterday)
    cb = _cb(-7502, f"onb:exam:{DEC}")  # стара кнопка / підроблений callback
    await onboarding.cb_examdate(cb)
    text = _sent(cb)
    assert "Дату іспиту збережено" in text and "Доступ" not in text  # дата пройшла, доступ — ні
    inf = await access.info(-7502)
    assert (inf.exam_date, inf.until) == (DEC, yesterday)
    assert await access.is_allowed(-7502, admin_id=0) is False


async def test_handler_payer_after_failed_exam_not_extended(db, fake_redis):
    paid = await billing.apply_subscription(-7503, 30, 300, "charge-7503")
    await onboarding.cb_exam_failed(_cb(-7503, "exam:res:failed"))
    cb = _cb(-7503, f"onb:exam:{DEC}")
    await onboarding.cb_examdate(cb)
    text = _sent(cb)
    assert "Дату іспиту збережено" in text and "Доступ" not in text
    inf = await access.info(-7503)
    assert (inf.exam_date, inf.exam_result, inf.until) == (DEC, "", paid)


async def test_handler_admin_window_reports_extension(db, fake_redis):
    await _admin_approved(-7504)
    cb = _cb(-7504, f"onb:exam:{DEC}")
    await onboarding.cb_examdate(cb)
    assert f"продовжено до дня іспиту — <b>{DEC}</b>" in _sent(cb)
    assert (await access.info(-7504)).until == DEC


async def test_handler_rejects_unofficial_date(db, fake_redis):
    await _admin_approved(-7505)
    cb = _cb(-7505, "onb:exam:2030-01-01")
    await onboarding.cb_examdate(cb)
    cb.answer.assert_awaited_once()
    assert cb.answer.await_args.kwargs.get("show_alert") is True
    assert (await access.info(-7505)).until == ADMIN_SIX
