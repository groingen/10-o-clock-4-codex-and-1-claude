"""Rebuild the seed parameters using the open source ZIP collected for the track."""
import argparse
import csv
import io
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from zipfile import ZipFile

from openpyxl import load_workbook


def source_rows(archive, name):
    with archive.open(name) as file, io.TextIOWrapper(file, encoding="utf-8-sig") as text:
        yield from csv.DictReader(text)


def seasonal_shape(totals):
    average = sum(totals.values()) / 12
    return [round(totals[month] / average, 3) for month in range(1, 13)]


def calibrate(archive):
    postal = Counter(row["REGION"] for row in source_rows(archive, "pochta_ru_postal_indexes_2026-11-16.csv"))
    sites = list(source_rows(archive, "bdg2_metadata.csv"))
    samples = list(source_rows(archive, "bdg2_meter_sample.csv"))
    intensities = []
    for row in source_rows(archive, "nyc_building_benchmark_200.csv"):
        if row["primary_property_type_self"] == "Office" and row["site_eui_kbtu_ft"] and row["property_gfa_self_reported"]:
            intensities.append(float(row["site_eui_kbtu_ft"]) * 0.293071 / 0.092903)
    electricity, heating = defaultdict(float), defaultdict(float)
    for row in source_rows(archive, "comstock_co_small_offices_baseline.csv"):
        month = int(row["timestamp"][5:7])
        electricity[month] += float(row["out.electricity.total.energy_consumption.kwh"])
        heating[month] += float(row["out.natural_gas.heating.energy_consumption.kwh"])
    book = load_workbook(io.BytesIO(archive.read("dgs_dc_work_orders_2026-11-23.xlsx")), read_only=True, data_only=True)
    orders = list(book.active.values)
    status_at = orders[0].index("Active Status")
    status = Counter(str(row[status_at]) for row in orders[1:] if row[status_at])
    book.close()
    coverage = Counter(row["meter_type"] for row in samples)
    office_areas = [float(row["sqm"]) for row in sites if row["primaryspaceusage"] == "Office" and row["sqm"]]
    return {
        "postal_rows": sum(postal.values()), "postal_region_counts": postal.most_common(5),
        "bdg_buildings": len(sites), "bdg_sample_counts": dict(coverage),
        "bdg_office_area_median_m2": round(median(office_areas), 1),
        "nyc_office_sample": len(intensities), "nyc_office_median_kwh_m2_year": round(median(intensities), 1),
        "comstock_electricity_shape": seasonal_shape(electricity), "comstock_heating_shape": seasonal_shape(heating),
        "dgs_orders": len(orders) - 1, "dgs_status_counts": dict(status),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, default=Path("data/calibration.json"))
    args = parser.parse_args()
    with ZipFile(args.archive) as archive:
        profile = calibrate(archive)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
