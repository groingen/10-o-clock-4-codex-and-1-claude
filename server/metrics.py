from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date
from functools import cache
from statistics import median

from .conditions import calendar_days, heating_degree_days
from .db import shift_month

THRESHOLD = 0.20
MIN_PEERS = 4
AREA_RESOURCES = {"electricity", "heat", "gas"}
# Values are stored in thousandths of the resource unit.
MIN_EXCESS = {"electricity": 50_000, "heat": 100, "water": 500, "gas": 5_000}
LEVELS = (
    (30, "high", "Высокое превышение"),
    (20, "overuse", "Превышение ориентира"),
    (15, "watch", "Наблюдение"),
    (5, "small", "Небольшое отклонение"),
    (float("-inf"), "normal", "В пределах ожидаемых колебаний"),
)
TIPS = {
    "electricity": ("Проверить график освещения и вентиляции", "Сверьте режим оборудования с часами работы. Проверьте потребление после закрытия."),
    "heat": ("Проверить настройки теплового узла", "Сравните температуру подачи и режим отопления с похожими объектами."),
    "water": ("Проверить счётчик и утечки", "Снимите контрольное показание вне рабочего времени и осмотрите арматуру."),
    "gas": ("Проверить настройки газового оборудования", "Попросите эксплуатацию сверить график работы и показания прибора."),
}


def month_usage(current, previous, opening_value=None):
    if current is None:
        return None
    previous_value = previous["value"] if previous is not None else opening_value
    if previous_value is None:
        return None
    if current["previous_final"] is not None:
        return current["previous_final"] - previous_value + current["value"]
    return current["value"] - previous_value


def cents(milli_units, rate):
    return (milli_units * rate + 50_000) // 100_000


def cost_bridge(current, previous):
    if any(row[key] is None for row in (current, previous) for key in ("usage", "rate")):
        return None
    q0, q1 = previous["usage"], current["usage"]
    p0, p1 = previous["rate"], current["rate"]
    volume = cents(q1 - q0, p0)
    tariff = cents(q1, p1 - p0)
    delta = current["cents"] - previous["cents"]
    return {"q0": q0, "q1": q1, "p0": p0, "p1": p1, "volume_cents": volume,
            "tariff_cents": tariff, "delta_cents": delta, "rounding_cents": delta - volume - tariff}


def daily_change(current, previous):
    if current["usage"] is None or not previous["usage"]:
        return None
    return (current["usage"] * previous["observed_days"] /
            (previous["usage"] * current["observed_days"]) - 1) * 100


def comparison_month(month, mode):
    return shift_month(month, -12 if mode == "year" else -1)


def benchmark_load(site, resource_code, reading):
    if resource_code == "water":
        return reading["visitors"]
    if resource_code in AREA_RESOURCES:
        return site["area"]
    return None


def usage_adjustment(code, current, reference):
    if code == "water" and current["visitors"] and reference["visitors"]:
        return current["visitors"] / reference["visitors"], "посещаемость"
    if code == "heat" and current["heating_degree_days"] and reference["heating_degree_days"]:
        return current["heating_degree_days"] / reference["heating_degree_days"], "градусо-сутки отопления"
    if code != "heat" and current["working_days"] and reference["working_days"]:
        return current["working_days"] / reference["working_days"], "рабочие дни"
    if current.get("observed_days") and reference.get("observed_days") and current["observed_days"] != reference["observed_days"]:
        return current["observed_days"] / reference["observed_days"], "число дней с показаниями"
    if current["coverage"] < 1 or reference["coverage"] < 1:
        return current["coverage"] / reference["coverage"], "доля месяца с показаниями"
    return 1, None


def deviation(actual, baseline, code, rate, *, threshold=THRESHOLD):
    if actual is None or baseline is None:
        return None
    excess = actual - baseline
    minimum = MIN_EXCESS.get(code, 1)
    percent = excess / baseline * 100 if baseline > 0 else None
    if percent is None:
        level_value = 30 if excess >= minimum else 5 if excess > 0 else 0
    else:
        level_value = percent
    _, level, label = next(entry for entry in LEVELS if level_value >= entry[0])
    return {
        "level": level, "level_label": "Ниже ожидаемого" if excess < 0 else label,
        "percent": percent, "excess": excess,
        "cents": cents(max(0, excess), rate) if rate is not None else None,
        "minimum_excess": minimum,
        "threshold_percent": round(threshold * 100, 3),
        "requires_review": excess >= minimum and (percent is None or excess >= baseline * threshold),
    }


