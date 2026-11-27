import argparse
import json
import random
from collections import defaultdict
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageOps


def read_manifest(path):
    with Path(path).open(encoding="utf-8") as file:
        return [json.loads(line) for line in file if line.strip()]


def photo_hashes(path):
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    hashes = []
    for view in (image, image.transpose(Image.Transpose.ROTATE_180)):
        pixels = list(view.get_flattened_data()) if hasattr(view, "get_flattened_data") else list(view.getdata())
        bits = (pixels[y * 9 + x] > pixels[y * 9 + x + 1] for y in range(8) for x in range(8))
        hashes.append(sum(1 << i for i, bit in enumerate(bits) if bit))
    return hashes


def group_photos(rows, image_dir):
    parents = list(range(len(rows)))

    def parent(i):
        while parents[i] != i:
            i = parents[i]
        return i

    signatures = []
    for row in rows:
        filename = row["source_photo"]
        if not filename or Path(filename).name != filename:
            raise ValueError("source_photo должен содержать имя исходного файла.")
        signatures.append(photo_hashes(image_dir / filename))
    for first, second in combinations(range(len(rows)), 2):
        if any((a ^ b).bit_count() <= 5 for a in signatures[first] for b in signatures[second]):
            parents[parent(first)] = parent(second)

    groups = defaultdict(list)
    for index, row in enumerate(rows):
        groups[parent(index)].append(row)
    return list(groups.values())


def split_groups(groups, prior_sources, seed):
    held_out_size = max(1, round(sum(map(len, groups)) * 0.15))
    parts = {"train": [], "val": [], "test": []}
    available = []
    for group in groups:
        if any(row["source_photo"] in prior_sources for row in group):
            parts["train"].extend(group)
        else:
            available.append(group)
    random.Random(seed).shuffle(available)
    for group in available:
        target = next((name for name in ("test", "val") if len(parts[name]) < held_out_size), "train")
        parts[target].extend(group)
    if not all(parts.values()):
        raise ValueError("Недостаточно независимых групп для train, val и test.")
    return parts


def extend_train(groups, original):
    parts = {name: list(read_manifest(original / f"{name}.jsonl")) for name in ("train", "val", "test")}
    previous = {row["source_photo"]: (name, row) for name, rows in parts.items() for row in rows}
    if not all(parts.values()) or len(previous) != sum(map(len, parts.values())):
        raise ValueError("В исходном разбиении нужны непустые части без повторов фото.")
    all_rows = {row["source_photo"]: row for group in groups for row in group}
    if any(all_rows.get(source) != row for source, (_, row) in previous.items()):
        raise ValueError("Прежние метки изменились. Для расширения нужны исходные train, val и test.")
    excluded = []
    for group in groups:
        new = [row for row in group if row["source_photo"] not in previous]
        touches_holdout = any(previous[source][0] != "train"
                              for source in (row["source_photo"] for row in group) if source in previous)
        destination = excluded if touches_holdout else parts["train"]
        destination.extend(new)
    return parts, excluded


def write_split(output, parts):
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".split-", dir=output.parent) as temporary:
        folder = Path(temporary) / "result"
        folder.mkdir()
        for name, rows in parts.items():
            with (folder / f"{name}.jsonl").open("w", encoding="utf-8") as file:
                for row in rows:
                    file.write(json.dumps(row, ensure_ascii=False) + "\n")
        folder.rename(output)


def main():
    parser = argparse.ArgumentParser(description="Разделить подтверждённые табло на train, val и test.")
    parser.add_argument("manifest", type=Path, help="Путь к общему labels.jsonl.")
    parser.add_argument("--photos", type=Path, required=True, help="Папка исходных фото для поиска дубликатов.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prior-train", type=Path, help="Манифест примеров, которые уже участвовали в обучении.")
    mode.add_argument("--extend", type=Path, help="Папка разбиения, в котором нужно расширить только train.")
    parser.add_argument("--output", type=Path, required=True, help="Новая папка для трёх манифестов.")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"Папка уже существует: {args.output}. Укажи другой --output.")

    try:
        rows = read_manifest(args.manifest)
        sources = [row["source_photo"] for row in rows]
        if len(sources) != len(set(sources)):
            raise ValueError("В манифесте повторяются имена исходных фото.")
        groups = group_photos(rows, args.photos)
        if args.extend:
            parts, excluded = extend_train(groups, args.extend)
            if excluded:
                parts["excluded"] = excluded
        else:
            prior = {row["source_photo"] for row in read_manifest(args.prior_train)} if args.prior_train else set()
            parts = split_groups(groups, prior, args.seed)
        write_split(args.output, parts)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"Ошибка разбиения. {exc}\n")

    print(f"Групп фотографий: {len(groups)} из {len(rows)} снимков.")
    print(", ".join(f"{name}: {len(items)}" for name, items in parts.items()))


if __name__ == "__main__":
    main()
