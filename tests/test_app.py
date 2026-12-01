import csv
import io
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook, load_workbook

from server.app import create_app
from server.db import connect, init_db
from server.metrics import cents, month_usage


class EnergyAppTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "test.sqlite3"
        self.app = create_app({"TESTING": True, "SECRET_KEY": "test-key", "DATABASE": str(self.db),
                               "UPLOAD_DIR": str(self.db.parent / "photos")})
        self.client = self.app.test_client()
        self.post("/role", role="operations")

    def post(self, path, **fields):
        with self.client.session_transaction() as session:
            csrf = session.get("_csrf")
        if csrf is None:
            self.client.get("/role")
            with self.client.session_transaction() as session:
                csrf = session["_csrf"]
        return self.client.post(path, data={"csrf": csrf, **fields})

    def analytics(self, suffix=""):
        return self.client.get("/api/v1/analytics?month=2026-10" + suffix).json

    def test_role_picker_and_permissions(self):
        self.client = self.app.test_client()
        self.assertEqual(self.client.get("/").location, "/role")
        self.assertEqual(self.client.get("/sites/1").location, "/role")
        self.assertEqual(self.client.get("/api/v1/sites").status_code, 401)
        self.assertEqual(self.client.get("/api/openapi.json").status_code, 200)
        page = self.client.get("/role").get_data(as_text=True)
        self.assertEqual(self.client.post("/role", data={"role": "admin"}).status_code, 400)
        self.assertEqual(self.post("/role", role="unknown").status_code, 400)
        for role, count, reading, works, sites, employees, settings in (
            ("staff", 1, True, False, False, 403, False),
            ("leader", 96, False, False, False, 200, False),
            ("operations", 96, True, True, False, 403, False),
            ("regional", 16, True, True, True, 200, False),
            ("admin", 96, True, True, True, 200, True),
        ):
            with self.subTest(role=role):
                self.assertIn(f'name="role" value="{role}"', page)
                self.assertEqual(self.post("/role", role=role).location, "/")
                self.assertEqual(len(self.client.get("/api/v1/sites").json["items"]), count)
                self.assertEqual("Сохранить показания" in self.client.get("/readings").get_data(as_text=True), reading)
                if not reading:
                    self.assertEqual(self.post("/readings", value="1").status_code, 403)
                self.assertEqual(self.client.get("/works/new").status_code, 200 if works else 403)
                self.assertEqual(self.client.get("/sites/new").status_code, 200 if sites else 403)
                self.assertEqual(self.client.get("/employees").status_code, employees)
                self.assertEqual(self.client.get("/employees/new").status_code, 200 if sites else 403)
                if not settings:
                    self.assertEqual(self.post("/settings", action="tariff").status_code, 403)

    def test_employee_edit_and_scope(self):
        self.post("/role", role="regional")
        fields = {"name": "Ирина Проверкина", "position": "Оператор", "site_id": "17", "active": "1"}
        self.assertEqual(self.post("/employees/new", **(fields | {"site_id": "1"})).status_code, 404)
        self.assertEqual(self.post("/employees/new", **fields).status_code, 303)
        with closing(connect(self.db)) as db:
            employee_id = db.execute("SELECT id FROM employees WHERE name=?", (fields["name"],)).fetchone()["id"]
        editor = f"/employees/{employee_id}/edit"
        self.assertIn(fields["name"], self.client.get(editor).get_data(as_text=True))
        self.assertEqual(self.post(editor, **(fields | {"site_id": "1"})).status_code, 404)
        fields |= {"site_id": "18", "position": "Старший оператор", "active": "0"}
        self.assertEqual(self.post(editor, **fields).status_code, 303)
        self.assertNotIn(fields["name"], self.client.get("/employees?site=18").get_data(as_text=True))
        inactive = self.client.get("/employees?site=18&status=inactive").get_data(as_text=True)
        self.assertIn(fields["name"], inactive)
        self.assertIn(fields["position"], inactive)
        self.assertEqual(self.client.get("/employees?site=1").status_code, 404)
        for role in ("staff", "leader", "operations"):
            self.post("/role", role=role)
            self.assertEqual(self.post(editor, **fields).status_code, 403)
        self.post("/role", role="admin")
        self.assertEqual(self.post(editor, **(fields | {"site_id": "1", "active": "1"})).status_code, 303)
        self.assertIn(fields["name"], self.client.get("/employees?site=1").get_data(as_text=True))

    def test_employee_table_migrates_existing_database(self):
        with closing(connect(self.db)) as db:
            baseline = db.execute("SELECT COUNT(*) AS total FROM readings").fetchone()["total"]
            db.execute("DROP TABLE employees")
        init_db(self.db)
        init_db(self.db)
        with closing(connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM readings").fetchone()[0], baseline)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM employees").fetchone()[0], 5)

    def test_edit_readings_from_existing_record(self):
        self.post("/role", role="staff")
        args = "&month=2026-10&resource=electricity"
        edit_own = "/readings?edit=1&site=ЭК-001" + args
        edit_other = "/readings?edit=1&site=ЭК-002" + args
        self.assertEqual(self.client.get(edit_other).status_code, 404)
        self.assertEqual(self.client.get(edit_own.replace("electricity", "unknown")).status_code, 404)
        self.assertIn("Изменить показания", self.client.get(edit_own).get_data(as_text=True))
        old = self.analytics()["rows"][0]["now"]["value"]
        self.assertEqual(self.post(edit_own, value=str(old / 1000 + 1.25), visitors="42", site_code="ЭК-002").status_code, 303)
        row = self.analytics()["rows"][0]
        self.assertEqual(row["now"]["value"], old + 1250)
        self.assertAlmostEqual(row["per_visitor"], row["now"]["usage"] / 1000 / 42)

    def test_pages_and_baseline(self):
        for route in ("/", "/sites", "/sites/1", "/readings", "/analytics", "/works", "/settings"):
            self.assertEqual(self.client.get(route).status_code, 200, route)
        result = self.analytics("&compare=year")
        self.assertEqual((result["sites_count"], result["covered"], result["previous_month"]), (96, 94, "2025-10"))
        self.assertTrue(any(x["site"]["id"] == 1 and x["resource"]["code"] == "electricity" for x in result["alerts"]))
        row = next(row for row in result["rows"] if row["site"]["id"] == 1)
        self.assertEqual(row["now"]["cents"], cents(row["now"]["usage"], row["now"]["rate"]))

    def test_new_regions_in_registry_and_analytics(self):
        for region, index, city in (("Санкт-Петербург", "196650", "Колпино"),
                                    ("Иркутская область", "665700", "Братск"),
                                    ("Пензенская область", "442530", "Кузнецк")):
            with self.subTest(region=region):
                registry = self.client.get("/sites", query_string={"region": region}).get_data(as_text=True)
                self.assertIn("Найдено отделений: 16", registry)
                self.assertIn(f"ОПС-{index}", registry)
                report = self.client.get("/api/v1/analytics", query_string={"region": region, "month": "2026-10"}).json
                self.assertEqual((report["sites_count"], report["covered"]), (16, 16))
                office = next(row for row in report["rows"] if row["site"]["code"] == f"ОПС-{index}")
                self.assertEqual(office["site"]["city"], city)
                self.assertGreater(office["now"]["cents"], 0)

        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE sites SET code='ИЗМЕНЁННЫЙ-КОД' WHERE code='ОПС-190000'")
        init_db(self.db)
        with closing(connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sites").fetchone()[0], 96)
            self.assertTrue(db.execute("SELECT 1 FROM sites WHERE code='ИЗМЕНЁННЫЙ-КОД'").fetchone())

    def test_tariff_arithmetic_and_meter_replacement(self):
        self.assertEqual(cents(300000, 70000), 210000)
        self.assertEqual(month_usage({"value": 2000, "previous_final": 1050000}, {"value": 1000000}), 52000)
        self.assertIsNone(month_usage({"value": 1000, "previous_final": None}, None))
        old = self.analytics()
        reading = next(r for r in old["rows"] if r["site"]["id"] == 1)["now"]["value"]
        response = self.post("/readings", site_code="ЭК-001", resource="electricity", month="2026-11",
                             value="4.75", previous_final=str((reading + 41_000) / 1000), visitors="200")
        self.assertEqual(response.status_code, 303)
        new = self.client.get("/api/v1/analytics?month=2026-11").json
        north = next(row for row in new["rows"] if row["site"]["id"] == 1)
        self.assertEqual(north["now"]["usage"], 45750)
        self.assertAlmostEqual(north["per_visitor"], 0.22875)

    def test_import_transaction_and_access_scope(self):
        self.assertEqual(self.post("/role", role="staff").status_code, 303)
        self.assertEqual(len(self.client.get("/api/v1/sites").json["items"]), 1)
        self.assertEqual(self.client.get("/sites/2").status_code, 404)
        self.assertEqual(self.client.get("/sites/new").status_code, 403)
        self.assertEqual(self.post("/settings", action="tariff").status_code, 403)
        reading = next(r for r in self.analytics()["rows"] if r["site"]["id"] == 1)["now"]["value"]
        good = f"ЭК-001;electricity;2026-11;{reading/1000 + 10}\n"
        payload = "site_code;resource;month;value\n" + good + "ЭК-002;electricity;2026-11;10\n"
        result = self.post("/readings", action="import", file=(io.BytesIO(payload.encode()), "scope.csv"))
        self.assertIn("Строка 3", result.get_data(as_text=True))
        with closing(connect(self.db)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM readings WHERE month='2026-11'").fetchone())
        result = self.post("/readings", action="import", file=(io.BytesIO(("site_code;resource;month;value\n" + good + good).encode()), "duplicates.csv"))
        self.assertIn("два показания", result.get_data(as_text=True))
        with closing(connect(self.db)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM readings WHERE month='2026-11'").fetchone())
        ok = self.post("/readings", action="import", file=(io.BytesIO(("site_code;resource;month;value\n" + good).encode()), "valid.csv"))
        self.assertEqual(ok.status_code, 303)
        self.assertEqual(self.client.post("/readings", data={"site_code": "ЭК-001"}).status_code, 400)

    def test_dictionaries_create_site_and_xlsx(self):
        self.post("/role", role="admin")
        self.assertEqual(self.post("/settings", kind="field", code="check-date", name="Дата проверки", field_type="date").status_code, 303)
        result = self.post("/sites/new", code="ЭК-QA", name="Тестовое отделение", region="Москва", city="Москва",
                           address="Тестовый проезд", area="20.5", floors="1", hours="09:00–18:00",
                           responsible="Проверка", type_id="5", **{"attr_check-date": "2026-11-25"})
        self.assertEqual(result.status_code, 303)
        self.assertIn("Дата проверки", self.client.get(result.location).get_data(as_text=True))
        book = Workbook()
        book.active.append(["site_code", "resource", "month", "value"])
        book.active.append(["ЭК-QA", "water", "2026-09", 12])
        book.active.append(["ЭК-QA", "water", "2026-10", 16])
        stream = io.BytesIO()
        book.save(stream)
        stream.seek(0)
        self.assertEqual(self.post("/readings", action="import", file=(stream, "readings.xlsx")).status_code, 303)
        result = self.analytics("&resource=water")
        row = next(r for r in result["rows"] if r["site"]["code"] == "ЭК-QA")
        self.assertEqual(row["now"]["usage"], 4000)
        csv_download = self.client.get("/analytics/export.csv?resource=water&month=2026-10")
        parsed = list(csv.reader(io.StringIO(csv_download.data.decode("utf-8-sig")), delimiter=";"))
        self.assertEqual(len(parsed), 98)
        excel = self.client.get("/analytics/export.xlsx?resource=water&month=2026-10")
        readback = load_workbook(io.BytesIO(excel.data), read_only=True, data_only=True)
        self.assertEqual(readback.active.max_row, 98)
        readback.close()

    def test_work_create_close_and_region_scope(self):
        result = self.post("/works/new", site_id="1", type_id="11", title="Проверка режима", due="2026-11-27")
        self.assertEqual(result.status_code, 303)
        job = next(r for r in self.client.get("/api/v1/works").json["items"] if r["title"] == "Проверка режима")
        self.assertEqual(self.post(f"/works/{job['id']}/state", state="done").status_code, 303)
        self.assertIn("Проверка режима", self.client.get(result.location).get_data(as_text=True))
        edit_path = f"/works/{job['id']}/edit"
        updated = {"site_id": "1", "type_id": "11", "title": "Исправленная работа", "due": "2026-11-28"}
        self.assertEqual(self.post(edit_path, **updated).status_code, 303)
        stored = next(r for r in self.client.get("/api/v1/works").json["items"] if r["id"] == job["id"])
        self.assertEqual((stored["state"], stored["title"]), ("done", updated["title"]))
        self.assertEqual(self.post("/role", role="regional").status_code, 303)
        self.assertEqual(len(self.client.get("/api/v1/sites").json["items"]), 16)
        self.assertEqual(self.post(f"/works/{job['id']}/state", state="planned").status_code, 404)
        self.assertEqual(self.post(edit_path, **(updated | {"site_id": "17"})).status_code, 404)

    def test_new_analytics_fields_and_export_reconcile(self):
        report = self.analytics('&compare=year')
        page = self.client.get('/analytics?month=2026-10&compare=year').get_data(as_text=True)
        self.assertIn('Причины изменения', page)
        self.assertIn('не подтверждённая экономия', page)
        self.assertNotIn('Потенциал экономии', page)
        self.assertIn('month=2026-10', page)
        exported = self.client.get('/analytics/export.csv?month=2026-10&compare=year')
        records = list(csv.DictReader(io.StringIO(exported.data.decode('utf-8-sig')), delimiter=';'))
        by_code = {r['Код']: r for r in records}
        for row in report['rows']:
            bridge = row['cost_bridge']
            record = by_code[row['site']['code']]
            if bridge:
                self.assertEqual(float(record['Изменение стоимости ₽']), bridge['delta_cents'] / 100)
                self.assertEqual(bridge['delta_cents'], sum(bridge[k] for k in ('volume_cents', 'tariff_cents', 'rounding_cents')))
            else:
                self.assertEqual(record['Изменение стоимости ₽'], '')

    def test_analytics_and_exports_do_not_escape_role_scope(self):
        for role, expected in [('staff', {1}), ('regional', set(range(17, 33)))]:
            self.post('/role', role=role)
            report = self.analytics()
            self.assertEqual({row['site']['id'] for row in report['rows']}, expected)
            self.assertTrue(all(a['site']['id'] in expected for a in report['alerts']))
            self.assertTrue(all(p['count'] <= len(expected) for p in report['series']))
            foreign = self.analytics('&region=Санкт-Петербург')
            self.assertEqual(foreign['rows'], [])
            self.assertEqual(foreign['alerts'], [])
            self.assertIsNone(foreign['total_cost'])
            data = self.client.get('/analytics/export.csv?month=2026-10').data.decode('utf-8-sig')
            self.assertEqual(len(list(csv.reader(io.StringIO(data), delimiter=';'))), len(expected) + 1)

    def test_negative_historical_edit_rolls_back(self):
        with closing(connect(self.db)) as db:
            before = dict(db.execute("SELECT * FROM readings WHERE site_id=1 AND resource_id=1 AND month='2026-09'").fetchone())
        response = self.post('/readings', site_code='ЭК-001', resource='electricity', month='2026-09', value='0')
        self.assertIn('меньше предыдущего', response.get_data(as_text=True))
        with closing(connect(self.db)) as db:
            after = dict(db.execute("SELECT * FROM readings WHERE site_id=1 AND resource_id=1 AND month='2026-09'").fetchone())
        self.assertEqual(before, after)

    def test_repeat_completion_preserves_actual_date(self):
        response = self.post('/works/new', site_id='1', type_id='11', title='Стабильная дата', due='2026-10-01')
        self.assertEqual(response.status_code, 303)
        job = next(w for w in self.client.get('/api/v1/works').json['items'] if w['title'] == 'Стабильная дата')
        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE works SET state='done',finished='2026-10-02' WHERE id=?", (job['id'],))
        self.assertEqual(self.post(f"/works/{job['id']}/state", state='done').status_code, 303)
        changed = next(w for w in self.client.get('/api/v1/works').json['items'] if w['id'] == job['id'])
        self.assertEqual(changed['finished'], '2026-10-02')
        self.post(f"/works/{job['id']}/state", state='progress')
        changed = next(w for w in self.client.get('/api/v1/works').json['items'] if w['id'] == job['id'])
        self.assertIsNone(changed['finished'])