def diagnostic_checks(code, current, comparison, historical_dispute):
    checks = []
    if current["meter_replaced"]:
        checks.append({"code": "meter_replacement", "title": "Сверить замену счётчика",
                       "detail": "В этом месяце зарегистрирована замена. Сверьте итоговое показание старого прибора и запись по новому."})
    if code == "water" and current["visitors"] and comparison["visitors"]:
        if abs(current["visitors"] - comparison["visitors"]) <= comparison["visitors"] * 0.10:
            checks.append({"code": "water_after_hours", "title": "Проверить расход воды в закрытом отделении",
                           "detail": "Посещаемость за сопоставимый месяц изменилась не более чем на 10%. Сравните показания при закрытии и перед открытием."})
    if code == "heat" and current["heating_degree_days"] is not None:
        checks.append({"code": "heating_controls", "title": "Проверить режим теплового узла",
                       "detail": "Сверьте температуру в помещениях и настройки автоматики с графиком работы отделения."})
    if historical_dispute:
        checks.append({"code": "compare_history", "title": "Сверить условия с прошлыми годами",
                       "detail": "Сравнение с аналогами и историей расходится или близко к порогу. Уточните график работы и условия сопоставимых месяцев."})
    if not checks:
        title, detail = TIPS.get(code, ("Проверить потребление ресурса", "Сверьте показания и режим эксплуатации с предыдущими периодами."))
        checks.append({"code": "resource_check", "title": title, "detail": detail})
    if not current["meter_replaced"]:
        checks.append({"code": "verify_reading", "title": "Сверить показание с первичным документом",
                       "detail": "Сравните запись с фотографией счётчика или журналом снятия показаний. Проверьте месяц и единицы измерения."})
    return checks


def measurement_reader(db, sites, month):
    by_id = {site["id"]: site for site in sites}
    month_params = (month,)
    readings = {
        (r["site_id"], r["resource_id"], r["month"]): r
        for r in db.execute("SELECT * FROM readings WHERE month<=?", month_params)
        if r["site_id"] in by_id
    }
    traffic = {
        (r["site_id"], r["month"]): r["visitors"]
        for r in db.execute("SELECT * FROM attendance WHERE month<=?", month_params)
        if r["site_id"] in by_id
    }
    conditions = {
        (r["site_id"], r["month"]): r
        for r in db.execute("SELECT * FROM monthly_conditions WHERE month<=?", month_params)
        if r["site_id"] in by_id
    }
    locations = {(site["region"], site["city"]) for site in by_id.values()}
    weather = defaultdict(dict)
    for row in db.execute(
        "SELECT *, substr(day,1,7) AS month FROM daily_weather WHERE day<=?",
        (month + "-31",),
    ):
        region, city, key = row["region"], row["city"], row["month"]
        if (region, city) in locations:
            weather[region, city, key][int(row["day"][-2:])] = row["heating_degree_days"]
    openings = {
        (r["site_id"], r["resource_id"], r["month"]): r
        for r in db.execute("SELECT * FROM opening_readings WHERE month<=?", month_params)
        if r["site_id"] in by_id
    }
    history_months = defaultdict(list)
    for sid, rid, key in readings:
        history_months[sid, rid, key[5:7]].append(key)
    for months in history_months.values():
        months.sort(reverse=True)
    rates = defaultdict(list)
    for r in db.execute("SELECT * FROM tariffs WHERE start_month<=? ORDER BY start_month DESC", (month,)):
        rates[r["region"], r["resource_id"]].append((r["start_month"], r["rate"]))

    planned_days = cache(calendar_days)

    @cache
    def evaluate(sid, rid, key):
        site = by_id[sid]
        current = readings.get((sid, rid, key))
        previous = readings.get((sid, rid, shift_month(key, -1)))
        opening = openings.get((sid, rid, key)) if previous is None else None
        quantity = month_usage(current, previous, opening["value"] if opening else None)
        rate = next((v for k, v in rates[site["region"], rid] if k <= key), None)
        context = conditions.get((sid, key))
        days = monthrange(int(key[:4]), int(key[5:7]))[1]
        recorded_on = opening["recorded_on"] if opening else None
        first_day = date.fromisoformat(recorded_on).day if opening else 1
        observed_days = days - first_day + 1
        manual_days = context["working_days"] if context else None
        manual_heat = context["heating_degree_days"] if context else None
        working_days = manual_days if manual_days is not None else planned_days(site["hours"], key, first_day)
        degree_days = manual_heat / 10 if manual_heat is not None else heating_degree_days(
            weather.get((site["region"], site["city"], key), {}), first_day, days,
        )
        return {
            "usage": quantity,
            "cents": cents(quantity, rate) if quantity is not None and rate is not None else None,
            "rate": rate,
            "visitors": traffic.get((sid, key)),
            "value": current["value"] if current is not None else None,
            "start_date": recorded_on,
            "observed_days": observed_days if quantity is not None else None,
            "coverage": observed_days / days,
            "working_days": working_days,
            "working_days_source": "recorded" if manual_days is not None else "calendar" if working_days is not None else None,
            "heating_degree_days": degree_days,
            "heating_degree_days_source": "recorded" if manual_heat is not None else "open-meteo" if degree_days is not None else None,
            "meter_replaced": current is not None and current["previous_final"] is not None,
        }
    return evaluate, history_months


