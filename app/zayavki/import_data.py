"""Загрузка справочников из файлов в базу. Повторный запуск обновляет строки (по коду / марке / ключу).

ПАПКА может содержать (что найдётся, то и загрузится):
  станки.xlsx               лист «оборудование» + листы с ТТХ (по колонке «код») + лист «постпроцессоры»
  материалы.csv             марка;гост;плотность_кг_м3;сортамент;цена_тг_кг;поставщик;дата_цены;обновлено;кто;источник
  нормы_времени.csv         операция;станок;Тпз_мин_на_партию;комментарий;обновлено;кто;источник
  ставки.csv                параметр;значение;ед;кто_решает;обновлено;кто;источник
  инструмент.xlsx           лист «инструмент» (как справочники/инструмент_шаблон.xlsx), серые строки-примеры удалите
  инструмент_и_оснастка.csv код;наименование;тип;цена_тг;ресурс;на_складе;обновлено;кто;источник (учебный формат)
  станки.csv                учебный формат, если нет станки.xlsx
  справочники.xlsx          один файл с листами материалы, нормы_времени, ставки, инструмент (справочники/справочники.xlsx);
                            если он есть, CSV и инструмент.xlsx не нужны
"""
import csv
import json
import re
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook

from . import db

SPEC_SKIP = {"как_пользоваться", "оборудование", "вопросы", "постпроцессоры"}


def _num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return v
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(v).replace(" ", ""))
    return float(m.group().replace(",", ".")) if m else None


def _date(v):
    if v in (None, "", "?"):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _json_safe(d: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, (date, datetime)) else v) for k, v in d.items() if v not in (None, "")}


def _sheet_rows(ws):
    rows = list(ws.iter_rows(values_only=True))
    head = [str(h).strip() if h is not None else "" for h in rows[0]]
    for r in rows[1:]:
        if r and r[0] not in (None, ""):
            yield dict(zip(head, r))


def _csv(path: Path):
    with path.open(encoding="utf-8-sig") as f:
        yield from csv.DictReader(f, delimiter=";")


async def import_machines_xlsx(c, path: Path):
    wb = load_workbook(path, data_only=True)
    specs: dict[str, dict] = {}
    for name in wb.sheetnames:
        if name in SPEC_SKIP:
            continue
        for r in _sheet_rows(wb[name]):
            code = str(r.get("код", "")).strip()
            if code:
                specs.setdefault(code, {})[name] = _json_safe({k: v for k, v in r.items() if k != "код"})
    n = 0
    for r in _sheet_rows(wb["оборудование"]):
        code = str(r["код"]).strip()
        rate_raw = r.get("норма_час, у.е./ч", r.get("норма_час, усл. ед./ч"))
        sp = specs.get(code, {})
        if isinstance(rate_raw, str):
            sp["норма_час_примечание"] = rate_raw
        await c.execute(
            "INSERT INTO machine(code, name, model, class, type, cnc, qty, status, rate_per_hour, capabilities, specs, docs_path, updated_at, updated_by, source) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (code) DO UPDATE SET name=EXCLUDED.name, model=EXCLUDED.model, "
            "class=EXCLUDED.class, type=EXCLUDED.type, cnc=EXCLUDED.cnc, qty=EXCLUDED.qty, status=EXCLUDED.status, rate_per_hour=COALESCE(machine.rate_per_hour, EXCLUDED.rate_per_hour), "
            "capabilities=EXCLUDED.capabilities, specs=EXCLUDED.specs, docs_path=EXCLUDED.docs_path, updated_at=EXCLUDED.updated_at, "
            "updated_by=EXCLUDED.updated_by, source=EXCLUDED.source",
            (code, r.get("наименование"), r.get("модель"), r.get("класс"), r.get("тип"), str(r.get("ЧПУ", "")).strip().lower() == "да",
             int(_num(r.get("кол-во")) or 1), r.get("статус"), _num(rate_raw), r.get("основные возможности (кратко)"), json.dumps(sp, ensure_ascii=False),
             r.get("документация"), _date(r.get("обновлено")), r.get("кто"), r.get("источник")))
        n += 1
    known = {row["code"] for row in await (await c.execute("SELECT code FROM machine")).fetchall()}
    p = 0
    if "постпроцессоры" in wb.sheetnames:
        await c.execute("DELETE FROM postprocessor")
        for r in _sheet_rows(wb["постпроцессоры"]):
            codes = [x for x in re.findall(r"[А-ЯЁA-Z]{1,2}-\d+", str(r["станок"])) if x in known] or [None]
            for code in codes:
                await c.execute("INSERT INTO postprocessor(machine_code, mode, gpp_file, controller, vmid, output_notes, mismatches, updated_at) "
                                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                                (code, r.get("режим"), r.get("файл постпроцессора (SolidCAM)"), r.get("стойка в ПП"), r.get("машина (vmid)"),
                                 r.get("что выводит"), r.get("расхождения с реальным станком"), _date(r.get("обновлено"))))
                p += 1
    print(f"станки: {n}, постпроцессоры: {p}")


