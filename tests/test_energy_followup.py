import tempfile
import unittest
from calendar import monthrange
from contextlib import closing
from pathlib import Path

from scripts.demo_energy import demo
from scripts.evaluate_energy import MONTH, evaluate, populate
from scripts.pilot_energy import synthetic_pilot
from server.app import create_app
from server.conditions import calendar_days, sync_weather
from server.db import connect


class EnergyFollowupTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.sqlite3"
        app = create_app({"TESTING": True, "SEED_DEMO": False, "SECRET_KEY": "test",
                          "DATABASE": str(self.path), "UPLOAD_DIR": str(self.path.parent / "photos")})
        with closing(connect(self.path)) as db, db:
            populate(db, list(db.execute("SELECT * FROM catalog WHERE kind='resource'")))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(role="operations", _csrf="test-token")

    def post(self, path, **data):
        return self.client.post(path, data={"csrf": "test-token", **data})

    def report(self, resource="electricity"):
        return self.client.get("/api/v1/analytics", query_string={"month": MONTH, "resource": resource}).json

    def test_regional_alert_and_role_scope(self):
        regional = self.report()["regional_alerts"]
        self.assertEqual([(a["region"], a["resource"]["code"]) for a in regional], [("regional", "electricity")])
        self.assertEqual((regional[0]["actual"], regional[0]["baseline"], regional[0]["comparable_sites"]),
                         (3_600_000, 2_400_000, 6))
        with self.client.session_transaction() as session:
            session["role"] = "staff"
        self.assertEqual(self.report()["regional_alerts"], [])

    def test_calendar_and_weather_cache_with_manual_precedence(self):
        self.assertEqual(calendar_days("Пн–пт 09:00–18:00", "2026-01", 1), 15)
        self.assertEqual(calendar_days("Пн–сб 09:00–18:00", "2026-12", 31), 0)
        self.assertIsNone(calendar_days("09:00–18:00", "2026-01", 1))
        calls = []

        def fake_fetch(host, path, **args):
            calls.append((host, path, args))
            if path == "/v1/search":
                return {"results": [
                    {"name": "Казань", "admin1": "Татарстан", "latitude": 55.8, "longitude": 49.1, "feature_code": "PPLA"},
                    {"name": "Казань", "admin1": "Кировская область", "feature_code": "PPL"},
                ]}
            days = monthrange(2025, 10)[1]
            return {"daily": {"time": [f"{MONTH}-{day:02d}" for day in range(1, days + 1)],
                              "temperature_2m_mean": [8] * days}}

        with closing(connect(self.path)) as db:
            with db:
                db.execute("UPDATE sites SET city=''")
                db.execute("UPDATE sites SET city='Казань',region='Республика Татарстан',hours='Пн–пт 09:00–18:00' WHERE id=1")
                db.execute("DELETE FROM monthly_conditions WHERE site_id=1 AND month=?", (MONTH,))
            self.assertEqual(sync_weather(db, MONTH + "-01", MONTH + "-31", fake_fetch), (31, []))
            self.assertEqual(sync_weather(db, MONTH + "-01", MONTH + "-31", fake_fetch), (0, []))
            self.assertEqual(len(calls), 2)
            now = next(row["now"] for row in self.report("heat")["rows"] if row["site"]["id"] == 1)
            self.assertEqual((now["heating_degree_days"], now["heating_degree_days_source"]), (310, "open-meteo"))
            self.assertEqual(now["working_days_source"], "calendar")
            with db:
                db.execute("INSERT INTO monthly_conditions VALUES (1,?,19,2200)", (MONTH,))
            now = next(row["now"] for row in self.report("heat")["rows"] if row["site"]["id"] == 1)
            self.assertEqual((now["working_days"], now["heating_degree_days"]), (19, 220))

    def test_closed_review_uses_first_complete_comparable_month_after_work(self):
        page = f"/works/new?site=1&alert_month={MONTH}&alert_resource=electricity"
        self.assertEqual(self.post(page, site_id="1", type_id="11", title="Проверка режима",
                                   due="2025-11-10").status_code, 303)

        def job():
            return self.client.get("/api/v1/works").json["items"][0]

        self.assertIsNone(job()["effect"])
        self.assertEqual(self.post(f"/works/{job()['id']}/state", state="done",
                                   confirmed_cause="Освещение", action_taken="Настроили расписание").status_code, 303)
        self.assertEqual(job()["effect"]["status"], "awaiting_reading")
        with closing(connect(self.path)) as db, db:
            db.execute("UPDATE works SET finished='2025-11-12'")
            for sid in range(1, 7):
                end = db.execute("SELECT value FROM readings WHERE site_id=? AND resource_id=1 AND month=?",
                                 (sid, MONTH)).fetchone()[0]
                db.execute("INSERT INTO readings VALUES (?,1,'2025-11',?,NULL)", (sid, end + 400_000))
                db.execute("INSERT INTO readings VALUES (?,1,'2025-12',?,NULL)",
                           (sid, end + 800_000 + (20_000 if sid == 1 else 0)))
        effect = job()["effect"]
        self.assertEqual((effect["status"], effect["after_month"], effect["estimated_reduction"]),
                         ("ready", "2025-12", 220_000))

    def test_effect_does_not_count_overlapping_work(self):
        page = f"/works/new?site=1&alert_month={MONTH}&alert_resource=electricity"
        self.assertEqual(self.post(page, site_id="1", type_id="11", title="Проверка режима",
                                   due="2025-11-10").status_code, 303)
        job = self.client.get("/api/v1/works").json["items"][0]
        self.assertEqual(self.post(f"/works/{job['id']}/state", state="done",
                                   confirmed_cause="Освещение", action_taken="Настроили расписание").status_code, 303)
        with closing(connect(self.path)) as db, db:
            db.execute("UPDATE works SET finished='2025-11-12' WHERE id=?", (job["id"],))
            other_id = db.execute("INSERT INTO works(site_id,type_id,title,due,state,finished) VALUES (1,11,'Другая мера','2025-12-01','done','2025-11-14')").lastrowid
            db.execute("INSERT INTO alert_reviews(site_id,resource_id,month,work_id) VALUES (1,1,'2025-09',?)", (other_id,))
        jobs = {work["id"]: work for work in self.client.get("/api/v1/works").json["items"]}
        self.assertEqual(jobs[job["id"]]["effect"]["status"], "overlapping_work")
        self.assertNotIn("estimated_reduction_cents", jobs[job["id"]]["effect"])
        calendar = self.client.get("/works?month=2025-11").get_data(as_text=True)
        self.assertNotIn("Другая мера", calendar)
        self.assertIn("Отдельный эффект не рассчитан", calendar)

    def test_labelled_evaluation(self):
        results = evaluate()["by_resource"]
        for resource in results.values():
            for level in resource.values():
                self.assertEqual((level["false_positives"], level["false_negatives"]), (0, 0))

    def test_configured_threshold_applies_to_analytics_and_work(self):
        self.client.application.config["REVIEW_THRESHOLDS"] = {"water": 0.7}
        report = self.report("water")
        row = next(row for row in report["rows"] if row["site"]["id"] == 1)
        self.assertEqual(row["deviation"]["threshold_percent"], 70)
        self.assertFalse(row["deviation"]["requires_review"])
        self.assertEqual(self.client.get(f"/works/new?site=1&alert_month={MONTH}&alert_resource=water").status_code, 404)
        self.assertTrue(any(a["resource"]["code"] == "electricity" for a in report["review_queue"]))

    def test_separate_pilot_and_demo_replay(self):
        pilot = synthetic_pilot()
        self.assertEqual((pilot["calibration_labels"], pilot["test_labels"]), (384, 384))
        heat = pilot["test"]["heat"]
        self.assertEqual((heat["default"]["fn"], heat["calibrated"]["fn"]), (5, 2))
        self.assertGreater(heat["calibrated"]["unavailable"], 0)
        evidence = demo()
        self.assertEqual(evidence["local"]["estimated_reduction_m3"], 1.8)
        self.assertEqual((evidence["regional"]["regional_signals"], evidence["regional"]["site_signals"]), (1, 0))

    def test_advice_rating_distinguishes_zero_and_updates_existing_vote(self):
        def check(report):
            signal = next(item for item in report["alerts"]
                          if item["site"]["id"] == 1 and item["resource"]["code"] == "water")
            return signal["checks"][0]

        url = f"/api/v1/analytics?month={MONTH}&resource=water"
        report = self.report("water")
        advice = check(report)
        self.assertEqual(advice["rating"], {"count": 0, "average": None, "mine": None})
        page = f"/works/new?site=1&alert_month={MONTH}&alert_resource=water"
        self.assertEqual(self.post(page, site_id="1", type_id="11", title="Сверка", due="2025-11-10",
                                   advice_code=advice["code"]).status_code, 303)
        job = self.client.get("/api/v1/works").json["items"][0]
        self.post(f"/works/{job['id']}/state", state="done", confirmed_cause="Утечка",
                  action_taken="Устранили течь", advice_applied="1")
        with closing(connect(self.path)) as db, db:
            db.execute("UPDATE works SET finished='2025-11-10' WHERE id=?", (job["id"],))

        url_rating = "/api/v1/advice-ratings"
        payload = {"site_id": 1, "resource": "water", "month": MONTH, "advice_code": advice["code"]}
        token = report["advice_rating"]["csrf_token"]
        self.assertEqual(self.client.post(url_rating, json={**payload, "stars": 0},
                                         headers={"X-CSRF-Token": token}).status_code, 409)
        pending = "/api/v1/advice-feedback?site_id=1&resource=water&submitted_month=2025-11"
        self.assertIsNone(self.client.get(pending).json["item"])
        self.post("/readings", site_code="isolated-1", resource="water", month="2025-11", value="37.8", visitors="1000")
        self.assertEqual(self.client.get(pending).json["item"]["advice_code"], advice["code"])
        response = self.client.post(url_rating, json={**payload, "stars": 0}, headers={"X-CSRF-Token": token})
        self.assertEqual(response.json["rating"], {"count": 1, "average": 0, "mine": 0})
        self.assertIsNone(self.client.get(pending).json["item"])

        second = self.client.application.test_client()
        with second.session_transaction() as session:
            session["role"] = "staff"
        other_report = second.get(url).json
        self.assertEqual(check(other_report)["rating"], {"count": 1, "average": 0, "mine": None})
        response = second.post(url_rating, json={**payload, "stars": 5},
                               headers={"X-CSRF-Token": other_report["advice_rating"]["csrf_token"]})
        self.assertEqual(response.json["rating"], {"count": 2, "average": 2.5, "mine": 5})

        self.post("/role", role="staff")
        report = self.client.get(url).json
        self.assertEqual(check(report)["rating"]["mine"], 0)
        response = self.client.post(url_rating, json={**payload, "stars": 3},
                                    headers={"X-CSRF-Token": report["advice_rating"]["csrf_token"]})
        self.assertEqual(response.json["rating"], {"count": 2, "average": 4, "mine": 3})
        self.assertEqual(check(self.client.get(url).json)["rating"], response.json["rating"])

    def test_advice_rating_requires_valid_score_permission_and_visible_advice(self):
        with self.client.session_transaction() as session:
            session["role"] = "staff"
        url = "/api/v1/advice-ratings"
        payload = {"site_id": 1, "resource": "water", "month": MONTH, "advice_code": "water_after_hours", "stars": 5}
        token = self.report()["advice_rating"]["csrf_token"]
        headers = {"X-CSRF-Token": token}
        self.assertEqual(self.client.post(url, json=payload).status_code, 400)
        for invalid in (-1, 6, 2.5, True, "5", None):
            self.assertEqual(self.client.post(url, json={**payload, "stars": invalid}, headers=headers).status_code, 400)
        self.assertEqual(self.client.post(url, json={**payload, "site_id": 2}, headers=headers).status_code, 404)
        self.assertEqual(self.client.post(url, json={**payload, "advice_code": "invented"}, headers=headers).status_code, 404)
        with self.client.session_transaction() as session:
            session["role"] = "leader"
        self.assertEqual(self.report()["advice_rating"], {"can_rate": False})
        self.assertEqual(self.client.post(url, json=payload, headers=headers).status_code, 403)

    def test_advice_skip_advances_once_and_is_private_to_session(self):
        report = self.report("water")
        target = next(item for item in report["review_queue"]
                      if item["site"]["id"] == 1 and item["resource"]["code"] == "water")
        first = target["advice"]["current"]["code"]
        self.assertEqual(target["advice"]["mode"], "rules")
        self.assertTrue(target["advice"]["has_next"])
        payload = {"site_id": 1, "resource": "water", "month": MONTH, "advice_code": first}
        headers = {"X-CSRF-Token": report["advice_rating"]["csrf_token"]}
        url = "/api/v1/advice-skips"
        advanced = self.client.post(url, json=payload, headers=headers).json["advice"]
        self.assertNotEqual(advanced["current"]["code"], first)
        self.assertEqual(self.client.post(url, json=payload, headers=headers).json["advice"], advanced)
        other = self.client.application.test_client()
        with other.session_transaction() as session:
            session["role"] = "operations"
        other_report = other.get(f"/api/v1/analytics?month={MONTH}&resource=water").json
        other_signal = next(item for item in other_report["review_queue"]
                            if item["site"]["id"] == 1 and item["resource"]["code"] == "water")
        self.assertEqual(other_signal["advice"]["current"]["code"], first)
        exhausted = self.client.post(url, json={**payload, "advice_code": advanced["current"]["code"]}, headers=headers)
        self.assertEqual(exhausted.json["advice"], {"mode": "rules", "current": None, "has_next": False, "remaining": 0})
        self.assertTrue(self.report("water")["review_queue"])

    def test_completed_rated_advice_moves_up_only_for_later_similar_signals(self):
        report = self.report("water")
        headers = {"X-CSRF-Token": report["advice_rating"]["csrf_token"]}
        payload = {"site_id": 1, "resource": "water", "month": MONTH, "advice_code": "water_after_hours"}
        skipped = self.client.post("/api/v1/advice-skips", json=payload, headers=headers)
        self.assertEqual(skipped.json["advice"]["current"]["code"], "verify_reading")
        page = f"/works/new?site=1&alert_month={MONTH}&alert_resource=water"
        self.assertEqual(self.post(page, site_id="1", type_id="11", title="Сверка", due="2025-11-10",
                                   advice_code="verify_reading").status_code, 303)
        job = self.client.get("/api/v1/works").json["items"][0]
        status_path = f"/works/{job['id']}/state"
        self.post(status_path, state="done", confirmed_cause="Ошибка показания", action_taken="Исправили")
        self.assertEqual(self.client.get("/api/v1/works").json["items"][0]["state"], "planned")
        self.post(status_path, state="done", confirmed_cause="Ошибка показания", action_taken="Исправили", advice_applied="1")
        with closing(connect(self.path)) as db, db:
            db.execute("UPDATE works SET finished='2025-11-10' WHERE id=?", (job["id"],))
            for sid in range(1, 7):
                db.execute("INSERT INTO readings VALUES (?,3,'2025-11',?,NULL)", (sid, 38_000 if sid == 1 else 36_000))
                db.execute("INSERT INTO attendance VALUES (?,'2025-11',1000)", (sid,))
            db.execute("UPDATE readings SET value=33000 WHERE site_id=1 AND resource_id=3 AND month=?", (MONTH,))

        def later():
            report = self.client.get("/api/v1/analytics?month=2025-11&resource=water").json
            return next(item["advice"] for item in report["review_queue"]
                        if item["site"]["id"] == 1 and item["resource"]["code"] == "water")

        self.assertEqual(later()["current"]["code"], "water_after_hours")
        self.assertFalse(any(a["site"]["id"] == 1 and a["resource"]["code"] == "water"
                             for a in self.report("water")["alerts"]))
        rating = self.client.post("/api/v1/advice-ratings", headers=headers,
                                  json={**payload, "advice_code": "verify_reading", "stars": 5})
        self.assertEqual(rating.status_code, 200)
        ranked = later()
        self.assertEqual((ranked["mode"], ranked["current"]["code"]), ("history", "verify_reading"))
        self.assertEqual(ranked["current"]["evidence"]["rating_count"], 1)
