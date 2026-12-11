"""Норма-час по станкам из файла экономиста (лист: № / Наименование станка / Норма/час).

Строка файла сопоставляется со станком по ключевому слову модели. Неоднозначные строки
(несколько одинаковых «ESAB», безымянный «Сварочный аппарат») не загружаются, а выводятся списком:
их код станка нужно указать в файле или дописать в KEYS.
"""
import re
from datetime import date
from pathlib import Path

import openpyxl

from . import db

KEYS = [  # (что ищем в наименовании, коды станков)
    (r"PST-4800", ["К-1"]),
    (r"Pegas", ["П-1"]),
    (r"LaserWeld", ["С-1"]),
    (r"лазерной\s+чистки", ["О-1"]),
    (r"цинкования", ["Ц-1"]),
    (r"Q11", ["Н-1"]),
    (r"CKE6150", ["Т-1"]),
    (r"СНО\s*250", ["ТО-1"]),
    (r"CLS20|C[ТT]40", ["Т-2"]),
    (r"LCMaster", ["Л-1"]),
    (r"WADE", ["Г-1"]),
    (r"CW6263", ["Т-3"]),
    (r"VDLS1300", ["Ф-1", "Ф-2"]),
    (r"IRON-CUT", ["П-2"]),
    (r"16К20", ["Т-4"]),
    (r"Rustler", ["С-2"]),
]
CODE_RE = re.compile(r"^\s*[А-ЯA-Z]{1,2}-\d+\s*$")


async def run(path: Path, who: str = "куратор"):
    ws = openpyxl.load_workbook(path, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    head = [str(c or "").strip().lower() for c in rows[0]]
    i_name = next(i for i, h in enumerate(head) if "наимен" in h)
    i_rate = next(i for i, h in enumerate(head) if "норм" in h)
    i_code = next((i for i, h in enumerate(head) if h in ("код", "код станка")), None)
    known = {r["code"]: r for r in await db.fetch("SELECT code, rate_per_hour FROM machine")}
    src = f"{path.name}, загружено {date.today():%d.%m.%Y}"
    changed, skipped = [], []
    for r in rows[1:]:
        name = " ".join(str(r[i_name] or "").split())
        rate = r[i_rate]
        if not name or not isinstance(rate, (int, float)):
            continue
        codes = []
        if i_code is not None and r[i_code] and CODE_RE.match(str(r[i_code])):
            codes = [str(r[i_code]).strip()]
        else:
            hits = [c for k, c in KEYS if re.search(k, name, re.I)]
            if len(hits) == 1:
                codes = hits[0]
        codes = [c for c in codes if c in known]
        if not codes:
            skipped.append(f"{name} — {rate}")
            continue
        for c in codes:
            old = known[c]["rate_per_hour"]
            await db.fetch("UPDATE machine SET rate_per_hour = %s, updated_at = current_date, updated_by = %s, "
                           "source = %s WHERE code = %s", rate, who, src, c)
            changed.append(f"{c}: {old if old is not None else '—'} → {rate}")
    print(f"Норма-час обновлена у {len(changed)} станков (источник: {src}):")
    for c in changed:
        print("  ", c)
    if skipped:
        print("Не загружены — не ясно, какой это станок (впишите код в колонку «Код» или заведите станок):")
        for s in skipped:
            print("  ", s)
    missing = sorted(set(known) - {c.split(':')[0] for c in changed})
    if missing:
        print("Станки без нормы-часа в файле: " + ", ".join(missing))
