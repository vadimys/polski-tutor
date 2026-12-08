"""scripts/purge_users.py: видалити всіх, крім адміна — PG + Redis, з dry-run за замовчуванням."""

import importlib.util
import sys
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.config import settings

ADMIN, STUDENT, TEACHER, LEGACY = 111_111_111, 222_222_222, 333_333_333, 444_444_444

_SPEC = importlib.util.spec_from_file_location(
    "purge_users", Path(__file__).resolve().parent.parent / "scripts" / "purge_users.py"
)
purge_users = importlib.util.module_from_spec(_SPEC)
sys.modules["purge_users"] = purge_users  # dataclass шукає свій модуль у sys.modules
_SPEC.loader.exec_module(purge_users)


@pytest.fixture
async def world(db, fake_redis, monkeypatch):
    """Адмін (referred_by викладача) + учень з оплатою/сесіями + викладач із групою/завданням
    + легасі-юзер лише в Redis; Redis-сліди всіх видів (сегмент-ключі, set/zset/hash-членство)."""
    import app.services.attribution as _attr
    import app.services.events as _events
    import app.services.experiments as _exp
    import app.services.goals as _goals
    import app.services.support as _support

    for mod in (_goals, _support, _events, _attr, _exp):
        monkeypatch.setattr(mod, "_redis", None, raising=False)
    monkeypatch.setattr(settings, "admin_id", ADMIN)

    from redis.asyncio import Redis

    from app.db.models import Assignment, AssignmentDone, Group, Payment, Session, User

    async with db() as s:
        s.add_all([
            User(id=ADMIN, username="boss", role="admin", access_status="approved", referred_by=TEACHER),
            User(id=STUDENT, username="stud", role="student", access_status="approved", referred_by=TEACHER),
            User(id=TEACHER, username="teach", role="teacher", access_status="approved"),
        ])
        await s.flush()
        s.add_all([
            Session(user_id=ADMIN, module="czytanie", score=80),
            Session(user_id=STUDENT, module="czytanie", score=50),
            Payment(user_id=STUDENT, stars=300, days=30, charge_id="c1"),
            Group(id=1, teacher_id=TEACHER, name="g"),
            Assignment(id=1, teacher_id=TEACHER, title="hw"),
        ])
        await s.flush()
        s.add(AssignmentDone(assignment_id=1, user_id=STUDENT))
        await s.commit()

    r = Redis.from_url(settings.redis_url, decode_responses=True)
    await r.sadd("polski:users", str(STUDENT), str(LEGACY), str(ADMIN))
    await r.set(f"polski:user:{LEGACY}", "{}")
    for uid in (ADMIN, STUDENT):
        await r.hset(f"polski:vocab:{uid}", "dom", "x")
        await r.set(f"attr:user:{uid}", "ig")
        await r.set(f"fsm:{uid}:{uid}:state", "Some:state")
    await r.sadd("stat:featu:menu", str(ADMIN), str(STUDENT), str(TEACHER))
    await r.sadd("attr:src:ig", str(ADMIN), str(STUDENT))
    await r.zadd("polski:league:2026-50", {str(ADMIN): 10, str(STUDENT): 20})
    await r.hset("reset:reqs", mapping={str(STUDENT): "x|y", str(ADMIN): "a|b"})
    await r.set("stat:feat:menu", 3)  # анонімний агрегат — лишається
    # EventMiddleware кладе вільний текст у назву фічі — це персональні дані учня
    await r.set("stat:feat:cb:Drogi Marku, piszę", 1)
    await r.sadd("stat:featu:cb:Drogi Marku, piszę", str(STUDENT))
    await r.set(f"ref:by:{ADMIN}", str(STUDENT))  # адміна «запросив» видалений юзер
    from app.services import support

    await support.create(STUDENT, "@stud", "problem", "приватний текст", "2026-12-08 10:00")
    await support.create(ADMIN, "@boss", "idea", "моя ідея", "2026-12-08 10:01")
    yield r
    await r.aclose()


async def _pg_ids(db, model, col):
    async with db() as s:
        return sorted(r[0] for r in (await s.execute(select(col))).all())


