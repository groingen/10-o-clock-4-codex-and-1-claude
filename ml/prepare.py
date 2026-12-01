import argparse
import ast
import csv
import math
import random
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageOps


DEFAULT_OUTPUT = Path(__file__).resolve().parent / "outputs" / "prepared"
THOUSANDTH = Decimal("0.001")
FLOAT_TOLERANCE = Decimal("0.000001")
REVIEW_FIELDS = (
    "image", "source_photo", "reading_m3", "suggested_digits", "status", "digits", "rotate_180",
)


def read_annotations(dataset):
    with (dataset / "data.csv").open(newline="", encoding="utf-8-sig") as source:
        rows = csv.DictReader(source)
        if not {"photo_name", "value", "location"}.issubset(rows.fieldnames or ()):
            raise ValueError("В data.csv нужны столбцы photo_name, value и location.")
        annotations = list(rows)
    if not annotations:
        raise ValueError("В data.csv нет размеченных фотографий.")
    names = [row["photo_name"] for row in annotations]
    if any(not name or Path(name).name != name or name in {".", ".."} for name in names):
        raise ValueError("В photo_name должно быть имя файла без пути.")
    if len(set(names)) != len(names):
        raise ValueError("В data.csv найдены повторяющиеся имена фотографий.")
    return annotations


def reading_and_suggestion(raw_value):
    reading = Decimal(raw_value)
    if not reading.is_finite() or reading < 0:
        raise ValueError("Показание должно быть неотрицательным конечным числом.")
    rounded = reading.quantize(THOUSANDTH, rounding=ROUND_HALF_UP)
    if abs(reading - rounded) > FLOAT_TOLERANCE or rounded >= 100_000:
        return format(reading, "f"), ""
    return format(rounded, ".3f"), f"{int(rounded * 1000):08d}"


def display_points(raw_location, size):
    location = ast.literal_eval(raw_location)
    if not isinstance(location, dict) or location.get("type") != "polygon":
        raise ValueError("location должен описывать полигон табло.")
    width, height = size
    coordinates = [(float(point["x"]), float(point["y"])) for point in location["data"]]
    if len(coordinates) < 3 or not all(0 <= x <= 1 and 0 <= y <= 1 for x, y in coordinates):
        raise ValueError("Для табло нужны минимум три точки с координатами от 0 до 1.")
    return [(x * width, y * height) for x, y in coordinates]


def crop_display(image, points):
    xs, ys = zip(*points)
    short_side = min(max(xs) - min(xs), max(ys) - min(ys))
    if short_side <= 0:
        raise ValueError("Полигон табло вырожден.")
    padding = max(5, math.ceil(short_side * 0.25))
    left = max(0, math.floor(min(xs)) - padding)
    top = max(0, math.floor(min(ys)) - padding)
    right = min(image.width, math.ceil(max(xs)) + padding)
    bottom = min(image.height, math.ceil(max(ys)) + padding)
    crop = image.crop((left, top, right, bottom))

    # Use the main axis of the polygon to make the row of digits horizontal.
    center_x = sum(xs) / len(xs)
    center_y = sum(ys) / len(ys)
    spread_x = sum((x - center_x) ** 2 for x in xs)
    spread_y = sum((y - center_y) ** 2 for y in ys)
    joint_spread = sum((x - center_x) * (y - center_y) for x, y in points)
    angle = math.degrees(math.atan2(2 * joint_spread, spread_x - spread_y) / 2)

    mask = Image.new("L", crop.size)
    ImageDraw.Draw(mask).polygon([(x - left, y - top) for x, y in points], fill=255)
    bounds = mask.rotate(angle, expand=True).getbbox()
    if bounds is None:
        raise ValueError("Полигон табло слишком мал для обрезки.")
    aligned = crop.rotate(angle, Image.Resampling.BICUBIC, expand=True, fillcolor=(255, 255, 255))
    x0, y0, x1, y1 = bounds
    margin = max(2, math.ceil((y1 - y0) * 0.08))
    return aligned.crop((max(0, x0 - margin), max(0, y0 - margin),
                         min(aligned.width, x1 + margin), min(aligned.height, y1 + margin)))


def prepare(dataset, output, limit, seed):
    annotations = read_annotations(dataset)
    if limit is not None:
        annotations = random.Random(seed).sample(annotations, min(limit, len(annotations)))
    if output.exists():
        raise ValueError(f"Папка уже существует: {output}. Укажи другой --output.")
    output.parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix=".prepare-", dir=output.parent) as temporary:
        folder = Path(temporary) / "result"
        (folder / "crops").mkdir(parents=True)
        with (folder / "review.tsv").open("w", newline="", encoding="utf-8") as table:
            writer = csv.DictWriter(table, fieldnames=REVIEW_FIELDS, delimiter="\t")
            writer.writeheader()
            for index, row in enumerate(annotations, 1):
                source_photo = row["photo_name"]
                relative_path = f"crops/{index:04d}.png"
                try:
                    with Image.open(dataset / "images" / source_photo) as source:
                        image = ImageOps.exif_transpose(source).convert("RGB")
                    crop_display(image, display_points(row["location"], image.size)).save(folder / relative_path)
                    reading, suggested_digits = reading_and_suggestion(row["value"])
                except (OSError, SyntaxError, ValueError, KeyError, TypeError, DecimalException) as exc:
                    raise ValueError(f"{source_photo}: {exc}") from exc
                writer.writerow({
                    "image": relative_path,
                    "source_photo": source_photo,
                    "reading_m3": reading,
                    "suggested_digits": suggested_digits,
                    "status": "pending",
                })
        folder.rename(output)

    return len(annotations)


def main():
    parser = argparse.ArgumentParser(description="Вырезать табло из фотографий WaterMeters и подготовить метки к проверке.")
    parser.add_argument("dataset", type=Path, help="Папка WaterMeters с data.csv и images/.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Новая папка для crops/ и review.tsv.")
    parser.add_argument("--limit", type=int, help="Размер случайной выборки. По умолчанию обрабатываются все фото.")
    parser.add_argument("--seed", type=int, default=42, help="Число для воспроизводимой случайной выборки.")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit должен быть положительным.")
    try:
        count = prepare(args.dataset, args.output, args.limit, args.seed)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Ошибка подготовки. {exc}\n")
    print(f"Подготовлено табло: {count}. Таблица для проверки находится в {args.output / 'review.tsv'}")


if __name__ == "__main__":
    main()
