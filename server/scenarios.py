"""Compare two explicitly specified budgets for the same 12-month service plan."""

from .imports import InputError, as_number
from .metrics import cents


def compare_scenarios(form, resources):
    if form.get("same_service") != "1":
        raise InputError("Подтвердите одинаковый объём услуг и сопоставимые условия для обоих вариантов.")

    lines = []
    excluded = []
    for resource in resources:
        code, name = resource["code"], resource["name"]
        names = [f"{code}_{side}_{field}" for side in ("base", "option") for field in ("usage", "rate")]
        if all(not form.get(key, "").strip() for key in names):
            excluded.append(name)
            continue
        values = [as_number(form.get(key), name, scale=scale) for key, scale in zip(names, (1000, 10000, 1000, 10000))]
        q0, p0, q1, p1 = values
        lines.append({"resource": name, "unit": resource["detail"], "q0": q0, "p0": p0, "q1": q1, "p1": p1,
                      "base": cents(q0, p0), "option": cents(q1, p1)})
    if not lines:
        raise InputError("Заполните расход и тариф хотя бы для одного ресурса в обоих вариантах.")

    base_fixed = as_number(form.get("base_fixed"), "прочие расходы базового варианта", scale=100)
    option_fixed = as_number(form.get("option_fixed"), "прочие расходы нового варианта", scale=100)
    investment = as_number(form.get("investment"), "единовременные затраты", scale=100)
    base_total = base_fixed + sum(row["base"] for row in lines)
    option_total = option_fixed + sum(row["option"] for row in lines)
    savings = base_total - option_total
    return {"lines": lines, "excluded": excluded, "base_total": base_total, "option_total": option_total,
            "savings": savings, "first_year": savings - investment,
            "payback_months": 12 * investment / savings if savings > 0 else None}
