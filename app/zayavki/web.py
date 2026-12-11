"""Простая веб-страница: вход, мои заявки, файлы, скан подписи экономиста."""
import html
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from . import auth, db, logic
from .config import COOKIE_SECURE, MAX_UPLOAD_MB, WEB_SESSION_TTL
from .tools import mcp

COOKIE = "zs"
e = html.escape

CSS = """
body{font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;color:#1d1d1f;background:#f6f6f4}
header{background:#fff;border-bottom:1px solid #ddd;padding:10px 24px;display:flex;gap:24px;align-items:center}
header b{font-size:17px} header .sp{flex:1} a{color:#1a5fb4}
main{max-width:1100px;margin:24px auto;padding:0 24px}
table{border-collapse:collapse;width:100%;background:#fff;margin:8px 0 24px}
th,td{border:1px solid #ddd;padding:6px 10px;text-align:left;vertical-align:top} th{background:#f0f0ee}
tr.mine td{background:#eef5ff} .warn{color:#b00020} .muted{color:#777}
form.box{background:#fff;border:1px solid #ddd;padding:16px;margin:12px 0 24px;display:grid;gap:8px;max-width:560px}
input,select,button{font:inherit;padding:6px 8px} button{background:#1a5fb4;color:#fff;border:0;border-radius:6px;cursor:pointer}
.login{max-width:360px;margin:80px auto}
"""


def page(title: str, body: str, user: dict | None = None) -> HTMLResponse:
    head = ""
    if user:
        head = (f"<header><b>Заявки</b><a href='/'>Мои заявки</a><a href='/vse'>Все</a><a href='/stanki'>Станки</a><span class='sp'></span>"
                f"<span>{e(user['full_name'])} · {e(user['role'])}</span><a href='/logout'>Выйти</a></header>")
    return HTMLResponse(f"<!doctype html><html lang='ru'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
                        f"<title>{e(title)}</title><style>{CSS}</style></head><body>{head}<main>{body}</main></body></html>")


async def _user(request: Request) -> dict | None:
    return await auth.web_user(request.cookies.get(COOKIE))


def _to_login(request: Request) -> RedirectResponse:
    return RedirectResponse(f"/login?next={quote(str(request.url.path))}", status_code=303)


# ---------------------------------------------------------------- вход
@mcp.custom_route("/login", methods=["GET", "POST"])
async def login(request: Request) -> Response:
    req_id = request.query_params.get("req", "")
    nxt = request.query_params.get("next", "/")
    err = ""
    if request.method == "POST":
        form = await request.form()
        u = await auth.login_user(str(form.get("login", "")), str(form.get("password", "")))
        if u is None:
            err = "<p class='warn'>Неверный логин или пароль.</p>"
        elif req_id:  # вход из Claude: возвращаем код в Claude
            try:
                return RedirectResponse(await mcp._auth_server_provider.complete_login(req_id, u["id"]), status_code=303)
            except ValueError as ex:
                err = f"<p class='warn'>{e(str(ex))}</p>"
        else:
            sid = await auth.new_web_session(u["id"], WEB_SESSION_TTL)
            resp = RedirectResponse(nxt if nxt.startswith("/") else "/", status_code=303)
            resp.set_cookie(COOKIE, sid, max_age=WEB_SESSION_TTL, httponly=True, secure=COOKIE_SECURE, samesite="lax")
            return resp
    who = "Claude просит доступ к заявкам от вашего имени." if req_id else ""
    return page("Вход", f"<div class='login'><h2>Заявки — вход</h2><p class='muted'>{who}</p>{err}"
                        f"<form class='box' method='post'><input name='login' placeholder='Логин' autofocus required>"
                        f"<input name='password' type='password' placeholder='Пароль' required><button>Войти</button></form></div>")


