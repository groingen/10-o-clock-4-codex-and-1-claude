"""Reproducible scenario evaluation on a temporary, labelled database."""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from server.db import connect, init_db
from server.metrics import summary

MONTH = "2025-10"
SITE_COUNT = 6
SCENARIOS = ("isolated", "regional", "holiday", "cold", "meter_change")
USAGE = {"electricity": 400_000, "heat": 2_000, "water": 3_000, "gas": 30_000}


def populate(db, resources):
    for region in SCENARIOS:
        for index in range(SITE_COUNT):
            code = f"{region}-{index + 1}"
            site_id = db.execute(
                """INSERT INTO sites(code,name,region,city,address,area,floors,hours,responsible,type_id)
                   VALUES (?,?,?,'Город','Улица',100,1,'09:00–18:00','Проверка',5)""",
                (code, code, region),
            ).lastrowid
            for key in ("2024-10", MONTH):
                current = key == MONTH
                working_days = 16 if current and region == "holiday" and index == 0 else 24
                degree_days = 300 if current and region == "cold" else 200
                db.execute("INSERT INTO monthly_conditions VALUES (?,?,?,?)",
                           (site_id, key, working_days, degree_days * 10))
                db.execute("INSERT INTO attendance VALUES (?,?,1000)", (site_id, key))
                for resource in resources:
                    kind, resource_id = resource["code"], resource["id"]
                    baseline = USAGE[kind]
                    amount = baseline
                    if current:
                        if region == "isolated" and index == 0:
                            amount = baseline * 8 // 5
                        if region == "regional" and kind == "electricity":
                            amount = baseline * 3 // 2
                        if region == "holiday" and kind in {"electricity", "gas"}:
                            amount = baseline * working_days // 24
                        if region == "cold" and kind == "heat":
                            amount = baseline * degree_days // 200
                    start = baseline * (10 if current else 1)
                    db.execute("INSERT INTO readings VALUES (?,?,?,?,NULL)",
                               (site_id, resource_id, key[:4] + "-09", start))
                    end, old_final = start + amount, None
                    if current and region == "meter_change" and index == 0:
                        old_final, end = start + amount // 2, amount - amount // 2
                    db.execute("INSERT INTO readings VALUES (?,?,?,?,?)",
                               (site_id, resource_id, key, end, old_final))


def score(expected, observed, sample_count):
    true = len(expected & observed)
    false = len(observed - expected)
    missed = len(expected - observed)
    return {
        "true_positives": true, "false_positives": false, "false_negatives": missed,
        "precision": true / (true + false) if true + false else None,
        "recall": true / (true + missed) if true + missed else None,
        "false_signals_per_100": round(100 * false / sample_count, 2),
    }


def evaluate():
    with TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "evaluation.sqlite3"
        init_db(db_path, with_demo=False)
        with closing(connect(db_path)) as db, db:
            resources = list(db.execute("SELECT * FROM catalog WHERE kind='resource'"))
            populate(db, resources)
            sites = list(db.execute("SELECT * FROM sites"))
            report = summary(db, sites, resources, MONTH, resources[0]["id"])
    metrics = {}
    for code in USAGE:
        metrics[code] = {
            "sites": score({"isolated-1"}, {a["site"]["code"] for a in report["alerts"]
                                           if a["resource"]["code"] == code}, len(sites)),
            "regions": score({"regional"} if code == "electricity" else set(),
                             {a["region"] for a in report["regional_alerts"] if a["resource"]["code"] == code},
                             len(SCENARIOS)),
        }
    return {"source": "synthetic", "scenarios": SCENARIOS, "by_resource": metrics}


if __name__ == "__main__":
    result = evaluate()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    raise SystemExit(any(m["false_positives"] or m["false_negatives"]
                         for resource in result["by_resource"].values() for m in resource.values()))