def summary(db, sites, resources, month, resource_id, mode="month", *, peer_sites=None, review_thresholds=None,
            measurements=None, include_resources=False):
    review_thresholds = review_thresholds or {}
    benchmark_sites = {site["id"]: site for site in sites}
    groups = {(site["region"], site["type_id"]) for site in sites}
    for peer in peer_sites or ():
        if (peer["region"], peer["type_id"]) in groups:
            benchmark_sites[peer["id"]] = peer
    evaluate, history_months = measurements or measurement_reader(db, benchmark_sites.values(), month)
    year_month = shift_month(month, -12)
    reviews = {
        (r["site_id"], r["resource_id"]): dict(r)
        for r in db.execute(
            """SELECT a.*, w.state, w.due FROM alert_reviews a JOIN works w ON w.id=a.work_id
               WHERE a.month=?""", (month,)
        )
        if r["site_id"] in benchmark_sites
    }

    current_readings = {}
    peer_intensities = defaultdict(dict)
    for site in benchmark_sites.values():
        for resource in resources:
            rid = resource["id"]
            reading = evaluate(site["id"], rid, month)
            current_readings[site["id"], rid] = reading
            load = benchmark_load(site, resource["code"], reading)
            if reading["usage"] is not None and load:
                peer_intensities[site["region"], site["type_id"], rid][site["id"]] = (reading["usage"] / load, reading)

    def peer_baseline(site, resource, current):
        rid, code = resource["id"], resource["code"]
        load = benchmark_load(site, code, current)
        if not load:
            return None
        group = peer_intensities[site["region"], site["type_id"], rid]
        estimates, adjustments = [], set()
        missing_adjustment = 0
        for sid, (intensity, reference) in group.items():
            if sid == site["id"] or (code == "water" and reference["coverage"] != current["coverage"]):
                continue
            factor, adjustment = (1, None) if code == "water" else usage_adjustment(code, current, reference)
            estimates.append(intensity * load * factor)
            if adjustment:
                adjustments.add(adjustment)
            if code == "heat" and (current["heating_degree_days"] is None or reference["heating_degree_days"] is None):
                missing_adjustment += 1
        if len(estimates) < MIN_PEERS:
            return None
        unit = "на посетителя" if code == "water" else "на м²"
        basis = f"медиана расхода {unit} у {len(estimates)} похожих отделений за тот же месяц"
        if adjustments:
            basis += " с учётом условий периода"
        return {"usage": round(median(estimates)), "based_on": basis, "method": "peers",
                "peer_count": len(estimates), "adjustments": sorted(adjustments),
                "peers_without_weather_data": missing_adjustment}

    def historical_baseline(site, resource, current):
        rid, code = resource["id"], resource["code"]
        periods = []
        for key in history_months[site["id"], rid, month[5:7]]:
            if key >= month:
                continue
            reference = evaluate(site["id"], rid, key)
            if reference["usage"] is None:
                continue
            factor, adjustment = usage_adjustment(code, current, reference)
            periods.append({
                "month": key, "usage": round(reference["usage"] * factor),
                "original_usage": reference["usage"], "adjustment_factor": factor, "adjustment": adjustment, "full_month": reference["coverage"] == 1,
            })
        if not periods:
            return None
        if len(periods) == 1:
            basis = "тот же месяц прошлого года" if periods[0]["month"] == year_month else f"тот же месяц ({periods[0]['month']})"
        else:
            basis = f"медиана расхода за тот же месяц по {len(periods)} годам"
        if any(period["adjustment"] for period in periods):
            if all(period["adjustment"] == "посещаемость" for period in periods):
                basis += " с поправкой на посещаемость"
            else:
                basis += " с учётом условий периода"
        return {"usage": round(median(period["usage"] for period in periods)), "based_on": basis,
                "periods": periods, "method": "same_calendar_month_history"}

    previous_month = comparison_month(month, mode)
    rows, alerts, low_signals = [], [], []
    by_resource = defaultdict(list)
    regional_pairs = defaultdict(list)
    for site in sites:
        current = current_readings[site["id"], resource_id]
        previous = evaluate(site["id"], resource_id, previous_month)
        quantity = current["usage"]
        base = previous["usage"]
        row = {
            "site": dict(site),
            "now": current,
            "previous": previous,
            "change": ((quantity - base) / base * 100) if quantity is not None and base else None,
            "per_area": quantity / 1000 / site["area"] if quantity is not None else None,
            "per_visitor": quantity / 1000 / current["visitors"] if quantity is not None and current["visitors"] else None,
            "daily_change": daily_change(current, previous),
            "cost_bridge": cost_bridge(current, previous),
            "expected": None,
            "deviation": None,
            "historical": None,
            "historical_dispute": False,
        }
        rows.append(row)
        for res in resources:
            rid, code = res["id"], res["code"]
            threshold = review_thresholds.get(code, THRESHOLD)
            new = current_readings[site["id"], rid]
            actual = new["usage"]
            expected = peer_baseline(site, res, new)
            historical = historical_baseline(site, res, new)
            if historical and actual is not None and new["coverage"] == 1:
                history = [period["usage"] for period in historical["periods"] if period["full_month"]]
                if history:
                    regional_pairs[site["region"], rid].append((actual, round(median(history)), new["rate"]))
            disputed = False
            if historical:
                if expected is None:
                    expected = historical
                elif actual is not None:
                    peer_result = deviation(actual, expected["usage"], code, new["rate"], threshold=threshold)
                    year_result = deviation(actual, historical["usage"], code, new["rate"], threshold=threshold)
                    percent = peer_result["percent"]
                    disputed = (
                        peer_result["requires_review"] != year_result["requires_review"]
                        or (percent is not None and threshold * 100 - 5 <= percent < threshold * 100 + 5)
                    )
                    if disputed and len(historical["periods"]) >= 2 and historical["usage"] > expected["usage"]:
                        expected = historical
            result = deviation(actual, expected["usage"] if expected else None, code, new["rate"], threshold=threshold)
            if rid == resource_id:
                row.update(expected=expected, deviation=result, historical=historical, historical_dispute=disputed)
            if include_resources:
                by_resource[rid].append((site, new, expected, result))
            if (result and result["percent"] is not None and result["percent"] <= -threshold * 100
                    and result["excess"] <= -result["minimum_excess"]):
                low_signals.append({"site": dict(site), "resource": dict(res), "month": month,
                                    "actual": actual, "baseline": expected["usage"], "percent": result["percent"],
                                    "detail": "Сверьте показания, даты работы и возможное закрытие отделения."})
            if result is None or not result["requires_review"]:
                continue
            reference_month = historical["periods"][0]["month"] if historical else shift_month(month, -1)
            checks = diagnostic_checks(code, new, evaluate(site["id"], rid, reference_month), disputed)
            signal_id = f"{site['id']}:{rid}:{month}"
            missing = ["measure_cost", "measured_effect"]
            if new["rate"] is None:
                missing.append("tariff")
            if code == "heat" and (new["heating_degree_days"] is None or expected.get("peers_without_weather_data")):
                missing.append("heating_degree_days")
            if code == "water" and not new["visitors"]:
                missing.append("attendance")
            if code != "heat" and new["working_days_source"] != "recorded":
                missing.append("actual_working_days")
            alerts.append({
                "id": signal_id, "kind": "above_benchmark", "benchmark": expected,
                "economics": {"deviation_cents": result["cents"], "savings_cents": None,
                              "payback_months": None, "missing_data": missing, "overlap_group": signal_id},
                "site": dict(site), "resource": dict(res), "month": month, "actual": actual,
                "baseline": expected["usage"], "rate": new["rate"], "based_on": expected["based_on"],
                "historical": historical, "historical_dispute": disputed, "checks": checks,
                "review": reviews.get((site["id"], rid)), **result,
                "title": checks[0]["title"], "detail": checks[0]["detail"],
            })
    rows.sort(key=lambda x: (x["now"]["usage"] is None, -(x["now"]["usage"] or 0), x["site"]["code"]))
    alerts.sort(key=lambda signal: (
        signal["cents"] is None, -(signal["cents"] or 0), -(signal["percent"] or 0),
        signal["site"]["code"], signal["resource"]["id"],
    ))
    regional_alerts = []
    region_counts = Counter(site["region"] for site in sites)
    resource_by_id = {resource["id"]: resource for resource in resources}
    for (region, rid), pairs in regional_pairs.items():
        if len(pairs) < MIN_PEERS or len(pairs) * 2 < region_counts[region]:
            continue
        resource = resource_by_id[rid]
        code = resource["code"]
        above = sum(deviation(actual, baseline, code, rate, threshold=review_thresholds.get(code, THRESHOLD))["requires_review"]
                    for actual, baseline, rate in pairs)
        if above * 2 <= len(pairs):
            continue
        actual = sum(pair[0] for pair in pairs)
        baseline = sum(pair[1] for pair in pairs)
        result = deviation(actual, baseline, code, pairs[0][2], threshold=review_thresholds.get(code, THRESHOLD))
        if result["requires_review"]:
            regional_alerts.append({
                "region": region, "resource": dict(resource), "month": month,
                "actual": actual, "baseline": baseline, "comparable_sites": len(pairs),
                "sites_above_threshold": above, "sites_in_scope": region_counts[region],
                "detail": "Проверьте общие условия работы или изменение учёта по региону.", **result,
            })
    regional_alerts.sort(key=lambda signal: (
        signal["cents"] is None, -(signal["cents"] or 0), -(signal["percent"] or 0),
        signal["region"], signal["resource"]["id"],
    ))
    keys = [shift_month(month, offset) for offset in range(-5, 1)]
    cohort = {site["id"] for site in sites if all(
        (reading := evaluate(site["id"], resource_id, key))["usage"] is not None and reading["coverage"] == 1
        for key in keys
    )} if len(sites) > 1 else {site["id"] for site in sites}
    totals = []
    for key in keys:
        observed = {site["id"]: evaluate(site["id"], resource_id, key)["usage"] for site in sites}
        values = [value for sid, value in observed.items() if sid in cohort and value is not None]
        totals.append({"month": key, "value": sum(values) if values else None, "count": len(values),
                       "available_count": sum(value is not None for value in observed.values())})
    available_rows = [r for r in rows if r["now"]["usage"] is not None]
    comparable = [r for r in available_rows if r["previous"]["usage"] is not None
                  and r["now"]["coverage"] == r["previous"]["coverage"] == 1]
    past_sum = sum(r["previous"]["usage"] for r in comparable)
    comparable_usage = sum(r["now"]["usage"] for r in comparable)
    priced = [r["now"]["cents"] for r in available_rows if r["now"]["cents"] is not None]
    report = {
        "month": month, "previous_month": previous_month, "mode": mode,
        "rows": rows, "alerts": alerts, "low_signals": sorted(low_signals, key=lambda x: x["percent"]), "series": totals, "regional_alerts": regional_alerts,
        "review_queue": [signal for signal in alerts if not signal["review"] or signal["review"]["state"] != "done"],
        "sites_count": len(sites), "covered": len(available_rows), "priced": len(priced),
        "total_cost": sum(priced) if priced else None,
        "total_usage": sum(r["now"]["usage"] for r in available_rows) if available_rows else None,
        "change": ((comparable_usage - past_sum) / past_sum * 100) if past_sum else None,
        "comparable_count": len(comparable), "series_cohort_count": len(cohort),
    }
    if include_resources:
        report["by_resource"] = by_resource
    return report


