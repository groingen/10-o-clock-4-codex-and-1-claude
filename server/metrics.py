from calendar import monthrange
from collections import defaultdict
from fractions import Fraction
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


def days_in_month(month):
    return monthrange(*map(int, month.split("-")))[1]


def cost_bridge(current, previous):
    """Sequential volume-then-tariff bridge, in cents; residual is rounding only."""
    if any(v[k] is None for v in (current, previous) for k in ("usage", "rate")):
        return None
    q0, q1 = previous["usage"], current["usage"]
    p0, p1 = previous["rate"], current["rate"]
    # Round contributions to cents; retain the residual to reconcile rounded invoices.
    volume = cents(q1 - q0, p0)
    tariff = cents(q1, p1 - p0)
    delta = current["cents"] - previous["cents"]
    return {"delta_cents": delta, "volume_cents": volume, "tariff_cents": tariff,
            "rounding_cents": delta - volume - tariff,
            "method": "(Q1-Q0)*P0 + Q1*(P1-P0)",
            "q0": q0, "q1": q1, "p0": p0, "p1": p1}


def baseline_for(evaluate, site, resource_id, month):
    """Historical daily rate, not a weather/load-adjusted counterfactual."""
    year = shift_month(month, -12)
    historic = evaluate(site, resource_id, year)["usage"]
    periods = [year] if historic is not None else [shift_month(month, -i) for i in (1, 2, 3)]
    samples = [(key, evaluate(site, resource_id, key)["usage"]) for key in periods]
    samples = [(key, value) for key, value in samples if value is not None]
    if historic is None and len(samples) < 2:
        return None
    daily = median([Fraction(value, days_in_month(key)) for key, value in samples])
    return {"value": round(daily * days_in_month(month)),
            "periods": [key for key, _ in samples],
            "samples": [{"month": key, "usage": value, "days": days_in_month(key)} for key, value in samples],
            "method": "same_month_last_year_daily" if historic is not None else "recent_daily_median",
            "label": "тот же месяц прошлого года, с учётом числа дней" if historic is not None else "медиана суточного расхода последних месяцев",
            "confidence": "limited" if historic is not None else "low"}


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
            "daily_change": ((quantity / days_in_month(month)) / (base / days_in_month(previous_month)) - 1) * 100 if quantity is not None and base else None,
            "cost_bridge": cost_bridge(current, previous),
            "missing_data": (["readings"] if quantity is None else []) + (["attendance"] if not current["visitors"] else []) + (["tariff"] if current["rate"] is None else []),
        })
        for res in resources:
            new = current if res["id"] == resource_id else evaluate(site, res["id"], month)
            baseline_info = baseline_for(evaluate, site, res["id"], month)
            if baseline_info is None or new["usage"] is None:
                continue
            baseline, actual = baseline_info["value"], new["usage"]
            difference = actual - baseline
            if baseline < 0 or abs(difference) < max(1, round(baseline * THRESHOLD)):
                continue
            increase = difference > 0
            title, detail = TIPS.get(res["code"], ("Проверить потребление ресурса", "Сверьте показания и режим эксплуатации с предыдущими периодами."))
            if not increase:
                title, detail = "Проверить снижение потребления", "Проверьте счётчик, закрытие объекта и полноту показаний. Снижение само по себе не подтверждает экономию."
            missing = ["weather", "operating_hours_history", "equipment_and_building_history"]
            old_visitors = [evaluate(site, res["id"], key)["visitors"] for key in baseline_info["periods"]]
            if not new["visitors"] or any(not v for v in old_visitors):
                missing.append("attendance")
            if new["rate"] is None:
                missing.append("tariff")
            value = cents(difference, new["rate"]) if new["rate"] is not None else None
            alerts.append({
                "id": f"{site['id']}:{res['id']}:{month}", "month": month,
                "site": dict(site), "resource": dict(res), "actual": actual, "baseline": baseline,
                "excess": max(0, difference), "difference": difference,
                "percent": difference / baseline * 100 if baseline else None,
                "kind": "increase" if increase else "decrease", "status": "investigate",
                "cents": value if increase else None, "difference_cents": value,
                "rate": new["rate"], "based_on": baseline_info["label"], "baseline_info": baseline_info,
                "title": title, "detail": detail, "missing_data": missing,
                "load_context": {"current_visitors": new["visitors"], "baseline_visitors": old_visitors},
                "recommendation": {
                    "kind": "diagnostic", "applicability": "Проверка показаний и условий эксплуатации; причина ещё не установлена.",
                    "savings_cents": None, "payback_months": None, "verified_savings_cents": None,
                    "missing_data": missing + ["measure_cost", "measured_effect", "post_measurement_period"],
                    "verification": "Зафиксировать мероприятие, затраты и базовую линию до работ; после работ сравнить полные периоды при сопоставимой погоде, загрузке и режиме. Статус работы «выполнено» не подтверждает экономию.",
                    "overlap_group": f"{site['id']}:{res['id']}:{month}",
                    "aggregation": "Отклонения и эффекты мероприятий одной группы не складываются; подтверждённый эффект учитывается один раз.",
                },
            })
    rows.sort(key=lambda x: (x["now"]["usage"] is None, -(x["now"]["usage"] or 0), x["site"]["code"]))
    alerts.sort(key=lambda x: (-abs(x["percent"] or 0), x["site"]["code"], x["resource"]["id"]))
    # Use one fixed cohort for every point: missing readings must not look like savings.
    keys = [shift_month(month, -offset) for offset in range(5, -1, -1)]
    cohort = [site for site in sites if all(evaluate(site, resource_id, key)["usage"] is not None for key in keys)]
    totals = []
    for key in keys:
        values = [evaluate(site, resource_id, key)["usage"] for site in cohort]
        totals.append({"month": key, "value": sum(values) if values else None, "count": len(values),
                       "available_count": sum(evaluate(site, resource_id, key)["usage"] is not None for site in sites)})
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
        "series_cohort_count": len(cohort),
        "daily_change": ((comparable_usage / days_in_month(month)) / (past_sum / days_in_month(previous_month)) - 1) * 100 if past_sum else None,
        "limitations": ["Погода, история режима, площади и оборудования не нормализованы.",
                        "Расход на посетителя — отдельный показатель, а не модель всей нагрузки.",
                        "Сортировка по расходу не является рейтингом эффективности.",
                        "Отклонение от истории не доказывает устранимый перерасход или экономию."],
    }