async def test_dry_run_changes_nothing(db, world):
    rep = await purge_users.purge(ADMIN, set(), dry=True)
    assert {t[0] for t in rep.targets} == {STUDENT, TEACHER, LEGACY}
    assert rep.admin == (ADMIN, "boss")
    assert rep.payments == (1, 300)
    assert f"polski:vocab:{STUDENT}" in rep.redis_keys_deleted
    assert "stat:feat:cb:Drogi Marku, piszę" in rep.redis_keys_deleted
    assert await world.exists("stat:feat:cb:Drogi Marku, piszę")
    from app.db.models import User

    assert await _pg_ids(db, User, User.id) == [ADMIN, STUDENT, TEACHER]
    assert await world.exists(f"polski:vocab:{STUDENT}")
    assert await world.sismember("stat:featu:menu", str(STUDENT))


async def test_purge_keeps_only_admin(db, world):
    from app.db.models import Assignment, AssignmentDone, Group, Payment, Session, User

    rep = await purge_users.purge(ADMIN, set(), dry=False)
    assert rep.pg_failed == [] and rep.pg_deleted == 3

    assert await _pg_ids(db, User, User.id) == [ADMIN]
    assert await _pg_ids(db, Session, Session.user_id) == [ADMIN]  # прогрес адміна цілий
    for model in (Payment, Group, Assignment, AssignmentDone):
        async with db() as s:
            assert (await s.execute(select(func.count()).select_from(model))).scalar() == 0
    async with db() as s:
        admin = await s.get(User, ADMIN)
        assert admin.role == "admin" and admin.referred_by == 0  # від'єднано від видаленого викладача

    r = world
    # дані адміна — на місці
    assert await r.hget(f"polski:vocab:{ADMIN}", "dom") == "x"
    assert await r.get(f"attr:user:{ADMIN}") == "ig"
    assert await r.exists(f"fsm:{ADMIN}:{ADMIN}:state")
    assert await r.smembers("stat:featu:menu") == {str(ADMIN)}
    assert await r.smembers("attr:src:ig") == {str(ADMIN)}
    assert await r.zrange("polski:league:2026-50", 0, -1) == [str(ADMIN)]
    assert await r.hkeys("reset:reqs") == [str(ADMIN)]
    assert await r.smembers("polski:users") == {str(ADMIN)}
    assert await r.get("stat:feat:menu") == "3"
    from app.services import support

    assert [t["uid"] for _, t in await support.all_tickets(open_only=False)] == [ADMIN]
    # сліди інших — зникли
    for k in (f"polski:vocab:{STUDENT}", f"attr:user:{STUDENT}", f"fsm:{STUDENT}:{STUDENT}:state",
              f"polski:user:{LEGACY}", "stat:feat:cb:Drogi Marku, piszę",
              "stat:featu:cb:Drogi Marku, piszę", f"ref:by:{ADMIN}"):
        assert not await r.exists(k), k


async def test_keep_extra_id(db, world):
    from app.db.models import User

    await purge_users.purge(ADMIN, {STUDENT}, dry=False)
    assert await _pg_ids(db, User, User.id) == [ADMIN, STUDENT]
    assert await world.exists(f"polski:vocab:{STUDENT}")


async def test_main_refuses_without_matching_admin(db, world, capsys):
    from app.db.models import User

    assert await purge_users.main(["--yes"]) == 2
    assert await purge_users.main(["--yes", "--keep-admin", str(STUDENT)]) == 2
    assert await _pg_ids(db, User, User.id) == [ADMIN, STUDENT, TEACHER]
    assert "ADMIN_ID" in capsys.readouterr().err


async def test_main_refuses_without_admin_id(db, world, monkeypatch):
    monkeypatch.setattr(settings, "admin_id", 0)
    assert await purge_users.main([]) == 2


async def test_main_dry_run_prints_report(db, world, capsys):
    from app.db.models import User

    assert await purge_users.main(["-v"]) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and f"id {ADMIN} @boss" in out
    assert "Користувачів до видалення: 3" in out and "300⭐" in out
    assert f"--keep-admin {ADMIN}" in out
    assert await _pg_ids(db, User, User.id) == [ADMIN, STUDENT, TEACHER]  # нічого не змінено


async def test_main_executes_with_matching_admin(db, world, capsys):
    from app.db.models import User

    assert await purge_users.main(["--yes", "--keep-admin", str(ADMIN)]) == 0
    assert "ВИКОНАНО" in capsys.readouterr().out
    assert await _pg_ids(db, User, User.id) == [ADMIN]