def work_effects(db, sites, resources, works, today, *, review_thresholds=None):
    closed = [work for work in works if work["alert_month"] and work["state"] == "done" and work["finished"]]
    if not closed:
        return {}
    site_by_id = {site["id"]: site for site in sites}
    resources_by_id = {resource["id"]: resource for resource in resources}
    reading_months = defaultdict(list)
    pairs = {(work["site_id"], work["alert_resource_id"]) for work in closed}
    earliest = min(max(work["alert_month"], work["finished"][:7]) for work in closed)
    for row in db.execute(
        "SELECT site_id,resource_id,month FROM readings WHERE month>? AND month<? ORDER BY month",
        (earliest, today.strftime("%Y-%m")),
    ):
        pair = row["site_id"], row["resource_id"]
        if pair in pairs:
            reading_months[pair].append(row["month"])

    events = defaultdict(list)
    for row in db.execute(
        """SELECT w.id, w.site_id, a.resource_id, w.finished
           FROM alert_reviews a JOIN works w ON w.id=a.work_id
           WHERE w.state='done' AND w.finished IS NOT NULL"""
    ):
        pair = row["site_id"], row["resource_id"]
        if pair in pairs:
            events[pair].append((row["id"], row["finished"][:7]))

    effects = {}
    for work in closed:
        sid, rid = work["site_id"], work["alert_resource_id"]
        site, resource = site_by_id[sid], resources_by_id[rid]
        start = work["alert_month"]
        before = summary(db, [site], [resource], start, rid, peer_sites=sites, review_thresholds=review_thresholds)["rows"][0]
        if before["deviation"] is None or not before["expected"]["usage"] or before["now"]["coverage"] < 1:
            effects[work["id"]] = {"status": "insufficient_baseline", "before_month": start}
            continue
        finished_month = work["finished"][:7]
        cutoff = max(start, finished_month)
        other_months = [month for work_id, month in events[sid, rid] if work_id != work["id"]]
        if any(start <= key <= cutoff for key in other_months):
            effects[work["id"]] = {"status": "overlapping_work", "before_month": start}
            continue
        next_work = min((key for key in other_months if key > cutoff), default=None)
        effects[work["id"]] = {"status": "awaiting_reading", "before_month": start}
        for month in reading_months[sid, rid]:
            if month <= cutoff:
                continue
            if next_work is not None and month >= next_work:
                effects[work["id"]] = {"status": "overlapping_work", "before_month": start}
                break
            after = summary(db, [site], [resource], month, rid, peer_sites=sites, review_thresholds=review_thresholds)["rows"][0]
            if after["deviation"] is None or not after["expected"]["usage"] or after["now"]["coverage"] < 1:
                continue
            if before["expected"]["method"] != after["expected"]["method"]:
                continue
            before_ratio = before["now"]["usage"] / before["expected"]["usage"]
            comparable_before = round(before_ratio * after["expected"]["usage"])
            reduction = comparable_before - after["now"]["usage"]
            rate = after["now"]["rate"]
            effects[work["id"]] = {
                "status": "ready", "before_month": start, "after_month": month,
                "resource": resource["code"], "before_usage": before["now"]["usage"],
                "before_expected": before["expected"]["usage"], "after_usage": after["now"]["usage"],
                "after_expected": after["expected"]["usage"], "comparable_before": comparable_before,
                "estimated_reduction": reduction, "rate": rate,
                "attribution": "observational", "baseline_method": before["expected"]["method"],
                "estimated_reduction_cents": cents(reduction, rate) if rate is not None else None,
            }
            break
    return effects
