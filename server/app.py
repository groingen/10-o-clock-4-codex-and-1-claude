import csv
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
from calendar import monthcalendar
from datetime import date, timedelta
from pathlib import Path
from zipfile import BadZipFile

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, send_from_directory, session, url_for
from openpyxl import Workbook

from .db import DEMO_MONTH, DEMO_REGIONS, ROOT, close_db, get_db, init_db, mutation
from .imports import COLUMNS, InputError, as_date, as_month, as_number, imported_rows, optional, parse_reading, required, save_readings
from .metrics import summary

ROLES = {
    "staff": ("Сотрудник отделения", "Отделение «Северное»"),
    "leader": ("Руководитель", "Вся сеть · просмотр"),
    "operations": ("Служба эксплуатации", "Вся сеть · показания и работы"),
    "regional": ("Региональный менеджер", "Республика Татарстан"),
    "admin": ("Администратор", "Вся сеть · полный доступ"),
}
PERMISSIONS = {
    "reading": {"staff", "operations", "regional", "admin"},
    "sites": {"regional", "admin"},
    "work": {"operations", "regional", "admin"},
    "settings": {"admin"},
}
KINDS = {
    "site_type": "Типы объектов", "resource": "Ресурсы", "asset_type": "Оборудование",
    "work_type": "Виды работ", "field": "Поля карточки",
}
STATES = {"planned": "Запланировано", "progress": "В работе", "done": "Выполнено"}
FIELD_TYPES = {"text": "Текст", "number": "Число", "date": "Дата", "boolean": "Да / нет"}
MONTH_NAMES = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")


def number(value, places=0):
    if value is None:
        return "—"
    rendered = f"{value:,.{places}f}".replace(",", "\u202f").replace(".", ",")
    return rendered.rstrip("0").rstrip(",") if places else rendered


def month_label(value):
    year, month = value.split("-")
    return f"{MONTH_NAMES[int(month) - 1]} {year}"


def can(permission):
    return g.role in PERMISSIONS[permission]


def require_permission(permission):
    if not can(permission):
        abort(403)


def catalog(kind):
    return list(get_db().execute("SELECT * FROM catalog WHERE kind=? ORDER BY id", (kind,)))


def entity(kind, value):
    if not str(value or "").isdigit():
        raise InputError("Выберите значение из справочника.")
    row = get_db().execute("SELECT * FROM catalog WHERE kind=? AND id=?", (kind, value)).fetchone()
    if row is None:
        raise InputError("Значение справочника не найдено.")
    return row


def site_scope():
    sql = "SELECT s.*, c.name AS type_name FROM sites AS s JOIN catalog AS c ON s.type_id=c.id"
    if g.role == "staff":
        return list(get_db().execute(sql + " WHERE s.code=? ORDER BY s.code", ("ЭК-001",)))
    if g.role == "regional":
        return list(get_db().execute(sql + " WHERE s.region=? ORDER BY s.code", (DEMO_REGIONS[1],)))
    return list(get_db().execute(sql + " ORDER BY s.code"))


def visible_site(value):
    row = next((site for site in site_scope() if str(site["id"]) == str(value)), None)
    if row is None:
        abort(404)
    return row


def query_options(sites):
    resource_list = catalog("resource")
    resource = next((r for r in resource_list if r["code"] == request.args.get("resource")), resource_list[0])
    recent = get_db().execute("SELECT MAX(month) FROM readings").fetchone()[0] or DEMO_MONTH
    try:
        month = as_month(request.args.get("month") or recent)
    except InputError:
        month = recent
    mode = "year" if request.args.get("compare") == "year" else "month"
    region = request.args.get("region", "")
    type_id = request.args.get("type", "")
    filtered = [s for s in sites if (not region or s["region"] == region) and
                (not type_id or str(s["type_id"]) == type_id)]
    return {"resource_list": resource_list, "resource": resource, "month": month, "mode": mode,
            "region": region, "type_id": type_id, "regions": sorted({s["region"] for s in sites}),
            "types": catalog("site_type"), "filtered": filtered}


def get_summary(options):
    return summary(get_db(), options["filtered"], options["resource_list"], options["month"], options["resource"]["id"], options["mode"])


