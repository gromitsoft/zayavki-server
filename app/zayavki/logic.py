"""Правила процесса заявки (из _system/CLAUDE.md), общие для коннектора и веб-страницы."""
import hashlib
import mimetypes
import re
from datetime import date
from io import BytesIO
from pathlib import Path

from . import db
from .config import FILES_DIR

SECTIONS = ["00_исходные", "01_сводка", "02_оценка", "03_расчёт", "04_КП", "05_техкарта", "06_программы", "07_отчёт"]
TEXT_EXT = {".txt", ".md", ".csv", ".nc", ".tap", ".gcode", ".eml", ".json", ".xml", ".dxf", ".log"}

DEFAULT_TODO = {
    1: "сводка и вопросы клиенту, передать технологу",
    2: "оценить: станки, операции, Тпз/Тшт, материал, инструмент и оснастка",
    3: "лист экономисту на подпись, загрузить скан с подписью",
    4: "КП по подписанному листу, отправить клиенту",
    5: "оснастка и инструмент под партию, сверка с оценкой",
    6: "программа, проверка G-кода, лист наладки",
    7: "изготовление, журнал по дням",
    8: "отчёт план/факт, закрыть",
}


class RuleError(Exception):
    """Нарушение правила процесса. Текст показывается сотруднику как есть."""


# ---------------------------------------------------------------- заявки
async def get_request(number: str) -> dict:
    r = await db.fetch_one(
        "SELECT r.*, c.name AS customer, s.name AS stage_name FROM request r "
        "JOIN customer c ON c.id = r.customer_id JOIN stage s ON s.code = r.stage_code WHERE r.number = %s",
        number.strip(),
    )
    if r is None:
        raise RuleError(f"Заявки {number} нет.")
    return r


async def history(request_id: int, user: dict, what: str, stage_code: int | None = None, via: str = "claude", c=None):
    sql = ("INSERT INTO request_history(request_id, stage_code, user_id, role, what, via) "
           "VALUES (%s, coalesce(%s, (SELECT stage_code FROM request WHERE id = %s)), %s, %s, %s, %s)")
    args = (request_id, stage_code, request_id, user["id"], user["role"], what, via)
    if c is not None:
        await c.execute(sql, args)
    else:
        await db.fetch(sql, *args)


async def create_request(user: dict, customer: str, part_name: str, quantity: str | None,
                         material: str | None, client_due: date | None, client_due_text: str | None,
                         training: bool = False, via: str = "claude") -> dict:
    if user["role"] not in ("менеджер", "куратор"):
        raise RuleError("Новую заявку заводит менеджер по продажам.")
    async with db.conn(user["login"]) as c:
        await c.execute("LOCK TABLE request IN SHARE ROW EXCLUSIVE MODE")
        cur = await c.execute("SELECT id FROM customer WHERE lower(name) = lower(%s)", (customer.strip(),))
        row = await cur.fetchone()
        if row is None:
            cur = await c.execute("INSERT INTO customer(name) VALUES (%s) RETURNING id", (customer.strip(),))
            row = await cur.fetchone()
        if training:
            cur = await c.execute("SELECT 'У-' || lpad((count(*)+1)::text, 3, '0') AS n FROM request WHERE is_training")
        else:
            cur = await c.execute("SELECT next_request_number() AS n")
        number = (await cur.fetchone())["n"]
        cur = await c.execute(
            "INSERT INTO request(number, customer_id, part_name, quantity, material_text, client_due, client_due_text, "
            "turn_role, todo, created_by, is_training) VALUES (%s,%s,%s,%s,%s,%s,%s,'менеджер',%s,%s,%s) RETURNING *",
            (number, row["id"], part_name, quantity, material, client_due, client_due_text, DEFAULT_TODO[1], user["id"], training),
        )
        req = await cur.fetchone()
        await history(req["id"], user, "заявка создана", 1, via, c)
    return req


