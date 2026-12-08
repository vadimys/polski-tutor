"""Trial — РАЗ на людину: дірка безкоштовного доступу (ревʼю 2026-12).

Було: `onb:send` (поза AccessMiddleware) і реферальні /start t|g|r щоразу викликали
grant_trial → стара кнопка «🚀 Почати безкоштовно» давала протермінованому/denied/будь-кому
нові 14 днів, а /zapomnij робив юзера знову «new» → ще один trial.

Стало: trial видається лише статусу «new» І якщо стійкий маркер `trial:used`
(HMAC-відбиток id у Redis) ще не стоїть; маркер переживає /zapomnij.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import sys
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db.base import session_factory
from app.db.models import User
from app.handlers import onboarding
from app.services import access, clock, gdpr


# ─────────────────────────── фейки aiogram ───────────────────────────
class _FakeState:
    """Мінімальний FSMContext: get_data/update_data/clear/set_state."""

    def __init__(self, data: dict | None = None) -> None:
        self._data = dict(data or {})

    async def get_data(self) -> dict:
        return dict(self._data)

    async def update_data(self, **kw) -> dict:  # noqa: ANN003
        self._data.update(kw)
        return dict(self._data)

    async def clear(self) -> None:
        self._data = {}

    async def set_state(self, _state=None) -> None:  # noqa: ANN001
        return None


def _bot() -> SimpleNamespace:
    return SimpleNamespace(
        send_message=AsyncMock(), get_me=AsyncMock(return_value=SimpleNamespace(username="bot"))
    )


def _user_ns(uid: int) -> SimpleNamespace:
    return SimpleNamespace(id=uid, username="tester", full_name="Tester")


def _cb(uid: int) -> SimpleNamespace:
    bot = _bot()
    msg = SimpleNamespace(answer=AsyncMock(), bot=bot)
    return SimpleNamespace(
        from_user=_user_ns(uid), answer=AsyncMock(), message=msg, bot=bot, data="onb:send"
    )


def _msg(uid: int) -> SimpleNamespace:
    return SimpleNamespace(from_user=_user_ns(uid), answer=AsyncMock(), bot=_bot())


def _texts(answer_mock: AsyncMock) -> str:
    """Усі тексти, надіслані через .answer(...), однією стрічкою (для асертів)."""
    out = []
    for call in answer_mock.await_args_list:
        if call.args:
            out.append(str(call.args[0]))
        elif "text" in call.kwargs:
            out.append(str(call.kwargs["text"]))
    return "\n".join(out)


async def _send(uid: int, data: dict | None = None) -> SimpleNamespace:
    cb = _cb(uid)
    await onboarding.cb_send(cb, _FakeState(data))
    return cb


async def _start(uid: int, args: str = "") -> SimpleNamespace:
    m = _msg(uid)
    await onboarding.cmd_start(m, _FakeState(), SimpleNamespace(args=args))
    return m


# ─────────────────────────── фікстури/хелпери ───────────────────────────
@pytest.fixture
def redis_all(fake_redis, monkeypatch):
    """fake_redis + скинути ВСІ ліниві Redis-синглтони app.* (онбординг/GDPR чіпають
    goals/support/vocab/experiments/referrals/…; fake_redis скидає лише частину)."""
    mods = [m for n, m in list(sys.modules.items()) if n.startswith("app.") and hasattr(m, "_redis")]
    for m in mods:
        monkeypatch.setattr(m, "_redis", None)
    yield fake_redis
    for n, m in list(sys.modules.items()):  # і ті, що імпортувались ліниво під час тесту
        if n.startswith("app.") and hasattr(m, "_redis"):
            m._redis = None


def _iso(days: int) -> str:
    return (clock.today_local() + timedelta(days=days)).isoformat()


async def _row(uid: int, **fields) -> None:  # noqa: ANN003
    async with session_factory()() as s:
        u = User(id=uid)
        for k, v in fields.items():
            setattr(u, k, v)
        s.add(u)
        await s.commit()


async def _until(uid: int) -> str:
    return (await access.info(uid)).until


async def _status(uid: int) -> str:
    return (await access.info(uid)).status


REFUSED = "недоступний — він видається лише один раз"  # текст відмови для «new» з маркером


async def _no_row(uid: int) -> bool:
    """Рядка users справді НЕМАЄ (info() мапить «привида» на new, тож статусу мало)."""
    async with session_factory()() as s:
        return await s.get(User, uid) is None


async def _members() -> set[str]:
    return set(await access._anchor_r().smembers(access.TRIAL_USED_KEY))


# ─────────────────────────── новий юзер: trial видається ───────────────────────────
async def test_new_user_gets_trial_once(db, redis_all):
    cb = await _send(-9201, {"exam_date": "", "confirmed": False})
    assert await _status(-9201) == "approved"
    assert await _until(-9201) == _iso(14)
    assert await access.is_allowed(-9201, 0)
    assert await access.trial_used(-9201)
    assert "Доступ відкрито" in _texts(cb.message.answer)


async def test_sequential_repeat_tap_does_not_regrant(db, redis_all):
    await _send(-9202)
    async with session_factory()() as s:  # штучно вкоротили — повтор НЕ має продовжити
        u = await s.get(User, -9202)
        u.access_until = _iso(2)
        await s.commit()
    cb = await _send(-9202)
    assert await _until(-9202) == _iso(2)
    assert "Доступ відкрито" not in _texts(cb.message.answer)


async def test_admin_notified_only_on_real_grant(db, redis_all, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "admin_id", 777)
    first = await _send(-9203)
    first.bot.send_message.assert_awaited_once()
    second = await _send(-9203)
    second.bot.send_message.assert_not_awaited()  # повторний тап не спамить адміну


async def test_concurrent_double_tap_single_grant(db, redis_all, monkeypatch):
    """Два onb:send одночасно (aiogram обробляє апдейти тасками; debounce — лише 0.4с):
    статус обидва бачать «new», але SADD-claim пропускає рівно один grant."""
    from app.config import settings

    monkeypatch.setattr(settings, "admin_id", 777)
    real = access.grant_trial

    async def _slow(*a, **k):  # noqa: ANN002, ANN003
        await asyncio.sleep(0.05)  # вікно між claim і commit — друга таска встигає зайти
        return await real(*a, **k)

    monkeypatch.setattr(access, "grant_trial", _slow)
    a, b = _cb(-9204), _cb(-9204)
    await asyncio.gather(
        onboarding.cb_send(a, _FakeState()), onboarding.cb_send(b, _FakeState())
    )
    assert await _until(-9204) == _iso(14)
    texts = _texts(a.message.answer) + "\n" + _texts(b.message.answer)
    assert texts.count("Доступ відкрито") == 1  # рівно один grant
    assert a.bot.send_message.await_count + b.bot.send_message.await_count == 1  # один алерт адміну


# ─────────────────────────── стара кнопка onb:send НЕ продовжує ───────────────────────────
async def test_expired_trial_old_button_shows_paywall(db, redis_all):
    await _row(-9211, access_status="approved", access_until=_iso(-3), decided_at="x")
    cb = await _send(-9211)
    assert await _until(-9211) == _iso(-3)  # не продовжено
    assert not await access.is_allowed(-9211, 0)
    assert "безкоштовний період завершився" in _texts(cb.message.answer)


async def test_denied_old_button_keeps_admin_decision(db, redis_all):
    await _row(-9212, access_status="denied", decided_at="x")
    cb = await _send(-9212)
    assert await _status(-9212) == "denied"  # рішення адміна не скасовано
    assert not await access.is_allowed(-9212, 0)
    assert "відхилено" in _texts(cb.message.answer)


async def test_active_trial_not_extended(db, redis_all):
    await _row(-9213, access_status="approved", access_until=_iso(3), decided_at="x")
    await _send(-9213)
    assert await _until(-9213) == _iso(3)  # НЕ today+14


async def test_pending_teacher_applicant_not_granted(db, redis_all):
    await _row(-9214, access_status="pending", requested_at="2026-12-01T10:00")
    cb = await _send(-9214)
    assert await _status(-9214) == "pending"
    assert not await access.is_allowed(-9214, 0)
    assert "на розгляді" in _texts(cb.message.answer)


async def test_expired_teacher_old_button_not_extended(db, redis_all):
    await _row(
        -9215, access_status="approved", access_until=_iso(-1), role="teacher", decided_at="x"
    )
    cb = await _send(-9215)
    assert await _until(-9215) == _iso(-1)
    assert "викладацького доступу минув" in _texts(cb.message.answer)


async def test_restart_flow_after_forget_does_not_regrant(db, redis_all):
    """/zapomnij → onb:restart → «дату пізніше» → нова кнопка «Почати» — без нового trial."""
    await _send(-9216)
    await gdpr.delete_data(-9216)
    st = _FakeState()
    await onboarding.cb_restart(_cb(-9216), st)
    await onboarding.cb_unconfirmed(_cb(-9216), st)
    cb = _cb(-9216)
    await onboarding.cb_send(cb, st)
    assert await _no_row(-9216)
    assert REFUSED in _texts(cb.message.answer)


async def test_role_student_after_forget_no_false_promise(db, redis_all):
    """Після /zapomnij вибір «учень» одразу каже правду, а не обіцяє «14 днів безкоштовно»."""
    await _send(-9217)
    await gdpr.delete_data(-9217)
    cb = _cb(-9217)
    await onboarding.cb_role_student(cb, _FakeState())
    out = _texts(cb.message.answer)
    assert REFUSED in out and "коли твій іспит" not in out


# ─────────────────────────── «привид» — рядок без запиту доступу ───────────────────────────
async def test_ghost_row_is_still_new_and_gets_trial(db, redis_all):
    """Рядок створено побічно (state.save/goals/година нагадувань) з дефолтним pending,
    але доступу ніхто не просив → це досі «new», trial має видатись."""
    await _row(-9221)  # усі дефолти: pending, requested_at='', decided_at=''
    assert await _status(-9221) == "new"
    await _send(-9221)
    assert await _status(-9221) == "approved"
    assert await _until(-9221) == _iso(14)


async def test_ghost_row_start_shows_role_choice(db, redis_all):
    """/start для «привида» — розвилка ролі, а не фальшиве «запит на розгляді»."""
    await _row(-9222)
    m = await _start(-9222)
    out = _texts(m.answer)
    assert "Хто ти?" in out and "на розгляді" not in out


@pytest.mark.parametrize(
    ("status", "until", "decided", "expected"),
    [
        ("pending", "", "", False),  # «привид» / ніколи не вирішували
        ("approved", "", "", True),  # безстроковий доступ
        ("denied", "", "", True),  # відмова адміна
        ("pending", "2026-01-01", "", True),  # колись мав доступ (до request_teacher)
        ("pending", "", "2026-01-01T10:00", True),  # колись було рішення
    ],
)
def test_had_access_decision_each_clause(status, until, decided, expected):
    assert access.had_access_decision(status, until, decided) is expected

# ─────────────────────────── /zapomnij не відкриває новий trial ───────────────────────────
async def test_forget_then_old_button_no_new_trial(db, redis_all):
    await _send(-9231)
    await gdpr.delete_data(-9231)
    assert await _status(-9231) == "new"  # дані справді стерто
    cb = await _send(-9231)
    assert not await access.is_allowed(-9231, 0)
    assert await _no_row(-9231)  # відмова НЕ відтворює рядок users
    assert not await access._anchor_r().exists("polski:vocab:-9231")  # і словник не сіється
    assert REFUSED in _texts(cb.message.answer)


async def test_forget_legacy_trial_user_marks_on_delete(db, redis_all):
    """Trial видано ДО цього фіксу (маркера немає) → /zapomnij ставить маркер перед видаленням."""
    await access.grant_trial(-9232, "u", referred_by=0, days=14)  # сирий примітив — без маркера
    assert not await access.trial_used(-9232)
    await gdpr.delete_data(-9232)
    assert await access.trial_used(-9232)
    await _send(-9232)
    assert not await access.is_allowed(-9232, 0)


async def test_forget_denied_user_cannot_selfserve(db, redis_all):
    await _row(-9233, access_status="denied", decided_at="x")
    await gdpr.delete_data(-9233)
    await _send(-9233)
    assert not await access.is_allowed(-9233, 0)


async def test_forget_without_access_history_keeps_eligibility(db, redis_all):
    """Хто ще НЕ мав trial (напр. «привид» чи pending-заявка) — /zapomnij його не «спалює»."""
    await _row(-9234)
    await gdpr.delete_data(-9234)
    assert not await access.trial_used(-9234)
    await _send(-9234)
    assert await access.is_allowed(-9234, 0)


def _days_ago(n: int) -> str:
    return (clock.today_local() - timedelta(days=n)).isoformat()


async def test_purge_stale_denied_after_trial_stays_marked(db, redis_all):
    """Мав trial, потім відмова → авто-чистка не стає шляхом до нового trial."""
    await _row(-9235, access_status="denied", decided_at=_days_ago(60), access_until=_days_ago(70))
    assert await gdpr.purge_stale(clock.today_local()) == 1
    assert await _no_row(-9235)
    await _send(-9235)
    assert not await access.is_allowed(-9235, 0)


async def test_purge_stale_pure_denial_expires_as_designed(db, redis_all):
    """Чиста відмова (доступу не було) після чистки «згасає», як і до фіксу."""
    await _row(-9236, access_status="denied", decided_at=_days_ago(60))
    assert await gdpr.purge_stale(clock.today_local()) == 1
    assert not await access.trial_used(-9236)


async def test_delete_data_marks_before_deleting(db, redis_all, monkeypatch):
    """Redis недоступний на маркуванні → дані НЕ видалено (краще повтор, ніж без маркера)."""
    await access.grant_trial(-9237, "u", referred_by=0, days=14)

    async def _down(*_a, **_k):  # noqa: ANN002, ANN003
        raise ConnectionError("redis down")

    monkeypatch.setattr(access, "mark_trial_used", _down)
    with pytest.raises(ConnectionError):
        await gdpr.delete_data(-9237)
    assert not await _no_row(-9237)


async def test_purge_stale_marks_before_deleting(db, redis_all, monkeypatch):
    await _row(-9238, access_status="denied", decided_at=_days_ago(60), access_until=_days_ago(70))

    async def _down(*_a, **_k):  # noqa: ANN002, ANN003
        raise ConnectionError("redis down")

    monkeypatch.setattr(access, "mark_trials_used", _down)
    with pytest.raises(ConnectionError):
        await gdpr.purge_stale(clock.today_local())
    assert not await _no_row(-9238)


# ─────────────────────────── реферальні /start t|g|r ───────────────────────────
async def _teacher(tid: int) -> None:
    await _row(tid, access_status="approved", role="teacher", access_until=_iso(300), decided_at="x")


async def test_teacher_link_grants_once_then_not_after_forget(db, redis_all):
    await _teacher(930001)
    m = await _start(930002, "t930001")
    assert await _until(930002) == _iso(30)
    m.bot.send_message.assert_awaited()  # викладача сповіщено про нового учня
    await gdpr.delete_data(930002)
    m2 = await _start(930002, "t930001")
    assert not await access.is_allowed(930002, 0)
    m2.bot.send_message.assert_not_awaited()  # «новий учень» — неправда, не сповіщаємо
    assert REFUSED in _texts(m2.answer)


async def test_group_link_after_forget_no_trial(db, redis_all):
    from app.services import groups

    await _teacher(930011)
    gid = await groups.create(930011, "B1-вечір")
    await _start(930012, f"g{gid}")
    assert await access.is_allowed(930012, 0)
    await gdpr.delete_data(930012)
    await _start(930012, f"g{gid}")
    assert not await access.is_allowed(930012, 0)


async def test_friend_link_after_forget_no_trial_no_invite(db, redis_all):
    await _start(930021, "r930020")
    assert await access.is_allowed(930021, 0)
    await gdpr.delete_data(930021)
    m = await _start(930021, "r930020")
    assert not await access.is_allowed(930021, 0)
    r = access._anchor_r()
    assert await r.get("ref:by:930021") is None  # запрошувач не отримає винагороду за «повтор»
    m.bot.send_message.assert_not_awaited()


async def test_friend_link_for_expired_user_no_trial(db, redis_all):
    """Гард рефакторингу: /start відповідає за станом (_reply_by_status) ДО рефералу."""
    await _row(930031, access_status="approved", access_until=_iso(-2), decided_at="x")
    m = await _start(930031, "r930030")
    assert await _until(930031) == _iso(-2)
    assert "безкоштовний період завершився" in _texts(m.answer)


# ─────────────────────────── маркер: приватність і стійкість ───────────────────────────
async def test_marker_has_no_raw_id(db, redis_all):
    await _send(-9241)
    members = await _members()
    assert members == {access.trial_fingerprint(-9241)}
    assert all("9241" not in m for m in members)  # сирого Telegram id немає
    assert len(next(iter(members))) == 64  # HMAC-SHA256 hex


def test_fingerprint_depends_on_secret(monkeypatch):
    from app.config import settings

    a = access.trial_fingerprint(42)
    monkeypatch.setattr(settings, "trial_marker_secret", "інший-секрет")
    assert access.trial_fingerprint(42) != a
    assert access.trial_fingerprint(42) == access.trial_fingerprint(42)  # детермінований


def test_fingerprint_falls_back_to_bot_token(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "trial_marker_secret", "")
    want = hmac.new(settings.bot_token.encode(), b"42", hashlib.sha256).hexdigest()
    assert access.trial_fingerprint(42) == want


async def test_marker_survives_redis_cleanup(db, redis_all):
    await _send(-9242)
    await gdpr._delete_redis(-9242)
    assert await access.trial_used(-9242)


async def test_failed_grant_does_not_burn_trial(db, redis_all, monkeypatch):
    async def _boom(*_a, **_k):  # noqa: ANN002, ANN003
        raise RuntimeError("db down")

    monkeypatch.setattr(access, "grant_trial", _boom)
    with pytest.raises(RuntimeError):
        await access.start_trial(-9243, "u", 0, 14)
    assert not await access.trial_used(-9243)  # збій БД не «спалює» trial


async def test_failed_rollback_keeps_original_error(db, redis_all, monkeypatch):
    """Подвійний збій (БД, потім Redis на SREM) — назовні первинна помилка, не ConnectionError."""

    async def _boom(*_a, **_k):  # noqa: ANN002, ANN003
        raise RuntimeError("db down")

    async def _srem_down(*_a, **_k):  # noqa: ANN002, ANN003
        raise ConnectionError("redis down")

    monkeypatch.setattr(access, "grant_trial", _boom)
    monkeypatch.setattr(access._anchor_r(), "srem", _srem_down)
    with pytest.raises(RuntimeError):
        await access.start_trial(-9245, "u", 0, 14)


async def test_start_trial_returns_none_when_not_new(db, redis_all):
    await _row(-9244, access_status="approved", access_until=_iso(-1), decided_at="x")
    assert await access.start_trial(-9244, "u", 0, 14) is None
    assert await _until(-9244) == _iso(-1)


# ─────────────────────────── GDPR: чесні /moidane і /zapomnij ───────────────────────────
async def test_export_after_forget_discloses_marker(db, redis_all):
    await _send(-9251)
    await gdpr.delete_data(-9251)
    out = await gdpr.export_data(-9251)
    assert "Псевдонімізований відбиток" in out and "немає збережених даних" not in out


async def test_export_active_user_lists_marker(db, redis_all):
    await _send(-9252)
    assert "Псевдонімізований відбиток" in await gdpr.export_data(-9252)


async def test_export_without_any_data(db, redis_all):
    assert await gdpr.export_data(-9253) == "У нас немає збережених даних про тебе."


async def test_forget_result_text_matches_what_is_kept(db, redis_all):
    from app.handlers import privacy

    await _send(-9254)  # мав trial → відбиток лишається
    cb = _cb(-9254)
    await privacy.cb_delete(cb)
    assert "/subskrypcja" in _texts(cb.message.answer)

    await _row(-9255)  # «привид» без історії доступу → нічого не лишається
    cb2 = _cb(-9255)
    await privacy.cb_delete(cb2)
    out = _texts(cb2.message.answer)
    assert "Усі твої дані видалено" in out and "відбиток" not in out
