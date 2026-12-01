import argparse
import json
import math
import os
import re
import ssl
import sys
from calendar import monthrange
from contextlib import closing
from datetime import date
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from .db import ROOT, connect, init_db, mutation, shift_month

# Government resolutions 1314 (2024), 1335 (2025), 1466 (2026), 1187 (2027).
TRANSFERS = {
    2024: (("01-06", "05-10"), ("01-07", "12-31"), ("04-27", "04-29"),
           ("11-02", "04-30"), ("12-28", "12-30")),
    2025: (("01-04", "05-02"), ("01-05", "12-31"), ("02-23", "05-08"),
           ("03-08", "06-13"), ("11-01", "11-03")),
    2026: (("01-03", "01-09"), ("01-04", "12-31")),
    2027: (("01-02", "11-05"), ("01-03", "12-31"), ("02-20", "02-22")),
}
HOLIDAYS = {*(f"01-{day:02d}" for day in range(1, 9)), "02-23", "03-08", "05-01", "05-09", "06-12", "11-04"}


@lru_cache(maxsize=8)
def closed_dates(year, weekdays):
    off = {date.fromisoformat(f"{year}-{day}") for day in HOLIDAYS}
    moved_workdays = set()
    for source, target in TRANSFERS[year]:
        origin = date.fromisoformat(f"{year}-{source}")
        if origin.weekday() >= weekdays:
            if origin not in off:
                moved_workdays.add(origin)
            off.add(date.fromisoformat(f"{year}-{target}"))
    for holiday in sorted(off.copy()):
        if holiday.month == 1 or holiday.strftime("%m-%d") not in HOLIDAYS or holiday.weekday() < weekdays:
            continue
        if any(source == holiday.strftime("%m-%d") for source, _ in TRANSFERS[year]):
            continue
        day = holiday.toordinal() + 1
        while date.fromordinal(day).weekday() >= weekdays or date.fromordinal(day) in off:
            day += 1
        off.add(date.fromordinal(day))
    return frozenset(off), frozenset(moved_workdays)


def calendar_days(hours, month, first_day):
    match = re.match(r"^пн\s*[-–—]\s*(пт|сб)\b", hours.strip().casefold())
    year, number = map(int, month.split("-"))
    if not match or year not in TRANSFERS:
        return None
    weekdays = 5 if match[1] == "пт" else 6
    closed, moved = closed_dates(year, weekdays)
    days = (date(year, number, day) for day in range(first_day, monthrange(year, number)[1] + 1))
    return sum(day in moved or (day.weekday() < weekdays and day not in closed) for day in days)


def heating_degree_days(daily_weather, first_day, last_day):
    if not daily_weather:
        return None
    values = [daily_weather.get(day) for day in range(first_day, last_day + 1)]
    return sum(values) / 10 if all(value is not None for value in values) else None


@lru_cache(maxsize=1)
def weather_tls_context():
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if (sys.platform == "darwin" and not (paths.cafile or paths.capath)
            and not (os.getenv("SSL_CERT_FILE") or os.getenv("SSL_CERT_DIR"))):
        bundle = Path("/etc/ssl/cert.pem")
        if bundle.is_file():
            context.load_verify_locations(cafile=bundle)
    return context


def fetch_json(host, path, **params):
    with urlopen(f"https://{host}{path}?{urlencode(params)}", timeout=12, context=weather_tls_context()) as response:
        return json.load(response)


def resolve_city(region, city, fetch=fetch_json):
    def normalized(name):
        return name.casefold().replace("ё", "е").strip()

    region = normalized(region).removeprefix("республика ")
    response = fetch("geocoding-api.open-meteo.com", "/v1/search", name=city, count=100, language="ru", countryCode="RU")
    candidates = [
        item for item in response.get("results", [])
        if item.get("feature_code", "").startswith("PPL") and normalized(item["name"]) == normalized(city)
        and normalized(item.get("admin1", "")).removeprefix("республика ") == region
    ]
    if len(candidates) != 1:
        raise ValueError("населённый пункт не удалось определить однозначно")
    return candidates[0]["latitude"], candidates[0]["longitude"]


def sync_weather(db, first, last, fetch=fetch_json):
    """Refresh daily data by locality. Each locality is committed independently."""
    updated, failures = 0, []
    locations = list(db.execute("SELECT DISTINCT region,city FROM sites WHERE city<>'' ORDER BY region,city"))
    days = [date.fromordinal(day).isoformat() for day in range(
        date.fromisoformat(first).toordinal(), date.fromisoformat(last).toordinal() + 1
    )]
    for region, city in locations:
        saved = {row[0] for row in db.execute(
            "SELECT day FROM daily_weather WHERE region=? AND city=? AND day BETWEEN ? AND ?", (region, city, first, last)
        )}
        missing = [day for day in days if day not in saved]
        if not missing:
            continue
        try:
            latitude, longitude = resolve_city(region, city, fetch)
            weather = fetch(
                "archive-api.open-meteo.com", "/v1/archive", latitude=latitude, longitude=longitude,
                start_date=missing[0], end_date=missing[-1], daily="temperature_2m_mean", timezone="auto",
                temperature_unit="celsius",
            )["daily"]
            temperatures = dict(zip(weather["time"], weather["temperature_2m_mean"], strict=True))
            rows = [
                (region, city, day, round(max(0, 18 - temperatures[day]) * 10))
                for day in missing if temperatures.get(day) is not None and math.isfinite(temperatures[day])
            ]
            with mutation(db):
                db.executemany("INSERT OR IGNORE INTO daily_weather VALUES (?,?,?,?)", rows)
            updated += len(rows)
            if len(rows) < len(missing):
                failures.append((region, city, f"доступно {len(rows)} из {len(missing)} запрошенных дней"))
        except (OSError, KeyError, TypeError, ValueError) as exc:
            failures.append((region, city, str(exc)))
    return updated, failures


def main():
    parser = argparse.ArgumentParser(description="Загрузить дневную погоду Open-Meteo в локальную SQLite")
    parser.add_argument("--database", type=Path, default=Path(os.getenv("ENERGY_DATA_DIR", ROOT / "instance")) / "energy.sqlite3")
    parser.add_argument("--month", action="append", help="закрытый месяц ГГГГ-ММ, можно указать несколько раз")
    args = parser.parse_args()
    today = date.today()
    periods = []
    for month in sorted(set(args.month or [shift_month(today.strftime("%Y-%m"), -1)])):
        try:
            start = date.fromisoformat(month + "-01")
        except ValueError:
            parser.error("месяц нужен в формате ГГГГ-ММ")
        end = start.replace(day=monthrange(start.year, start.month)[1])
        if end >= today:
            parser.error("укажите завершённый месяц")
        periods.append((start, end))
    if not args.database.is_file():
        parser.error("сначала запустите сервис, чтобы создать базу")
    init_db(args.database, with_demo=False)
    failed = False
    with closing(connect(args.database)) as db:
        for start, end in periods:
            updated, failures = sync_weather(db, start.isoformat(), end.isoformat())
            print(f"{start:%Y-%m} · добавлено дней погоды {updated}")
            for region, city, message in failures:
                print(f"{region}, {city} — {message}")
            failed = failed or bool(failures)
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
