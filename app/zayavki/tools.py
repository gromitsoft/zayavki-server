"""Команды коннектора «Заявки» для Claude (MCP)."""
from datetime import date, datetime
from typing import Literal

import psycopg

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from . import db, logic, sheets
from .auth import Provider, current_user
from .config import PUBLIC_URL

INSTRUCTIONS = """\
Коннектор «Заявки» — база заявок металлообработки (этапы 1–8: Новая, Оценка технолога, Расчёт экономиста, КП,
Подготовка производства, Программа и наладка, Изготовление, Отчёт). Сервер знает, кто вошёл и в какой роли
(менеджер по продажам, технолог, куратор); роль у сотрудника не спрашивай, смотри её в ответе moi_zadachi.

Правила:
1. Этап переводи (perevesti_etap) только когда сотрудник явно сказал «передай технологу», «утверждаю»,
   «клиент согласовал», «изготовлено» и т. п. Сам не утверждай. Сервер проверит роль и условия.
2. Каждое число — с источником: строка справочника (spravochnik), пример расчёта, паспорт станка, чертёж,
   письмо или слова сотрудника. Если данных нет — посчитай сам (Tо по режимам резания, Tшт и Tп-з по переходам,
   режимы — по каталогу производителя инструмента) или найди в интернете (каталоги, цены поставщиков, свойства
   материалов). Такое число помечай в источнике «расчёт Claude, проверить» или «интернет: <сайт>, проверить»
   и в ответе перечисли их отдельным списком «Проверить технологу». Без утверждения технолога и экономиста
   эти числа в КП не идут. Ставки норма-часа, накладные и маржу не придумывай никогда — это экономист.
3. Не считай цену при неполной заявке: сначала вопросы клиенту в 01_сводка (zapisat_dokument).
4. Цена материала старше 30 дней — предупреди.
5. Ничего не перезаписывается: повторная запись = новая версия, это делает сервер.
6. КП только после утверждения экономиста со сканом (сервер проверит). Ставки, накладные, маржу и скидки
   не меняй и не предлагай — это экономист; просьбу запиши замечанием (zamechanie).
7. Инструмент и оснастку оценивай уже на этапе 2; на этапе 5 сверяй и сообщай о расхождении больше 20%.
8. Никогда не отправляй письма клиентам и не передавай программу на станок.
9. Большие файлы (STEP, PDF чертежей, сканы) сотрудник загружает на веб-странице заявки: дай ссылку из ответа.
10. По станкам есть библиотека (dokumenty_stankov): паспорта, руководства, фото шильдиков и стоек, оснастка,
    постпроцессоры SolidCAM, примеры УП и эталон стиля УП. Проверяя программу технолога, сверяйся с эталоном стиля
    и примерами; отвечая про возможности станка — с паспортом, и называй документ как источник.
11. Примеры расчётов реальных деталей (dokumenty_stankov, kategoriya="примеры_расчётов"): техпроцесс, инструмент,
    нормы Tо/Tшт/Tп-з по операциям, калькуляция и УП. При оценке новой детали найди похожую (тип, материал, станки)
    и опирайся на её нормы времени, называя пример как источник. Денежные суммы из примеров (руб, «нормо-час 3500»)
    НЕ переносить: ставки и цены — только из справочника станков и от экономиста.
12. Все деньги — в условных единицах (у.е.): норма-час, материал, инструмент, себестоимость, цена в КП.
    Цену из интернета или из письма в другой валюте не пересчитывай сам — запиши как есть с пометкой «перевести в у.е.».
Отвечай коротко, по-русски: сначала итог, потом таблица, потом что проверить. В конце одной строкой: что изменилось
в статусе и чей теперь ход.
"""

mcp = MCPServer(
    name="Заявки",
    instructions=INSTRUCTIONS,
    auth_server_provider=Provider(),
    auth=AuthSettings(
        issuer_url=PUBLIC_URL,
        resource_server_url=f"{PUBLIC_URL}/mcp",
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    ),
)


def _link(number: str) -> str:
    return f"{PUBLIC_URL}/z/{number}"