@mcp.custom_route("/logout", methods=["GET"])
async def logout(request: Request) -> Response:
    await auth.end_web_session(request.cookies.get(COOKIE))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    await db.fetch("SELECT 1")
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- списки
def _rows_table(rows: list[dict], role: str) -> str:
    if not rows:
        return "<p class='muted'>Нет заявок.</p>"
    out = ["<table><tr><th>Заявка</th><th>Деталь</th><th>Заказчик</th><th>Этап</th><th>Чей ход</th><th>Раб. дней</th>"
           "<th>Что сделать</th><th>Срок клиента</th></tr>"]
    for r in rows:
        cls = " class='mine'" if r["Чей ход"] == role else ""
        flags = (" <span class='warn'>застряла</span>" if r["Застряла"] else "") + (" <span class='warn'>срок</span>" if r["Срок горит"] else "")
        out.append(f"<tr{cls}><td><a href='/z/{quote(r['Заявка'])}'>{e(r['Заявка'])}</a></td><td>{e(r['Деталь'])}</td><td>{e(r['Заказчик'])}</td>"
                   f"<td>{r['Этап №']} — {e(r['Этап'])}{flags}</td><td>{e(r['Чей ход'] or 'ждём: ' + (r['Ждём'] or ''))}</td>"
                   f"<td>{r['Раб. дней на этапе']}</td><td>{e(r['Что сделать'] or '')}</td><td>{e(str(r['Срок клиента'] or ''))}</td></tr>")
    out.append("</table>")
    return "".join(out)


@mcp.custom_route("/", methods=["GET"])
async def home(request: Request) -> Response:
    u = await _user(request)
    if not u:
        return _to_login(request)
    rows = await db.fetch("SELECT * FROM v_request_status ORDER BY \"Срок клиента\" NULLS LAST, \"На этапе с\"")
    mine = rows if u["role"] == "куратор" else [r for r in rows if r["Чей ход"] == u["role"]]
    body = f"<h2>Мои задачи</h2>{_rows_table(mine, u['role'])}"
    if u["role"] == "куратор":
        rem = await db.fetch("SELECT m.at, m.role, m.text, r.number FROM remark m LEFT JOIN request r ON r.id = m.request_id "
                             "WHERE NOT m.resolved ORDER BY m.at DESC LIMIT 50")
        if rem:
            body += "<h2>Замечания сотрудников</h2><table><tr><th>Дата</th><th>Роль</th><th>Заявка</th><th>Текст</th></tr>" + "".join(
                f"<tr><td>{m['at']:%d.%m.%Y}</td><td>{e(m['role'] or '')}</td><td>{e(m['number'] or '')}</td><td>{e(m['text'])}</td></tr>" for m in rem) + "</table>"
    return page("Мои задачи", body, u)


@mcp.custom_route("/vse", methods=["GET"])
async def all_requests(request: Request) -> Response:
    u = await _user(request)
    if not u:
        return _to_login(request)
    rows = await db.fetch("SELECT * FROM v_request_status ORDER BY \"Заявка\"")
    return page("Все заявки", f"<h2>Все заявки в работе</h2>{_rows_table(rows, u['role'])}", u)


