"""Подключение к Postgres. Нагрузка маленькая (3 человека), поэтому соединение на запрос."""
from contextlib import asynccontextmanager

import psycopg
from psycopg.rows import dict_row

from .config import DATABASE_URL


@asynccontextmanager
async def conn(user_login: str | None = None):
    """Транзакция. user_login попадает в app.user — его видит журнал изменений справочников."""
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, row_factory=dict_row) as c:
        async with c.transaction():
            if user_login:
                await c.execute("SELECT set_config('app.user', %s, true)", (user_login,))
            yield c


async def fetch(sql: str, *args, user: str | None = None) -> list[dict]:
    async with conn(user) as c:
        cur = await c.execute(sql, args)
        return await cur.fetchall() if cur.description else []


async def fetch_one(sql: str, *args, user: str | None = None) -> dict | None:
    rows = await fetch(sql, *args, user=user)
    return rows[0] if rows else None
