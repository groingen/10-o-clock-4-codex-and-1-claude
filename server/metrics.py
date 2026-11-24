from collections import defaultdict
from statistics import median

from .db import shift_month

THRESHOLD = 0.20
TIPS = {
    "electricity": ("Проверить график освещения и вентиляции", "Сверьте режим оборудования с часами работы. Проверьте потребление после закрытия."),
    "heat": ("Проверить настройки теплового узла", "Сравните температуру подачи и режим отопления с похожими объектами."),
    "water": ("Проверить счётчик и утечки", "Снимите контрольное показание вне рабочего времени и осмотрите арматуру."),
    "gas": ("Проверить настройки газового оборудования", "Попросите эксплуатацию сверить график работы и показания прибора."),
}


def month_usage(current, previous):
    if current is None or previous is None:
        return None
    if current["previous_final"] is not None:
        return current["previous_final"] - previous["value"] + current["value"]
    return current["value"] - previous["value"]


def cents(milli_units, rate):
    return (milli_units * rate + 50_000) // 100_000


def comparison_month(month, mode):
    return shift_month(month, -12 if mode == "year" else -1)


def summary(db, sites, resources, month, resource_id, mode="month"):
    ids = {site["id"] for site in sites}
    start = shift_month(month, -13)
    readings = {
        (r["site_id"], r["resource_id"], r["month"]): r
        for r in db.execute("SELECT * FROM readings WHERE month BETWEEN ? AND ?", (start, month))
        if r["site_id"] in ids
    }
    traffic = {
        (r["site_id"], r["month"]): r["visitors"]
        for r in db.execute("SELECT * FROM attendance WHERE month BETWEEN ? AND ?", (start, month))
        if r["site_id"] in ids
    }
    rates = defaultdict(list)
    for r in db.execute("SELECT * FROM tariffs WHERE start_month<=? ORDER BY start_month DESC", (month,)):
        rates[r["region"], r["resource_id"]].append((r["start_month"], r["rate"]))

    def evaluate(site, rid, key):
        sid = site["id"]
        current = readings.get((sid, rid, key))
        previous = readings.get((sid, rid, shift_month(key, -1)))
        quantity = month_usage(current, previous)
        rate = next((v for k, v in rates[site["region"], rid] if k <= key), None)
        visitors = traffic.get((sid, key))
        return {
            "usage": quantity,
            "cents": cents(quantity, rate) if quantity is not None and rate is not None else None,
            "rate": rate,
            "visitors": visitors,
            "value": current["value"] if current is not None else None,
        }

    previous_month = comparison_month(month, mode)
    rows, alerts = [], []
    for site in sites:
        current = evaluate(site, resource_id, month)
        previous = evaluate(site, resource_id, previous_month)
        quantity = current["usage"]
        base = previous["usage"]
        rows.append({
            "site": dict(site),
            "now": current,
            "previous": previous,
            "change": ((quantity - base) / base * 100) if quantity is not None and base else None,
            "per_area": quantity / 1000 / site["area"] if quantity is not None else None,
            "per_visitor": quantity / 1000 / current["visitors"] if quantity is not None and current["visitors"] else None,
        })
        for res in resources:
            new = current if res["id"] == resource_id else evaluate(site, res["id"], month)
            histori = evaluate(site, res["id"], shift_month(month, -12))["usage"]
            if histori is not None:
                baseline = histori
                based_on = "тот же месяц прошлого года"
            else:
                recent = [evaluate(site, res["id"], shift_month(month, -i))["usage"] for i in (1, 2, 3)]
                available = [q for q in recent if q is not None]
                if len(available) < 2:
                    continue
                baseline = round(median(available))
                based_on = "медиана последних месяцев"
            actual = new["usage"]
            if actual is None or baseline <= 0 or actual - baseline < max(1, round(baseline * THRESHOLD)):
                continue
            title, detail = TIPS.get(res["code"], ("Проверить потребление ресурса", "Сверьте показания и режим эксплуатации с предыдущими периодами."))
            excess = actual - baseline
            alerts.append({
                "site": dict(site), "resource": dict(res), "actual": actual, "baseline": baseline,
                "excess": excess, "percent": (actual - baseline) / baseline * 100,
                "cents": cents(excess, new["rate"]) if new["rate"] is not None else None,
                "rate": new["rate"], "based_on": based_on, "title": title, "detail": detail,
            })
    rows.sort(key=lambda x: (x["now"]["usage"] is None, -(x["now"]["usage"] or 0), x["site"]["code"]))
    alerts.sort(key=lambda x: (-x["percent"], x["site"]["code"], x["resource"]["id"]))
    totals = []
    for offset in range(5, -1, -1):
        key = shift_month(month, -offset)
        values = [v["usage"] for site in sites if (v := evaluate(site, resource_id, key))["usage"] is not None]
        totals.append({"month": key, "value": sum(values) if values else None, "count": len(values)})
    available_rows = [r for r in rows if r["now"]["usage"] is not None]
    comparable = [r for r in available_rows if r["previous"]["usage"] is not None]
    past_sum = sum(r["previous"]["usage"] for r in comparable)
    comparable_usage = sum(r["now"]["usage"] for r in comparable)
    priced = [r["now"]["cents"] for r in available_rows if r["now"]["cents"] is not None]
    return {
        "month": month, "previous_month": previous_month, "mode": mode,
        "rows": rows, "alerts": alerts, "series": totals,
        "sites_count": len(sites), "covered": len(available_rows), "priced": len(priced),
        "total_cost": sum(priced) if priced else None,
        "total_usage": sum(r["now"]["usage"] for r in available_rows) if available_rows else None,
        "change": ((comparable_usage - past_sum) / past_sum * 100) if past_sum else None,
        "comparable_count": len(comparable),
    }
