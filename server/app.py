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

from flask import Flask, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, send_from_directory, session, url_for
from openpyxl import Workbook

from .advice import advice_context, advice_views, feedback_candidates
from .db import DEMO_MONTH, DEMO_REGIONS, DEMO_STAFF_SITE_ID, ROOT, close_db, get_db, init_db, mutation
from .imports import COLUMNS, EXTRA_COLUMNS, InputError, as_date, as_month, as_number, imported_rows, optional, parse_reading, required, save_readings
from .metrics import summary, work_effects
from .ocr import OcrBusy, OcrUnavailable, WaterMeterOCR
from .scenarios import compare_scenarios
from .site_media import MAX_SITE_FILE, demo_floor_plan, load_photo_credits, store_site_file
from .telemetry import telemetry

ROLES = {
    "staff": ("Сотрудник отделения", "Своё отделение", "Вносит и исправляет показания и посещаемость.", "building"),
    "leader": ("Руководитель", "Вся сеть", "Смотрит аналитику, реестр и штат, выгружает отчёты.", "chart"),
    "operations": ("Служба эксплуатации", "Вся сеть", "Редактирует показания, оборудование и работы.", "gauge"),
    "regional": ("Региональный менеджер", "Республика Татарстан", "Ведёт отделения и сотрудников региона, правит показания и работы.", "grid"),
    "admin": ("Администратор", "Вся сеть", "Редактирует данные всей сети, тарифы и справочники.", "settings"),
}
PERMISSIONS = {
    "reading": {"staff", "operations", "regional", "admin"},
    "advice_rating": {"staff", "operations", "regional", "admin"},
    "sites": {"regional", "admin"},
    "employee_view": {"leader", "regional", "admin"},
    "employees": {"regional", "admin"},
    "work": {"operations", "regional", "admin"},
    "settings": {"admin"},
}
KINDS = {
    "site_type": "Типы объектов", "asset_type": "Оборудование", "resource": "Ресурсы",
    "work_type": "Категории работ", "field": "Пользовательские параметры",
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


def work_count(count):
    if 11 <= count % 100 <= 14:
        noun = "работ"
    elif count % 10 == 1:
        noun = "работа"
    elif 2 <= count % 10 <= 4:
        noun = "работы"
    else:
        noun = "работ"
    return f"{count} {noun}"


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
    sql = "SELECT s.*, c.name AS type_name, c.code AS type_code FROM sites AS s JOIN catalog AS c ON s.type_id=c.id"
    if g.role == "staff":
        return list(get_db().execute(sql + " WHERE s.id=?", (DEMO_STAFF_SITE_ID,)))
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
    visible = {site["id"] for site in sites}
    current_month = date.today().strftime("%Y-%m")
    recent = max(
        (row["month"] for row in get_db().execute(
            "SELECT site_id, MAX(month) AS month FROM readings WHERE month<=? GROUP BY site_id", (current_month,)
        ) if row["site_id"] in visible),
        default=min(DEMO_MONTH, current_month),
    )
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


def get_summary(options, *, peer_sites=None):
    return summary(
        get_db(), options["filtered"], options["resource_list"], options["month"],
        options["resource"]["id"], options["mode"], peer_sites=peer_sites,
        review_thresholds=current_app.config["REVIEW_THRESHOLDS"],
    )


def chart_report(options, sites, *, compare_peers=False):
    db = get_db()
    report, visuals = telemetry(db, options, peer_sites=sites if compare_peers else None,
                                review_thresholds=current_app.config["REVIEW_THRESHOLDS"])
    attach_advice(db, report["alerts"], sites, options["month"], session.get("advice_rater"))
    return report, visuals


def moments(sites):
    visible = {s["id"] for s in sites}
    return [
        dict(row) for row in get_db().execute(
            """SELECT w.*, s.name AS site_name, s.code AS site_code, c.name AS kind,
                      a.month AS alert_month, a.resource_id AS alert_resource_id, a.confirmed_cause, a.action_taken,
                      p.advice_code, p.applied AS advice_applied
               FROM works w JOIN sites s ON s.id=w.site_id JOIN catalog c ON c.id=w.type_id
               LEFT JOIN alert_reviews a ON a.work_id=w.id
               LEFT JOIN advice_applications p ON p.work_id=w.id
               ORDER BY w.due, w.id"""
        ) if row["site_id"] in visible
    ]


def visible_work(work_id):
    work = get_db().execute(
        """SELECT w.*, a.month AS alert_month, a.confirmed_cause, a.action_taken, p.advice_code, p.applied
           FROM works w LEFT JOIN alert_reviews a ON a.work_id=w.id
           LEFT JOIN advice_applications p ON p.work_id=w.id WHERE w.id=?""", (work_id,)
    ).fetchone()
    if work is None:
        abort(404)
    visible_site(work["site_id"])
    return work


def sidebar(options=None, report=None):
    sites = site_scope()
    if request.endpoint not in ("home", "analytics") or options is None:
        options = query_options(sites)
        report = None
    if report is None:
        report = get_summary(options)
    args = {
        "resource": options["resource"]["code"], "month": options["month"],
        "region": options["region"], "compare": options["mode"],
    }
    works = moments(sites)
    scoped_ids = {site["id"] for site in options["filtered"]}
    search = [{"label": site["name"], "hint": site["code"] + ", " + site["city"],
               "href": url_for("site_detail", site_id=site["id"], **args)} for site in sites]
    search.extend({"label": work["title"], "hint": work["site_code"] + ", " + work["due"],
                   "href": url_for("works", month=work["due"][:7], _anchor=f"work-{work['id']}")} for work in works)
    if can("employee_view"):
        visible = {site["id"]: site["code"] for site in sites}
        search.extend({"label": employee["name"], "hint": visible[employee["site_id"]] + ", " + employee["position"],
                       "href": url_for("employees", q=employee["name"], status="all")}
                      for employee in get_db().execute("SELECT site_id,name,position FROM employees ORDER BY name")
                      if employee["site_id"] in visible)
    return {
        "args": args, "resources": options["resource_list"], "sites": len(options["filtered"]),
        "open_works": sum(work["state"] != "done" and work["site_id"] in scoped_ids for work in works),
        "flagged": {alert["resource"]["code"] for alert in report["alerts"]},
        "search": search,
    }


def signal_for_work(db, site, resources, month, resource_id, sites):
    report = summary(db, [site], resources, month, resource_id, peer_sites=sites,
                     review_thresholds=current_app.config["REVIEW_THRESHOLDS"])
    return next((item for item in report["review_queue"] if item["resource"]["id"] == resource_id), None)


def advice_feedback(db, month, rater_id):
    return {
        (row["site_id"], row["resource_id"], row["advice_code"]): {
            "count": row["votes"], "average": row["average"], "mine": row["mine"],
        }
        for row in db.execute(
            """SELECT site_id, resource_id, advice_code, COUNT(*) AS votes, ROUND(AVG(stars), 2) AS average,
                      MAX(CASE WHEN rater_id=? THEN stars END) AS mine
               FROM advice_ratings WHERE month=? GROUP BY site_id, resource_id, advice_code""",
            (rater_id, month),
        )
    }


def attach_advice(db, signals, sites, month, rater_id):
    feedback = advice_feedback(db, month, rater_id)
    default = {"count": 0, "average": None, "mine": None}
    for signal in signals:
        sid, rid = signal["site"]["id"], signal["resource"]["id"]
        for check in signal["checks"]:
            check["rating"] = feedback.get((sid, rid, check["code"]), default)
    views = advice_views(db, signals, sites, month, rater_id)
    for signal in signals:
        signal["advice"] = views[signal["site"]["id"], signal["resource"]["id"]]


def advice_target(site_id, code):
    sites = site_scope()
    site = next((site for site in sites if str(site["id"]) == str(site_id)), None)
    resource = next((resource for resource in catalog("resource") if resource["code"] == code), None)
    if site is None or resource is None:
        abort(404)
    return site, resource, sites


def advice_request(payload):
    site_id = payload.get("site_id")
    code, advice_code = payload.get("resource"), payload.get("advice_code")
    if type(site_id) is not int or site_id < 1 or not isinstance(code, str) or not isinstance(advice_code, str):
        raise InputError("Укажите отделение, ресурс и код совета.")
    return site_id, code, as_month(payload.get("month")), advice_code


def reading_feedback(site_id, resource, month):
    through = min(month, date.today().strftime("%Y-%m"))
    items = feedback_candidates(get_db(), site_id, resource["id"], session["advice_rater"], through)
    item = next((entry for entry in items if entry["mine"] is None), None)
    return {**item, "resource": resource["code"]} if item else None


def table_data(report, resource):
    header = ["Отделение", "Код", "Регион", "Период", "Ресурс", "Ед.", "Потребление",
              "Стоимость ₽", "На м²", "На посетителя", "Период сравнения", "Изменение %", "Изменение на день %", "Эффект объёма ₽", "Эффект тарифа ₽", "Округление ₽", "Изменение стоимости ₽",
              "Ориентир", "Отклонение от ориентира %", "Стоимость перерасхода ₽"]
    rows = []
    for row in report["rows"]:
        site, current = row["site"], row["now"]
        expected, delta = row["expected"], row["deviation"]
        rows.append([site["name"], site["code"], site["region"], report["month"], resource["name"], resource["detail"],
                     current["usage"] / 1000 if current["usage"] is not None else None,
                     current["cents"] / 100 if current["cents"] is not None else None,
                     round(row["per_area"], 4) if row["per_area"] is not None else None,
                     round(row["per_visitor"], 4) if row["per_visitor"] is not None else None,
                     report["previous_month"], round(row["change"], 2) if row["change"] is not None else None,
                     round(row["daily_change"], 2) if row["daily_change"] is not None else None,
                     *[row["cost_bridge"][key] / 100 if row["cost_bridge"] else None
                       for key in ("volume_cents", "tariff_cents", "rounding_cents", "delta_cents")],
                     expected["usage"] / 1000 if expected else None,
                     round(delta["percent"], 2) if delta and delta["percent"] is not None else None,
                     delta["cents"] / 100 if delta and delta["cents"] is not None and delta["excess"] > 0 else None])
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


def create_app(config=None):
    app = Flask(__name__, template_folder=str(ROOT / "frontend/templates"), static_folder=str(ROOT / "frontend/static"))
    base = Path(os.getenv("ENERGY_DATA_DIR", ROOT / "instance"))
    app.config.update(DATABASE=str(base / "energy.sqlite3"), UPLOAD_DIR=str(base / "photos"),
                      MAX_CONTENT_LENGTH=4_000_000, MAX_FORM_MEMORY_SIZE=1_000_000,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=os.getenv("ENERGY_SECURE_COOKIE") == "1", SEED_DEMO=True)
    if config:
        app.config.update(config)
    thresholds = app.config.get("REVIEW_THRESHOLDS")
    if thresholds is None:
        thresholds = json.loads(os.getenv("ENERGY_REVIEW_THRESHOLDS", "{}"))
    if not isinstance(thresholds, dict) or any(
        type(value) not in (float, int) or not 0 < value <= 1 for value in thresholds.values()
    ):
        raise ValueError("ENERGY_REVIEW_THRESHOLDS должен задавать доли превышения от 0 до 1 по кодам ресурсов.")
    app.config["REVIEW_THRESHOLDS"] = thresholds
    app.extensions["water_meter_ocr"] = WaterMeterOCR(Path(app.config["DATABASE"]).parent / "ocr")
    photo_credits = load_photo_credits(ROOT)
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
        role = session.get("role")
        g.role = role if role in ROLES else None
        if not g.role and request.endpoint not in (None, "role_selection", "change_role", "openapi"):
            if request.path.startswith("/api/"):
                return jsonify(error="Сначала выберите роль", role_selection=url_for("role_selection")), 401
            return redirect(url_for("role_selection"), code=303 if request.method == "POST" else 302)
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_urlsafe(24)
        if (request.endpoint in {"home", "analytics", "site_detail", "readings", "work_new",
                                 "api_analytics", "api_rate_advice", "api_skip_advice", "api_advice_feedback"}
                and can("advice_rating") and "advice_rater" not in session):
            session["advice_rater"] = secrets.token_urlsafe(24)
        if request.method == "POST":
            if request.endpoint == "edit_site":
                require_permission("sites")
                request.max_content_length = 2 * MAX_SITE_FILE + 256_000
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
        return dict(roles=ROLES, role=g.get("role"), can=can, csrf=session.get("_csrf"),
                    now=today.isoformat(), reminder=(today + timedelta(days=7)).isoformat(),
                    states=STATES, number=number, month_label=month_label, work_count=work_count,
                    kinds=KINDS, field_types=FIELD_TYPES, sidebar=sidebar)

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

    @app.get("/role")
    def role_selection():
        return render_template("role.html", title="Выберите роль", show_role_picker=True)

    @app.post("/role")
    def change_role():
        new = request.form.get("role")
        if new not in ROLES:
            abort(400)
        rater_id = session.get("advice_rater")
        session.clear()
        session["role"] = new
        if rater_id is not None:
            session["advice_rater"] = rater_id
        flash(f"Вы вошли как «{ROLES[new][0]}».", "success")
        return redirect(url_for("home"), code=303)

    @app.get("/")
    def home():
        sites = site_scope()
        opts = query_options(sites)
        report, visuals = chart_report(opts, sites)
        pending_signals = [alert for alert in report["review_queue"] if alert["review"] is None]
        upcoming = [w for w in moments(opts["filtered"]) if w["state"] != "done"]
        hottest = {}
        for alert in report["alerts"]:
            hottest.setdefault(alert["site"]["id"], alert)
        branch_rows = sorted(report["rows"], key=lambda row: (
            -(hottest.get(row["site"]["id"], {}).get("percent") or 0), row["now"]["usage"] is None, row["site"]["code"],
        ))[:5]
        return render_template("home.html", title="Обзор сети", opts=opts, report=report, upcoming=upcoming[:4], visuals=visuals,
                               branch_rows=branch_rows, hottest=hottest, pending_signals=pending_signals)

    @app.get("/sites")
    def sites():
        opts = query_options(site_scope())
        search = request.args.get("q", "").strip()
        rows = [s for s in opts["filtered"] if search.casefold() in " ".join(
            s[k] for k in ("code", "name", "city", "address", "region")).casefold()]
        return render_template("sites.html", title="Отделения", opts=opts, rows=rows, search=search)

    @app.get("/employees")
    def employees():
        require_permission("employee_view")
        sites = site_scope()
        site_id = request.args.get("site", "")
        search = request.args.get("q", "").strip()
        active = request.args.get("status", "active")
        permitted = {site["id"]: site for site in sites}
        if site_id:
            site = visible_site(site_id)
            permitted = {site["id"]: site}
        rows = [
            (row, permitted[row["site_id"]])
            for row in get_db().execute("SELECT * FROM employees ORDER BY active DESC, name COLLATE NOCASE, id")
            if row["site_id"] in permitted
            and (active == "all" or bool(row["active"]) == (active != "inactive"))
            and search.casefold() in (row["name"] + " " + row["position"]).casefold()
        ]
        return render_template("employees.html", title="Сотрудники", rows=rows, sites=sites,
                               selected_site=site_id, search=search, status=active)

    @app.route("/employees/new", methods=["GET", "POST"])
    @app.route("/employees/<int:employee_id>/edit", methods=["GET", "POST"])
    def edit_employee(employee_id=None):
        require_permission("employees")
        db = get_db()

        def employee_in_scope():
            employee = db.execute("SELECT * FROM employees WHERE id=?", (employee_id,)).fetchone()
            if employee is None:
                abort(404)
            visible_site(employee["site_id"])
            return employee

        employee = employee_in_scope() if employee_id is not None else None
        form = dict(employee) if employee else {"site_id": request.args.get("site", ""), "active": 1}
        if request.method == "POST":
            form = request.form.to_dict()
            try:
                name = required(form.get("name"), "ФИО")
                position = required(form.get("position"), "должность")
                active = form.get("active")
                if active not in ("0", "1"):
                    raise InputError("Выберите статус сотрудника.")
                with mutation(db):
                    site = visible_site(form.get("site_id"))
                    if employee_id is not None:
                        employee_in_scope()
                        db.execute("UPDATE employees SET site_id=?, name=?, position=?, active=? WHERE id=?",
                                   (site["id"], name, position, int(active), employee_id))
                    else:
                        db.execute("INSERT INTO employees(site_id,name,position,active) VALUES (?,?,?,?)",
                                   (site["id"], name, position, int(active)))
                flash("Карточка сотрудника сохранена.", "success")
                return redirect(url_for("employees", site=site["id"], status="all"), code=303)
            except InputError as exc:
                flash(str(exc), "error")
        return render_template("edit_employee.html", title="Редактировать сотрудника" if employee else "Новый сотрудник",
                               form=form, sites=site_scope())

    @app.get("/sites/<int:site_id>")
    def site_detail(site_id):
        site = visible_site(site_id)
        opts = query_options([site])
        opts["filtered"] = [site]
        report, visuals = chart_report(opts, site_scope(), compare_peers=True)
        attributes = json.loads(site["attributes"])
        info = [dict(item, value=attributes.get(item["code"])) for item in catalog("field")]
        assets = list(get_db().execute(
            """SELECT a.*, c.name AS kind FROM assets a JOIN catalog c ON c.id=a.type_id
               WHERE site_id=? ORDER BY a.id""", (site_id,)))
        history = list(get_db().execute(
            """SELECT r.*, c.name AS resource, c.detail AS unit FROM readings r JOIN catalog c ON c.id=r.resource_id
               WHERE site_id=? AND resource_id=? ORDER BY month DESC LIMIT 12""", (site_id, opts["resource"]["id"])))
        floor = min(site["floors"], max(1, request.args.get("floor", 1, type=int)))
        diagram = demo_floor_plan(site["area"], site["floors"], site["type_code"], floor) if site["demo_media"] and not site["plan"] else None
        photo_credit = photo_credits.get(site["demo_media"]) if not site["photo"] else None
        return render_template("site.html", title=site["name"], site=site, opts=opts, report=report, visuals=visuals,
                               info=info, assets=assets, history=history, works=moments([site]), asset_types=catalog("asset_type"),
                               photo_credit=photo_credit, floor=floor, diagram=diagram)

    @app.get("/sites/<int:site_id>/photo")
    def photo(site_id):
        site = visible_site(site_id)
        if not site["photo"]:
            abort(404)
        return send_from_directory(app.config["UPLOAD_DIR"], site["photo"])

    @app.get("/sites/<int:site_id>/plan")
    def site_plan(site_id):
        site = visible_site(site_id)
        if not site["plan"]:
            abort(404)
        return send_from_directory(app.config["UPLOAD_DIR"], site["plan"],
                                   as_attachment=site["plan"].endswith(".pdf"),
                                   download_name=f"План отделения{Path(site['plan']).suffix}")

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
            directory = Path(app.config["UPLOAD_DIR"])
            uploads = {}
            committed = False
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
                values = (
                    required(form.get("code"), "код", 32), required(form.get("name"), "название"),
                    region, required(form.get("city"), "город"), required(form.get("address"), "адрес", 240),
                    as_number(form.get("area"), "площадь", scale=100, min_value=.01, max_value=1_000_000) / 100,
                    as_number(form.get("floors"), "этажность", min_value=1, max_value=200),
                    required(form.get("hours"), "режим работы"), required(form.get("responsible"), "ответственный"),
                    site_type["id"],
                )
                db = get_db()
                for field in ("photo", "plan"):
                    uploads[field] = store_site_file(request.files.get(field), directory, plan=field == "plan")
                with mutation(db):
                    existing = visible_site(site_id) if site_id else None
                    previous = {field: existing[field] if existing else "" for field in uploads}
                    values += (*(path.name if path else previous[field] for field, path in uploads.items()),
                               json.dumps(attrs, ensure_ascii=False))
                    if site_id:
                        db.execute("""UPDATE sites SET code=?,name=?,region=?,city=?,address=?,area=?,floors=?,hours=?,
                                      responsible=?,type_id=?,photo=?,plan=?,attributes=? WHERE id=?""", (*values, site_id))
                    else:
                        site_id = db.execute("""INSERT INTO sites(code,name,region,city,address,area,floors,hours,
                                     responsible,type_id,photo,plan,attributes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", values).lastrowid
                committed = True
                for field, old_file in previous.items():
                    if uploads[field] and old_file:
                        try:
                            (directory / old_file).unlink(missing_ok=True)
                        except OSError:
                            current_app.logger.warning("Could not remove replaced site file: %s", old_file)
                flash("Карточка отделения сохранена.", "success")
                return redirect(url_for("site_detail", site_id=site_id), code=303)
            except (InputError, sqlite3.IntegrityError) as exc:
                flash("Такой код отделения уже существует." if isinstance(exc, sqlite3.IntegrityError) else str(exc), "error")
            finally:
                if not committed:
                    for path in uploads.values():
                        if path:
                            path.unlink(missing_ok=True)
        return render_template("edit_site.html", title="Редактировать отделение" if existing else "Новое отделение",
                               site=existing, form=form, attrs=attrs, fields=fields, types=catalog("site_type"))

    @app.post("/sites/<int:site_id>/assets")
    @app.post("/sites/<int:site_id>/assets/<int:asset_id>/edit")
    def new_asset(site_id, asset_id=None):
        require_permission("work")
        try:
            kind = entity("asset_type", request.form.get("type_id"))
            name = required(request.form.get("name"), "название оборудования")
            serial = optional(request.form.get("serial"), "инвентарный номер", 80)
            db = get_db()
            with mutation(db):
                visible_site(site_id)
                if asset_id is None:
                    db.execute("INSERT INTO assets(site_id,type_id,name,serial) VALUES (?,?,?,?)", (site_id, kind["id"], name, serial))
                elif not db.execute(
                    "UPDATE assets SET type_id=?,name=?,serial=? WHERE site_id=? AND id=?",
                    (kind["id"], name, serial, site_id, asset_id),
                ).rowcount:
                    abort(404)
            flash("Оборудование сохранено.", "success")
        except (InputError, sqlite3.IntegrityError) as exc:
            flash("Оборудование с таким названием уже есть." if isinstance(exc, sqlite3.IntegrityError) else str(exc), "error")
        return redirect(url_for("site_detail", site_id=site_id) + "#equipment", code=303)

    @app.route("/readings", methods=["GET", "POST"])
    def readings():
        sites = site_scope()
        resources = catalog("resource")
        opts = query_options(sites)
        all_sites = {s["code"]: s for s in sites}
        all_resources = {r["code"]: r for r in resources}
        form = dict(site_code=request.args.get("site", ""), resource=opts["resource"]["code"], month=opts["month"])
        editing = None
        if request.args.get("edit") == "1":
            require_permission("reading")
            site = all_sites.get(form["site_code"])
            if site is None or any(form[key] != request.args.get(key) for key in ("resource", "month")):
                abort(404)
            editing = get_db().execute(
                """WITH entry(site_id, resource_id, month) AS (VALUES (?,?,?))
                   SELECT r.value, r.previous_final, a.visitors, o.value AS start_value, o.recorded_on AS start_date,
                          c.working_days, c.heating_degree_days
                   FROM entry e
                   LEFT JOIN readings r USING (site_id, resource_id, month)
                   LEFT JOIN opening_readings o USING (site_id, resource_id, month)
                   LEFT JOIN attendance a ON a.site_id=e.site_id AND a.month=e.month
                   LEFT JOIN monthly_conditions c ON c.site_id=e.site_id AND c.month=e.month
                   WHERE r.site_id IS NOT NULL OR o.site_id IS NOT NULL""",
                (site["id"], opts["resource"]["id"], opts["month"]),
            ).fetchone()
            if editing is None:
                abort(404)
            for key in ("value", "previous_final", "start_value"):
                form[key] = number(editing[key] / 1000, 3).replace("\u202f", " ") if editing[key] is not None else ""
            form.update(visitors=editing["visitors"], start_date=editing["start_date"], working_days=editing["working_days"])
            if editing["heating_degree_days"] is not None:
                form["heating_degree_days"] = editing["heating_degree_days"] / 10
        if request.method == "POST":
            require_permission("reading")
            today = date.today()
            posted = request.form.to_dict()
            if editing is not None:
                for key in ("value", "visitors", "previous_final", *EXTRA_COLUMNS):
                    if key in posted:
                        form[key] = posted[key]
            else:
                form = posted
            try:
                if editing is None and posted.get("action") == "import":
                    items = []
                    for lineno, row in imported_rows(request.files.get("file")):
                        try:
                            items.append(parse_reading(row, all_sites, all_resources, today=today))
                        except InputError as exc:
                            raise InputError(f"Строка {lineno}. {exc}") from exc
                    if not items:
                        raise InputError("Нет строк для загрузки.")
                else:
                    item = parse_reading(form, all_sites, all_resources, today=today)
                    if editing is not None and editing["value"] is not None and item[3] is None:
                        raise InputError("Укажите показание на конец месяца.")
                    items = [item]
                db = get_db()
                with mutation(db):
                    permitted = {s["id"] for s in site_scope()}
                    if any(entry[0] not in permitted for entry in items):
                        abort(404)
                    save_readings(db, items, replace_fields=posted.keys() if editing is not None else frozenset())
                flash(f"Сохранено записей: {len(items)}.", "success")
                first_resource = next(resource for resource in resources if resource["id"] == items[0][1])
                query = {"month": items[0][2], "resource": first_resource["code"]}
                if len(items) == 1 and items[0][3] is not None:
                    query["feedback_site"] = items[0][0]
                return redirect(url_for("readings", **query), code=303)
            except (InputError, BadZipFile) as exc:
                flash(str(exc) if isinstance(exc, InputError) else "Файл XLSX повреждён.", "error")
        visible = {s["id"] for s in sites}
        history = [r for r in get_db().execute(
            """WITH entries AS (
                   SELECT site_id, resource_id, month FROM readings WHERE resource_id=:resource AND month=:month
                   UNION
                   SELECT site_id, resource_id, month FROM opening_readings WHERE resource_id=:resource AND month=:month
               )
               SELECT e.site_id, e.month, r.value, o.value AS start_value, o.recorded_on AS start_date,
                      s.code, s.name, c.name AS resource, c.detail AS unit
               FROM entries e
               LEFT JOIN readings r USING (site_id, resource_id, month)
               LEFT JOIN opening_readings o USING (site_id, resource_id, month)
               JOIN sites s ON s.id=e.site_id JOIN catalog c ON c.id=e.resource_id
               ORDER BY s.code""", {"resource": opts["resource"]["id"], "month": opts["month"]})
            if r["site_id"] in visible]
        feedback_site = request.args.get("feedback_site", type=int)
        feedback = reading_feedback(feedback_site, opts["resource"], opts["month"]) if can("advice_rating") and feedback_site in visible else None
        return render_template("readings.html", title="Показания", sites=sites, resources=resources,
                               opts=opts, form=form, history=history, editing=editing, feedback=feedback,
                               ocr_available=can("reading") and app.extensions["water_meter_ocr"].available)

    @app.get("/readings/template.<fmt>")
    def reading_template(fmt):
        if fmt not in ("csv", "xlsx"):
            abort(404)
        return spreadsheet_response(COLUMNS, [], fmt, "readings-template")

    @app.get("/analytics")
    def analytics():
        sites = site_scope()
        opts = query_options(sites)
        report, visuals = chart_report(opts, sites)
        return render_template("analytics.html", title="Аналитика", opts=opts, report=report, visuals=visuals)

    @app.route("/scenarios", methods=["GET", "POST"])
    def scenarios():
        resources = catalog("resource")
        form = request.form.to_dict()
        result = None
        if request.method == "POST":
            try:
                result = compare_scenarios(form, resources)
            except InputError as exc:
                flash(str(exc), "error")
        return render_template("scenarios.html", title="Сравнение помещений и модернизации",
                               resources=resources, form=form, result=result), 422 if request.method == "POST" and result is None else 200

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
        work_types = catalog("work_type")
        selected_kind = next((str(kind["id"]) for kind in work_types if str(kind["id"]) == request.args.get("category")), "")
        entries = moments(opts["filtered"])
        if selected_kind:
            entries = [work for work in entries if str(work["type_id"]) == selected_kind]
        today = date.today()
        horizon = (today + timedelta(days=7)).isoformat()
        reminders = [work for work in entries if work["state"] != "done" and work["due"] <= horizon]
        overdue = sum(work["due"] < today.isoformat() for work in reminders)
        entries = [w for w in entries if w["due"].startswith(month) and (not active_state or w["state"] == active_state)]
        resources = catalog("resource")
        units = {resource["id"]: resource["detail"] for resource in resources}
        effects = work_effects(get_db(), sites, resources, entries, today,
                               review_thresholds=app.config["REVIEW_THRESHOLDS"])
        for work in entries:
            work["effect"] = effects.get(work["id"])
            work["effect_unit"] = units.get(work["alert_resource_id"])
        year, month_no = map(int, month.split("-"))
        by_day = {d: [w for w in entries if int(w["due"][-2:]) == d] for d in range(1, 32)}
        return render_template("works.html", title="Работы и календарь", rows=entries, opts=opts,
                               selected_month=month, selected_state=active_state, grid=monthcalendar(year, month_no), by_day=by_day,
                               work_types=work_types, selected_kind=selected_kind, reminders=reminders, overdue=overdue)

    @app.route("/works/new", methods=["GET", "POST"])
    @app.route("/works/<int:work_id>/edit", methods=["GET", "POST"])
    def work_new(work_id=None):
        require_permission("work")
        sites = site_scope()
        job = visible_work(work_id) if work_id is not None else None
        db = get_db()
        alert_key = None
        signal = None

        def existing_review(existing_id):
            if request.method == "POST" and request.headers.get("X-Energy-Drawer") == "1":
                work = visible_work(existing_id)
                return jsonify(href=url_for("works", month=work["due"][:7], _anchor=f"work-{existing_id}"),
                               id=existing_id, title=work["title"], due=work["due"], site_id=work["site_id"])
            return redirect(url_for("work_new", work_id=existing_id), code=303)

        if job is None and ("alert_month" in request.args or "alert_resource" in request.args):
            site = visible_site(request.args.get("site"))
            try:
                alert_month = as_month(request.args.get("alert_month"))
            except InputError as exc:
                abort(400, description=str(exc))
            resources = catalog("resource")
            resource = next((r for r in resources if r["code"] == request.args.get("alert_resource")), None)
            if resource is None:
                abort(404)
            alert_key = site["id"], resource["id"], alert_month
            existing = db.execute(
                "SELECT work_id FROM alert_reviews WHERE site_id=? AND resource_id=? AND month=?", alert_key
            ).fetchone()
            if existing:
                return existing_review(existing["work_id"])
            if request.method == "GET":
                signal = signal_for_work(db, site, resources, alert_month, resource["id"], sites)
                if signal is None:
                    abort(404)
        form = dict(job) if job else {"site_id": request.args.get("site", ""), "type_id": request.args.get("type_id", ""),
                "title": request.args.get("title", "")[:120],
                "description": request.args.get("detail", "")[:300], "due": request.args.get("due", date.today().isoformat())}
        if signal:
            form["contractor"] = "Бригада № 2"
            current = advice_views(db, [signal], sites, alert_month, session.get("advice_rater"))[alert_key[:2]]["current"]
            if current:
                form.update(title=current["title"], description=current["detail"], advice_code=current["code"])
            else:
                form.update(title=signal["title"], description=signal["detail"])
        if request.method == "POST":
            form = request.form.to_dict()
            try:
                advice_code = optional(form.get("advice_code"), "код совета", 64)
                if advice_code and not alert_key:
                    raise InputError("Выберите сигнал для работы по совету.")
                kind = entity("work_type", form.get("type_id"))
                asset = form.get("asset_id") or None
                title = required(form.get("title"), "название")
                due = as_date(form.get("due"))
                contractor = optional(form.get("contractor"), "подрядчик")
                description = optional(form.get("description"), "описание", 600)
                with mutation(db):
                    site = visible_site(form.get("site_id"))
                    if asset and not db.execute("SELECT id FROM assets WHERE id=? AND site_id=?", (asset, site["id"])).fetchone():
                        raise InputError("Это оборудование относится к другому отделению.")
                    values = (site["id"], kind["id"], asset, title, contractor, due, description)
                    if job:
                        locked_job = visible_work(work_id)
                        if locked_job["alert_month"] and locked_job["site_id"] != site["id"]:
                            raise InputError("Отделение в работе по сигналу изменить нельзя.")
                        db.execute("UPDATE works SET site_id=?,type_id=?,asset_id=?,title=?,contractor=?,due=?,description=? WHERE id=?",
                                   (*values, work_id))
                    else:
                        selected_advice = None
                        if alert_key:
                            if site["id"] != alert_key[0]:
                                raise InputError("Отделение должно совпадать с отделением сигнала.")
                            existing = db.execute(
                                "SELECT work_id FROM alert_reviews WHERE site_id=? AND resource_id=? AND month=?", alert_key
                            ).fetchone()
                            if existing:
                                return existing_review(existing["work_id"])
                            visible = site_scope()
                            signal = signal_for_work(db, site, resources, alert_month, resource["id"], visible)
                            if signal is None:
                                raise InputError("По текущим показаниям этот сигнал больше не требует проверки.")
                            if advice_code:
                                view = advice_views(db, [signal], visible, alert_month, session.get("advice_rater"))
                                selected_advice = view[site["id"], resource["id"]]["current"]
                                if selected_advice is None or selected_advice["code"] != advice_code:
                                    raise InputError("Обновите сигнал и выберите текущий совет.")
                        work_id = db.execute(
                            """INSERT INTO works(site_id,type_id,asset_id,title,contractor,due,description,state)
                               VALUES (?,?,?,?,?,?,?,'planned')""", values
                        ).lastrowid
                        if alert_key:
                            db.execute(
                                "INSERT INTO alert_reviews(work_id,site_id,resource_id,month) VALUES (?,?,?,?)",
                                (work_id, *alert_key),
                            )
                        if selected_advice:
                            db.execute(
                                "INSERT INTO advice_applications(work_id,advice_code,title,detail,context) VALUES (?,?,?,?,?)",
                                (work_id, advice_code, selected_advice["title"], selected_advice["detail"], advice_context(signal)),
                            )
                location = url_for("works", month=due[:7], _anchor=f"work-{work_id}")
                if request.headers.get("X-Energy-Drawer") == "1":
                    return jsonify(href=location, id=work_id, title=title, due=due, site_id=site["id"]), 200 if job else 201
                flash("Изменения сохранены." if job else "Работа запланирована.", "success")
                return redirect(location, code=303)
            except InputError as exc:
                flash(str(exc), "error")
        ids = {s["id"] for s in sites}
        assets = [a for a in get_db().execute("SELECT id,site_id,name FROM assets ORDER BY name") if a["site_id"] in ids]
        return render_template("work_form.html", title="Редактировать работу" if job else "Запланировать работу", sites=sites,
                               work_types=catalog("work_type"), form=form, assets=assets, linked=bool(alert_key))

    @app.post("/works/<int:work_id>/state")
    def work_state(work_id):
        require_permission("work")
        state = request.form.get("state")
        if state not in STATES:
            abort(400)
        db = get_db()
        try:
            with mutation(db):
                job = visible_work(work_id)
                finished = None
                if state == "done":
                    finished = job["finished"] or date.today().isoformat()
                    if job["alert_month"]:
                        cause = required(request.form.get("confirmed_cause", job["confirmed_cause"]), "подтверждённая причина", 400)
                        action = required(request.form.get("action_taken", job["action_taken"]), "принятые меры", 600)
                        db.execute("UPDATE alert_reviews SET confirmed_cause=?,action_taken=? WHERE work_id=?", (cause, action, work_id))
                    if job["advice_code"]:
                        applied = request.form.get("advice_applied")
                        if applied is not None and applied not in {"0", "1"}:
                            raise InputError("Укажите, применили ли совет.")
                        if applied is None and job["applied"] is None:
                            raise InputError("Укажите, применили ли совет.")
                        if applied is not None:
                            db.execute("UPDATE advice_applications SET applied=? WHERE work_id=?", (int(applied), work_id))
                db.execute("UPDATE works SET state=?,finished=? WHERE id=?", (state, finished, work_id))
            flash("Статус работы обновлён.", "success")
        except InputError as exc:
            flash(str(exc), "error")
        return redirect(url_for("works", month=job["due"][:7]) + f"#work-{work_id}", code=303)

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        catalog_form = {"kind": request.args.get("catalog", "resource")}
        if request.method == "POST":
            require_permission("settings")
            editing_tariff = request.form.get("action") == "tariff"
            if not editing_tariff and not request.form.get("item_id"):
                catalog_form = request.form.to_dict()
            try:
                db = get_db()
                with mutation(db):
                    if editing_tariff:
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
                        code = optional(request.form.get("code"), "код", 45).lower()
                        if not code:
                            code = f"{kind.replace('_', '-')}-{secrets.token_hex(4)}"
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
                target = url_for("settings", _anchor="tariffs") if editing_tariff else url_for("settings", catalog=kind, _anchor=f"catalog-{kind}")
                return redirect(target, code=303)
            except (InputError, sqlite3.IntegrityError) as exc:
                flash("Такой код уже используется в справочнике." if isinstance(exc, sqlite3.IntegrityError) else str(exc), "error")
        profile = json.loads((ROOT / "data/calibration.json").read_text(encoding="utf-8"))
        items = {kind: catalog(kind) for kind in KINDS}
        if catalog_form.get("kind") not in KINDS:
            catalog_form["kind"] = "resource"
        opts = query_options(site_scope())
        tariffs = [row for row in get_db().execute("""SELECT t.*, c.name AS resource, c.detail AS unit
                     FROM tariffs t JOIN catalog c ON c.id=t.resource_id ORDER BY region, resource_id,start_month DESC""")
                   if row["region"] in opts["regions"]]
        return render_template("settings.html", title="Настройки", profile=profile, items=items,
                               opts=opts, tariffs=tariffs, catalog_form=catalog_form)

    @app.get("/api/v1/sites")
    def api_sites():
        return jsonify(items=[dict(s) for s in site_scope()])

    @app.post("/api/v1/readings/ocr")
    def api_reading_ocr():
        require_permission("reading")
        try:
            result = app.extensions["water_meter_ocr"].read(request.files.get("photo"))
        except InputError as exc:
            return jsonify(error=str(exc)), 422
        except OcrBusy:
            return jsonify(error="Распознаётся другое фото. Попробуйте ещё раз через несколько секунд."), 429
        except OcrUnavailable as exc:
            if exc.__cause__ is not None:
                app.logger.exception("Could not read a water meter photo")
            return jsonify(error="Модель распознавания недоступна. Показание можно ввести вручную."), 503
        return jsonify(result)

    @app.get("/api/v1/analytics")
    def api_analytics():
        sites = site_scope()
        opts = query_options(sites)
        report = get_summary(opts)
        attach_advice(get_db(), report["alerts"], sites, opts["month"], session.get("advice_rater"))
        rating_access = {"can_rate": can("advice_rating")}
        if rating_access["can_rate"]:
            rating_access["csrf_token"] = session["_csrf"]
        return jsonify(resource=dict(opts["resource"]), advice_rating=rating_access, **report)

    @app.post("/api/v1/advice-skips")
    def api_skip_advice():
        require_permission("advice_rating")
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="Ожидается объект JSON."), 400
        try:
            site_id, code, month, advice_code = advice_request(payload)
        except InputError as exc:
            return jsonify(error=str(exc)), 400
        db = get_db()
        rater_id = session["advice_rater"]
        with mutation(db):
            site, resource, sites = advice_target(site_id, code)
            rid = resource["id"]
            report = summary(db, [site], [resource], month, rid, peer_sites=sites,
                             review_thresholds=app.config["REVIEW_THRESHOLDS"])
            if not report["alerts"]:
                abort(404)
            signal = report["alerts"][0]
            key = month, site_id, rid, advice_code, rater_id
            attach_advice(db, [signal], sites, month, rater_id)
            existing = db.execute(
                """SELECT 1 FROM advice_skips WHERE month=? AND site_id=? AND resource_id=?
                   AND advice_code=? AND rater_id=?""", key
            ).fetchone()
            if not existing:
                current = signal["advice"]["current"]
                if current is None or current["code"] != advice_code:
                    return jsonify(error="Совет уже изменился.", advice=signal["advice"]), 409
                db.execute("INSERT INTO advice_skips VALUES (?,?,?,?,?,?)", (*key, advice_context(signal)))
                attach_advice(db, [signal], sites, month, rater_id)
        return jsonify(advice=signal["advice"])

    @app.get("/api/v1/advice-feedback")
    def api_advice_feedback():
        require_permission("advice_rating")
        site, resource, _ = advice_target(request.args.get("site_id"), request.args.get("resource"))
        current_month = date.today().strftime("%Y-%m")
        try:
            month = as_month(request.args.get("submitted_month", current_month))
        except InputError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(item=reading_feedback(site["id"], resource, month), csrf_token=session["_csrf"])

    @app.post("/api/v1/advice-ratings")
    def api_rate_advice():
        require_permission("advice_rating")
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="Ожидается объект JSON."), 400
        stars = payload.get("stars")
        if type(stars) is not int or not 0 <= stars <= 5:
            return jsonify(error="Оценка должна быть целым числом от 0 до 5."), 400
        try:
            site_id, code, month, advice_code = advice_request(payload)
        except InputError as exc:
            return jsonify(error=str(exc)), 400
        db = get_db()
        rater_id = session["advice_rater"]
        with mutation(db):
            _, resource, _ = advice_target(site_id, code)
            rid = resource["id"]
            if not db.execute(
                """SELECT 1 FROM advice_applications p JOIN alert_reviews a ON a.work_id=p.work_id
                   WHERE a.site_id=? AND a.resource_id=? AND a.month=? AND p.advice_code=?""",
                (site_id, rid, month, advice_code),
            ).fetchone():
                abort(404)
            period = date.today().strftime("%Y-%m")
            items = feedback_candidates(db, site_id, rid, rater_id, period)
            item = next((item for item in items if item["month"] == month and item["advice_code"] == advice_code), None)
            if item is None:
                return jsonify(error="Оценка доступна после применения совета и подачи следующих показаний."), 409
            key = site_id, rid, advice_code
            db.execute(
                """INSERT INTO advice_ratings(month,site_id,resource_id,advice_code,rater_id,stars,feedback_month)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(month, site_id, resource_id, advice_code, rater_id)
                   DO UPDATE SET stars=excluded.stars,
                                 feedback_month=COALESCE(advice_ratings.feedback_month,excluded.feedback_month)""",
                (month, *key, rater_id, stars, item["feedback_month"]),
            )
            rating = advice_feedback(db, month, rater_id)[key]
        return jsonify(rating=rating)

    @app.get("/api/v1/works")
    def api_works():
        sites = site_scope()
        items = moments(sites)
        effects = work_effects(get_db(), sites, catalog("resource"), items, date.today(),
                               review_thresholds=app.config["REVIEW_THRESHOLDS"])
        for item in items:
            item["effect"] = effects.get(item["id"])
        return jsonify(items=items)

    @app.get("/api/openapi.json")
    def openapi():
        params = [{"name": name, "in": "query", "schema": {"type": "string"}}
                  for name in ("resource", "month", "compare", "region", "type")]
        return jsonify(openapi="3.0.3", info={"title": "opti API", "version": "1.0.0"}, paths={
            "/api/v1/sites": {"get": {"summary": "Доступные по роли отделения", "responses": {"200": {"description": "Реестр"}}}},
            "/api/v1/analytics": {"get": {"summary": "Сводка и аномалии", "parameters": params,
                                         "responses": {"200": {"description": "Расход в тысячных долях, рубли в копейках. review_queue содержит открытые проверки, regional_alerts — сигналы по регионам."}}}},
            "/api/v1/works": {"get": {"summary": "Журнал работ", "responses": {"200": {"description": "Работы и оценка изменения расхода в поле effect"}}}},
            "/api/v1/readings/ocr": {"post": {"summary": "Распознать целые м³ по фото водосчётчика",
                                              "requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
                                                  "type": "object", "required": ["photo"], "properties": {"photo": {"type": "string", "format": "binary"}},
                                              }}}},
                                              "responses": {"200": {"description": "Черновик показания для ручной сверки"},
                                                            "503": {"description": "Модель недоступна"}}}},
            "/api/v1/advice-ratings": {"post": {"summary": "Сохранить оценку полезности совета",
                                               "responses": {"200": {"description": "Личная оценка, среднее и количество голосов"}}}},
            "/api/v1/advice-skips": {"post": {"summary": "Пропустить текущий совет",
                                             "responses": {"200": {"description": "Следующий совет"}}}},
            "/api/v1/advice-feedback": {"get": {"summary": "Найти совет для оценки после подачи показаний",
                                               "responses": {"200": {"description": "Применённый совет или null"}}}},
        })

    return app