async def transition(user: dict, number: str, to_code: int, comment: str | None = None, via: str = "claude") -> dict:
    req = await get_request(number)
    t = await db.fetch_one("SELECT * FROM stage_transition WHERE from_code = %s AND to_code = %s", req["stage_code"], to_code)
    if t is None:
        allowed = await db.fetch(
            "SELECT t.to_code, s.name, t.who FROM stage_transition t JOIN stage s ON s.code = t.to_code WHERE from_code = %s",
            req["stage_code"])
        opts = "; ".join(f"{a['to_code']} — {a['name']} ({a['who']})" for a in allowed) or "нет"
        raise RuleError(f"С этапа {req['stage_code']} «{req['stage_name']}» на этап {to_code} перевести нельзя. Можно: {opts}.")
    if user["role"] != t["who"] and user["role"] != "куратор":
        raise RuleError(f"Этот переход делает {t['who']} (слово «{t['trigger_phrase']}»), а вы — {user['role']}.")

    async with db.conn(user["login"]) as c:
        rid = req["id"]
        if (req["stage_code"], to_code) == (2, 3):
            cur = await c.execute("SELECT count(*) AS n FROM estimate_op WHERE request_id = %s", (rid,))
            if (await cur.fetchone())["n"] == 0:
                raise RuleError("Оценки технолога нет: сначала запишите операции (zapisat_otsenku).")
            await c.execute("INSERT INTO approval(request_id, kind, by_user) VALUES (%s, 'оценка технолога', %s)", (rid, user["id"]))
        if (req["stage_code"], to_code) == (3, 4):
            cur = await c.execute("SELECT count(*) AS n FROM approval WHERE request_id = %s AND kind = 'экономист'", (rid,))
            if (await cur.fetchone())["n"] == 0:
                raise RuleError("Нет утверждения экономиста: загрузите скан подписанного листа на странице заявки.")
        if (req["stage_code"], to_code) == (5, 6):
            await c.execute("INSERT INTO approval(request_id, kind, by_user) VALUES (%s, 'подготовка', %s)", (rid, user["id"]))
        if (req["stage_code"], to_code) == (6, 7):
            cur = await c.execute("SELECT count(*) AS n FROM document WHERE request_id = %s AND section = '06_программы'", (rid,))
            if (await cur.fetchone())["n"] == 0:
                raise RuleError("В 06_программы нет ни одной программы.")
            await c.execute("INSERT INTO approval(request_id, kind, by_user) VALUES (%s, 'программа проверена', %s)", (rid, user["id"]))
        cur = await c.execute("SELECT turn_role FROM stage WHERE code = %s", (to_code,))
        turn = (await cur.fetchone())["turn_role"]
        await c.execute(
            "UPDATE request SET stage_code = %s, turn_role = %s, waiting_for = NULL, stage_since = current_date, todo = %s WHERE id = %s",
            (to_code, turn, DEFAULT_TODO.get(to_code), rid))
        what = f"этап {req['stage_code']} → {to_code} («{t['trigger_phrase']}»)" + (f": {comment}" if comment else "")
        await history(rid, user, what, to_code, via, c)
    return await get_request(number)


async def set_waiting(user: dict, number: str, waiting_for: str, todo: str | None = None) -> dict:
    """Ход у клиента или у экономиста (бумага): «КП отправлено», «лист у экономиста»."""
    req = await get_request(number)
    async with db.conn(user["login"]) as c:
        await c.execute("UPDATE request SET turn_role = NULL, waiting_for = %s, todo = coalesce(%s, todo) WHERE id = %s",
                        (waiting_for, todo, req["id"]))
        await history(req["id"], user, f"ждём: {waiting_for}", None, "claude", c)
    return await get_request(number)


async def resume_turn(user: dict, number: str, note: str) -> dict:
    """Ход вернулся к нам (клиент ответил, экономист вернул лист)."""
    req = await get_request(number)
    async with db.conn(user["login"]) as c:
        await c.execute("UPDATE request SET turn_role = (SELECT turn_role FROM stage WHERE code = %s), waiting_for = NULL WHERE id = %s",
                        (req["stage_code"], req["id"]))
        await history(req["id"], user, note, None, "claude", c)
    return await get_request(number)


# ---------------------------------------------------------------- файлы
def _safe_name(name: str) -> str:
    name = Path(name).name.strip().replace(" ", "_")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    return name or "файл"


def extract_text(data: bytes, file_name: str, mime: str | None) -> str | None:
    ext = Path(file_name).suffix.lower()
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(data))
            return "\n\n".join((p.extract_text() or "") for p in reader.pages)[:200_000]
        if ext in TEXT_EXT or (mime or "").startswith("text/"):
            for enc in ("utf-8", "cp1251"):
                try:
                    return data.decode(enc)[:200_000]
                except UnicodeDecodeError:
                    continue
    except Exception as e:  # повреждённый PDF и т.п. не должен ломать загрузку
        return f"[текст не извлечён: {e}]"
    return None


