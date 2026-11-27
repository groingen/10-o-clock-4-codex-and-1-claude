import argparse
import csv
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory


def export_labels(prepared):
    with (prepared / "review.tsv").open(newline="", encoding="utf-8") as table:
        rows = csv.DictReader(table, delimiter="\t")
        required = {"image", "source_photo", "status", "digits", "rotate_180"}
        if not required.issubset(rows.fieldnames or ()):
            raise ValueError("В review.tsv отсутствуют столбцы, необходимые для выгрузки.")
        accepted = []
        for line_number, row in enumerate(rows, 2):
            status = row["status"]
            if status not in {"pending", "accepted", "rejected", "heldout"}:
                raise ValueError(f"Строка {line_number}: неизвестный статус.")
            if status != "accepted":
                continue
            if not re.fullmatch(r"[0-9]{8}", row["digits"] or "") or row["rotate_180"] not in {"0", "1"}:
                raise ValueError(f"Строка {line_number}: укажи восемь цифр и rotate_180 со значением 0 или 1.")
            image = Path(row["image"] or "")
            if image.parent != Path("crops") or not (prepared / image).is_file():
                raise ValueError(f"Строка {line_number}: файл табло не найден в crops/.")
            if not row["source_photo"]:
                raise ValueError(f"Строка {line_number}: укажи имя исходного фото.")
            accepted.append({
                "image": image.as_posix(),
                "text": row["digits"],
                "rotate_180": row["rotate_180"] == "1",
                "source_photo": row["source_photo"],
            })

    if not accepted:
        raise ValueError("В review.tsv пока нет подтверждённых строк со статусом accepted.")
    if len({entry["image"] for entry in accepted}) != len(accepted):
        raise ValueError("Среди подтверждённых строк повторяются изображения.")
    output = prepared / "labels.jsonl"
    with TemporaryDirectory(prefix=".labels-", dir=prepared) as temporary:
        manifest = Path(temporary) / output.name
        with manifest.open("w", encoding="utf-8") as file:
            for entry in accepted:
                file.write(json.dumps(entry, ensure_ascii=False) + "\n")
        manifest.replace(output)
    return len(accepted)


def main():
    parser = argparse.ArgumentParser(description="Выгрузить подтверждённые пары из review.tsv в labels.jsonl.")
    parser.add_argument("prepared", type=Path, help="Папка с review.tsv и crops/.")
    args = parser.parse_args()
    try:
        count = export_labels(args.prepared)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Ошибка выгрузки. {exc}\n")
    print(f"Выгружено проверенных пар: {count}. Файл: {args.prepared / 'labels.jsonl'}")


if __name__ == "__main__":
    main()
