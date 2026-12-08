"""Видалити ВСІХ користувачів, крім адміна (ADMIN_ID), — Postgres + Redis.

За замовчуванням — DRY-RUN: лише показує, кого/що буде видалено. Реальне видалення —
тільки з `--yes --keep-admin <ADMIN_ID>` (ID має збігтися з ADMIN_ID у .env — захист
від того, щоб випадково не стерти власний акаунт при хибному конфігу).

Що робить для кожного не-адміна:
  1) `gdpr.delete_data` — штатне «право на забуття»: users/sessions/payments(каскад)/
     assignment_done, групи й завдання викладача, відомі Redis-ключі (словник, XP, ліга,
     тікети, реферали, A/B, FSM …).
  2) Redis-свіп добиває решту: ключі, де один із `:`-сегментів = uid (FSM, attr:user,
     viewas, ліміти, квоти, прапорці…), членство uid у set/zset/hash (stat:featu:*,
     attr:src:*, ref:inv:*, reset:reqs, ліга …), `ref:by:*`, що вказують на видаленого,
     і лічильники `stat:feat:X`, якими користувались ЛИШЕ видалені (EventMiddleware кладе
     в X вільний текст — есе/тікети). Решту анонімних агрегатів (aicost, churn) не чіпаємо.

Запуск на homeserver (скрипт не входить в образ — передаємо через stdin, як canary):
    # 0) бекап перед незворотною дією (custom-формат → відновлення pg_restore --clean)
    docker compose exec -T postgres pg_dump -U polski -Fc polski > pre-purge-$(date +%F).dump
    docker compose exec -T redis redis-cli SAVE && docker compose cp redis:/data/dump.rdb ./pre-purge-$(date +%F).rdb
    # 1) подивитись, що буде видалено
    docker compose exec -T bot python - < scripts/purge_users.py
    # 2) виконати
    docker compose exec -T bot python - --yes --keep-admin <ADMIN_ID> < scripts/purge_users.py
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from dataclasses import dataclass, field

_MIN_SEGMENT_DIGITS = 5  # ключ-сегмент вважаємо uid лише від 5 цифр (не плутати з id тікетів/груп)


@dataclass
class Report:
    targets: list[tuple[int, str, str, str]] = field(default_factory=list)  # (id, username, role, status)
    admin: tuple[int, str] | None = None
    payments: tuple[int, int] = (0, 0)  # (к-сть, сума ⭐) оплат, що підуть каскадом
    pg_deleted: int = 0
    pg_failed: list[int] = field(default_factory=list)
    redis_keys_deleted: list[str] = field(default_factory=list)
    redis_members_removed: Counter = field(default_factory=Counter)


async def collect_targets(admin_id: int, keep: set[int]) -> tuple[list[tuple[int, str, str, str]], tuple[int, str] | None]:
    """Усі user id з Postgres + легасі-множини Redis `polski:users`, окрім адміна/keep."""
    from redis.asyncio import Redis
    from sqlalchemy import select

    from app.config import settings
    from app.db.base import session_factory
    from app.db.models import User

    spare = keep | {admin_id}
    rows: dict[int, tuple[int, str, str, str]] = {}
    admin: tuple[int, str] | None = None
    async with session_factory()() as s:
        for u in (await s.execute(select(User))).scalars().all():
            if u.id == admin_id:
                admin = (u.id, u.username or "")
            if u.id in spare:
                continue
            rows[u.id] = (u.id, u.username or "", u.role, u.access_status)
    r = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        for sid in await r.smembers("polski:users"):
            try:
                uid = int(sid)
            except ValueError:
                continue
            if uid not in spare and uid not in rows:
                rows[uid] = (uid, "", "legacy-redis", "")
    finally:
        await r.aclose()
    return sorted(rows.values()), admin


async def payments_of(ids: set[int]) -> tuple[int, int]:
    """Скільки оплат (і на яку суму в ⭐) видалиться каскадом разом із цими юзерами."""
    from sqlalchemy import func, select

    from app.db.base import session_factory
    from app.db.models import Payment

    if not ids:
        return 0, 0
    async with session_factory()() as s:
        n, stars = (
            await s.execute(
                select(func.count(Payment.id), func.coalesce(func.sum(Payment.stars), 0)).where(
                    Payment.user_id.in_(ids)
                )
            )
        ).one()
    return int(n), int(stars)


async def sweep_redis(targets: set[int], *, dry: bool, report: Report) -> None:
    """Добити Redis-сліди: ключі з uid-сегментом + членство uid у set/zset/hash."""
    from redis.asyncio import Redis

    from app.config import settings

    seg_ids = {str(t) for t in targets if len(str(abs(t))) >= _MIN_SEGMENT_DIGITS}
    member_ids = {str(t) for t in targets}
    orphan_feats: list[str] = []  # stat:featu:X, що спорожніють → їхній лічильник stat:feat:X
    r = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        keys = [k async for k in r.scan_iter(count=1000)]
        for key in keys:
            if seg_ids.intersection(key.split(":")):
                report.redis_keys_deleted.append(key)
                if not dry:
                    await r.delete(key)
                continue
            kind = await r.type(key)
            if kind == "string" and key.startswith("ref:by:"):
                # зворотний вказівник «мене запросив X», де X — видалений користувач
                if await r.get(key) in member_ids:
                    report.redis_keys_deleted.append(key)
                    if not dry:
                        await r.delete(key)
                continue
            if kind == "set":
                members = await r.smembers(key)
                hit = member_ids.intersection(members)
                if hit and key.startswith("stat:featu:") and not (members - hit):
                    # фічу юзали лише видалені. EventMiddleware кладе в назву фічі вільний
                    # текст (есе, тікети) → прибираємо й анонімний лічильник з цим текстом
                    orphan_feats.append("stat:feat:" + key.removeprefix("stat:featu:"))
                if hit and not dry:
                    await r.srem(key, *hit)
            elif kind == "zset":
                hit = member_ids.intersection(await r.zrange(key, 0, -1))
                if hit and not dry:
                    await r.zrem(key, *hit)
            elif kind == "hash":
                hit = member_ids.intersection(await r.hkeys(key))
                if hit and not dry:
                    await r.hdel(key, *hit)
            else:
                continue
            if hit:
                report.redis_members_removed[key] += len(hit)
        for feat in orphan_feats:
            if await r.exists(feat):
                report.redis_keys_deleted.append(feat)
                if not dry:
                    await r.delete(feat)
    finally:
        await r.aclose()


async def purge(admin_id: int, keep: set[int], *, dry: bool) -> Report:
    from app.services import gdpr

    report = Report()
    report.targets, report.admin = await collect_targets(admin_id, keep)
    ids = {t[0] for t in report.targets}
    report.payments = await payments_of(ids)
    if not dry:
        for uid in sorted(ids):
            try:
                await gdpr.delete_data(uid)
                report.pg_deleted += 1
            except Exception as e:  # noqa: BLE001 — один збій не має зупиняти решту
                print(f"  ! delete_data({uid}) failed: {type(e).__name__}: {e}", file=sys.stderr)
                report.pg_failed.append(uid)
    await sweep_redis(ids, dry=dry, report=report)
    return report


def _print(report: Report, *, dry: bool, admin_id: int, verbose: bool) -> None:
    mode = "DRY-RUN (нічого не змінено)" if dry else "ВИКОНАНО"
    print(f"=== purge_users: {mode} ===")
    if report.admin:
        uname = f"@{report.admin[1]}" if report.admin[1] else "(без username)"
        print(f"Лишаємо адміна: id {admin_id} {uname}")
    else:
        print(f"Лишаємо адміна: id {admin_id} (рядка в users ще немає — створиться на старті бота)")
    by_role = Counter(t[2] for t in report.targets)
    by_status = Counter(t[3] for t in report.targets if t[3])
    print(f"Користувачів до видалення: {len(report.targets)}  ролі={dict(by_role)}  статуси={dict(by_status)}")
    n_pay, stars = report.payments
    if n_pay:
        print(f"Оплат цих користувачів (видаляються каскадом): {n_pay} на {stars}⭐ — "
              "потрібні для обліку? Збережи бекап/експорт.")
    if verbose:
        for uid, uname, role, status in report.targets:
            print(f"  - {uid} {('@' + uname) if uname else ''} [{role}/{status}]")
    if not dry:
        print(f"Postgres+GDPR видалено: {report.pg_deleted}" + (f", збої: {report.pg_failed}" if report.pg_failed else ""))
    verb = "буде видалено" if dry else "видалено"
    print(f"Redis-ключів із uid {verb} (свіп): {len(report.redis_keys_deleted)}")
    if verbose:
        for k in report.redis_keys_deleted:
            print(f"  - {k}")
    removed = sum(report.redis_members_removed.values())
    verb_m = "буде знято" if dry else "знято"
    print(f"Членств uid у спільних set/zset/hash {verb_m}: {removed} у {len(report.redis_members_removed)} ключах")
    if dry and report.targets:
        print("\nНЕ ЗВОРОТНО. Спершу бекап (див. docstring), тоді:\n"
              f"  docker compose exec -T bot python - --yes --keep-admin {admin_id} < scripts/purge_users.py")


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Видалити всіх користувачів, крім адміна")
    ap.add_argument("--yes", action="store_true", help="реально видалити (без нього — dry-run)")
    ap.add_argument("--keep-admin", type=int, default=None, help="ID адміна (має = ADMIN_ID), обов'язково з --yes")
    ap.add_argument("--keep", type=int, action="append", default=[], help="додатково лишити цей user id (можна кілька)")
    ap.add_argument("-v", "--verbose", action="store_true", help="показати id/username і ключі")
    args = ap.parse_args(argv)

    from app.config import settings

    admin_id = settings.admin_id
    if not admin_id:
        print("ADMIN_ID не задано — відмова (інакше видалили б і адміна).", file=sys.stderr)
        return 2
    dry = not args.yes
    if not dry and args.keep_admin != admin_id:
        print(f"--keep-admin має збігатися з ADMIN_ID ({admin_id}). Перевір і повтори.", file=sys.stderr)
        return 2
    report = await purge(admin_id, set(args.keep), dry=dry)
    _print(report, dry=dry, admin_id=admin_id, verbose=args.verbose)
    return 1 if report.pg_failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
