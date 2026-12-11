"""Лист экономиста (Excel + PDF на печать). Цифры только из базы, у каждой источник.
Графы экономиста (накладные, прибыль, цена, срок, подпись) остаются пустыми."""
from datetime import date
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from . import db

FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")


async def collect(number: str) -> dict:
    req = await db.fetch_one(
        "SELECT r.*, c.name AS customer FROM request r JOIN customer c ON c.id = r.customer_id WHERE r.number = %s", number)
    ver = (await db.fetch_one("SELECT coalesce(max(estimate_ver), 0) AS v FROM estimate_op WHERE request_id = %s", req["id"]))["v"]
    ops = await db.fetch(
        "SELECT e.*, m.name AS machine_name, m.model, m.rate_per_hour, m.rate_unit FROM estimate_op e "
        "LEFT JOIN machine m ON m.code = e.machine_code WHERE e.request_id = %s AND e.estimate_ver = %s ORDER BY e.op_no",
        req["id"], ver)
    mats = await db.fetch(
        "SELECT em.*, m.grade, m.price, m.currency, m.price_date FROM estimate_material em "
        "LEFT JOIN material m ON m.id = em.material_id WHERE em.request_id = %s AND em.estimate_ver = %s", req["id"], ver)
    tools = await db.fetch("SELECT * FROM request_tool WHERE request_id = %s AND phase = 'предварительно'", req["id"])
    rates = await db.fetch("SELECT * FROM rate_param ORDER BY key")
    return {"req": req, "ver": ver, "ops": ops, "mats": mats, "tools": tools, "rates": rates}


def _n(x) -> float:
    return float(x) if x is not None else 0.0


def compute(d: dict, qty: int) -> dict:
    lines, warn = [], []
    labour = 0.0
    for o in d["ops"]:
        hours = (_n(o["setup_min"]) + _n(o["piece_min"]) * qty) / 60
        rate = o["rate_per_hour"]
        if rate is None:
            warn.append(f"оп. {o['op_no']}: у станка {o['machine_code']} нет нормы-часа в справочнике")
        cost = hours * _n(rate)
        labour += cost
        lines.append((o["op_no"], o["operation"], o["machine_code"] or "", _n(o["setup_min"]), _n(o["piece_min"]),
                      round(hours, 2), rate, round(cost, 2), o["source"]))
    mat_lines, mat_total = [], 0.0
    for m in d["mats"]:
        kg = _n(m["kg_per_piece"]) * qty
        cost = kg * _n(m["price"])
        if m["price"] is None:
            warn.append(f"материал «{m['description']}»: нет цены в справочнике")
        elif m["price_date"] and (date.today() - m["price_date"]).days > 30:
            warn.append(f"цена материала {m['grade']} от {m['price_date']:%d.%m.%Y} — старше 30 дней")
        mat_total += cost
        mat_lines.append((m["description"], round(kg, 2), m["price"], round(cost, 2), m["source"]))
    tool_total = sum(_n(t["cost"]) for t in d["tools"])
    return {"qty": qty, "lines": lines, "labour": round(labour, 2), "mat_lines": mat_lines, "mat_total": round(mat_total, 2),
            "tool_total": round(tool_total, 2), "money": round(mat_total + tool_total, 2), "warn": warn}


def build_xlsx(d: dict, calcs: list[dict]) -> bytes:
    req = d["req"]
    wb = Workbook()
    thin = Side(style="thin", color="999999")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    head = Font(bold=True)
    yellow = PatternFill("solid", fgColor="FFF2CC")
    for i, c in enumerate(calcs):
        ws = wb.active if i == 0 else wb.create_sheet()
        ws.title = f"{c['qty']} шт"
        ws.append([f"Лист экономиста — заявка {req['number']}"])
        ws["A1"].font = Font(bold=True, size=14)
        ws.append([f"Заказчик: {req['customer']}"])
        ws.append([f"Деталь: {req['part_name']}, партия {c['qty']} шт. Оценка технолога v{d['ver']}. Сформировано {date.today():%d.%m.%Y}"])
        ws.append([])
        ws.append(["Оп.", "Операция", "Станок", "Тпз, мин", "Тшт, мин", "Нормо-часы", "Норма-час, усл. ед./ч", "Сумма, усл. ед.", "Источник"])
        for cell in ws[ws.max_row]:
            cell.font = head
        for ln in c["lines"]:
            ws.append(list(ln))
        ws.append(["", "Итого работы, усл. ед.", "", "", "", "", "", c["labour"], ""])
        ws.append([])
        ws.append(["", "Материал", "", "кг на партию", "", "цена за кг, тенге", "", "Сумма, тенге", "Источник"])
        for cell in ws[ws.max_row]:
            cell.font = head
        for m in c["mat_lines"]:
            ws.append(["", m[0], "", m[1], "", m[2], "", m[3], m[4]])
        ws.append(["", "Итого материал", "", "", "", "", "", c["mat_total"], ""])
        ws.append(["", "Инструмент и оснастка (предварительно), тенге", "", "", "", "", "", c["tool_total"], "оценка технолога"])
        ws.append(["", "ИТОГО работа, усл. ед. нормо-часа", "", "", "", "", "", c["labour"], "перевод в тенге — экономист"])
        ws.cell(ws.max_row, 2).font = head
        ws.cell(ws.max_row, 8).font = head
        ws.append(["", "ИТОГО материал и инструмент, тенге", "", "", "", "", "", c["money"], ""])
        ws.cell(ws.max_row, 2).font = head
        ws.cell(ws.max_row, 8).font = head
        ws.append([])
        ws.append(["", "ЗАПОЛНЯЕТ ЭКОНОМИСТ"])
        ws.cell(ws.max_row, 2).font = head
        for label in ("Накладные, %", "Прибыль, %", "Цена за партию", "Цена за 1 шт", "Срок изготовления", "Решение / примечание",
                      "ФИО, подпись, дата"):
            ws.append(["", label, "", "", "", "", "", "", ""])
            for col in range(3, 9):
                ws.cell(ws.max_row, col).fill = yellow
                ws.cell(ws.max_row, col).border = box
        if c["warn"]:
            ws.append([])
            ws.append(["", "Проверить:"])
            for w in c["warn"]:
                ws.append(["", w])
        ws.append([])
        ws.append(["", "Справочно, ставки из справочника (решения экономиста):"])
        for r in d["rates"]:
            ws.append(["", r["key"], r["value"], r["unit"] or ""])
        for col, w in zip("ABCDEFGHI", (6, 34, 10, 12, 12, 12, 14, 14, 36)):
            ws.column_dimensions[col].width = w
        for row in ws.iter_rows():
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
    bio = BytesIO()
    wb.save(bio)
    return bio.getvalue()


