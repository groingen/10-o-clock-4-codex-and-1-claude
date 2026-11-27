import argparse
import json
from pathlib import Path

import torch
from torch.utils.data import DataLoader

from .dataset import DIGIT_COUNT, MeterDataset, collate_meter_batch
from .decoding import decode_fixed_length
from .model import MeterCRNN, decode_greedy
from .train_split import edit_distance


@torch.no_grad()
def compare_readings(model, batches):
    model.eval()
    rows = []
    for batch in batches:
        scores, lengths = model(batch.images, batch.image_widths)
        greedy = decode_greedy(scores, lengths)
        fixed = decode_fixed_length(scores, lengths)
        for expected, simple, constrained in zip(batch.texts, greedy, fixed):
            rows.append({
                "expected": expected,
                "greedy": simple,
                "fixed": constrained,
                "agree_on_full_reading": simple == constrained and len(constrained) == DIGIT_COUNT,
            })

    report = {"examples": len(rows), "target_characters": sum(len(row["expected"]) for row in rows)}
    for method in ("greedy", "fixed"):
        report[method] = {
            "exact": sum(row[method] == row["expected"] for row in rows),
            "character_errors": sum(edit_distance(row["expected"], row[method]) for row in rows),
        }
    agreed = [row for row in rows if row["agree_on_full_reading"]]
    report["agreement"] = {
        "examples": len(agreed),
        "exact": sum(row["fixed"] == row["expected"] for row in agreed),
    }
    return report, rows


def main():
    parser = argparse.ArgumentParser(description="Сравнить два способа чтения на отложенных табло.")
    parser.add_argument("manifest", type=Path, help="Путь к манифесту с эталонными строками.")
    parser.add_argument("--prepared", type=Path, required=True, help="Папка с crops/.")
    parser.add_argument("--weights", type=Path, required=True, help="Файл весов модели.")
    parser.add_argument("--output", type=Path, required=True, help="Новый файл отчёта JSON.")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Выбери новый путь для отчёта.")

    try:
        torch.set_num_threads(2)
        data = MeterDataset(args.manifest, image_root=args.prepared)
        batches = DataLoader(data, batch_size=16, collate_fn=collate_meter_batch)
        model = MeterCRNN()
        weights = torch.load(args.weights, map_location="cpu", weights_only=True)
        model.load_state_dict(weights["model_state_dict"])
        report, rows = compare_readings(model, batches)
        for row, (image, _, _) in zip(rows, data.entries):
            row["image"] = image
        report.update(weights=str(args.weights), manifest=str(args.manifest), predictions=rows)
        with args.output.open("x", encoding="utf-8") as file:
            file.write(json.dumps(report, indent=2) + "\n")
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        parser.exit(1, f"Ошибка оценки. {exc}\n")

    for name in ("greedy", "fixed"):
        scores = report[name]
        print(f"{name}: {scores['exact']}/{report['examples']} точных показаний, "
              f"ошибок в символах {scores['character_errors']}/{report['target_characters']}")
    agreement = report["agreement"]
    print(f"Оба способа дали одну полную строку на {agreement['examples']}/{report['examples']} табло. "
          f"Из них точных: {agreement['exact']}/{agreement['examples']}.")


if __name__ == "__main__":
    main()
