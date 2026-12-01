import csv
import io
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .db import shift_month
from .metrics import month_usage

EXTRA_COLUMNS = ("start_value", "start_date", "working_days", "heating_degree_days")
COLUMNS = ("site_code", "resource", "month", "value", "visitors", "previous_final", *EXTRA_COLUMNS)


class InputError(ValueError):
    pass


def required(value, label, limit=120):
    text = str(value or "").strip()
    if not text or len(text) > limit:
        raise InputError(f"Поле «{label}» должно содержать от 1 до {limit} символов.")
    return text


def optional(value, label, limit=240):
    text = str(value or "").strip()
    if len(text) > limit:
        raise InputError(f"Поле «{label}» слишком длинное.")
    return text


def as_number(value, label, scale=1, min_value=0, max_value=1_000_000_000):
    try:
        number = Decimal(str(value).strip().replace(",", ".").replace(" ", ""))
        if not number.is_finite() or not Decimal(str(min_value)) <= number <= max_value:
            raise InvalidOperation
        scaled = number * scale
        if scaled != scaled.to_integral_value(rounding=ROUND_HALF_UP):
            raise InvalidOperation
        return int(scaled)
    except (InvalidOperation, TypeError, ValueError):
        raise InputError(f"Проверьте число в поле «{label}» и допустимую точность.") from None


def as_month(value):
    if isinstance(value, (date, datetime)):
        value = value.strftime("%Y-%m")
    value = str(value or "").strip()
    try:
        parsed = date.fromisoformat(value + "-01")
    except ValueError:
        raise InputError("Месяц нужен в формате ГГГГ-ММ.") from None
    if parsed.year < 1902 or parsed.year > 2100:
        raise InputError("Допустимый диапазон месяцев — с 1902 по 2100 год.")
    return value


def as_date(value):
    if isinstance(value, datetime):
        value = value.date()
    value = str(value or "").strip()
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise InputError("Укажите дату в формате ГГГГ-ММ-ДД.") from None


def imported_rows(upload):
    if not upload or not upload.filename:
        raise InputError("Выберите файл CSV или XLSX.")
    try:
        if upload.filename.lower().endswith(".xlsx"):
            with ZipFile(upload.stream) as archive:
                entries = archive.infolist()
                if len(entries) > 100 or sum(item.file_size for item in entries) > 30_000_000:
                    raise InputError("Книга слишком большая. Используйте один лист с показаниями.")
            upload.stream.seek(0)
            book = load_workbook(upload.stream, read_only=True, data_only=True, keep_links=False)
            try:
                yield from _records(book.active.values)
            finally:
                book.close()
        elif upload.filename.lower().endswith(".csv"):
            raw = upload.read()
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("cp1251")
            delimiter = ";" if text.splitlines() and ";" in text.splitlines()[0] else ","
            yield from _records(csv.reader(io.StringIO(text), delimiter=delimiter))
        else:
            raise InputError("Поддерживаются .csv и .xlsx.")
    except (InvalidFileException, OSError, KeyError, SyntaxError, csv.Error, UnicodeError) as exc:
        raise InputError("Не удалось прочитать файл. Проверьте шаблон импорта.") from exc


def _records(source):
    iterator = iter(source)
    header = [str(x or "").strip().lower() for x in next(iterator, ())]
    if len(header) != len(set(header)) or not set(COLUMNS[:4]).issubset(header):
        raise InputError("Нужны уникальные колонки site_code, resource, month и value.")
    for number, row in enumerate(iterator, 2):
        if number > 5001:
            raise InputError("За один импорт можно загрузить до 5000 строк.")
        if all(v in (None, "") for v in row):
            continue
        yield number, dict(zip(header, row))


def parse_reading(data, sites_by_code, resources_by_code, *, today):
    site = sites_by_code.get(str(data.get("site_code") or "").strip())
    resource = resources_by_code.get(str(data.get("resource") or "").strip())
    if site is None or resource is None:
        raise InputError("Код отделения или ресурса неизвестен либо недоступен для этой роли.")
    month = as_month(data.get("month"))
    if month > today.strftime("%Y-%m"):
        raise InputError("Показания за будущий месяц сохранить нельзя.")
    previous = data.get("previous_final")
    visitors = data.get("visitors")
    start_value, start_date = data.get("start_value"), data.get("start_date")
    if (start_value in (None, "")) != (start_date in (None, "")):
        raise InputError("Заполните стартовое показание и дату снятия вместе.")
    extras = {}
    if start_date not in (None, ""):
        recorded_on = as_date(start_date)
        if recorded_on[:7] != month:
            raise InputError("Дата стартового показания должна быть в первом месяце учёта.")
        if recorded_on > today.isoformat():
            raise InputError("Дата стартового показания не может быть в будущем.")
        extras["opening"] = (recorded_on, as_number(start_value, "стартовое показание", scale=1000))
    value = data.get("value")
    if value not in (None, ""):
        value = as_number(value, "показание", scale=1000)
    elif "opening" in extras and previous in (None, ""):
        value = None
    else:
        raise InputError("Укажите показание на конец месяца.")
    if data.get("working_days") not in (None, ""):
        days = monthrange(int(month[:4]), int(month[5:]))[1]
        extras["working_days"] = as_number(data["working_days"], "рабочие дни", max_value=days)
    if data.get("heating_degree_days") not in (None, ""):
        extras["heating_degree_days"] = as_number(data["heating_degree_days"], "градусо-сутки отопления", scale=10)
    return (
        site["id"], resource["id"], month, value,
        as_number(previous, "последнее показание старого счётчика", scale=1000) if previous not in (None, "") else None,
        as_number(visitors, "посетители") if visitors not in (None, "") else None,
        extras,
    )