async def import_machines_csv(c, path: Path):
    n = 0
    for r in _csv(path):
        await c.execute(
            "INSERT INTO machine(code, name, type, status, rate_per_hour, capabilities, specs, updated_at, updated_by, source) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (code) DO UPDATE SET name=EXCLUDED.name, rate_per_hour=COALESCE(machine.rate_per_hour, EXCLUDED.rate_per_hour), "
            "capabilities=EXCLUDED.capabilities, specs=EXCLUDED.specs, updated_at=EXCLUDED.updated_at, source=EXCLUDED.source",
            (r["код"], r["модель"], r["тип"], r["статус"], _num(r["стоимость_нормо_часа_тг"]), r["ходы_или_размеры"],
             json.dumps({"стойка": r["стойка"], "макс_обороты": r["макс_обороты"]}, ensure_ascii=False), _date(r["обновлено"]), r["кто"], r["источник"]))
        n += 1
    print(f"станки (csv): {n}")


async def import_materials(c, path: Path):
    n = 0
    for r in _csv(path):
        cur = await c.execute("SELECT id FROM material WHERE grade = %s AND coalesce(assortment,'') = coalesce(%s,'')", (r["марка"], r["сортамент"]))
        ex = await cur.fetchone()
        vals = (r["марка"], r["гост"], _num(r["плотность_кг_м3"]), r["сортамент"], _num(r["цена_тг_кг"]), "у.е.", r["поставщик"],
                _date(r["дата_цены"]), _date(r["обновлено"]), r["кто"], r["источник"])
        if ex:
            await c.execute("UPDATE material SET grade=%s, standard=%s, density=%s, assortment=%s, price=%s, currency=%s, supplier=%s, price_date=%s, "
                            "updated_at=%s, updated_by=%s, source=%s WHERE id=%s", vals + (ex["id"],))
        else:
            await c.execute("INSERT INTO material(grade, standard, density, assortment, price, currency, supplier, price_date, updated_at, updated_by, source) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals)
        n += 1
    print(f"материалы: {n}")


async def import_norms(c, path: Path):
    await c.execute("DELETE FROM time_norm")
    n = 0
    for r in _csv(path):
        await c.execute("INSERT INTO time_norm(operation, machine_code, setup_min, comment, updated_at, updated_by, source) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                        (r["операция"], r["станок"] or None, _num(r["Тпз_мин_на_партию"]), r["комментарий"], _date(r["обновлено"]), r["кто"], r["источник"]))
        n += 1
    print(f"нормы времени: {n}")


async def import_rates(c, path: Path):
    n = 0
    for r in _csv(path):
        await c.execute("INSERT INTO rate_param(key, value, unit, decided_by, updated_at, updated_by, source) VALUES (%s,%s,%s,'экономист',%s,%s,%s) "
                        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, unit=EXCLUDED.unit, updated_at=EXCLUDED.updated_at, "
                        "updated_by=EXCLUDED.updated_by, source=EXCLUDED.source",
                        (r["параметр"], r["значение"], r["ед"], _date(r["обновлено"]), r["кто"], r["источник"]))
        n += 1
    print(f"ставки: {n}")


async def import_tools_xlsx(c, path: Path):
    wb = load_workbook(path, data_only=True)
    n = 0
    for r in _sheet_rows(wb["инструмент"]):
        if _is_example(r.get("код")):
            continue
        extra = _json_safe({k: r.get(k) for k in ("производитель", "материал режущей части", "покрытие / сплав", "ap макс, мм", "рабочая длина / вылет, мм")})
        await c.execute(
            "INSERT INTO tool(code, kind, description, maker, article, for_machines, operation, size_mm, holder, iso_materials, vc, feed, life_min, edges, "
            "in_stock, min_stock, price, currency, supplier, lead_days, location, note, extra, updated_at, updated_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (code) DO UPDATE SET "
            "kind=EXCLUDED.kind, description=EXCLUDED.description, in_stock=EXCLUDED.in_stock, price=EXCLUDED.price, extra=EXCLUDED.extra, "
            "updated_at=EXCLUDED.updated_at, updated_by=EXCLUDED.updated_by",
            (str(r["код"]), r.get("тип"), r.get("обозначение ISO / описание"), r.get("производитель"), r.get("артикул"), r.get("для станков"),
             r.get("операция"), str(r.get("Ø или размер, мм") or ""), r.get("хвостовик / державка"), r.get("материалы ISO (P,M,K,N,S,H)"),
             _num(r.get("Vc, м/мин")), str(r.get("подача (fz мм/зуб или f мм/об)") or ""), _num(r.get("стойкость, мин")),
             _num(r.get("кол-во режущих кромок")), _num(r.get("в_наличии, шт")), _num(r.get("мин_остаток, шт")), _num(r.get("цена за шт")),
             r.get("валюта") or "у.е.", r.get("поставщик"), _num(r.get("срок_поставки, дн")), r.get("где хранится"), r.get("примечание"),
             json.dumps(extra, ensure_ascii=False), _date(r.get("обновлено")), r.get("кто")))
        n += 1
    print(f"инструмент: {n}")


async def import_tools_csv(c, path: Path):
    n = 0
    for r in _csv(path):
        await c.execute("INSERT INTO tool(code, kind, description, price, note, extra, updated_at, updated_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (code) DO UPDATE SET description=EXCLUDED.description, price=EXCLUDED.price, note=EXCLUDED.note, extra=EXCLUDED.extra",
                        (r["код"], r["тип"], r["наименование"], _num(r["цена_тг"]), r["ресурс"],
                         json.dumps({"на_складе": r["на_складе"], "источник": r["источник"]}, ensure_ascii=False), _date(r["обновлено"]), r["кто"]))
        n += 1
    print(f"инструмент (csv): {n}")


def _is_example(v) -> bool:
    return v is None or str(v).strip() == "" or str(v).strip().lower().startswith("пример")


async def import_reference_xlsx(c, path: Path):
    wb = load_workbook(path, data_only=True)
    if "материалы" in wb.sheetnames:
        n = 0
        for r in _sheet_rows(wb["материалы"]):
            if _is_example(r.get("марка")):
                continue
            grade, assort = str(r["марка"]).strip(), r.get("сортамент")
            cur = await c.execute("SELECT id FROM material WHERE grade = %s AND coalesce(assortment,'') = coalesce(%s,'')", (grade, assort))
            ex = await cur.fetchone()
            vals = (grade, r.get("ГОСТ"), _num(r.get("плотность, кг/м3")), assort, _num(r.get("цена за кг, у.е.", r.get("цена за кг, тенге"))), "у.е.",
                    r.get("поставщик"), _date(r.get("дата цены")), date.today(), r.get("кто заполнил"), r.get("источник"))
            if ex:
                await c.execute("UPDATE material SET grade=%s, standard=%s, density=%s, assortment=%s, price=%s, currency=%s, supplier=%s, "
                                "price_date=%s, updated_at=%s, updated_by=%s, source=%s WHERE id=%s", vals + (ex["id"],))
            else:
                await c.execute("INSERT INTO material(grade, standard, density, assortment, price, currency, supplier, price_date, updated_at, "
                                "updated_by, source) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals)
            n += 1
        print(f"материалы: {n}")
    if "нормы_времени" in wb.sheetnames:
        rows = [r for r in _sheet_rows(wb["нормы_времени"]) if not _is_example(r.get("операция"))]
        if rows:
            await c.execute("DELETE FROM time_norm")
        for r in rows:
            await c.execute("INSERT INTO time_norm(operation, machine_code, setup_min, piece_min, comment, updated_at, updated_by, source) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                            (r["операция"], (str(r.get("станок (код)") or "").strip() or None), _num(r.get("Тпз, мин на партию")),
                             _num(r.get("Тшт, мин (если есть типовое)")), r.get("комментарий"), date.today(), r.get("кто заполнил"), r.get("источник")))
        print(f"нормы времени: {len(rows)}")
    if "ставки" in wb.sheetnames:
        n = 0
        for r in _sheet_rows(wb["ставки"]):
            if _is_example(r.get("параметр")) or r.get("значение") in (None, ""):
                continue
            await c.execute("INSERT INTO rate_param(key, value, unit, decided_by, updated_at, updated_by, source) VALUES (%s,%s,%s,'экономист',%s,%s,%s) "
                            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, unit=EXCLUDED.unit, updated_at=EXCLUDED.updated_at, "
                            "updated_by=EXCLUDED.updated_by, source=EXCLUDED.source",
                            (str(r["параметр"]).strip(), str(r["значение"]), r.get("единица"), date.today(), "экономист", r.get("примечание") or "справочники.xlsx"))
            n += 1
        print(f"ставки: {n}")
    if "инструмент" in wb.sheetnames:
        await import_tools_xlsx(c, path)


async def run(folder: Path):
    async with db.conn("import") as c:
        if (folder / "станки.xlsx").exists():
            await import_machines_xlsx(c, folder / "станки.xlsx")
        elif (folder / "станки.csv").exists():
            await import_machines_csv(c, folder / "станки.csv")
        if (folder / "справочники.xlsx").exists():
            await import_reference_xlsx(c, folder / "справочники.xlsx")
        if (folder / "материалы.csv").exists():
            await import_materials(c, folder / "материалы.csv")
        if (folder / "нормы_времени.csv").exists():
            await import_norms(c, folder / "нормы_времени.csv")
        if (folder / "ставки.csv").exists():
            await import_rates(c, folder / "ставки.csv")
        if (folder / "инструмент.xlsx").exists():
            await import_tools_xlsx(c, folder / "инструмент.xlsx")
        elif (folder / "инструмент_и_оснастка.csv").exists():
            await import_tools_csv(c, folder / "инструмент_и_оснастка.csv")
    print("Готово.")