# ---------------------------------------------------------------- заявка
@mcp.custom_route("/z/{number}", methods=["GET"])
async def request_page(request: Request) -> Response:
    u = await _user(request)
    if not u:
        return _to_login(request)
    number = request.path_params["number"]
    try:
        r = await logic.get_request(number)
    except logic.RuleError as ex:
        return page("Нет заявки", f"<p>{e(str(ex))}</p>", u)
    docs = await logic.list_documents(number)
    hist = await db.fetch("SELECT at, stage_code, role, what FROM request_history WHERE request_id = %s ORDER BY id DESC", r["id"])
    appr = await db.fetch("SELECT kind, at, signed_by, price_text, due_text FROM approval WHERE request_id = %s ORDER BY at", r["id"])
    msg = request.query_params.get("msg")
    b = [f"<h2>{e(r['number'])} · {e(r['part_name'])}</h2>"]
    if msg:
        b.append(f"<p class='warn'>{e(msg)}</p>")
    b.append(f"<table><tr><th>Заказчик</th><td>{e(r['customer'])}</td></tr><tr><th>Количество</th><td>{e(r['quantity'] or '')}</td></tr>"
             f"<tr><th>Этап</th><td>{r['stage_code']} — {e(r['stage_name'])}</td></tr>"
             f"<tr><th>Чей ход</th><td>{e(r['turn_role'] or 'ждём: ' + (r['waiting_for'] or ''))}</td></tr>"
             f"<tr><th>На этапе с</th><td>{r['stage_since']:%d.%m.%Y}</td></tr><tr><th>Что сделать</th><td>{e(r['todo'] or '')}</td></tr>"
             f"<tr><th>Срок клиента</th><td>{e(str(r['client_due'] or r['client_due_text'] or ''))}</td></tr></table>")
    b.append("<h3>Файлы</h3><table><tr><th>Раздел</th><th>Файл</th><th>Версия</th><th>Размер</th><th>Кто, когда</th></tr>")
    for d in docs:
        b.append(f"<tr><td>{e(d['section'])}</td><td><a href='/f/{d['id']}'>{e(d['file_name'])}</a></td><td>v{d['version']}</td>"
                 f"<td>{(d['size_bytes'] or 0) // 1024} КБ</td><td>{e(d['who'] or '')}, {d['uploaded_at']:%d.%m.%Y %H:%M}</td></tr>")
    b.append("</table>")
    opts = "".join(f"<option{' selected' if s == '00_исходные' else ''}>{s}</option>" for s in logic.SECTIONS)
    b.append(f"<form class='box' method='post' action='/z/{quote(r['number'])}/upload' enctype='multipart/form-data'>"
             f"<b>Загрузить файлы</b><select name='section'>{opts}</select><input type='file' name='files' multiple required>"
             f"<button>Загрузить</button><span class='muted'>До {MAX_UPLOAD_MB} МБ. Повторная загрузка создаёт новую версию.</span></form>")
    if r["stage_code"] == 3 and u["role"] in ("менеджер", "куратор"):
        b.append(f"<form class='box' method='post' action='/z/{quote(r['number'])}/ekonomist' enctype='multipart/form-data'>"
                 f"<b>Лист подписан экономистом</b><input type='file' name='scan' accept='.pdf,.jpg,.jpeg,.png' required>"
                 f"<input name='signed_by' placeholder='ФИО экономиста' required><input name='price' placeholder='Цена в у.е., как вписал экономист' required>"
                 f"<input name='due' placeholder='Срок, как вписал экономист' required><button>Сохранить утверждение</button></form>")
    if appr:
        b.append("<h3>Утверждения</h3><table>" + "".join(
            f"<tr><td>{e(a['kind'])}</td><td>{a['at']:%d.%m.%Y}</td><td>{e(a['signed_by'] or '')}</td><td>{e(a['price_text'] or '')}</td>"
            f"<td>{e(a['due_text'] or '')}</td></tr>" for a in appr) + "</table>")
    b.append("<h3>История</h3><table>" + "".join(
        f"<tr><td>{h['at']:%d.%m.%Y %H:%M}</td><td>этап {h['stage_code']}</td><td>{e(h['role'] or '')}</td><td>{e(h['what'])}</td></tr>"
        for h in hist) + "</table>")
    return page(r["number"], "".join(b), u)


@mcp.custom_route("/z/{number}/upload", methods=["POST"])
async def upload(request: Request) -> Response:
    u = await _user(request)
    if not u:
        return _to_login(request)
    number = request.path_params["number"]
    form = await request.form(max_part_size=MAX_UPLOAD_MB * 1024 * 1024)
    section = str(form.get("section"))
    names = []
    try:
        for f in form.getlist("files"):
            data = await f.read()
            d = await logic.save_document(u, number, section, f.filename, data, via="web")
            names.append(d["storage_path"])
    except logic.RuleError as ex:
        return RedirectResponse(f"/z/{quote(number)}?msg={quote(str(ex))}", status_code=303)
    return RedirectResponse(f"/z/{quote(number)}?msg={quote('Загружено: ' + ', '.join(names))}", status_code=303)


