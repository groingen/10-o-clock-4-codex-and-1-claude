"""Project the same monthly calculations into the dashboard's chart and sparklines."""

from .db import shift_month
from .metrics import measurement_reader, summary


def telemetry(db, options, *, peer_sites=None, review_thresholds=None):
    sites, resources = options["filtered"], options["resource_list"]
    month, active = options["month"], options["resource"]
    months = [shift_month(month, offset) for offset in range(-17, 1)]
    measurements = measurement_reader(db, [*(peer_sites or ()), *sites], month)
    points = {r["id"]: [] for r in resources}
    sparks = {r["code"]: {s["id"]: [] for s in sites} for r in resources}

    reports = []
    for period in months:
        report = summary(db, sites, resources, period, active["id"], options["mode"], peer_sites=peer_sites,
                         review_thresholds=review_thresholds, measurements=measurements, include_resources=True)
        reports.append(report.pop("by_resource"))
    pairs = {r["id"]: {s["id"] for s in sites} for r in resources}
    if len(sites) > 1:
        for rows in reports:
            for rid, observations in rows.items():
                pairs[rid].intersection_update(site["id"] for site, reading, _, _ in observations
                                               if reading["usage"] is not None and reading["coverage"] == 1)
    monthly_coverage = {rid for rid, cohort in pairs.items() if sites and not cohort}

    for index, (period, rows) in enumerate(zip(months, reports)):
        for resource in resources:
            rid, code = resource["id"], resource["code"]
            actual, norm, prices, alerts = [], [], [], []
            for site, reading, expected, deviation in rows[rid]:
                value = reading["usage"]
                review = bool(deviation and deviation["requires_review"])
                percent = deviation["percent"] if deviation else None
                if index >= len(months) - 12:
                    sparks[code][site["id"]].append({
                        "month": period, "value": value / 1000 if value is not None else None,
                        "anomaly": review, "deltaPercent": percent,
                    })
                if value is None or (rid not in monthly_coverage and site["id"] not in pairs[rid]):
                    continue
                actual.append(value)
                if expected is not None:
                    norm.append(expected["usage"])
                if reading["cents"] is not None:
                    prices.append(reading["cents"])
                if review:
                    alerts.append((site["code"], percent))

            value = sum(actual) / 1000 if actual else None
            baseline = sum(norm) / 1000 if actual and len(norm) == len(actual) else None
            peak = max((item for item in alerts if item[1] is not None), key=lambda item: item[1], default=None)
            points[rid].append({
                "month": period, "value": value, "baseline": baseline, "count": len(actual),
                "cost": sum(prices) / 100 if prices else None, "priced": len(prices),
                "deltaPercent": (value - baseline) / baseline * 100 if baseline and value is not None else None,
                "anomalyCount": len(alerts), "anomalyTag": alerts[0][0] if len(alerts) == 1 else None,
                "peakSite": peak[0] if peak else None, "peakPercent": peak[1] if peak else None,
            })

    streams = []
    for resource in resources:
        rid = resource["id"]
        stream = points[rid]
        use_monthly_coverage = rid in monthly_coverage and any(point["value"] is not None for point in stream)
        seasonal = [
            {"month": shift_month(month, offset), "value": past["value"], "count": past["count"],
             "baseline": None, "deltaPercent": None, "cost": None, "anomalyCount": 0, "isReference": True,
             "sourceMonth": past["month"]}
            for offset, past in enumerate(stream[-12:-9], start=1) if rid not in monthly_coverage
        ]
        streams.append({"code": resource["code"], "name": resource["name"], "unit": resource["detail"],
                        "points": stream, "cohortCount": len(pairs[rid]), "monthlyCoverage": use_monthly_coverage,
                        "seasonal": seasonal if any(item["value"] is not None for item in seasonal) else []})
    return report, {"month": month, "total": len(sites), "active": active["code"],
                    "resourceStreams": streams, "sparks": sparks[active["code"]], "resourceSparks": sparks}
