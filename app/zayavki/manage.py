"""Обслуживание: python -m zayavki.manage <команда>

  init-db                     создать таблицы (schema.sql), если базы ещё нет
  add-user LOGIN РОЛЬ         добавить сотрудника (роль: менеджер | технолог | куратор), пароль спросит
  passwd LOGIN                сменить пароль
  disable LOGIN               отключить сотрудника (уволен)
  migrate                     обновить таблицы после обновления кода (данные не трогает)
  import ПАПКА                загрузить справочники и станки из файлов (см. import_data.py)
  import-rates ФАЙЛ.xlsx     норма-час по станкам из файла экономиста (Наименование станка / Норма/час)
  import-docs ПАПКА           загрузить папку база-станков: паспорта, фото, постпроцессоры, примеры УП
"""
import asyncio
import getpass
import sys
from pathlib import Path

from . import auth, db


ROLE_NAMES = {"менеджер": "Менеджер по продажам", "технолог": "Технолог", "куратор": "Куратор"}


async def init_db():
    exists = await db.fetch_one("SELECT to_regclass('public.request') AS t")
    if exists["t"]:
        print("База уже создана.")
        return
    sql = (Path(__file__).parent.parent / "schema.sql").read_text(encoding="utf-8")
    import psycopg
    from .config import DATABASE_URL
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as c:
        await c.execute(sql)
    print("Таблицы созданы.")


async def migrate():
    import psycopg
    from .config import DATABASE_URL
    done = {r["version"] for r in await db.fetch("SELECT version FROM schema_version")}
    mig_dir = Path(__file__).parent.parent / "migrations"
    applied = 0
    for f in sorted(mig_dir.glob("*.sql"), key=lambda p: [int(x) for x in p.stem.split(".")]):
        if f.stem in done:
            continue
        async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True) as c:
            async with c.transaction():
                await c.execute(f.read_text(encoding="utf-8"))
        print(f"Применено обновление базы {f.stem}.")
        applied += 1
    print("База в актуальном состоянии." if not applied else "Готово.")


def _ask_pw() -> str:
    while True:
        p1 = getpass.getpass("Пароль (не короче 10 символов): ")
        if len(p1) < 10:
            print("Слишком короткий.")
            continue
        if p1 == getpass.getpass("Ещё раз: "):
            return p1
        print("Не совпадает.")


async def main(argv):
    if not argv:
        print(__doc__)
        return
    cmd, *a = argv
    if cmd == "init-db":
        await init_db()
    elif cmd == "add-user":
        login, role = a[0], a[-1]
        name = a[1] if len(a) == 3 else ROLE_NAMES.get(role, role)
        await db.fetch("INSERT INTO app_user(login, full_name, role, password_hash) VALUES (%s,%s,%s,%s)",
                       login, name, role, auth.hash_password(_ask_pw()))
        print(f"Сотрудник {login} ({role}) добавлен.")
    elif cmd == "passwd":
        r = await db.fetch_one("UPDATE app_user SET password_hash = %s WHERE login = %s RETURNING id", auth.hash_password(_ask_pw()), a[0])
        print("Пароль изменён." if r else "Нет такого логина.")
    elif cmd == "disable":
        r = await db.fetch_one("UPDATE app_user SET active = false WHERE login = %s RETURNING id", a[0])
        await db.fetch("UPDATE oauth_token SET revoked = true WHERE user_id = %s", r["id"]) if r else None
        print("Отключён, все входы отозваны." if r else "Нет такого логина.")
    elif cmd == "migrate":
        await migrate()
    elif cmd == "import-rates":
        from .import_rates import run as run_rates
        await run_rates(Path(a[0]))
    elif cmd == "import-docs":
        from .machine_docs import run as run_docs
        await run_docs(Path(a[0]))
    elif cmd == "import":
        from .import_data import run
        await run(Path(a[0]))
    else:
        print(__doc__)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