@mcp.custom_route("/z/{number}/ekonomist", methods=["POST"])
async def economist(request: Request) -> Response:
    u = await _user(request)
    if not u or u["role"] not in ("менеджер", "куратор"):
        return _to_login(request)
    number = request.path_params["number"]
    form = await request.form(max_part_size=MAX_UPLOAD_MB * 1024 * 1024)
    scan = form.get("scan")
    try:
        r = await logic.get_request(number)
        if r["stage_code"] != 3:
            raise logic.RuleError("Утверждение экономиста вносится на этапе 3.")
        d = await logic.save_document(u, number, "03_расчёт", f"скан_подписи_{r['number']}{'.' + scan.filename.rsplit('.', 1)[-1] if '.' in scan.filename else ''}",
                                      await scan.read(), "скан_подписи", via="web")
        async with db.conn(u["login"]) as c:
            await c.execute("INSERT INTO approval(request_id, kind, by_user, signed_by, document_id, price_text, due_text) "
                            "VALUES (%s,'экономист',%s,%s,%s,%s,%s)",
                            (r["id"], u["id"], form.get("signed_by"), d["id"], form.get("price"), form.get("due")))
            await logic.history(r["id"], u, f"утверждено экономистом ({form.get('signed_by')}): цена {form.get('price')}, срок {form.get('due')}", None, "web", c)
    except logic.RuleError as ex:
        return RedirectResponse(f"/z/{quote(number)}?msg={quote(str(ex))}", status_code=303)
    return RedirectResponse(f"/z/{quote(number)}?msg={quote('Утверждение сохранено. Теперь в Claude: «КП по ' + number + '»')}", status_code=303)


@mcp.custom_route("/f/{doc_id:int}", methods=["GET"])
async def download(request: Request) -> Response:
    u = await _user(request)
    if not u:
        return _to_login(request)
    try:
        d = await logic.get_document(request.path_params["doc_id"])
    except logic.RuleError:
        return Response("Нет файла", status_code=404)
    name = d["file_name"] if d["version"] == 1 else d["storage_path"].rsplit("/", 1)[-1]
    return FileResponse(logic.document_path(d), filename=name)


# ---------------------------------------------------------------- библиотека станков
@mcp.custom_route("/stanki", methods=["GET"])
async def machines_page(request: Request) -> Response:
    u = await _user(request)
    if not u:
        return _to_login(request)
    machines = await db.fetch("SELECT code, name, model, rate_per_hour, status FROM machine ORDER BY code")
    docs = await db.fetch("SELECT id, category, machine_codes, rel_path, size_bytes FROM machine_doc ORDER BY rel_path")
    b = ["<h2>Станки и документы</h2><table><tr><th>Код</th><th>Станок</th><th>Норма-час</th><th>Статус</th><th>Документы</th></tr>"]
    for m in machines:
        links = " · ".join(f"<a href='/d/{d['id']}'>{e(d['rel_path'].rsplit('/', 1)[-1])}</a>" for d in docs if m["code"] in d["machine_codes"])
        b.append(f"<tr><td>{e(m['code'])}</td><td>{e(m['name'] or '')}<br><span class='muted'>{e(m['model'] or '')}</span></td>"
                 f"<td>{m['rate_per_hour'] or ''}</td><td>{e(m['status'] or '')}</td><td>{links}</td></tr>")
    b.append("</table><h3>Общие материалы</h3><ul>")
    b += [f"<li><a href='/d/{d['id']}'>{e(d['rel_path'])}</a> <span class='muted'>{e(d['category'])}</span></li>" for d in docs if not d["machine_codes"]]
    b.append("</ul>")
    return page("Станки", "".join(b), u)


@mcp.custom_route("/d/{doc_id:int}", methods=["GET"])
async def machine_doc_download(request: Request) -> Response:
    u = await _user(request)
    if not u:
        return _to_login(request)
    from .machine_docs import LIB_DIR
    d = await db.fetch_one("SELECT rel_path, file_name FROM machine_doc WHERE id = %s", request.path_params["doc_id"])
    if d is None:
        return Response("Нет файла", status_code=404)
    return FileResponse(LIB_DIR / d["rel_path"], filename=d["file_name"])
