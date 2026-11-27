"""Replay the local and regional energy scenarios through the server API."""

import csv
import io
import json
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from server.app import create_app
from server.db import connect

from .evaluate_energy import MONTH, USAGE, populate


class ReplayDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 1, 12)


class NovemberDate(date):
    @classmethod
    def today(cls):
        return cls(2025, 11, 12)


def demo():
    with TemporaryDirectory() as tmp:
        target = Path(tmp) / "demo.sqlite"
        app = create_app({"TESTING": True, "SEED_DEMO": False, "SECRET_KEY": "demo",
                          "DATABASE": str(target), "UPLOAD_DIR": str(Path(tmp) / "photos")})
        with closing(connect(target)) as db, db:
            populate(db, list(db.execute("SELECT * FROM catalog WHERE kind='resource'")))
            db.execute("INSERT INTO tariffs VALUES ('isolated',3,'2024-01',700000)")
            endings = list(db.execute(
                """SELECT s.code, r.value FROM readings r JOIN sites s ON s.id=r.site_id
                   WHERE s.region='isolated' AND r.resource_id=3 AND r.month=?""", (MONTH,)
            ))
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(role="operations", _csrf="demo-token")

        def post(path, **form):
            response = client.post(path, data={"csrf": "demo-token", **form})
            if response.status_code != 303:
                raise RuntimeError(f"{path} returned {response.status_code}")
            return response

        report = client.get(f"/api/v1/analytics?month={MONTH}&resource=water").get_json()
        local = next(signal for signal in report["review_queue"] if signal["resource"]["code"] == "water")
        regional = client.get(f"/api/v1/analytics?month={MONTH}&region=regional").get_json()
        if len(regional["regional_alerts"]) != 1 or regional["alerts"]:
            raise RuntimeError("Ожидается один региональный сигнал.")
        post(f"/works/new?site={local['site']['id']}&alert_month={MONTH}&alert_resource=water",
             site_id=local["site"]["id"], type_id=11, due="2025-11-12", title=local["title"], description=local["detail"])
        work = client.get("/api/v1/works").get_json()["items"][0]
        with patch("server.app.date", NovemberDate):
            post(f"/works/{work['id']}/state", state="done", confirmed_cause="Течь сливного бачка",
                 action_taken="Заменили уплотнение")
            work = client.get("/api/v1/works").get_json()["items"][0]
        if work["effect"]["status"] != "awaiting_reading":
            raise RuntimeError("Ожидаются показания за полный месяц после выполнения.")
        values = io.StringIO()
        writer = csv.writer(values)
        writer.writerow(("site_code", "resource", "month", "value", "visitors"))
        for site, end in endings:
            for index, month in enumerate(("2025-11", "2025-12"), 1):
                writer.writerow((site, "water", month, (end + index * USAGE["water"]) / 1000, 1000))
        post("/readings", action="import", file=(io.BytesIO(values.getvalue().encode()), "after.csv"))
        with patch("server.app.date", ReplayDate):
            work = client.get("/api/v1/works").get_json()["items"][0]
        effect = work["effect"]
        if effect["status"] != "ready" or effect["estimated_reduction"] != 1800:
            raise RuntimeError("Проверьте расчёт после работы.")
        closed = client.get(f"/api/v1/analytics?month={MONTH}&resource=water").get_json()
        if any(signal["site"]["id"] == local["site"]["id"] and signal["resource"]["code"] == "water"
               for signal in closed["review_queue"]):
            raise RuntimeError("Закрытая проверка осталась в очереди.")
        signal = regional["regional_alerts"][0]
        return {
            "source": "synthetic",
            "local": {
                "site": local["site"]["code"], "actual_m3": local["actual"] / 1000,
                "expected_m3": local["baseline"] / 1000, "checks": local["checks"],
                "cause": work["confirmed_cause"], "action": work["action_taken"],
                "effect_month": effect["after_month"], "estimated_reduction_m3": effect["estimated_reduction"] / 1000,
                "estimated_reduction_rubles": effect["estimated_reduction_cents"] / 100,
            },
            "regional": {
                "region": signal["region"], "resource": signal["resource"]["code"],
                "comparable_sites": signal["comparable_sites"], "excess_percent": signal["percent"],
                "regional_signals": len(regional["regional_alerts"]), "site_signals": len(regional["alerts"]),
            },
        }


if __name__ == "__main__":
    print(json.dumps(demo(), ensure_ascii=False, indent=2))