def moments(sites):
    visible = {s["id"] for s in sites}
    return [
        dict(row) for row in get_db().execute(
            """SELECT w.*, s.name AS site_name, s.code AS site_code, c.name AS kind
               FROM works w JOIN sites s ON s.id=w.site_id JOIN catalog c ON c.id=w.type_id
               ORDER BY w.due, w.id"""
        ) if row["site_id"] in visible
    ]


def table_data(report, resource):
    header = ["Отделение", "Код", "Регион", "Период", "Ресурс", "Ед.", "Потребление",
              "Стоимость ₽", "На м²", "На посетителя", "Период сравнения", "Изменение %"]
    rows = []
    for row in report["rows"]:
        site, current = row["site"], row["now"]
        rows.append([site["name"], site["code"], site["region"], report["month"], resource["name"], resource["detail"],
                     current["usage"] / 1000 if current["usage"] is not None else None,
                     current["cents"] / 100 if current["cents"] is not None else None,
                     round(row["per_area"], 4) if row["per_area"] is not None else None,
                     round(row["per_visitor"], 4) if row["per_visitor"] is not None else None,
                     report["previous_month"], round(row["change"], 2) if row["change"] is not None else None])
    return header, rows


def spreadsheet_response(header, rows, fmt, filename):
    def safe(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    if fmt == "xlsx":
        book = Workbook()
        sheet = book.active
        sheet.title = "Данные"
        sheet.append(header)
        for row in rows:
            sheet.append([safe(value) for value in row])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        stream = io.BytesIO()
        book.save(stream)
        stream.seek(0)
        return send_file(stream, download_name=f"{filename}.xlsx", as_attachment=True,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    csv_text = io.StringIO(newline="")
    writer = csv.writer(csv_text, delimiter=";")
    writer.writerow(header)
    writer.writerows([[safe(value) for value in row] for row in rows])
    return send_file(io.BytesIO(csv_text.getvalue().encode("utf-8-sig")), download_name=f"{filename}.csv",
                     mimetype="text/csv", as_attachment=True)


def save_photo(upload, directory):
    if upload is None or not upload.filename:
        return None
    data = upload.read(3_000_001)
    if len(data) > 3_000_000:
        raise InputError("Фото должно быть меньше 3 МБ.")
    ext = ("jpg" if data.startswith(b"\xff\xd8\xff") else "png" if data.startswith(b"\x89PNG\r\n\x1a\n")
           else "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None)
    if ext is None:
        raise InputError("Выберите фото формата JPEG, PNG или WebP.")
    path = directory / f"{secrets.token_hex(16)}.{ext}"
    path.write_bytes(data)
    return path


def create_app(config=None):
    app = Flask(__name__, template_folder=str(ROOT / "frontend/templates"), static_folder=str(ROOT / "frontend/static"))
    base = Path(os.getenv("ENERGY_DATA_DIR", ROOT / "instance"))
    app.config.update(DATABASE=str(base / "energy.sqlite3"), UPLOAD_DIR=str(base / "photos"),
                      MAX_CONTENT_LENGTH=4_000_000, MAX_FORM_MEMORY_SIZE=1_000_000,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=os.getenv("ENERGY_SECURE_COOKIE") == "1", SEED_DEMO=True)
    if config:
        app.config.update(config)
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
    Path(app.config["UPLOAD_DIR"]).mkdir(parents=True, exist_ok=True)
    if not app.config["SECRET_KEY"]:
        key = Path(app.config["DATABASE"]).with_suffix(".key")
        secret = os.getenv("ENERGY_SECRET_KEY")
        if not secret:
            try:
                with key.open("x", encoding="utf-8") as file:
                    file.write(secrets.token_hex(32))
                key.chmod(0o600)
            except FileExistsError:
                pass
            secret = key.read_text(encoding="utf-8")
        app.config["SECRET_KEY"] = secret
    init_db(app.config["DATABASE"], app.config["SEED_DEMO"])
    app.teardown_appcontext(close_db)

    @app.before_request
    def context():
        if request.endpoint == "static":
            return
        g.role = session.get("role", "operations")
        if g.role not in ROLES:
            g.role = "operations"
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_urlsafe(24)
        if request.method == "POST":
            token = request.headers.get("X-CSRF-Token") or request.form.get("csrf", "")
            if not hmac.compare_digest(str(token), session["_csrf"]):
                abort(400, description="Срок действия формы истёк. Обновите страницу.")

    @app.after_request
    def response_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.context_processor
    def defaults():
        today = date.today()
        return dict(roles=ROLES, role=g.get("role", "operations"), can=can, csrf=session.get("_csrf"),
                    now=today.isoformat(), reminder=(today + timedelta(days=7)).isoformat(),
                    states=STATES, number=number, month_label=month_label,
                    kinds=KINDS, field_types=FIELD_TYPES)

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error_page(error):
        titles = {400: "Проверьте форму", 403: "У этой роли нет доступа", 404: "Страница недоступна", 413: "Файл слишком большой"}
        if request.path.startswith("/api/"):
            return jsonify(error=titles.get(error.code, error.description)), error.code
        return render_template("error.html", title=titles.get(error.code, error.name),
                               detail=error.description if error.code == 400 else None), error.code

    @app.post("/role")
    def change_role():
        new = request.form.get("role")
        if new not in ROLES:
            abort(400)
        session["role"] = new
        flash(f"Вы вошли как «{ROLES[new][0]}».", "success")
        return redirect(url_for("home"), code=303)

    @app.get("/")
    def home():
        opts = query_options(site_scope())
        report = get_summary(opts)
        upcoming = [w for w in moments(opts["filtered"]) if w["state"] != "done"]
        return render_template("home.html", title="Обзор сети", opts=opts, report=report, upcoming=upcoming[:4])

    @app.get("/sites")
    def sites():
        opts = query_options(site_scope())
        search = request.args.get("q", "").strip()
        rows = [s for s in opts["filtered"] if search.casefold() in " ".join(
            s[k] for k in ("code", "name", "city", "address", "region")).casefold()]
        return render_template("sites.html", title="Отделения", opts=opts, rows=rows, search=search)

    @app.get("/sites/<int:site_id>")
    def site_detail(site_id):
        site = visible_site(site_id)
        opts = query_options([site])
        opts["filtered"] = [site]
        report = get_summary(opts)
        info = [{"name": item["name"], "detail": item["detail"], "value": json.loads(site["attributes"]).get(item["code"])}
                for item in catalog("field")]
        assets = list(get_db().execute(
            """SELECT a.*, c.name AS kind FROM assets a JOIN catalog c ON c.id=a.type_id
               WHERE site_id=? ORDER BY a.id""", (site_id,)))
        history = list(get_db().execute(
            """SELECT r.*, c.name AS resource, c.detail AS unit FROM readings r JOIN catalog c ON c.id=r.resource_id
               WHERE site_id=? AND resource_id=? ORDER BY month DESC LIMIT 12""", (site_id, opts["resource"]["id"])))
        return render_template("site.html", title=site["name"], site=site, opts=opts, report=report,
                               info=info, assets=assets, history=history, works=moments([site]), asset_types=catalog("asset_type"))

    @app.get("/sites/<int:site_id>/photo")
    def photo(site_id):
        site = visible_site(site_id)
        if not site["photo"]:
            abort(404)
        return send_from_directory(app.config["UPLOAD_DIR"], site["photo"])

    @app.route("/sites/new", methods=["GET", "POST"])
    @app.route("/sites/<int:site_id>/edit", methods=["GET", "POST"])
    def edit_site(site_id=None):
        require_permission("sites")
        existing = visible_site(site_id) if site_id else None
        fields = catalog("field")
        form = dict(existing) if existing else {}
        attrs = json.loads(existing["attributes"]) if existing else {}
        if request.method == "POST":
            form = request.form.to_dict()
            photo_path = None
            try:
                for field in fields:
                    key = field["code"]
                    val = form.get("attr_" + key, "").strip()
                    if not val:
                        attrs.pop(key, None)
                    elif field["detail"] == "number":
                        attrs[key] = as_number(val, field["name"], scale=1000, min_value=-1_000_000_000) / 1000
                    elif field["detail"] == "date":
                        attrs[key] = as_date(val)
                    elif field["detail"] == "boolean":
                        if val not in ("0", "1"):
                            raise InputError(f"Выберите «да» или «нет» для «{field['name']}».")
                        attrs[key] = val == "1"
                    else:
                        attrs[key] = optional(val, field["name"])
                region = required(form.get("region"), "регион")
                if g.role == "regional" and region != DEMO_REGIONS[1]:
                    abort(403)
                site_type = entity("site_type", form.get("type_id"))
                photo_path = save_photo(request.files.get("photo"), Path(app.config["UPLOAD_DIR"]))
                values = (
                    required(form.get("code"), "код", 32), required(form.get("name"), "название"),
                    region, required(form.get("city"), "город"), required(form.get("address"), "адрес", 240),
                    as_number(form.get("area"), "площадь", scale=100, min_value=.01, max_value=1_000_000) / 100,
                    as_number(form.get("floors"), "этажность", min_value=1, max_value=200),
                    required(form.get("hours"), "режим работы"), required(form.get("responsible"), "ответственный"),
                    site_type["id"], photo_path.name if photo_path else (existing["photo"] if existing else ""),
                    json.dumps(attrs, ensure_ascii=False),
                )
                db = get_db()
                with mutation(db):
                    if site_id:
                        db.execute("""UPDATE sites SET code=?,name=?,region=?,city=?,address=?,area=?,floors=?,hours=?,
                                      responsible=?,type_id=?,photo=?,attributes=? WHERE id=?""", (*values, site_id))
                    else:
                        site_id = db.execute("""INSERT INTO sites(code,name,region,city,address,area,floors,hours,
                                     responsible,type_id,photo,attributes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", values).lastrowid
                if photo_path and existing and existing["photo"]:
                    (Path(app.config["UPLOAD_DIR"]) / existing["photo"]).unlink(missing_ok=True)
                flash("Карточка отделения сохранена.", "success")
                return redirect(url_for("site_detail", site_id=site_id), code=303)
            except (InputError, sqlite3.IntegrityError) as exc:
                if photo_path:
                    photo_path.unlink(missing_ok=True)
                flash("Такой код отделения уже существует." if isinstance(exc, sqlite3.IntegrityError) else str(exc), "error")
        return render_template("edit_site.html", title="Редактировать отделение" if existing else "Новое отделение",
                               site=existing, form=form, attrs=attrs, fields=fields, types=catalog("site_type"))

    @app.post("/sites/<int:site_id>/assets")
    def new_asset(site_id):
        require_permission("work")
        visible_site(site_id)
        try:
            kind = entity("asset_type", request.form.get("type_id"))
            name = required(request.form.get("name"), "название оборудования")
            serial = optional(request.form.get("serial"), "инвентарный номер", 80)
            db = get_db()
            with mutation(db):
                db.execute("INSERT INTO assets(site_id,type_id,name,serial) VALUES (?,?,?,?)", (site_id, kind["id"], name, serial))
            flash("Оборудование добавлено.", "success")
        except (InputError, sqlite3.IntegrityError) as exc:
            flash("Оборудование с таким названием уже есть." if isinstance(exc, sqlite3.IntegrityError) else str(exc), "error")
        return redirect(url_for("site_detail", site_id=site_id) + "#equipment", code=303)

    @app.route("/readings", methods=["GET", "POST"])
    def readings():
        sites = site_scope()
        resources = catalog("resource")
        opts = query_options(sites)
        form = dict(site_code=request.args.get("site", ""), resource=opts["resource"]["code"], month=opts["month"])
        if request.method == "POST":
            require_permission("reading")
            form = request.form.to_dict()
            all_sites = {s["code"]: s for s in sites}
            all_resources = {r["code"]: r for r in resources}
            try:
                if request.form.get("action") == "import":
                    items = []
                    for lineno, row in imported_rows(request.files.get("file")):
                        try:
                            items.append(parse_reading(row, all_sites, all_resources))
                        except InputError as exc:
                            raise InputError(f"Строка {lineno}. {exc}") from exc
                    if not items:
                        raise InputError("Нет строк для загрузки.")
                else:
                    items = [parse_reading(form, all_sites, all_resources)]
                db = get_db()
                with mutation(db):
                    save_readings(db, items)
                flash(f"Сохранено записей: {len(items)}.", "success")
                first_resource = next(resource for resource in resources if resource["id"] == items[0][1])
                return redirect(url_for("readings", month=items[0][2], resource=first_resource["code"]), code=303)
            except (InputError, BadZipFile) as exc:
                flash(str(exc) if isinstance(exc, InputError) else "Файл XLSX повреждён.", "error")
        visible = {s["id"] for s in sites}
        history = [r for r in get_db().execute(
            """SELECT r.*, s.code, s.name, c.name AS resource, c.detail AS unit FROM readings r
               JOIN sites s ON s.id=r.site_id JOIN catalog c ON c.id=r.resource_id
               WHERE r.resource_id=? AND r.month=? ORDER BY s.code""", (opts["resource"]["id"], opts["month"]))
            if r["site_id"] in visible]
        return render_template("readings.html", title="Показания", sites=sites, resources=resources,
                               opts=opts, form=form, history=history)

    @app.get("/readings/template.<fmt>")
    def reading_template(fmt):
        if fmt not in ("csv", "xlsx"):
            abort(404)
        return spreadsheet_response(COLUMNS, [], fmt, "readings-template")

    @app.get("/analytics")
    def analytics():
        opts = query_options(site_scope())
        report = get_summary(opts)
        return render_template("analytics.html", title="Аналитика", opts=opts, report=report)

    @app.get("/analytics/export.<fmt>")
    def export(fmt):
        if fmt not in ("csv", "xlsx"):
            abort(404)
        opts = query_options(site_scope())
        return spreadsheet_response(*table_data(get_summary(opts), opts["resource"]), fmt, "energy-" + opts["month"])

    @app.get("/works")
    def works():
        sites = site_scope()
        opts = query_options(sites)
        try:
            month = as_month(request.args.get("month") or date.today().strftime("%Y-%m"))
        except InputError:
            month = date.today().strftime("%Y-%m")
        active_state = request.args.get("state", "")
        entries = moments(opts["filtered"])
        entries = [w for w in entries if w["due"].startswith(month) and (not active_state or w["state"] == active_state)]
        year, month_no = map(int, month.split("-"))
        by_day = {d: [w for w in entries if int(w["due"][-2:]) == d] for d in range(1, 32)}
        return render_template("works.html", title="Работы и календарь", rows=entries, opts=opts,
                               selected_month=month, selected_state=active_state, grid=monthcalendar(year, month_no), by_day=by_day)

    @app.route("/works/new", methods=["GET", "POST"])
    def work_new():
        require_permission("work")
        sites = site_scope()
        form = {"site_id": request.args.get("site", ""), "title": request.args.get("title", "")[:120],
                "description": request.args.get("detail", "")[:300], "due": request.args.get("due", date.today().isoformat())}
        if request.method == "POST":
            form = request.form.to_dict()
            try:
                site = visible_site(form.get("site_id"))
                kind = entity("work_type", form.get("type_id"))
                asset = form.get("asset_id") or None
                if asset and not get_db().execute("SELECT id FROM assets WHERE id=? AND site_id=?", (asset, site["id"])).fetchone():
                    raise InputError("Это оборудование относится к другому отделению.")
                title = required(form.get("title"), "название")
                due = as_date(form.get("due"))
                db = get_db()
                with mutation(db):
                    db.execute("""INSERT INTO works(site_id,type_id,asset_id,title,contractor,due,state,description)
                                  VALUES (?,?,?,?,?,?,'planned',?)""",
                               (site["id"], kind["id"], asset, title, optional(form.get("contractor"), "подрядчик"), due,
                                optional(form.get("description"), "описание", 600)))
                flash("Работа запланирована.", "success")
                return redirect(url_for("works", month=due[:7]), code=303)
            except InputError as exc:
                flash(str(exc), "error")
        ids = {s["id"] for s in sites}
        assets = [a for a in get_db().execute("SELECT id,site_id,name FROM assets ORDER BY name") if a["site_id"] in ids]
        return render_template("work_form.html", title="Запланировать работу", sites=sites,
                               work_types=catalog("work_type"), form=form, assets=assets)

    @app.post("/works/<int:work_id>/state")
    def work_state(work_id):
        require_permission("work")
        job = get_db().execute("SELECT * FROM works WHERE id=?", (work_id,)).fetchone()
        if job is None:
            abort(404)
        visible_site(job["site_id"])
        state = request.form.get("state")
        if state not in STATES:
            abort(400)
        db = get_db()
        with mutation(db):
            db.execute("UPDATE works SET state=?,finished=? WHERE id=?", (state, date.today().isoformat() if state == "done" else None, work_id))
        flash("Статус работы обновлён.", "success")
        return redirect(url_for("works", month=job["due"][:7]) + f"#work-{work_id}", code=303)

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        if request.method == "POST":
            require_permission("settings")
            try:
                db = get_db()
                with mutation(db):
                    if request.form.get("action") == "tariff":
                        resource = entity("resource", request.form.get("resource_id"))
                        region = required(request.form.get("region"), "регион")
                        if not db.execute("SELECT 1 FROM sites WHERE region=? LIMIT 1", (region,)).fetchone():
                            raise InputError("Укажите регион из реестра отделений.")
                        db.execute("""INSERT INTO tariffs VALUES (?,?,?,?) ON CONFLICT(region,resource_id,start_month)
                                      DO UPDATE SET rate=excluded.rate""",
                                   (region, resource["id"], as_month(request.form.get("start_month")),
                                    as_number(request.form.get("rate"), "тариф", scale=10000, max_value=100_000)))
                    else:
                        kind = request.form.get("kind")
                        if kind not in KINDS:
                            raise InputError("Выберите справочник.")
                        code = required(request.form.get("code"), "код", 45).lower()
                        if not re.fullmatch(r"[a-z][a-z0-9_-]*", code):
                            raise InputError("Код начинается с латинской буквы и содержит только латиницу, цифры, дефис или _.")
                        name = required(request.form.get("name"), "название", 100)
                        detail = optional(request.form.get("detail"), "параметр", 60)
                        if kind == "field":
                            detail = request.form.get("field_type")
                            if detail not in FIELD_TYPES:
                                raise InputError("Укажите тип пользовательского поля.")
                        elif kind == "resource":
                            detail = required(detail, "единица измерения", 16)
                        item = request.form.get("item_id")
                        if item:
                            old = entity(kind, item)
                            db.execute("UPDATE catalog SET name=?,detail=? WHERE id=?", (name, old["detail"], old["id"]))
                        else:
                            db.execute("INSERT INTO catalog(kind,code,name,detail) VALUES (?,?,?,?)", (kind, code, name, detail))
                flash("Настройки сохранены.", "success")
                return redirect(url_for("settings"), code=303)
            except (InputError, sqlite3.IntegrityError) as exc:
                flash("Такой код уже используется в справочнике." if isinstance(exc, sqlite3.IntegrityError) else str(exc), "error")
        profile = json.loads((ROOT / "data/calibration.json").read_text(encoding="utf-8"))
        items = {kind: catalog(kind) for kind in KINDS}
        opts = query_options(site_scope())
        tariffs = [row for row in get_db().execute("""SELECT t.*, c.name AS resource, c.detail AS unit
                     FROM tariffs t JOIN catalog c ON c.id=t.resource_id ORDER BY region, resource_id,start_month DESC""")
                   if row["region"] in opts["regions"]]
        return render_template("settings.html", title="Настройки", profile=profile, items=items,
                               opts=opts, tariffs=tariffs)

    @app.get("/api/v1/sites")
    def api_sites():
        return jsonify(items=[dict(s) for s in site_scope()])

    @app.get("/api/v1/analytics")
    def api_analytics():
        opts = query_options(site_scope())
        return jsonify(resource=dict(opts["resource"]), **get_summary(opts))

    @app.get("/api/v1/works")
    def api_works():
        return jsonify(items=moments(site_scope()))

    @app.get("/api/openapi.json")
    def openapi():
        params = [{"name": name, "in": "query", "schema": {"type": "string"}}
                  for name in ("resource", "month", "compare", "region", "type")]
        return jsonify(openapi="3.0.3", info={"title": "Энергоконтроль API", "version": "1.0.0"}, paths={
            "/api/v1/sites": {"get": {"summary": "Доступные по роли отделения", "responses": {"200": {"description": "Реестр"}}}},
            "/api/v1/analytics": {"get": {"summary": "Сводка и аномалии", "parameters": params,
                                         "responses": {"200": {"description": "Расход в тысячных долях, рубли в копейках"}}}},
            "/api/v1/works": {"get": {"summary": "Журнал работ", "responses": {"200": {"description": "Работы"}}}},
        })

    return app