def save_readings(conn, entries, *, replace_fields=frozenset()):
    seen, attendance, sequences = set(), {}, set()
    conditions, openings = {}, {}
    for site_id, resource_id, month, value, previous_final, visitors, extras in entries:
        key = site_id, resource_id, month
        if key in seen:
            raise InputError("В файле есть два показания одного ресурса для отделения и месяца.")
        seen.add(key)
        sequences.add(key[:2])
        if value is not None:
            conn.execute(
                """INSERT INTO readings VALUES (?,?,?,?,?)
                     ON CONFLICT(site_id,resource_id,month) DO UPDATE SET value=excluded.value,
                       previous_final=CASE WHEN ? THEN excluded.previous_final
                                           ELSE COALESCE(excluded.previous_final, readings.previous_final) END""",
                (site_id, resource_id, month, value, previous_final, "previous_final" in replace_fields),
            )
        if visitors is not None or "visitors" in replace_fields:
            key = site_id, month
            if key in attendance and attendance[key] != visitors:
                raise InputError("Для одного отделения и месяца указано разное число посетителей.")
            attendance[key] = visitors
        if "opening" in extras:
            pair = site_id, resource_id
            if pair in openings:
                raise InputError("У одного ресурса отделения может быть только одно стартовое показание.")
            openings[pair] = month, *extras["opening"]
        for field, label in (("working_days", "рабочих дней"), ("heating_degree_days", "градусо-суток отопления")):
            if field not in extras and field not in replace_fields:
                continue
            amount = extras.get(field)
            month_conditions = conditions.setdefault((site_id, month), {})
            if field in month_conditions and month_conditions[field] != amount:
                raise InputError(f"Для одного отделения и месяца указано разное число {label}.")
            month_conditions[field] = amount
    conn.executemany(
        "DELETE FROM attendance WHERE site_id=? AND month=?",
        [(sid, month) for (sid, month), count in attendance.items() if count is None],
    )
    conn.executemany(
        """INSERT INTO attendance VALUES (?,?,?)
             ON CONFLICT(site_id,month) DO UPDATE SET visitors=excluded.visitors""",
        [(sid, month, count) for (sid, month), count in attendance.items() if count is not None],
    )
    conn.executemany(
        """INSERT INTO monthly_conditions VALUES (?,?,?,?)
           ON CONFLICT(site_id,month) DO UPDATE SET
             working_days=CASE WHEN ? THEN excluded.working_days ELSE monthly_conditions.working_days END,
             heating_degree_days=CASE WHEN ? THEN excluded.heating_degree_days ELSE monthly_conditions.heating_degree_days END""",
        [(sid, month, data.get("working_days"), data.get("heating_degree_days"),
          "working_days" in data, "heating_degree_days" in data)
         for (sid, month), data in conditions.items()],
    )
    for pair, opening in openings.items():
        updated = conn.execute(
            """INSERT INTO opening_readings VALUES (?,?,?,?,?)
               ON CONFLICT(site_id,resource_id) DO UPDATE SET
                 recorded_on=excluded.recorded_on,value=excluded.value
               WHERE opening_readings.month=excluded.month""",
            (*pair, *opening),
        )
        if updated.rowcount == 0:
            raise InputError("Стартовое показание уже сохранено за другой месяц. Исправьте его в журнале показаний.")
    for site_id, resource_id in sequences:
        sequence = list(conn.execute(
            "SELECT * FROM readings WHERE site_id=? AND resource_id=? ORDER BY month", (site_id, resource_id)
        ))
        if not sequence:
            continue
        for older, newer in zip(sequence, sequence[1:]):
            if newer["previous_final"] is not None and older["month"] != shift_month(newer["month"], -1):
                raise InputError(f"Для замены счётчика в {newer['month']} нужно показание за предыдущий месяц.")
            if (newer["previous_final"] is not None and newer["previous_final"] < older["value"]
                    or month_usage(newer, older) < 0):
                raise InputError(f"Показание за {newer['month']} меньше предыдущего. При замене укажите последнее показание старого прибора.")
        first = sequence[0]
        opening = conn.execute(
            "SELECT * FROM opening_readings WHERE site_id=? AND resource_id=?", (site_id, resource_id)
        ).fetchone()
        if opening and opening["month"] > first["month"]:
            raise InputError("Стартовое показание должно предшествовать первому итоговому показанию.")
        if opening is None or opening["month"] < first["month"]:
            if first["previous_final"] is not None:
                raise InputError("Для замены счётчика в первом месяце укажите стартовое показание.")
        elif (first["previous_final"] is not None and first["previous_final"] < opening["value"]
              or month_usage(first, None, opening["value"]) < 0):
            raise InputError("Итоговое показание не может быть меньше стартового.")
