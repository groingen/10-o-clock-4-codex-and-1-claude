"""Build a review sample or tune and evaluate thresholds on labelled months."""

import argparse
import csv
import json
import math
import random
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from server.db import ROOT, connect, init_db, shift_month
from server.imports import as_month
from server.metrics import THRESHOLD, summary

from .evaluate_energy import USAGE

CANDIDATES = (0.10, 0.15, 0.20, 0.25, 0.30, 0.35)
SAMPLE_FIELDS = ("site_code", "resource", "month", "split", "sample_weight", "actual", "confirmed", "notes")


def reports(db, month_resources, thresholds=None):
    sites = list(db.execute("SELECT * FROM sites"))
    resources = {r["code"]: r for r in db.execute("SELECT * FROM catalog WHERE kind='resource'")}
    for month, code in sorted(month_resources):
        resource = resources.get(code)
        if resource is None:
            raise ValueError(f"Неизвестный ресурс {code}")
        report = summary(db, sites, [resource], month, resource["id"], review_thresholds=thresholds)
        for row in report["rows"]:
            yield (row["site"]["code"], code, month), row


def results(labels, predictions):
    counts = dict(tp=0, fp=0, fn=0, tn=0, unavailable=0, unavailable_positive=0)
    weighted = dict(tp=0, fp=0, fn=0, tn=0)
    for key, (confirmed, weight) in labels.items():
        row = predictions.get(key)
        deviation = row["deviation"] if row else None
        if deviation is None:
            counts["unavailable"] += 1
            counts["unavailable_positive"] += int(confirmed)
            continue
        flagged = deviation["requires_review"]
        outcome = "tp" if confirmed and flagged else "fn" if confirmed else "fp" if flagged else "tn"
        counts[outcome] += 1
        weighted[outcome] += weight
    tp, fp, fn, tn = (weighted[k] for k in ("tp", "fp", "fn", "tn"))
    total = tp + fp + fn + tn
    return {
        **counts, "loss": round(2 * fn + fp, 6),
        "precision": round(tp / (tp + fp), 4) if tp + fp else None,
        "recall": round(tp / (tp + fn), 4) if tp + fn else None,
        "coverage": round((len(labels) - counts["unavailable"]) / len(labels), 4) if labels else None,
        "signals_per_100": round(100 * (tp + fp) / total, 2) if total else None,
        "false_signals_per_100": round(100 * fp / total, 2) if total else None,
    }


def run_pilot(db, splits):
    if not all(splits.get(split) for split in ("calibration", "test")):
        raise ValueError("Нужны подтверждённые наблюдения в обеих выборках.")
    calibration, test = splits["calibration"], splits["test"]
    if set(calibration) & set(test):
        raise ValueError("Выборки содержат одинаковые наблюдения.")
    calibration_sites = {key[0] for key in calibration}
    test_sites = {key[0] for key in test}
    if calibration_sites & test_sites and max(key[2] for key in calibration) >= min(key[2] for key in test):
        raise ValueError("Для повторяющихся отделений тестовые месяцы должны быть позже месяцев настройки.")

    chosen = {}
    evidence = {}
    for code in sorted({key[1] for key in calibration} | {key[1] for key in test}):
        train = {key: label for key, label in calibration.items() if key[1] == code}
        periods = {(key[2], code) for key in train}
        evidence[code] = {}
        for threshold in CANDIDATES:
            predicted = dict(reports(db, periods, {code: threshold}))
            evidence[code][threshold] = results(train, predicted)
        metrics = evidence[code][THRESHOLD]
        has_both = metrics["tp"] + metrics["fn"] > 0 and metrics["tn"] + metrics["fp"] > 0
        chosen[code] = min(CANDIDATES, key=lambda t: (evidence[code][t]["loss"], abs(t - THRESHOLD), t)) if has_both else THRESHOLD

    periods = {(key[2], key[1]) for key in test}
    unchanged = dict(reports(db, periods))
    proposed = dict(reports(db, periods, chosen))
    test_metrics = {}
    for code in chosen:
        labels = {key: label for key, label in test.items() if key[1] == code}
        test_metrics[code] = {"default": results(labels, unchanged), "calibrated": results(labels, proposed)}
    return {"candidate_thresholds": chosen, "calibration": evidence, "test": test_metrics,
            "calibration_labels": len(calibration), "test_labels": len(test)}


