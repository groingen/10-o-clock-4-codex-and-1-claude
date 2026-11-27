import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

import torch
from torch.utils.data import DataLoader

from .dataset import MeterDataset, collate_meter_batch
from .model import MeterCRNN, decode_greedy
from .split import group_photos, read_manifest


def write_manifest(path, entries):
    with path.open("w", encoding="utf-8") as file:
        for entry in entries:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")


@torch.no_grad()
def select(prepared, photos, heldout, checkpoints, output):
    torch.set_num_threads(2)
    models = []
    for checkpoint in checkpoints:
        model = MeterCRNN()
        weights = torch.load(checkpoint, map_location="cpu", weights_only=True)
        model.load_state_dict(weights["model_state_dict"])
        models.append(model.eval())

    existing = read_manifest(prepared / "labels.jsonl")
    with (prepared / "review.tsv").open(newline="", encoding="utf-8") as file:
        candidates = [
            {"image": row["image"], "source_photo": row["source_photo"], "text": row["suggested_digits"]}
            for row in csv.DictReader(file, delimiter="\t")
            if row["status"] == "pending" and row["suggested_digits"]
        ]
    if not candidates:
        raise ValueError("В таблице нет новых кандидатов с черновой строкой.")
    views = [{**candidate, "rotate_180": rotated} for candidate in candidates for rotated in (False, True)]
    with TemporaryDirectory(prefix="meter-scan-") as temporary:
        manifest = Path(temporary) / "views.jsonl"
        write_manifest(manifest, views)
        batches = DataLoader(MeterDataset(manifest, image_root=prepared), batch_size=32, collate_fn=collate_meter_batch)
        matches = defaultdict(list)
        offset = 0
        for batch in batches:
            outputs = [decode_greedy(*model(batch.images, batch.image_widths)) for model in models]
            batch_views = views[offset:offset + len(batch.texts)]
            for view, answers in zip(batch_views, zip(*outputs)):
                if all(answer == view["text"] for answer in answers):
                    matches[view["source_photo"]].append(view)
            offset += len(batch_views)

    selected = [items[0] for items in matches.values() if len(items) == 1]
    locked = read_manifest(heldout)
    locked_sources = {row["source_photo"] for row in locked}
    groups = group_photos(locked + selected, photos)
    retained = [row for group in groups if not any(row["source_photo"] in locked_sources for row in group)
                for row in group]
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".agreement-", dir=output.parent) as temporary:
        result = Path(temporary) / "result"
        result.mkdir()
        write_manifest(result / "agreements.jsonl", retained)
        write_manifest(result / "labels.jsonl", existing + retained)
        result.rename(output)
    return len(candidates), len(selected), len(retained)


def main():
    parser = argparse.ArgumentParser(description="Сверить исходные метки с чтением двух моделей.")
    parser.add_argument("prepared", type=Path)
    parser.add_argument("--photos", type=Path, required=True)
    parser.add_argument("--heldout", type=Path, required=True)
    parser.add_argument("--weights", type=Path, required=True, nargs=2)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Выбери новую папку для результатов.")
    if args.weights[0].resolve() == args.weights[1].resolve():
        parser.error("Нужны два разных файла весов.")
    try:
        candidates, selected, retained = select(args.prepared, args.photos, args.heldout, args.weights, args.output)
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        parser.exit(1, f"Ошибка сверки. {exc}\n")
    print(f"Проверено кандидатов: {candidates}. Однозначно совпало: {selected}. "
          f"После проверки на близкие копии отложенных фото: {retained}.")


if __name__ == "__main__":
    main()
