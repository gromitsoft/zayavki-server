"""Библиотека документов по станкам: папка база-станков (паспорта, руководства, фото шильдиков,
стойки, оснастка, постпроцессоры SolidCAM, примеры УП, эталон стиля УП)
и папка примеры_расчётов (готовые техпроцессы, нормы и калькуляции реальных деталей с их УП).

Привязка файла к станкам:
  1) папка из колонки «документация» листа «оборудование» станки.xlsx (импорт станков делается раньше);
  2) иначе по названию модели в имени папки (VDLS1300, CNC-250R, …);
  3) стойки: «токарный…» → токарные с ЧПУ, «фрезерный…» → фрезерные с ЧПУ;
  4) остальное — общие материалы (machine_codes пустой).
Повторный запуск обновляет изменившиеся файлы и ничего не удаляет.
"""
import hashlib
import mimetypes
import re
import shutil
from pathlib import Path

from . import db
from .config import FILES_DIR
from .logic import extract_text

LIB_DIR = FILES_DIR / "_база-станков"
SKIP = {".DS_Store", "Thumbs.db", "desktop.ini"}
SKIP_EXT = {".zip", ".rar", ".7z"}  # архивы не грузим: их содержимое лежит рядом распакованным
# примеры расчётов: к каким станкам относится — по упоминанию модели в имени файла или тексте
CALC_KEYS = [(r"CT40|CLS20", "CLS20"), (r"VDLS", "VDLS1300"), (r"CKE6150", "CKE6150"), (r"CW6263", "CW6263"),
             (r"16К20", "16К20"), (r"Pegas", "PEGAS"), (r"IRON-?CUT", "IRON-CUT")]
TEXT_EXTRA = {".gpp", ".vmid"}


def _tokens(s: str) -> list[str]:
    return [t.lower() for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9-]{3,}", s) if not t.lower().startswith("img")]


def _by_model(folder: str, machines: list[dict]) -> list[str]:
    toks = _tokens(folder)
    if not toks:
        return []
    scored = []
    for m in machines:
        model = (m["model"] or "").lower().replace(" ", "")
        score = sum(1 for t in toks if t.replace("-", "") in model.replace("-", ""))
        if score:
            scored.append((score, m["code"]))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    return sorted(c for s, c in scored if s == best)


def classify(rel: Path, machines: list[dict]) -> tuple[str, list[str]]:
    parts = rel.parts
    top = parts[0] if len(parts) > 1 else "справочник"
    if top == "документация" and len(parts) > 2:
        sub = parts[1]
        if sub == "стойки":
            name = rel.name.lower()
            if "токарн" in name:
                return "стойки", [m["code"] for m in machines if m["cnc"] and "токарн" in (m["type"] or "")]
            if "фрезерн" in name:
                return "стойки", [m["code"] for m in machines if m["cnc"] and "фрезерн" in (m["type"] or "")]
            return "стойки", []
        if sub == "оснастка":
            return "оснастка", _by_model(parts[2] if len(parts) > 3 else rel.stem, machines)
        folder = f"документация/{sub}/"
        codes = [m["code"] for m in machines if (m["docs_path"] or "").strip() == folder]
        return "документация", codes or _by_model(sub, machines)
    if top == "постпроцессоры":
        return "постпроцессоры", _by_model(parts[1] if len(parts) > 2 else "", machines)
    if top == "программы":
        return "программы", []
    if top == "примеры_расчётов":
        return "примеры_расчётов", []
    return top, []


def _calc_codes(rel: Path, text: str | None, machines: list[dict]) -> list[str]:
    hay = f"{rel}\n{text or ''}"
    codes = set()
    for key, model in CALC_KEYS:
        if re.search(key, hay, re.I):
            codes |= {m["code"] for m in machines if model.lower() in (m["model"] or "").lower()}
    return sorted(codes)


def _pdf_pages(path: Path) -> int | None:
    try:
        from pypdf import PdfReader
        return len(PdfReader(str(path)).pages)
    except Exception:
        return None


async def run(folder: Path):
    folder = folder.resolve()
    machines = await db.fetch("SELECT code, model, type, cnc, docs_path FROM machine")
    if not machines:
        print("Сначала загрузите станки: manage import /import (со станки.xlsx).")
    new = upd = same = 0
    unlinked = []
    for f in sorted(folder.rglob("*")):
        if not f.is_file() or f.name in SKIP or f.name.startswith("~$") or f.suffix.lower() in SKIP_EXT:
            continue
        rel = f.relative_to(folder)
        data = f.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        category, codes = classify(rel, machines)
        old = await db.fetch_one("SELECT sha256, text_extract FROM machine_doc WHERE rel_path = %s", str(rel))
        if old and old["sha256"] == sha:
            if category == "примеры_расчётов":
                codes = _calc_codes(rel, old["text_extract"], machines)
            await db.fetch("UPDATE machine_doc SET category = %s, machine_codes = %s WHERE rel_path = %s", category, codes, str(rel))
            same += 1
            continue
        dest = LIB_DIR / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, dest)
        mime = mimetypes.guess_type(f.name)[0]
        text = extract_text(data, f.name + (".txt" if f.suffix.lower() in TEXT_EXTRA else ""), mime)
        pages = _pdf_pages(dest) if f.suffix.lower() == ".pdf" else None
        if category == "примеры_расчётов":
            codes = _calc_codes(rel, text, machines)
        await db.fetch(
            "INSERT INTO machine_doc(rel_path, category, machine_codes, file_name, size_bytes, sha256, mime, pages, text_extract) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (rel_path) DO UPDATE SET category=EXCLUDED.category, "
            "machine_codes=EXCLUDED.machine_codes, size_bytes=EXCLUDED.size_bytes, sha256=EXCLUDED.sha256, mime=EXCLUDED.mime, "
            "pages=EXCLUDED.pages, text_extract=EXCLUDED.text_extract, imported_at=now()",
            str(rel), category, codes, f.name, len(data), sha, mime, pages, text)
        if old:
            upd += 1
        else:
            new += 1
        if not codes and category in ("документация", "оснастка", "постпроцессоры"):
            unlinked.append(str(rel))
    print(f"Документы станков: новых {new}, обновлено {upd}, без изменений {same}.")
    if unlinked:
        print("Не привязаны к станку (видны как общие):")
        for u in unlinked:
            print("  ", u)
    rows = await db.fetch("SELECT unnest(machine_codes) AS code, count(*) AS n FROM machine_doc GROUP BY 1 ORDER BY 1")
    print("По станкам: " + ", ".join(f"{r['code']} — {r['n']}" for r in rows))
