import csv
import json
import random
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, timedelta
from pathlib import Path

from flask import current_app, g

ROOT = Path(__file__).resolve().parents[1]
DEMO_MONTH = "2026-10"
DEMO_REGIONS = ("Москва", "Республика Татарстан", "Свердловская область")
DEMO_STAFF_SITE_ID = 1
BASE_RESOURCES = (
    ("electricity", "Электроэнергия", "кВт·ч"),
    ("heat", "Тепло", "Гкал"),
    ("water", "Вода", "м³"),
    ("gas", "Газ", "м³"),
)
SITE_LABELS = ("Городское отделение", "Районное отделение", "Малое отделение")
WORK_LABELS = ("Техническое обслуживание", "Уборка", "Поверка приборов учёта", "Ремонт")


def months_between(start, end):
    year, month = map(int, start.split("-"))
    while (key := f"{year:04d}-{month:02d}") <= end:
        yield key
        month += 1
        if month == 13:
            year, month = year + 1, 1


def shift_month(key, offset):
    year, month = map(int, key.split("-"))
    year, month = divmod(year * 12 + month - 1 + offset, 12)
    return f"{year:04d}-{month + 1:02d}"


def connect(path):
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(exception=None):
    if conn := g.pop("db", None):
        conn.close()


@contextmanager
def mutation(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def init_db(path, with_demo=True):
    with closing(connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript((ROOT / "server/schema.sql").read_text(encoding="utf-8"))
        with mutation(conn):
            site_columns = {column["name"] for column in conn.execute("PRAGMA table_info(sites)")}
            if "plan" not in site_columns:
                conn.execute("ALTER TABLE sites ADD COLUMN plan TEXT NOT NULL DEFAULT ''")
            if "demo_media" not in site_columns:
                conn.execute("ALTER TABLE sites ADD COLUMN demo_media TEXT NOT NULL DEFAULT ''")
                if with_demo:
                    with (ROOT / "data/post_offices.csv").open(encoding="utf-8", newline="") as file:
                        codes = [(f"ОПС-{row['index']}", f"Индекс {row['index']}") for row in csv.DictReader(file)]
                    conn.executemany("UPDATE sites SET demo_media=code WHERE code=? AND address=?", codes)
                    conn.executemany("UPDATE sites SET demo_media=code WHERE code=? AND address LIKE '% · демо'",
                                     ((f"ЭК-{serial:03d}",) for serial in range(1, 49)))
            conn.execute("""UPDATE catalog SET name='Поверка приборов учёта'
                            WHERE kind='work_type' AND code='work-3' AND name='Поверка'""")
            rating_columns = {column["name"] for column in conn.execute("PRAGMA table_info(advice_ratings)")}
            if "feedback_month" not in rating_columns:
                conn.execute("ALTER TABLE advice_ratings ADD COLUMN feedback_month TEXT")
            if not conn.execute("SELECT 1 FROM catalog LIMIT 1").fetchone():
                items = [
                    *(("resource", *resource) for resource in BASE_RESOURCES),
                    *(("site_type", f"site-{i}", label, "") for i, label in enumerate(SITE_LABELS, 1)),
                    *(("asset_type", f"asset-{i}", label, "") for i, label in enumerate(("Счётчик", "Вентиляция", "Отопление"), 1)),
                    *(("work_type", f"work-{i}", label, "") for i, label in enumerate(WORK_LABELS, 1)),
                    ("field", "year", "Год постройки", "number"),
                    ("field", "accessible", "Доступная среда", "boolean"),
                ]
                conn.executemany("INSERT INTO catalog(kind, code, name, detail) VALUES (?, ?, ?, ?)", items)
                if with_demo:
                    seed_demo(conn)
            # Add the regional reference sample once, including on existing demo databases.
            if with_demo and conn.execute("PRAGMA user_version").fetchone()[0] < 1:
                seed_demo(conn, extended=True)
                conn.execute("PRAGMA user_version=1")
            if with_demo and not conn.execute("SELECT 1 FROM employees LIMIT 1").fetchone():
                conn.executemany(
                    """INSERT INTO employees(site_id, name, position)
                       SELECT id, ?, ? FROM sites WHERE code = ?""",
                    (
                        ("Анна Орлова", "Начальник отделения", "ЭК-001"),
                        ("Илья Лебедев", "Оператор связи", "ЭК-001"),
                        ("Тимур Сафиуллин", "Начальник отделения", "ЭК-017"),
                        ("Лилия Нуриева", "Оператор связи", "ЭК-017"),
                        ("Ольга Соколова", "Начальник отделения", "ЭК-033"),
                    ),
                )


def seed_demo(conn, extended=False):
    profile = json.loads((ROOT / "data/calibration.json").read_text(encoding="utf-8"))
    rng = random.Random(25 if extended else 24)
    electricity = profile["comstock_electricity_shape"]
    heat = profile["comstock_heating_shape"]
    # Gas has an off-season base load and responds more gradually to seasonal demand.
    gas = [0.36 + 0.64 * (0.75 * demand + 0.25 * heat[index - 1]) for index, demand in enumerate(heat)]
    office_area = profile["bdg_office_area_median_m2"]
    intensity = profile["nyc_office_median_kwh_m2_year"]
    data_months = list(months_between(shift_month(DEMO_MONTH, -24), DEMO_MONTH))
    type_ids = [row[0] for row in conn.execute("SELECT id FROM catalog WHERE kind='site_type' ORDER BY id LIMIT 3")]
    asset_types = [row[0] for row in conn.execute("SELECT id FROM catalog WHERE kind='asset_type' ORDER BY id")]
    work_types = [row[0] for row in conn.execute("SELECT id FROM catalog WHERE kind='work_type' ORDER BY id")]
    if extended:
        offices = {}
        with (ROOT / "data/post_offices.csv").open(encoding="utf-8", newline="") as file:
            for row in csv.DictReader(file):
                index = row["index"]
                offices.setdefault(row["region"], []).append(
                    (f"ОПС-{index}", f"ОПС {row['name']}", row["city"], f"Индекс {index}")
                )
        regions = [(region, "Демо-сотрудник", sites) for region, sites in offices.items()]
    else:
        regions = []
        cities = ("Москва", "Казань", "Екатеринбург")
        streets = ("Энергетический проезд", "Сортировочный переулок", "Северный тракт")
        responsible = ("Анна Орлова", "Тимур Сафиуллин", "Ольга Соколова")
        for r, (region, city, street, manager) in enumerate(zip(DEMO_REGIONS, cities, streets, responsible)):
            sites = []
            for n in range(16):
                serial = r * 16 + n + 1
                name = "Отделение «Северное»" if serial == 1 else f"Отделение № {serial:03d}"
                sites.append((f"ЭК-{serial:03d}", name, city, f"{street}, {n + 1} · демо"))
            regions.append((region, manager, sites))
    completion_ratio = sum(
        count for status, count in profile["dgs_status_counts"].items()
        if status.casefold() in {"closed", "complete", "completed"}
    ) / max(1, profile["dgs_orders"])
    for r, (region, manager, sites) in enumerate(regions, start=len(DEMO_REGIONS) if extended else 0):
        for resource_id, base_rate in enumerate((76000, 25400000, 462000, 78900), 1):
            rate = int(base_rate * (1 + r * 0.04))
            conn.executemany(
                "INSERT INTO tariffs VALUES (?, ?, ?, ?) ON CONFLICT(region,resource_id,start_month) DO NOTHING",
                [(region, resource_id, "2024-01", rate), (region, resource_id, "2026-07", int(rate * 1.06))],
            )
        for n, (code, name, city, address) in enumerate(sites):
            size = (n + r) % len(type_ids)
            area = round(max(45, min(780, office_area * (0.21, 0.13, 0.055)[size] * rng.uniform(0.63, 1.32))))
            serial = r * 16 + n + 1
            inserted = conn.execute(
                """INSERT INTO sites(code,name,region,city,address,area,floors,hours,responsible,type_id,attributes,demo_media)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(code) DO NOTHING""",
                (code, name, region, city, address,
                 area, 2 if size == 0 else 1, "Пн–сб 09:00–19:00" if size != 2 else "Пн–пт 09:00–17:00",
                 manager, type_ids[size], json.dumps({"year": rng.randrange(1984, 2019), "accessible": size != 2}), code),
            )
            if not inserted.rowcount:
                continue
            site_id = inserted.lastrowid
            for asset_type, label in zip(asset_types, ("Счётчик электроэнергии", "Приточная установка", "Тепловой узел")):
                conn.execute("INSERT INTO assets(site_id,type_id,name,serial) VALUES (?,?,?,?)",
                             (site_id, asset_type, label, f"ДЕМО-{serial:03d}-{asset_type}"))
            totals = [int(rng.uniform(300, 4200) * 1000) for _ in BASE_RESOURCES]
            for i, key in enumerate(data_months):
                mi = int(key[-2:]) - 1
                growth = 0.97 if key.startswith("2026") else 1
                traffic = round(area * (6.2 + r * 0.25) * rng.uniform(0.88, 1.13))
                conn.execute("INSERT INTO attendance VALUES (?,?,?)", (site_id, key, traffic))
                typical_electricity = area * intensity * 0.38 / 12
                usage = [
                    typical_electricity * electricity[mi] * growth,
                    area * 0.0088 * max(0.009, heat[mi]) * growth,
                    traffic * 0.0062 * growth,
                    area * 0.075 * gas[mi] * growth,
                ]
                if key == DEMO_MONTH:
                    if serial in (1, 7, 18, 37):
                        usage[0] *= 1.36
                    if serial in (3, 26):
                        usage[2] *= 1.69
                    if serial in (20, 34):
                        usage[1] *= 1.49
                for index, amount in enumerate(usage):
                    totals[index] += round(amount * rng.uniform(0.94, 1.06) * 1000)
                    if serial in (16, 29) and i == len(data_months) - 2 and index == 0:
                        continue
                    conn.execute("INSERT INTO readings VALUES (?,?,?,?,NULL)", (site_id, index + 1, key, totals[index]))
            if n % 2 == 0:
                state = ("done" if rng.random() < max(0.25, min(0.55, completion_ratio)) else "planned") if n >= 6 else ("progress" if n == 4 else "planned")
                due = date.today() + timedelta(days=(n - 2 if n < 6 else n - 11))
                title = ("Проверка вентиляции", "Уборка входной зоны", "Поверка электросчётчика", "Осмотр теплового узла")[(n // 2) % 4]
                conn.execute(
                    """INSERT INTO works(site_id,type_id,title,contractor,due,state,description,finished)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (site_id, work_types[(n // 2) % 4], title, "Эксплуатационная группа",
                     due.isoformat(), state, "Проверить оборудование и зафиксировать результат.",
                     due.isoformat() if state == "done" else None),
                )
