import csv
import io
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook, load_workbook

from server.app import create_app
from server.db import connect
from server.metrics import cents, month_usage


class EnergyAppTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "test.sqlite3"
        self.app = create_app({"TESTING": True, "SECRET_KEY": "test-key", "DATABASE": str(self.db),
                               "UPLOAD_DIR": str(self.db.parent / "photos")})
        self.client = self.app.test_client()
        self.client.get("/")
        with self.client.session_transaction() as session:
            self.csrf = session["_csrf"]

    def post(self, path, **fields):
        return self.client.post(path, data={"csrf": self.csrf, **fields})

    def analytics(self, suffix=""):
        return self.client.get("/api/v1/analytics?month=2026-10" + suffix).json

    def test_pages_and_baseline(self):
        for route in ("/", "/sites", "/sites/1", "/readings", "/analytics", "/works", "/settings"):
            self.assertEqual(self.client.get(route).status_code, 200, route)
        result = self.analytics("&compare=year")
        self.assertEqual((result["sites_count"], result["covered"], result["previous_month"]), (48, 46, "2025-10"))
        self.assertTrue(any(x["site"]["id"] == 1 and x["resource"]["code"] == "electricity" for x in result["alerts"]))
        row = next(row for row in result["rows"] if row["site"]["id"] == 1)
        self.assertEqual(row["now"]["cents"], cents(row["now"]["usage"], row["now"]["rate"]))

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
        self.assertEqual(len(parsed), 50)
        excel = self.client.get("/analytics/export.xlsx?resource=water&month=2026-10")
        readback = load_workbook(io.BytesIO(excel.data), read_only=True, data_only=True)
        self.assertEqual(readback.active.max_row, 50)
        readback.close()

    def test_work_create_close_and_region_scope(self):
        result = self.post("/works/new", site_id="1", type_id="11", title="Проверка режима", due="2026-11-27")
        self.assertEqual(result.status_code, 303)
        job = next(r for r in self.client.get("/api/v1/works").json["items"] if r["title"] == "Проверка режима")
        self.assertEqual(self.post(f"/works/{job['id']}/state", state="done").status_code, 303)
        self.assertIn("Проверка режима", self.client.get(result.location).get_data(as_text=True))
        self.assertEqual(self.post("/role", role="regional").status_code, 303)
        self.assertEqual(len(self.client.get("/api/v1/sites").json["items"]), 16)
        self.assertEqual(self.post(f"/works/{job['id']}/state", state="planned").status_code, 404)