def generate_cohort(db, split, months, seed):
    rng = random.Random(seed)
    windows = set(months) | {shift_month(month, -12) for month in months}
    resources = list(db.execute("SELECT * FROM catalog WHERE kind='resource'"))
    labels = {}
    for cohort in range(4):
        region = f"{split}-{cohort}"
        for index in range(8):
            site = f"{region}-{index}"
            area = rng.randint(65, 160)
            sid = db.execute(
                """INSERT INTO sites(code,name,region,city,address,area,floors,hours,responsible,type_id)
                   VALUES (?,?,?,'Город','Улица',?,1,'09:00–18:00','Пилот',5)""", (site, site, region, area),
            ).lastrowid
            site_factor = rng.uniform(0.92, 1.08)
            for period, month in enumerate(sorted(windows), 1):
                sample = month in months
                season = int(month[-2:])
                workdays = rng.randint(15, 24)
                degree_days = (550 if season in (1, 10) else 200) * rng.uniform(0.78, 1.22)
                visitors = round(area * rng.uniform(7, 14))
                if rng.random() > 0.12:
                    db.execute("INSERT INTO attendance VALUES (?,?,?)", (sid, month, visitors))
                db.execute("INSERT INTO monthly_conditions VALUES (?,?,?,?)",
                           (sid, month, workdays if rng.random() > 0.1 else None,
                            round(degree_days * 10) if rng.random() > 0.1 else None))
                previous = shift_month(month, -1)
                for resource in resources:
                    code, rid = resource["code"], resource["id"]
                    load = visitors / 1000 if code == "water" else area / 100
                    if code == "heat":
                        load *= degree_days / 350
                    elif code != "water":
                        load *= workdays / 22
                    fault = sample and rng.random() < 0.15
                    shock = rng.uniform(0.16, 0.58) if fault else rng.uniform(-0.12, 0.15)
                    usage = round(USAGE[code] * load * site_factor * (1 + shock))
                    start = period * 10_000_000
                    if not sample or rng.random() > 0.05:
                        db.execute("INSERT INTO readings VALUES (?,?,?,?,NULL)", (sid, rid, previous, start))
                    if not sample or rng.random() > 0.04:
                        db.execute("INSERT INTO readings VALUES (?,?,?,?,NULL)", (sid, rid, month, start + usage))
                    if sample:
                        labels[site, code, month] = (fault, 1.0)
    return labels


def synthetic_pilot():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "pilot.sqlite"
        init_db(path, with_demo=False)
        with closing(connect(path)) as db, db:
            splits = {
                "calibration": generate_cohort(db, "calibration", ("2025-07", "2025-10", "2026-01"), 701),
                "test": generate_cohort(db, "test", ("2026-04", "2026-07", "2026-10"), 907),
            }
            return {"source": "synthetic", **run_pilot(db, splits)}


def write_review_sample(db, months, split, per_group, output):
    resources = [row[0] for row in db.execute("SELECT code FROM catalog WHERE kind='resource'")]
    strata = defaultdict(list)
    for key, row in reports(db, {(month, code) for month in months for code in resources}):
        if row["deviation"] is not None:
            strata[key[2], key[1], row["deviation"]["requires_review"]].append((key, row))
    writer = csv.writer(output)
    writer.writerow(SAMPLE_FIELDS)
    rng = random.Random(901)
    chosen = []
    for stratum in sorted(strata):
        population = sorted(strata[stratum], key=lambda item: item[0])
        count = min(per_group, len(population))
        for (site, code, month), row in rng.sample(population, count):
            if site.lstrip().startswith(("=", "+", "-", "@", "'")) or site.isdecimal():
                site = "'" + site
            chosen.append((site, code, month, split, len(population) / count, row["now"]["usage"], "", ""))
    rng.shuffle(chosen)
    writer.writerows(chosen)


def read_labels(paths):
    splits = defaultdict(dict)
    seen = set()
    for path in paths:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            if not {"site_code", "resource", "month", "split", "confirmed"} <= set(reader.fieldnames or ()):
                raise ValueError("В CSV не хватает полей для разметки.")
            for row in reader:
                confirmed = (row["confirmed"] or "").strip()
                if not confirmed:
                    continue
                split = row["split"]
                if split not in ("calibration", "test") or confirmed not in ("0", "1"):
                    raise ValueError("Допустимы split calibration или test и confirmed 0 или 1.")
                key = row["site_code"].removeprefix("'"), row["resource"], as_month(row["month"])
                weight = float(row.get("sample_weight") or 1)
                if key in seen or not math.isfinite(weight) or weight <= 0:
                    raise ValueError("Наблюдения должны быть уникальными, а вес положительным.")
                seen.add(key)
                splits[split][key] = (confirmed == "1", weight)
    return splits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("synthetic")
    sample = commands.add_parser("sample")
    sample.add_argument("--database", type=Path, required=True)
    sample.add_argument("--month", action="append", required=True, type=as_month)
    sample.add_argument("--split", choices=("calibration", "test"), required=True)
    sample.add_argument("--per-group", type=int, default=5)
    labelled = commands.add_parser("score")
    labelled.add_argument("--database", type=Path, required=True)
    labelled.add_argument("--labels", type=Path, action="append", required=True)
    args = parser.parse_args()
    try:
        if args.command == "synthetic":
            result = synthetic_pilot()
        else:
            with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)) as source, \
                    closing(sqlite3.connect(":memory:")) as db:
                source.backup(db)
                db.row_factory = sqlite3.Row
                db.executescript((ROOT / "server/schema.sql").read_text(encoding="utf-8"))
                if args.command == "sample":
                    if args.per_group < 1:
                        raise ValueError("Число наблюдений в группе должно быть положительным.")
                    write_review_sample(db, args.month, args.split, args.per_group, sys.stdout)
                    return
                result = {"source": "labelled_database", **run_pilot(db, read_labels(args.labels))}
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