async def _user():
    try:
        return await current_user()
    except PermissionError as e:
        raise ToolError(str(e))


def _rule(fn):
    """Нарушение правила процесса возвращаем Claude понятным текстом."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        try:
            return await fn(*a, **kw)
        except logic.RuleError as e:
            raise ToolError(str(e))
        except psycopg.Error as e:  # ошибка базы — отдаём Claude понятный текст, а не пустую ошибку
            diag = getattr(e, "diag", None)
            detail = getattr(diag, "message_detail", None) if diag else None
            raise ToolError(f"Сервер не смог записать данные: {str(e).splitlines()[0]}" + (f" ({detail})" if detail else "")
                            + ". Ничего не записано, можно исправить и повторить.")
    return wrapper


def _status(r: dict) -> str:
    turn = r["turn_role"] or f"ждём: {r['waiting_for'] or '—'}"
    return (f"| Заявка | {r['number']} {r['part_name']}{', ' + r['quantity'] if r['quantity'] else ''} |\n|---|---|\n"
            f"| Заказчик | {r['customer']} |\n| Этап | {r['stage_code']} — {r['stage_name']} |\n| Чей ход | {turn} |\n"
            f"| На этапе с | {r['stage_since']:%d.%m.%Y} |\n| Что сделать | {r['todo'] or ''} |\n"
            f"| Срок клиента | {r['client_due'] or r['client_due_text'] or ''} |\n| Страница | {_link(r['number'])} |")


# ------------------------------------------------------------------ чтение
@mcp.tool(structured_output=False)
async def moi_zadachi(uchebnye: bool = False) -> str:
    """Утренняя сводка «Что у меня сегодня?» для вошедшего сотрудника: мои задачи, застрявшие заявки, горящие сроки,
    напоминания на сегодня, чего ждём от других. Только чтение. uchebnye=True — только учебные заявки У-NNN (учебный проект)."""
    u = await _user()
    return f"Вы: {u['full_name']}, роль: {u['role']}.\n\n" + await logic.my_tasks(u, training=uchebnye)


@mcp.tool(structured_output=False)
@_rule
async def zayavka(nomer: str) -> str:
    """Всё по одной заявке: статус, история, файлы, оценка технолога, утверждения. nomer — например 2026-004 или У-001."""
    await _user()
    r = await logic.get_request(nomer)
    hist = await db.fetch("SELECT h.at, h.stage_code, h.role, h.what FROM request_history h WHERE request_id = %s ORDER BY h.id", r["id"])
    docs = await logic.list_documents(nomer)
    ops = await db.fetch("SELECT * FROM estimate_op WHERE request_id = %s ORDER BY estimate_ver, part NULLS FIRST, op_no", r["id"])
    mats = await db.fetch("SELECT * FROM estimate_material WHERE request_id = %s ORDER BY estimate_ver", r["id"])
    tools = await db.fetch("SELECT * FROM request_tool WHERE request_id = %s ORDER BY phase, id", r["id"])
    appr = await db.fetch("SELECT a.*, u.full_name FROM approval a LEFT JOIN app_user u ON u.id = a.by_user WHERE request_id = %s", r["id"])
    out = [f"# Заявка {r['number']}", _status(r), "\n## История"]
    out += [f"- {h['at']:%d.%m.%Y %H:%M} · этап {h['stage_code']} · {h['role'] or ''} · {h['what']}" for h in hist]
    out.append("\n## Файлы (id · раздел/имя · версия)")
    out += [f"- {d['id']} · {d['section']}/{d['file_name']} · v{d['version']} · {d['size_bytes'] or 0} байт" for d in docs] or ["- нет"]
    if ops:
        out.append("\n## Оценка технолога\n| v | Оп. | Операция | Станок | Тпз, мин | Тшт, мин | Источник |\n|---|---|---|---|---|---|---|")
        out += [f"| {o['estimate_ver']} | {o['op_no']} | {(o['part'] + ': ') if o['part'] else ''}{o['operation']} | {o['machine_code'] or ''} | {o['setup_min'] or ''} | "
                f"{o['piece_min'] or ''} | {o['source']} |" for o in ops]
    if mats:
        out.append("\n## Материал")
        out += [f"- v{m['estimate_ver']}: {m['description']}, {m['kg_per_piece']} кг/шт ({m['source']})" for m in mats]
    if tools:
        out.append("\n## Инструмент и оснастка")
        out += [f"- {t['phase']}: {t['tool_code'] or ''} {t['description'] or ''} — {t['action'] or ''}, {t['cost'] or ''} ({t['source']})" for t in tools]
    if appr:
        out.append("\n## Утверждения")
        out += [f"- {a['kind']}: {a['at']:%d.%m.%Y}, {a['full_name'] or ''} {a['signed_by'] or ''} {a['price_text'] or ''} {a['due_text'] or ''}" for a in appr]
    return "\n".join(out)


@mcp.tool(structured_output=False)
async def spisok_zayavok(vklyuchaya_zakrytye: bool = False, uchebnye: bool = False) -> str:
    """Список заявок: номер, деталь, заказчик, этап, чей ход. По умолчанию только рабочие и не закрытые."""
    await _user()
    rows = await db.fetch(
        "SELECT r.number, r.part_name, c.name AS customer, r.stage_code, s.name AS stage, r.turn_role, r.waiting_for "
        "FROM request r JOIN customer c ON c.id = r.customer_id JOIN stage s ON s.code = r.stage_code "
        "WHERE (%s OR r.stage_code < 90) AND r.is_training = %s ORDER BY r.number", vklyuchaya_zakrytye, uchebnye)
    if not rows:
        return "Заявок нет."
    return "| Заявка | Деталь | Заказчик | Этап | Чей ход |\n|---|---|---|---|---|\n" + "\n".join(
        f"| {r['number']} | {r['part_name']} | {r['customer']} | {r['stage_code']} — {r['stage']} | {r['turn_role'] or 'ждём: ' + (r['waiting_for'] or '')} |"
        for r in rows)


@mcp.tool(structured_output=False)
@_rule
async def prochitat_fayl(file_id: int, stranicy_kartinkoy: int = 0) -> list:
    """Прочитать файл заявки по id (id есть в ответе zayavka). Возвращает текст (PDF, письмо, УП, DXF).
    stranicy_kartinkoy — сколько первых страниц PDF или картинку чертежа показать изображением (0–3),
    нужно для чертежей без текстового слоя: размеры, допуски, шероховатость."""
    await _user()
    d = await logic.get_document(file_id)
    path = logic.document_path(d)
    out: list = [f"Файл {d['number']}/{d['section']}/{d['file_name']} v{d['version']}, {d['size_bytes']} байт."]
    if d["text_extract"]:
        out.append(d["text_extract"][:60_000])
    n = max(0, min(stranicy_kartinkoy, 3))
    ext = path.suffix.lower()
    if n and ext == ".pdf":
        import io

        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(path))
        for i in range(min(n, len(pdf))):
            img = pdf[i].render(scale=2).to_pil()
            img.thumbnail((2000, 2000))
            bio = io.BytesIO()
            img.save(bio, format="PNG")
            out.append(Image(data=bio.getvalue(), format="png"))
    elif n and ext in (".png", ".jpg", ".jpeg", ".webp"):
        out.append(Image(path=path))
    if len(out) == 1:
        out.append(f"Текста нет (например, STEP или скан). Скачать: {_link(d['number'])}")
    return out


@mcp.tool(structured_output=False)
async def spravochnik(
    nazvanie: Literal["станки", "материалы", "нормы_времени", "ставки", "инструмент", "постпроцессоры"],
    poisk: str | None = None,
) -> str:
    """Справочники (только чтение). poisk — фильтр по тексту (код станка, марка, тип инструмента)."""
    await _user()
    q = {
        "станки": "SELECT code, name, model, type, cnc, status, rate_per_hour, rate_unit, capabilities, specs, updated_at, source FROM machine",
        "материалы": "SELECT grade, standard, density, assortment, price, currency, supplier, price_date, source FROM material",
        "нормы_времени": "SELECT operation, machine_code, setup_min, piece_min, comment, source FROM time_norm",
        "ставки": "SELECT key, value, unit, decided_by, updated_at, source FROM rate_param",
        "инструмент": "SELECT code, kind, description, for_machines, size_mm, life_min, in_stock, price, currency, lead_days, location FROM tool",
        "постпроцессоры": "SELECT machine_code, mode, gpp_file, controller, vmid, output_notes, mismatches FROM postprocessor",
    }[nazvanie]
    rows = await db.fetch(q)
    if poisk:
        p = poisk.lower()
        rows = [r for r in rows if p in " ".join(str(v) for v in r.values()).lower()]
    if not rows:
        return f"В справочнике «{nazvanie}» ничего не найдено."
    out = [f"Справочник «{nazvanie}», строк: {len(rows)}. Ссылайтесь на него как на источник."]
    for r in rows:
        if nazvanie == "материалы" and r.get("price_date") and (date.today() - r["price_date"]).days > 30:
            r = {**r, "ВНИМАНИЕ": "цена старше 30 дней"}
        out.append("- " + "; ".join(f"{k}: {v}" for k, v in r.items() if v not in (None, "", {})))
    return "\n".join(out)


# ------------------------------------------------------------------ запись
@mcp.tool(structured_output=False)
@_rule
async def novaya_zayavka(zakazchik: str, detal: str, kolichestvo: str | None = None, material: str | None = None,
                         srok_klienta: date | None = None, srok_klienta_tekstom: str | None = None,
                         uchebnaya: bool = False) -> str:
    """Завести новую заявку (менеджер по продажам). Номер ГГГГ-NNN выдаёт сервер (учебные — У-NNN).
    Потом: письмо и вложения сотрудник загружает на странице заявки, сводку пишет zapisat_dokument в 01_сводка."""
    u = await _user()
    r = await logic.create_request(u, zakazchik, detal, kolichestvo, material, srok_klienta, srok_klienta_tekstom, uchebnaya)
    r = await logic.get_request(r["number"])
    return f"Заявка {r['number']} создана.\n\n{_status(r)}\n\nЗагрузить письмо и чертежи: {_link(r['number'])}"


@mcp.tool(structured_output=False)
@_rule
async def zapisat_dokument(nomer: str, razdel: Literal["01_сводка", "02_оценка", "03_расчёт", "04_КП", "05_техкарта", "06_программы", "07_отчёт"],
                           imya_fayla: str, tekst: str) -> str:
    """Сохранить текстовый документ в раздел заявки: сводку, вопросы клиенту, оценку, техкарту, разбор или текст УП (.nc),
    лист наладки, отчёт. Если файл с таким именем есть, сервер сохранит новую версию _v2, _v3."""
    u = await _user()
    d = await logic.save_document(u, nomer, razdel, imya_fayla, tekst.encode("utf-8"))
    return f"Сохранено: {d['storage_path']} (id {d['id']}, версия {d['version']})."


class Operaciya(BaseModel):
    detal: str | None = Field(None, description="какая деталь, если в заявке несколько позиций (Муфта DN20, Сгон DN20…)")
    nomer_operacii: str = Field(description="005, 010, … — в пределах детали")
    operaciya: str
    stanok: str | None = Field(None, description="код станка из справочника: Т-1, Ф-1, П-1…")
    tpz_min: float | None = Field(None, description="подготовительно-заключительное время на партию, мин")
    tsht_min: float | None = Field(None, description="штучное время, мин")
    istochnik: str = Field(description="откуда цифра: строка справочника норм, слова технолога, расчёт")
    primechanie: str | None = None


class Material(BaseModel):
    opisanie: str = Field(description="круг Ø65 Сталь 45, L=82 мм")
    marka: str | None = Field(None, description="марка как в справочнике материалов, для цены")
    kg_na_detal: float
    istochnik: str


class Instrument(BaseModel):
    kod: str | None = Field(None, description="код из справочника инструмента, если есть")
    opisanie: str | None = None
    deystvie: Literal["есть", "купить", "изготовить"]
    stoimost: float | None = None
    istochnik: str


@mcp.tool(structured_output=False)
@_rule
async def zapisat_otsenku(nomer: str, operacii: list[Operaciya], material: list[Material] | None = None,
                          instrument: list[Instrument] | None = None, etap: Literal["предварительно", "подготовка"] = "предварительно") -> str:
    """Записать оценку технолога (этап 2) или инструмент под партию (этап 5, etap='подготовка').
    Каждая запись — новая версия оценки, старая сохраняется. Делает технолог; перевод этапа — отдельно, после «утверждаю»."""
    u = await _user()
    if u["role"] not in ("технолог", "куратор"):
        raise ToolError("Оценку записывает технолог.")
    r = await logic.get_request(nomer)
    codes = {m["code"] for m in await db.fetch("SELECT code FROM machine")}
    bad = sorted({o.stanok for o in operacii if o.stanok and o.stanok.strip() not in codes})
    if bad:
        raise ToolError(f"Нет таких станков в справочнике: {', '.join(bad)}. Указывай код станка: {', '.join(sorted(codes))}.")
    seen = set()
    for o in operacii:
        key = ((o.detal or "").strip().lower(), o.nomer_operacii.strip())
        if key in seen:
            raise ToolError(f"Операция {o.nomer_operacii} повторяется{' у детали ' + o.detal if o.detal else ''}. "
                            "Если в заявке несколько деталей — заполни поле detal у каждой операции.")
        seen.add(key)
    tool_codes = {t["code"] for t in await db.fetch("SELECT code FROM tool")}
    async with db.conn(u["login"]) as c:
        ver = 1
        if operacii:
            cur = await c.execute("SELECT coalesce(max(estimate_ver),0)+1 AS v FROM estimate_op WHERE request_id = %s", (r["id"],))
            ver = (await cur.fetchone())["v"]
            for o in operacii:
                await c.execute(
                    "INSERT INTO estimate_op(request_id, estimate_ver, part, op_no, operation, machine_code, setup_min, piece_min, source, note) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (r["id"], ver, (o.detal or "").strip() or None, o.nomer_operacii.strip(), o.operaciya,
                     o.stanok.strip() if o.stanok else None, o.tpz_min, o.tsht_min, o.istochnik, o.primechanie))
        for m in material or []:
            cur = await c.execute("SELECT id FROM material WHERE lower(grade) = lower(%s) ORDER BY price_date DESC NULLS LAST LIMIT 1", (m.marka or "",))
            mid = await cur.fetchone()
            await c.execute("INSERT INTO estimate_material(request_id, estimate_ver, material_id, description, kg_per_piece, source) "
                            "VALUES (%s,%s,%s,%s,%s,%s)", (r["id"], ver, mid["id"] if mid else None, m.opisanie, m.kg_na_detal, m.istochnik))
        for t in instrument or []:
            if t.kod and t.kod not in tool_codes:  # позиции нет в справочнике — сохраняем как описание
                t = t.model_copy(update={"opisanie": f"{t.kod} {t.opisanie or ''}".strip(), "kod": None})
            await c.execute("INSERT INTO request_tool(request_id, phase, tool_code, description, action, cost, source) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                            (r["id"], etap, t.kod, t.opisanie, t.deystvie, t.stoimost, t.istochnik))
        await logic.history(r["id"], u, f"оценка v{ver}: операций {len(operacii)}, материал {len(material or [])}, инструмент {len(instrument or [])}", None, "claude", c)
    msg = f"Оценка записана, версия {ver}."
    if etap == "подготовка":
        pre = await db.fetch_one("SELECT coalesce(sum(cost),0) AS s FROM request_tool WHERE request_id = %s AND phase = 'предварительно'", r["id"])
        now = await db.fetch_one("SELECT coalesce(sum(cost),0) AS s FROM request_tool WHERE request_id = %s AND phase = 'подготовка'", r["id"])
        if pre["s"] and abs(float(now["s"]) - float(pre["s"])) / float(pre["s"]) > 0.2:
            msg += f" ВНИМАНИЕ: инструмент под партию {now['s']} против предварительной оценки {pre['s']} — расхождение больше 20%."
    return msg


@mcp.tool(structured_output=False)
@_rule
async def perevesti_etap(nomer: str, na_etap: int, kommentariy: str | None = None) -> str:
    """Перевести заявку на другой этап — только после явных слов сотрудника. Переходы: 1→2 «передай технологу» (менеджер),
    2→3 «утверждаю» (технолог), 2→1 вернуть менеджеру, 3→4 скан подписи экономиста загружен (менеджер),
    4→5 «клиент согласовал» (менеджер), 5→6 «утверждаю» (технолог), 6→7 «утверждаю, программа проверена» (технолог),
    7→8 «изготовлено» (технолог), 8→90 закрыть (менеджер), 1–4→99 отказ (менеджер)."""
    u = await _user()
    r = await logic.transition(u, nomer, na_etap, kommentariy)
    return f"Готово.\n\n{_status(r)}"


@mcp.tool(structured_output=False)
@_rule
async def zhdem(nomer: str, chego_zhdem: str) -> str:
    """Ход ушёл из команды: «КП отправлено» → ждём ответа клиента; «лист у экономиста» → ждём подпись; вопросы клиенту отправлены."""
    u = await _user()
    r = await logic.set_waiting(u, nomer, chego_zhdem)
    return _status(r)


@mcp.tool(structured_output=False)
@_rule
async def vernut_hod(nomer: str, chto_proizoshlo: str) -> str:
    """Ход вернулся к нам на том же этапе: клиент ответил на вопросы, экономист вернул лист с замечаниями."""
    u = await _user()
    r = await logic.resume_turn(u, nomer, chto_proizoshlo)
    return _status(r)


@mcp.tool(structured_output=False)
@_rule
async def list_ekonomista(nomer: str, partii: list[int]) -> str:
    """Собрать лист экономиста (Excel + PDF на печать) по последней оценке технолога. partii — размеры партий,
    например [50, 100]: по листу на каждую. Графы экономиста пустые. Делает менеджер по продажам на этапе 3."""
    u = await _user()
    r = await logic.get_request(nomer)
    if r["stage_code"] != 3 and u["role"] != "куратор":
        raise ToolError(f"Лист экономиста готовится на этапе 3, а заявка на этапе {r['stage_code']}.")
    d = await sheets.collect(r["number"])
    if not d["ops"]:
        raise ToolError("Нет оценки технолога.")
    calcs = [sheets.compute(d, q) for q in partii]
    x = await logic.save_document(u, nomer, "03_расчёт", f"лист_экономиста_{r['number']}.xlsx", sheets.build_xlsx(d, calcs), "лист_экономиста")
    p = await logic.save_document(u, nomer, "03_расчёт", f"лист_экономиста_{r['number']}.pdf", sheets.build_pdf(d, calcs), "лист_экономиста")
    lines = [f"Лист готов: {x['storage_path']}, {p['storage_path']}. Распечатать: {_link(r['number'])}",
             "| Партия | Работа, у.е. | Материал, у.е. | Инструмент, у.е. | Прямые затраты, у.е. |\n|---|---|---|---|---|"]
    lines += [f"| {c['qty']} | {c['labour']:,.2f} | {c['mat_total']:,.2f} | {c['tool_total']:,.2f} | {c['direct']:,.2f} |" for c in calcs]
    warns = sorted({w for c in calcs for w in c["warn"]})
    if warns:
        lines.append("Проверить: " + "; ".join(warns))
    lines.append("Все суммы в у.е.; прямые затраты без накладных и прибыли. Накладные, прибыль, цену и срок вписывает экономист.")
    return "\n".join(lines)


@mcp.tool(structured_output=False)
@_rule
async def zapisat_kp(nomer: str, tekst_kp: str, pismo_klientu: str | None = None) -> str:
    """Сохранить КП и черновик письма клиенту в 04_КП. Сервер разрешит только при утверждении экономиста со сканом.
    Цена и срок — строго как вписал экономист (видны в zayavka → Утверждения). Письмо сотрудник отправляет сам."""
    u = await _user()
    r = await logic.get_request(nomer)
    ok = await db.fetch_one("SELECT price_text, due_text FROM approval WHERE request_id = %s AND kind = 'экономист' ORDER BY at DESC LIMIT 1", r["id"])
    if ok is None:
        raise ToolError("КП нельзя: нет утверждения экономиста со сканом подписи.")
    k = await logic.save_document(u, nomer, "04_КП", f"КП_{r['number']}.md", tekst_kp.encode(), "КП")
    out = [f"КП сохранено: {k['storage_path']}"]
    if pismo_klientu:
        p = await logic.save_document(u, nomer, "04_КП", "письмо_клиенту.txt", pismo_klientu.encode(), "письмо")
        out.append(f"Письмо: {p['storage_path']}")
    out.append(f"Экономист утвердил: цена {ok['price_text'] or '—'}, срок {ok['due_text'] or '—'}. Сверьте с текстом КП.")
    return "\n".join(out)


@mcp.tool(structured_output=False)
@_rule
async def zhurnal_izgotovleniya(nomer: str, operaciya: str | None = None, stanok: str | None = None, fakt_chasov: float | None = None,
                                godnyh: int | None = None, brak: int | None = None, primechanie: str | None = None,
                                data: date | None = None) -> str:
    """Строка журнала изготовления (этап 7): факт часов, годные, брак, отклонения."""
    u = await _user()
    r = await logic.get_request(nomer)
    await db.fetch("INSERT INTO production_log(request_id, day, op_no, machine_code, hours_fact, good_qty, scrap_qty, note, by_user) "
                   "VALUES (%s, coalesce(%s, current_date), %s,%s,%s,%s,%s,%s,%s)",
                   r["id"], data, operaciya, stanok, fakt_chasov, godnyh, brak, primechanie, u["id"])
    tot = await db.fetch_one("SELECT sum(hours_fact) h, sum(good_qty) g, sum(scrap_qty) b FROM production_log WHERE request_id = %s", r["id"])
    return f"Записано. Всего по заявке: {tot['h'] or 0} ч, годных {tot['g'] or 0}, брак {tot['b'] or 0}."


@mcp.tool(structured_output=False)
@_rule
async def napomnit(kogda: date, tekst: str, nomer: str | None = None,
                   komu: Literal["менеджер", "технолог", "куратор"] | None = None) -> str:
    """Напоминание на дату (правило 11). «Через 2 рабочих дня» посчитай по рабочим дням сам. По умолчанию — себе."""
    u = await _user()
    rid = (await logic.get_request(nomer))["id"] if nomer else None
    row = await db.fetch_one("INSERT INTO reminder(for_role, remind_on, request_id, text, created_by) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                             komu or u["role"], kogda, rid, tekst, u["id"])
    return f"Напомню {kogda:%d.%m.%Y} (id {row['id']})."


@mcp.tool(structured_output=False)
async def napominanie_sdelano(id_napominaniya: int) -> str:
    """Снять напоминание — только когда сотрудник сказал «сделано» или «убери напоминание»."""
    await _user()
    r = await db.fetch_one("UPDATE reminder SET status = 'сделано', done_at = now() WHERE id = %s RETURNING id", id_napominaniya)
    return "Снято." if r else "Такого напоминания нет."


@mcp.tool(structured_output=False)
@_rule
async def zamechanie(tekst: str, nomer: str | None = None) -> str:
    """Записать замечание сотрудника куратору («запиши замечание: …»), в том числе просьбы изменить ставку или норму."""
    u = await _user()
    rid = (await logic.get_request(nomer))["id"] if nomer else None
    await db.fetch("INSERT INTO remark(user_id, role, request_id, text) VALUES (%s,%s,%s,%s)", u["id"], u["role"], rid, tekst)
    return "Замечание записано, куратор увидит его на странице."


# ------------------------------------------------------------------ библиотека по станкам
@mcp.tool(structured_output=False)
async def dokumenty_stankov(stanok: str | None = None, poisk: str | None = None,
                            kategoriya: Literal["документация", "оснастка", "стойки", "постпроцессоры", "программы", "примеры_расчётов", "справочник"] | None = None) -> str:
    """Список документов по станкам: паспорта, руководства (PDF), фото шильдиков и ТТХ, стойки, оснастка,
    постпроцессоры SolidCAM, примеры УП, эталон стиля УП, примеры расчётов реальных деталей. stanok — код (Т-1, Ф-1…); poisk — слово в имени или тексте."""
    await _user()
    sql = ("SELECT id, category, machine_codes, rel_path, size_bytes, pages, (text_extract IS NOT NULL AND length(text_extract) > 50) AS has_text "
           "FROM machine_doc WHERE true")
    args: list = []
    if stanok:
        sql += " AND (%s = ANY(machine_codes) OR machine_codes = '{}')"
        args.append(stanok.strip())
    if kategoriya:
        sql += " AND category = %s"
        args.append(kategoriya)
    if poisk:
        sql += " AND (rel_path ILIKE %s OR text_extract ILIKE %s)"
        args += [f"%{poisk}%", f"%{poisk}%"]
    rows = await db.fetch(sql + " ORDER BY category, rel_path", *args)
    if not rows:
        return "Ничего не найдено. Библиотека загружается командой manage import-docs."
    out = [f"Документов: {len(rows)}. Прочитать: prochitat_dokument_stanka(id). Скачать: {PUBLIC_URL}/stanki",
           "| id | Категория | Станки | Файл | Размер | Текст |", "|---|---|---|---|---|---|"]
    for r in rows:
        size = f"{(r['size_bytes'] or 0) // 1024} КБ" + (f", {r['pages']} стр." if r["pages"] else "")
        out.append(f"| {r['id']} | {r['category']} | {', '.join(r['machine_codes']) or 'общее'} | {r['rel_path']} | {size} | "
                   f"{'есть' if r['has_text'] else 'нет — смотреть картинкой'} |")
    return "\n".join(out)


@mcp.tool(structured_output=False)
async def prochitat_dokument_stanka(id_dokumenta: int, s_simvola: int = 0, stranicy_kartinkoy: int = 0, s_stranicy: int = 1) -> list:
    """Прочитать документ из библиотеки станков. Текст отдаётся кусками по 40 000 символов: следующий кусок — s_simvola.
    Фото (шильдик, ТТХ, экран стойки) приходит картинкой. Для PDF без текстового слоя или со схемами:
    stranicy_kartinkoy (до 3) страниц картинкой, начиная со страницы s_stranicy."""
    await _user()
    d = await db.fetch_one("SELECT * FROM machine_doc WHERE id = %s", id_dokumenta)
    if d is None:
        raise ToolError(f"Документа {id_dokumenta} нет.")
    from .machine_docs import LIB_DIR
    path = LIB_DIR / d["rel_path"]
    out: list = [f"{d['rel_path']} ({d['category']}; станки: {', '.join(d['machine_codes']) or 'общее'}"
                 + (f"; {d['pages']} стр." if d["pages"] else "") + ")"]
    text = d["text_extract"] or ""
    if text:
        chunk = text[s_simvola:s_simvola + 40_000]
        out.append(chunk)
        if s_simvola + 40_000 < len(text):
            out.append(f"[дальше есть ещё текст: s_simvola={s_simvola + 40_000}, всего {len(text)} символов]")
    ext = path.suffix.lower()
    import io

    from PIL import Image as PILImage

    def _png(img) -> Image:
        img.thumbnail((1800, 1800))
        bio = io.BytesIO()
        img.convert("RGB").save(bio, format="JPEG", quality=85)
        return Image(data=bio.getvalue(), format="jpeg")

    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        out.append(_png(PILImage.open(path)))
    elif ext == ".pdf" and stranicy_kartinkoy:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(path))
        start = max(1, s_stranicy) - 1
        for i in range(start, min(start + min(stranicy_kartinkoy, 3), len(pdf))):
            out.append(f"Страница {i + 1}:")
            out.append(_png(pdf[i].render(scale=2).to_pil()))
    if len(out) == 1:
        out.append(f"Текста нет (архив или бинарный файл). Скачать: {PUBLIC_URL}/stanki")
    return out