async def save_document(user: dict, number: str, section: str, file_name: str, data: bytes,
                        kind: str | None = None, via: str = "claude") -> dict:
    if section not in SECTIONS:
        raise RuleError(f"Раздела «{section}» нет. Разделы: {', '.join(SECTIONS)}.")
    req = await get_request(number)
    file_name = _safe_name(file_name)
    mime = mimetypes.guess_type(file_name)[0]
    async with db.conn(user["login"]) as c:
        cur = await c.execute(
            "SELECT coalesce(max(version), 0) + 1 AS v FROM document WHERE request_id = %s AND section = %s AND file_name = %s",
            (req["id"], section, file_name))
        v = (await cur.fetchone())["v"]
        stem, ext = Path(file_name).stem, Path(file_name).suffix
        disk_name = file_name if v == 1 else f"{stem}_v{v}{ext}"
        rel = Path(req["number"]) / section / disk_name
        path = FILES_DIR / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise RuleError(f"Файл {rel} уже есть на диске, перезапись запрещена.")
        path.write_bytes(data)
        cur = await c.execute(
            "INSERT INTO document(request_id, section, kind, file_name, version, storage_path, size_bytes, sha256, mime, "
            "text_extract, uploaded_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id, file_name, version, storage_path",
            (req["id"], section, kind, file_name, v, str(rel), len(data), hashlib.sha256(data).hexdigest(), mime,
             extract_text(data, file_name, mime), user["id"]))
        doc = await cur.fetchone()
        await history(req["id"], user, f"файл {section}/{disk_name}", None, via, c)
    return doc


async def list_documents(number: str) -> list[dict]:
    req = await get_request(number)
    return await db.fetch(
        "SELECT d.id, d.section, d.file_name, d.version, d.storage_path, d.size_bytes, d.kind, d.uploaded_at, u.full_name AS who "
        "FROM document d LEFT JOIN app_user u ON u.id = d.uploaded_by WHERE d.request_id = %s ORDER BY d.section, d.file_name, d.version",
        req["id"])


async def get_document(doc_id: int) -> dict:
    d = await db.fetch_one("SELECT d.*, r.number FROM document d JOIN request r ON r.id = d.request_id WHERE d.id = %s", doc_id)
    if d is None:
        raise RuleError(f"Файла №{doc_id} нет.")
    return d


def document_path(d: dict) -> Path:
    return FILES_DIR / d["storage_path"]


# ---------------------------------------------------------------- сводка «мои задачи»
def _role_of(user: dict) -> str:
    return user["role"]


async def my_tasks(user: dict, role: str | None = None, training: bool = False) -> str:
    """Утренняя сводка по правилу 13. Только чтение. training=True — только учебные заявки (У-NNN)."""
    role = role or _role_of(user)
    if training:
        rows = await db.fetch("SELECT * FROM v_request_status WHERE \"Учебная\" ORDER BY \"Срок клиента\" NULLS LAST, \"На этапе с\"")
    else:
        rows = await db.fetch("SELECT * FROM v_request_status WHERE NOT \"Учебная\" ORDER BY \"Срок клиента\" NULLS LAST, \"На этапе с\"")
    reminders = await db.fetch("SELECT * FROM v_reminders_due WHERE \"Кому\" = %s OR %s", role if role != "куратор" else "менеджер", role == "куратор")
    out = [f"# {'Учебная сводка' if training else 'Сводка'} на {date.today():%d.%m.%Y} — {role}"]

    mine = rows if role == "куратор" else [r for r in rows if r["Чей ход"] == role]
    if mine:
        out.append("\n## Мои задачи" if role != "куратор" else "\n## Все заявки в работе")
        out.append("| Заявка | Деталь | Этап | Раб. дней | Что сделать | Срок клиента |\n|---|---|---|---|---|---|")
        for r in mine:
            out.append(f"| {r['Заявка']} | {r['Деталь']} | {r['Этап №']} — {r['Этап']} | {r['Раб. дней на этапе']} | "
                       f"{r['Что сделать'] or ''} | {r['Срок клиента'] or ''} |")
    stuck = [r for r in rows if r["Застряла"]]
    if stuck:
        out.append("\n## Застряли (больше 3 рабочих дней на этапе)")
        out += [f"- {r['Заявка']} {r['Деталь']}: этап {r['Этап №']}, {r['Раб. дней на этапе']} дн., ход: {r['Чей ход'] or r['Ждём']}" for r in stuck]
    hot = [r for r in rows if r["Срок горит"]]
    if hot:
        out.append("\n## Сроки (меньше 10 рабочих дней, а заявка ещё не в производстве)")
        out += [f"- {r['Заявка']} {r['Деталь']}: срок {r['Срок клиента']}, этап {r['Этап №']}" for r in hot]
    if reminders:
        out.append("\n## Напоминания на сегодня")
        out += [f"- {'ПРОСРОЧЕНО ' if m['Просрочено'] else ''}{m['Когда']:%d.%m}: {m['Заявка'] or ''} {m['Текст']} (id {m['id']})" for m in reminders]
    waiting = [r for r in rows if r["Чей ход"] != role and role != "куратор" and (r["Чей ход"] or r["Ждём"])]
    if waiting:
        out.append("\n## Ждём от других")
        out += [f"- {r['Заявка']} {r['Деталь']}: ход — {r['Чей ход'] or 'клиент/экономист'}{', ждём: ' + r['Ждём'] if r['Ждём'] else ''}" for r in waiting]
    if len(out) == 1:
        out.append("\nЗадач нет.")
    return "\n".join(out)
