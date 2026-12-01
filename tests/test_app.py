import csv
import hashlib
import io
import json
import re
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from statistics import median
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook

from server.app import create_app
from server.db import ROOT, connect, init_db
from server.metrics import cents, deviation, month_usage


class EnergyAppTest(unittest.TestCase):
    def setUp(self):
        clock = patch("server.app.date", wraps=date)
        self.addCleanup(clock.stop)
        clock.start().today.return_value = date(2026, 12, 1)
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
        signal = next(x for x in result["alerts"] if x["site"]["id"] == 1 and x["resource"]["code"] == "electricity")
        row = next(row for row in result["rows"] if row["site"]["id"] == 1)
        self.assertEqual(row["now"]["cents"], cents(row["now"]["usage"], row["now"]["rate"]))
        self.assertEqual(row["expected"], signal["benchmark"])
        self.assertEqual(row["expected"]["usage"], signal["baseline"])
        detail = self.client.get("/sites/1?month=2026-10").get_data(as_text=True)
        self.assertIn(signal["based_on"], detail)
        markup = self.client.get("/analytics?month=2026-10&compare=year").get_data(as_text=True)
        telemetry = json.loads(re.search(r'data-telemetry-input>(.*?)</script>', markup).group(1))
        graph = next(stream for stream in telemetry["resourceStreams"] if stream["code"] == "electricity")
        self.assertLessEqual(round(graph["points"][-1]["value"] * 1000), result["total_usage"])
        self.assertEqual({point["count"] for point in graph["points"]}, {graph["cohortCount"]})
        self.assertLessEqual(graph["points"][-1]["anomalyCount"], sum(item["resource"]["code"] == "electricity" for item in result["alerts"]))
        water_overview = self.client.get("/?resource=water&month=2026-10").get_data(as_text=True)
        self.assertRegex(water_overview, r'class="incident-title"><strong>[^<]+ — отклонение по ресурсу «вода» ')

    def test_chart_keeps_available_months_when_no_site_has_a_complete_history(self):
        with closing(connect(self.db)) as db, db:
            db.execute(
                """DELETE FROM readings WHERE month='2026-03'
                   AND resource_id=(SELECT id FROM catalog WHERE kind='resource' AND code='water')"""
            )
        result = self.analytics("&resource=water")
        markup = self.client.get("/analytics?month=2026-10&resource=water").get_data(as_text=True)
        self.assertIn("data-chart-coverage>Охват по месяцам может различаться", markup)
        telemetry = json.loads(re.search(r'data-telemetry-input>(.*?)</script>', markup).group(1))
        stream = next(item for item in telemetry["resourceStreams"] if item["code"] == "water")
        self.assertTrue(stream["monthlyCoverage"])
        self.assertEqual(stream["cohortCount"], 0)
        self.assertEqual(stream["seasonal"], [])
        points = {point["month"]: point for point in stream["points"]}
        self.assertIsNone(points["2026-03"]["value"])
        self.assertGreater(points["2026-02"]["count"], 0)
        self.assertGreater(points["2026-10"]["count"], 0)
        self.assertEqual(points["2026-10"]["count"], result["covered"])
        self.assertEqual(points["2026-10"]["value"], result["total_usage"] / 1000)

    def test_water_ocr_requires_permission_and_leaves_saving_to_readings_form(self):
        endpoint = "/api/v1/readings/ocr"
        ocr = self.app.extensions["water_meter_ocr"]
        draft = {"reading": "00125", "unit": "м³", "review_required": True, "low_confidence": False}
        self.assertEqual(self.client.post(endpoint).status_code, 400)
        with patch.object(ocr, "read", return_value=draft) as scan:
            self.post("/role", role="leader")
            self.assertEqual(self.post(endpoint).status_code, 403)
            scan.assert_not_called()

            self.post("/role", role="staff")
            response = self.post(endpoint, photo=(io.BytesIO(b"test upload"), "meter.png"))
            self.assertEqual(response.json, draft)
            scan.assert_called_once()
        with closing(connect(self.db)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM readings WHERE month='2026-11'").fetchone())

    def test_same_month_peers_set_expected_usage(self):
        for resource in ("heat", "water"):
            with self.subTest(resource=resource):
                query = {"resource": resource, "month": "2025-10"}
                response = self.client.get("/api/v1/analytics", query_string=query).json
                north = next(row for row in response["rows"] if row["site"]["id"] == 1)
                site = north["site"]
                peers = [
                    row for row in response["rows"]
                    if row["site"]["id"] != site["id"] and row["site"]["region"] == site["region"]
                    and row["site"]["type_id"] == site["type_id"]
                ]
                if resource == "water":
                    intensities = [row["now"]["usage"] / row["now"]["visitors"] for row in peers]
                    load = north["now"]["visitors"]
                else:
                    intensities = [row["now"]["usage"] / row["site"]["area"] for row in peers]
                    load = site["area"]
                    self.assertFalse(any(alert["resource"]["code"] == "heat" for alert in response["alerts"]))
                self.assertEqual(north["expected"]["usage"], round(median(intensities) * load))
                filtered = self.client.get("/api/v1/analytics", query_string={
                    **query, "region": site["region"], "type": site["type_id"],
                }).json
                filtered_north = next(row for row in filtered["rows"] if row["site"]["id"] == site["id"])
                self.assertEqual(filtered_north["expected"], north["expected"])

    def test_yearly_water_baseline_without_access_to_peers(self):
        self.post("/role", role="staff")
        row = self.analytics("&resource=water&compare=year")["rows"][0]
        previous = row["previous"]
        expected = row["expected"]
        self.assertEqual(expected["usage"], round(previous["usage"] * row["now"]["visitors"] / previous["visitors"]))
        self.assertEqual(expected["based_on"], "тот же месяц прошлого года с поправкой на посещаемость")
        self.assertEqual(expected["method"], "same_calendar_month_history")
        early = self.client.get("/api/v1/analytics?resource=water&month=2025-10").json
        self.assertIsNotNone(early["rows"][0]["now"]["usage"])
        self.assertIsNone(early["rows"][0]["expected"])
        self.assertEqual(early["alerts"], [])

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

    def test_resaving_or_importing_keeps_old_meter_reading(self):
        with closing(connect(self.db)) as db, db:
            water = db.execute("SELECT id FROM catalog WHERE kind='resource' AND code='water'").fetchone()[0]
            db.execute("DELETE FROM readings WHERE site_id=1 AND resource_id=?", (water,))
            db.execute("DELETE FROM opening_readings WHERE site_id=1 AND resource_id=?", (water,))
        fields = {"site_code": "ЭК-001", "resource": "water"}
        base = self.post("/readings", **fields, month="2026-09", value="100")
        replacement = self.post("/readings", **fields, month="2026-10", value="130", previous_final="150")
        repeated = self.post("/readings", **fields, month="2026-10", value="130", previous_final="")
        csv_data = io.BytesIO("site_code;resource;month;value\nЭК-001;water;2026-10;130\n".encode())
        imported = self.post("/readings", action="import", file=(csv_data, "readings.csv"))
        self.assertEqual([r.status_code for r in (base, replacement, repeated, imported)], [303] * 4)
        with closing(connect(self.db)) as db:
            previous, current = db.execute(
                "SELECT * FROM readings WHERE site_id=1 AND resource_id=? ORDER BY month", (water,),
            ).fetchall()
        self.assertEqual(current["previous_final"], 150_000)
        self.assertEqual(month_usage(current, previous), 180_000)

        edit = self.client.get("/readings?edit=1&site=ЭК-001&resource=water&month=2026-10")
        self.assertEqual(edit.status_code, 200)
        cleared = self.post("/readings?edit=1&site=ЭК-001&resource=water&month=2026-10",
                            value="130", previous_final="")
        self.assertEqual(cleared.status_code, 303)
        with closing(connect(self.db)) as db:
            current = db.execute(
                "SELECT * FROM readings WHERE site_id=1 AND resource_id=? AND month='2026-10'", (water,),
            ).fetchone()
        self.assertIsNone(current["previous_final"])

    def test_damaged_xlsx_shows_import_error(self):
        original = io.BytesIO()
        Workbook().save(original)
        damaged = io.BytesIO()
        with ZipFile(original) as source, ZipFile(damaged, "w") as archive:
            for name in source.namelist():
                archive.writestr(name, b"<Types>" if name == "[Content_Types].xml" else source.read(name))
        damaged.seek(0)
        response = self.post("/readings", action="import", file=(damaged, "damaged.xlsx"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Не удалось прочитать файл", response.get_data(as_text=True))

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

    def test_future_readings_are_rejected_and_legacy_future_rows_do_not_select_the_period(self):
        self.post("/role", role="staff")
        fields = {"site_code": "ЭК-001", "resource": "water"}
        future_month = self.post("/readings", **fields, month="2099-01", value="900000")
        self.assertIn("Показания за будущий месяц сохранить нельзя", future_month.get_data(as_text=True))
        future_date = self.post("/readings", **fields, month="2026-12", start_date="2026-12-02", start_value="100")
        self.assertIn("Дата стартового показания не может быть в будущем", future_date.get_data(as_text=True))

        payload = ("site_code;resource;month;value\n"
                   "ЭК-001;water;2026-11;900000\n"
                   "ЭК-001;water;2099-01;900001\n")
        imported = self.post("/readings", action="import", file=(io.BytesIO(payload.encode()), "future.csv"))
        self.assertIn("Строка 3. Показания за будущий месяц сохранить нельзя", imported.get_data(as_text=True))
        with closing(connect(self.db)) as db, db:
            self.assertIsNone(db.execute("SELECT 1 FROM readings WHERE month>'2026-10'").fetchone())
            db.execute(
                """INSERT INTO readings(site_id,resource_id,month,value)
                   SELECT 1,id,'2099-01',900001000 FROM catalog WHERE kind='resource' AND code='water'"""
            )

        self.post("/role", role="leader")
        report = self.client.get("/api/v1/analytics?resource=water").json
        self.assertEqual(report["month"], "2026-10")
        self.assertGreater(report["covered"], 0)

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

    def test_demo_photos_and_floor_plans_cover_every_seeded_site(self):
        credits = json.loads((ROOT / "data/site_photos.json").read_text(encoding="utf-8"))
        records = self.client.get("/api/v1/sites").json["items"]
        self.assertEqual(len(records), 96)
        self.assertEqual(set(credits), {row["code"] for row in records})
        images = [ROOT / "frontend/static" / entry["image"] for entry in credits.values()]
        self.assertEqual(len({hashlib.sha256(path.read_bytes()).digest() for path in images}), 96)
        self.assertEqual(len({entry["source"] for entry in credits.values()}), 96)
        for entry in credits.values():
            self.assertTrue(entry["author"] and entry["license"] and entry["license_url"])
        page = self.client.get("/sites/1?floor=2").get_data(as_text=True)
        self.assertIn(credits["ЭК-001"]["image"], page)
        self.assertIn("Иллюстративное фото", page)
        self.assertIn("2-й этаж из 2", page)
        self.assertIn("Комната персонала", page)

    def test_site_media_migrates_and_custom_site_can_upload_its_own_plan(self):
        with closing(connect(self.db)) as db, db:
            db.execute("ALTER TABLE sites DROP COLUMN plan")
            db.execute("ALTER TABLE sites DROP COLUMN demo_media")
        init_db(self.db)
        with closing(connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sites WHERE demo_media=code").fetchone()[0], 96)
        self.post("/role", role="admin")
        data = dict(code="ЭК-NEW", name="Своё отделение", region="Москва", city="Москва",
                    address="Новая, 1", area="240", floors="2", hours="Пн–пт 09:00–18:00",
                    responsible="Тест", type_id="5")
        bad = self.post("/sites/new", **data, photo=(io.BytesIO(b"\xff\xd8\xff"), "photo.jpg"),
                        plan=(io.BytesIO(b"<svg></svg>"), "unsafe.svg"))
        self.assertIn("формате PDF", bad.get_data(as_text=True))
        self.assertEqual(list((self.db.parent / "photos").iterdir()), [])
        new = self.post("/sites/new", **data)
        self.assertEqual(new.status_code, 303)
        page = self.client.get(new.location).get_data(as_text=True)
        self.assertIn("План ещё не загружен", page)
        self.assertNotIn("Условная схема ·", page)
        pdf = b"%PDF-1.7 plan fixture"
        saved = self.post(new.location + "/edit", **data, plan=(io.BytesIO(pdf), "floor.pdf"))
        self.assertEqual(saved.status_code, 303)
        response = self.client.get(new.location + "/plan")
        self.assertEqual(response.data, pdf)
        self.assertTrue(response.headers["Content-Disposition"].startswith("attachment"))
        response.close()
        self.post("/role", role="staff")
        self.assertEqual(self.client.get(new.location + "/plan").status_code, 404)

    def test_settings_adds_every_dictionary_and_all_custom_field_types(self):
        self.post("/role", role="admin")
        types = {"text": "Круглосуточно", "number": "12.75", "date": "2026-11-27", "boolean": "0"}
        for kind, details in [
            ("site_type", {"name": "Тестовый тип"}), ("asset_type", {"name": "Умный датчик"}),
            ("resource", {"name": "Пар", "detail": "кг"}), ("work_type", {"name": "Профилактика"}),
            *(("field", {"name": f"Параметр {kind}", "code": f"demo-{kind}", "field_type": kind}) for kind in types),
        ]:
            self.assertEqual(self.post("/settings", kind=kind, **details).status_code, 303)
        with closing(connect(self.db)) as db:
            type_id = db.execute("SELECT id FROM catalog WHERE name='Тестовый тип'").fetchone()[0]
        result = self.post("/sites/new", code="ЭК-CAT", name="Справочники", region="Москва", city="Москва",
                           address="Новая, 2", area="20.5", floors="1", hours="09:00–18:00",
                           responsible="Проверка", type_id=type_id,
                           **{f"attr_demo-{kind}": value for kind, value in types.items()})
        self.assertEqual(result.status_code, 303)
        site = self.client.get(result.location).get_data(as_text=True)
        for label in ("Тестовый тип", "Умный датчик", "Пар", "Круглосуточно", "12,75", "27.11.2026", "<dd>Нет</dd>"):
            self.assertIn(label, site)

    def test_work_categories_filter_calendar_journal_and_reminders(self):
        with closing(connect(self.db)) as db:
            kinds = {row["code"]: row["id"] for row in db.execute("SELECT * FROM catalog WHERE kind='work_type'")}
        for title, category, due in (
            ("Уборка контрольная", "work-2", "2026-12-03"),
            ("Ремонт контрольный", "work-4", "2026-12-03"),
            ("Уборка с просрочкой", "work-2", "2026-11-26"),
        ):
            self.assertEqual(self.post("/works/new", site_id=1, type_id=kinds[category], title=title, due=due).status_code, 303)
        page = self.client.get(f"/works?month=2026-12&category={kinds['work-2']}").get_data(as_text=True)
        self.assertIn("Напоминания", page)
        self.assertIn("Уборка с просрочкой", page)
        self.assertIn("Уборка контрольная", page)
        self.assertIn("Поверка приборов учёта", page)
        self.assertNotIn("Ремонт контрольный", page)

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

    def test_deviation_boundaries_and_monetary_priority(self):
        for actual, label in ((1049, "normal"), (1050, "small"), (1150, "watch"),
                              (1200, "overuse"), (1299, "overuse"), (1300, "high")):
            self.assertEqual(deviation(actual, 1000, "heat", None)["level"], label)
        self.assertFalse(deviation(1200, 1000, "electricity", None)["requires_review"])
        self.assertFalse(deviation(499, 0, "water", None)["requires_review"])
        self.assertTrue(deviation(500, 0, "water", None)["requires_review"])
        self.assertIsNone(deviation(500, 0, "water", None)["percent"])
        queue = self.analytics()["review_queue"]
        self.assertEqual(len(queue), 8)
        self.assertEqual([item["cents"] for item in queue], sorted((item["cents"] for item in queue), reverse=True))
        self.assertGreater(max(item["percent"] for item in queue), queue[0]["percent"])

    def test_review_from_signal_records_result_and_leaves_queue(self):
        queue = self.analytics()["review_queue"]
        signal = next(a for a in queue if a["site"]["id"] == 26 and a["resource"]["code"] == "water")
        self.assertIn("в закрытом отделении", signal["checks"][0]["title"])
        page = "/works/new?site=26&alert_month=2026-10&alert_resource=water"
        work_form = self.client.get(page).get_data(as_text=True)
        self.assertIn(signal["checks"][0]["title"], work_form)
        self.assertIn('name="contractor" value="Бригада № 2"', work_form)
        fields = dict(site_id="26", type_id="11", title="Проверка водомера", due="2026-11-27", contractor="Бригада № 3")
        self.assertEqual(self.post(page, **fields).status_code, 303)
        job = next(r for r in self.client.get("/api/v1/works").json["items"] if r["alert_month"] == "2026-10")
        self.assertEqual(job["contractor"], fields["contractor"])
        edit = f"/works/{job['id']}/edit"
        self.assertEqual(self.post(page, **fields).location, edit)
        self.post(edit, **(fields | {"site_id": "1"}))
        self.post(f"/works/{job['id']}/state", state="done")
        linked = next(a for a in self.analytics()["review_queue"] if a["review"])
        self.assertEqual(linked["review"]["state"], "planned")
        self.assertEqual(linked["site"]["id"], 26)
        closed = self.post(f"/works/{job['id']}/state", state="done",
                           confirmed_cause="Течь сливного бачка", action_taken="Заменили уплотнение")
        self.assertEqual(closed.status_code, 303)
        result = self.analytics()
        self.assertFalse(any(a["review"] for a in result["review_queue"]))
        review = next(a["review"] for a in result["alerts"] if a["review"])
        self.assertEqual((review["confirmed_cause"], review["action_taken"]), ("Течь сливного бачка", "Заменили уплотнение"))
        stored = next(r for r in self.client.get("/api/v1/works").json["items"] if r["id"] == job["id"])
        self.assertEqual((stored["state"], stored["action_taken"]), ("done", "Заменили уплотнение"))

    def test_opening_reading_before_month_end_and_partial_baseline(self):
        self.post("/role", role="admin")
        created = self.post("/sites/new", code="NEW", name="Новое отделение", region="Москва", city="Москва",
                            address="Новая улица", area="100", floors="1", hours="09:00–18:00",
                            responsible="Проверка", type_id="5")
        self.assertEqual(created.status_code, 303)
        book = Workbook()
        book.active.append(["site_code", "resource", "month", "value", "start_date", "start_value"])
        book.active.append(["NEW", "electricity", "2026-10", None, date(2026, 10, 16), 120])
        stream = io.BytesIO()
        book.save(stream)
        stream.seek(0)
        response = self.post("/readings", action="import", file=(stream, "opening.xlsx"))
        self.assertEqual(response.status_code, 303)
        report = self.analytics()
        row = next(r for r in report["rows"] if r["site"]["code"] == "NEW")
        self.assertIsNone(row["now"]["usage"])
        self.assertEqual(row["now"]["start_date"], "2026-10-16")
        journal = self.client.get(response.location).get_data(as_text=True).split("Журнал показаний", 1)[1]
        self.assertIn("<small>NEW</small>", journal)
        self.assertIn("Ожидается итоговое", journal)
        self.assertIn('datetime="2026-10-16"', journal)
        edit = "/readings?edit=1&site=NEW&resource=electricity&month=2026-10"
        form = self.client.get(edit)
        self.assertEqual(form.status_code, 200)
        self.assertRegex(form.get_data(as_text=True), r'name="start_value"[^>]*value="120"')
        self.assertEqual(self.post(edit, value="", start_value="121").status_code, 303)
        peers = [r for r in report["rows"] if r["site"]["region"] == "Москва"
                 and r["site"]["type_id"] == 5 and r["site"]["code"] != "NEW" and r["now"]["usage"] is not None]
        monthly = median(r["now"]["usage"] / r["site"]["area"] * 100 for r in peers)
        response = self.post(edit, value="129")
        self.assertEqual(response.status_code, 303)
        row = next(r for r in self.analytics()["rows"] if r["site"]["code"] == "NEW")
        self.assertEqual(row["now"]["usage"], 8000)
        self.assertEqual(row["now"]["observed_days"], 16)
        self.assertEqual(row["expected"]["usage"], round(monthly * 16 / 31))
        journal = self.client.get(response.location).get_data(as_text=True).split("Журнал показаний", 1)[1]
        self.assertEqual(journal.count("<small>NEW</small>"), 1)
        self.assertIn("Стартовое 121", journal)
        self.assertIn("129 кВт·ч", journal)

        moved = self.post("/readings", site_code="NEW", resource="electricity", month="2026-09",
                          start_date="2026-09-30", start_value="100")
        self.assertIn("Стартовое показание уже сохранено за другой месяц", moved.get_data(as_text=True))
        current = next(r["now"] for r in self.analytics()["rows"] if r["site"]["code"] == "NEW")
        self.assertEqual((current["start_date"], current["usage"]), ("2026-10-16", 8000))

    def test_edit_clears_only_explicitly_blank_shared_monthly_fields(self):
        edit = "/readings?edit=1&site=ЭК-001&resource=water&month=2026-10"

        def current():
            return next(row["now"] for row in self.analytics("&resource=water")["rows"]
                        if row["site"]["code"] == "ЭК-001")

        self.assertEqual(self.post(edit, visitors="1234", working_days="11", heating_degree_days="222.5").status_code, 303)
        self.assertEqual((current()["visitors"], current()["working_days"], current()["heating_degree_days"]),
                         (1234, 11, 222.5))

        # Blank cells in an import still mean that no monthly conditions were supplied.
        value = current()["value"] / 1000
        csv_file = io.BytesIO(f"site_code,resource,month,value,visitors,working_days,heating_degree_days\n"
                              f"ЭК-001,water,2026-10,{value},,,\n".encode())
        self.assertEqual(self.post("/readings", action="import", file=(csv_file, "readings.csv")).status_code, 303)
        before = current()
        self.assertEqual((before["visitors"], before["working_days"], before["heating_degree_days"]), (1234, 11, 222.5))

        self.assertEqual(self.post(edit, working_days="", heating_degree_days="0").status_code, 303)
        cleared = current()
        self.assertEqual((cleared["visitors"], cleared["heating_degree_days"]), (1234, 0))
        self.assertEqual(cleared["heating_degree_days_source"], "recorded")
        self.assertNotEqual(cleared["working_days_source"], "recorded")

        self.assertEqual(self.post(edit, visitors="", heating_degree_days="").status_code, 303)
        cleared = current()
        self.assertIsNone(cleared["visitors"])
        self.assertNotEqual(cleared["heating_degree_days_source"], "recorded")

    def test_disputed_baseline_uses_working_days_and_heating_degree_days(self):
        with closing(connect(self.db)) as db, db:
            for n in range(5):
                db.execute(
                    """INSERT INTO sites(code,name,region,city,address,area,floors,hours,responsible,type_id)
                       VALUES (?,?,'Контрольный регион','Город','Улица',100,1,'09:00–18:00','Проверка',5)""",
                    (f"QA-{n}", f"Отделение {n}"),
                )
        rows = [
            ("QA-0", "electricity", "2024-09", 0, "", ""), ("QA-0", "electricity", "2024-10", 800, 16, ""),
            ("QA-0", "electricity", "2025-09", 2000, "", ""), ("QA-0", "electricity", "2025-10", 2900, 18, ""),
            ("QA-0", "electricity", "2026-09", 4000, "", ""), ("QA-0", "electricity", "2026-10", 5300, 24, ""),
            ("QA-0", "heat", "2024-09", 0, "", ""), ("QA-0", "heat", "2024-10", 4, "", 200),
            ("QA-0", "heat", "2025-09", 10, "", ""), ("QA-0", "heat", "2025-10", 15, "", 250),
            ("QA-0", "heat", "2026-09", 20, "", ""), ("QA-0", "heat", "2026-10", 26, "", 300),
        ]
        for n in range(1, 5):
            rows.extend(((f"QA-{n}", "electricity", "2026-09", 0, "", ""),
                         (f"QA-{n}", "electricity", "2026-10", 1000, "", "")))
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(("site_code", "resource", "month", "value", "working_days", "heating_degree_days"))
        writer.writerows(rows)
        response = self.post("/readings", action="import", file=(io.BytesIO(stream.getvalue().encode()), "conditions.csv"))
        self.assertEqual(response.status_code, 303)
        electric = self.analytics()
        site = next(r for r in electric["rows"] if r["site"]["code"] == "QA-0")
        self.assertTrue(site["historical_dispute"])
        self.assertEqual(site["expected"]["usage"], 1_200_000)
        self.assertEqual([p["month"] for p in site["historical"]["periods"]], ["2025-10", "2024-10"])
        self.assertFalse(site["deviation"]["requires_review"])
        heating = next(r for r in self.analytics("&resource=heat")["rows"] if r["site"]["code"] == "QA-0")
        self.assertEqual((heating["expected"]["usage"], heating["deviation"]["percent"]), (6000, 0))

    def test_new_analytics_fields_and_export_reconcile(self):
        report = self.analytics('&compare=year')
        page = self.client.get('/analytics?month=2026-10&compare=year').get_data(as_text=True)
        self.assertIn('Причины изменения', page)
        self.assertIn('Стоимость отклонения', page)
        self.assertIn('Потенциал экономии до', page)
        self.assertIn('при устранении всего перерасхода', page)
        self.assertIn('month=2026-10', page)
        exported = self.client.get('/analytics/export.csv?month=2026-10&compare=year')
        records = list(csv.DictReader(io.StringIO(exported.data.decode('utf-8-sig')), delimiter=';'))
        by_code = {r['Код']: r for r in records}
        for row in report['rows']:
            bridge = row['cost_bridge']
            record = by_code[row['site']['code']]
            if row['expected']:
                self.assertEqual(float(record['Ориентир']), row['expected']['usage'] / 1000)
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

    def test_scenario_reconciles_costs_and_requires_comparable_service(self):
        fields = dict(electricity_base_usage="1000", electricity_base_rate="8", electricity_option_usage="750",
                      electricity_option_rate="8", base_fixed="12000", option_fixed="11000", investment="6000")
        self.assertEqual(self.post("/scenarios", **fields).status_code, 422)
        result = self.post("/scenarios", **fields, same_service="1")
        page = result.get_data(as_text=True)
        self.assertEqual(result.status_code, 200)
        self.assertIn("20\u202f000 ₽/год", page)
        self.assertIn("17\u202f000 ₽/год", page)
        self.assertIn("24 мес.", page)
        self.assertIn("Исключены из расчёта", page)
        self.assertEqual(self.post("/scenarios", **(fields | {"electricity_option_rate": ""}), same_service="1").status_code, 422)
        result = self.post("/scenarios", **(fields | {"option_fixed": "20000"}), same_service="1")
        self.assertIn("Окупаемость не рассчитывается", result.get_data(as_text=True))