def build_pdf(d: dict, calcs: list[dict]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    pdfmetrics.registerFont(TTFont("DejaVu", str(FONT_DIR / "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont("DejaVu-Bold", str(FONT_DIR / "DejaVuSans-Bold.ttf")))
    st = getSampleStyleSheet()
    for s in st.byName.values():
        s.fontName = "DejaVu"
    small = st["BodyText"].clone("small", fontSize=8, leading=10)
    req = d["req"]
    story = []
    for i, c in enumerate(calcs):
        if i:
            story.append(PageBreak())
        story.append(Paragraph(f"<font name='DejaVu-Bold'>Лист экономиста — заявка {req['number']}</font>", st["Title"]))
        story.append(Paragraph(f"Заказчик: {req['customer']}. Деталь: {req['part_name']}, партия {c['qty']} шт. "
                               f"Оценка технолога v{d['ver']}. Сформировано {date.today():%d.%m.%Y}.", st["BodyText"]))
        story.append(Spacer(1, 6))
        rows = [["Оп.", "Операция", "Станок", "Тпз", "Тшт", "Н-ч", "Норма-час", "Сумма", "Источник"]]
        rows += [[a, Paragraph(b, small), m, f"{tz:g}", f"{ts:g}", f"{h:g}", "" if r is None else f"{float(r):g}", f"{s:,.2f}",
                  Paragraph(src, small)] for a, b, m, tz, ts, h, r, s, src in c["lines"]]
        rows.append(["", "Итого работы, усл. ед.", "", "", "", "", "", f"{c['labour']:,.2f}", "перевод в тенге — экономист"])
        for m in c["mat_lines"]:
            rows.append(["", Paragraph(f"Материал: {m[0]} (тенге)", small), "", "", "", f"{m[1]:g} кг", "" if m[2] is None else f"{float(m[2]):g}",
                         f"{m[3]:,.2f}", Paragraph(m[4], small)])
        rows.append(["", "Инструмент, оснастка (тенге)", "", "", "", "", "", f"{c['tool_total']:,.2f}", "оценка технолога"])
        rows.append(["", "Материал и инструмент, тенге", "", "", "", "", "", f"{c['money']:,.2f}", ""])
        t = Table(rows, colWidths=[30, 190, 45, 35, 35, 40, 55, 70, 260], repeatRows=1)
        t.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), "DejaVu", 8), ("FONT", (0, 0), (-1, 0), "DejaVu-Bold", 8),
                               ("GRID", (0, 0), (-1, -1), 0.3, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("FONT", (0, -1), (-1, -1), "DejaVu-Bold", 8)]))
        story += [t, Spacer(1, 10), Paragraph("<font name='DejaVu-Bold'>Заполняет экономист</font>", st["BodyText"])]
        e = Table([[x, ""] for x in ("Накладные, %", "Прибыль, %", "Цена за партию", "Цена за 1 шт", "Срок изготовления",
                                       "Решение / примечание", "ФИО, подпись, дата")], colWidths=[150, 450], rowHeights=20)
        e.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), "DejaVu", 9), ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                               ("BACKGROUND", (1, 0), (1, -1), colors.HexColor("#FFF2CC"))]))
        story.append(e)
        if c["warn"]:
            story.append(Spacer(1, 6))
            story += [Paragraph("Проверить: " + w, small) for w in c["warn"]]
    bio = BytesIO()
    SimpleDocTemplate(bio, pagesize=landscape(A4), leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24).build(story)
    return bio.getvalue()
