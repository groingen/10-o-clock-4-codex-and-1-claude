import argparse
import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory

import torch
from torch import nn
from torch.utils.data import DataLoader

from .dataset import MeterDataset, collate_meter_batch
from .decoding import decode_fixed_length
from .model import CTC_BLANK, MeterCRNN, decode_greedy
from .train import save_checkpoint, training_step


DECODERS = {"greedy": decode_greedy, "fixed": decode_fixed_length}


def edit_distance(expected, predicted):
    previous = list(range(len(predicted) + 1))
    for i, target in enumerate(expected, 1):
        row = [i]
        for j, digit in enumerate(predicted, 1):
            row.append(min(row[-1] + 1, previous[j] + 1, previous[j - 1] + (target != digit)))
        previous = row
    return previous[-1]


@torch.no_grad()
def evaluate(model, batches, criterion, decoder=decode_greedy):
    model.eval()
    predictions = []
    loss_sum = 0.0
    for batch in batches:
        log_probs, lengths = model(batch.images, batch.image_widths)
        loss_sum += criterion(log_probs, batch.targets, lengths, batch.target_lengths).item() * len(batch.texts)
        for expected, text in zip(batch.texts, decoder(log_probs, lengths)):
            predictions.append({"expected": expected, "predicted": text,
                                "exact": text == expected, "edits": edit_distance(expected, text)})
    metrics = {
        "examples": len(predictions),
        "exact": sum(row["exact"] for row in predictions),
        "character_errors": sum(row["edits"] for row in predictions),
        "target_characters": sum(len(row["expected"]) for row in predictions),
        "ctc_loss": loss_sum / len(predictions),
    }
    return metrics, predictions


def train_and_evaluate(prepared, split, output, epochs, batch_size, *,
                       max_steps=None, validation_only=False, initial_weights=None, learning_rate=0.001,
                       augment=False, decoder_name="greedy"):
    torch.set_num_threads(2)
    torch.manual_seed(42)
    random.seed(42)
    decoder = DECODERS[decoder_name]
    names = ("train", "val") if validation_only else ("train", "val", "test")
    datasets = {name: MeterDataset(split / f"{name}.jsonl", image_root=prepared) for name in names}
    batches = {name: DataLoader(dataset, batch_size=batch_size,
                                collate_fn=collate_meter_batch) for name, dataset in datasets.items()}
    training_data = MeterDataset(split / "train.jsonl", image_root=prepared, augment=True) if augment else datasets["train"]
    training_batches = DataLoader(training_data, batch_size=batch_size, shuffle=True, collate_fn=collate_meter_batch)
    model = MeterCRNN()
    if initial_weights is not None:
        saved = torch.load(initial_weights, map_location="cpu", weights_only=True)
        model.load_state_dict(saved["model_state_dict"])
    criterion = nn.CTCLoss(blank=CTC_BLANK)
    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate)
    best_score = None
    best_state = None
    best_epoch = 0
    steps = 0
    initial_validation = None
    log_every = min(20, max(1, epochs // 5))
    if initial_weights is not None:
        initial_validation, _ = evaluate(model, batches["val"], criterion, decoder)
        print(f"До дообучения: val {initial_validation['exact']}/{initial_validation['examples']}, "
              f"ошибок в символах {initial_validation['character_errors']}", flush=True)
        best_score = (initial_validation["exact"], -initial_validation["character_errors"], -initial_validation["ctc_loss"])
        best_state = {key: tensor.detach().clone() for key, tensor in model.state_dict().items()}

    for epoch in range(1, epochs + 1):
        model.train()
        for batch in training_batches:
            training_step(model, batch, optimizer, criterion)
            steps += 1
            if steps == max_steps:
                break

        validation, _ = evaluate(model, batches["val"], criterion, decoder)
        score = (validation["exact"], -validation["character_errors"], -validation["ctc_loss"])
        if best_score is None or score > best_score:
            best_score = score
            best_state = {key: tensor.detach().clone() for key, tensor in model.state_dict().items()}
            best_epoch = epoch
        if epoch == 1 or epoch % log_every == 0 or epoch == epochs or steps == max_steps:
            print(f"Эпоха {epoch}: val {validation['exact']}/{validation['examples']}, "
                  f"ошибок в символах {validation['character_errors']}", flush=True)
        if steps == max_steps:
            break

    model.load_state_dict(best_state)
    training, _ = evaluate(model, batches["train"], criterion, decoder)
    report = {"seed": 42, "trained_epochs": epoch, "optimizer_steps": steps,
              "best_epoch": best_epoch, "batch_size": batch_size, "learning_rate": learning_rate, "train": training}
    report.update(augment=augment, decoder=decoder_name)
    if initial_validation is not None:
        report["initial_weights"] = str(initial_weights)
        report["val_before_training"] = initial_validation
    predictions = {}
    for name in names[1:]:
        report[name], predictions[name] = evaluate(model, batches[name], criterion, decoder)
        for row, (image, _, _) in zip(predictions[name], datasets[name].entries):
            row["image"] = image

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".run-", dir=output.parent) as temporary:
        folder = Path(temporary) / "result"
        folder.mkdir()
        save_checkpoint(model, folder / "best.pt", best_epoch, training["exact"], training["examples"])
        (folder / "metrics.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        for name, rows in predictions.items():
            with (folder / f"{name}_predictions.jsonl").open("w", encoding="utf-8") as file:
                for row in rows:
                    file.write(json.dumps(row) + "\n")
        folder.rename(output)
    return report


def main():
    parser = argparse.ArgumentParser(description="Обучить CRNN на train и проверить лучший результат на test.")
    parser.add_argument("prepared", type=Path, help="Папка с crops/.")
    parser.add_argument("--split", type=Path, required=True, help="Папка с train.jsonl, val.jsonl и test.jsonl.")
    parser.add_argument("--output", type=Path, required=True, help="Новая папка для весов, метрик и ответов.")
    parser.add_argument("--epochs", type=int, default=160)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--max-steps", type=int, help="Ограничить число шагов оптимизатора.")
    parser.add_argument("--validation-only", action="store_true", help="Завершить оценку после валидации.")
    parser.add_argument("--initial-weights", type=Path, help="Путь к best.pt для дообучения.")
    parser.add_argument("--learning-rate", type=float, default=0.001)
    parser.add_argument("--augment", action="store_true", help="Менять вид реальных табло только в обучении.")
    parser.add_argument("--decoder", choices=DECODERS, default="greedy")
    args = parser.parse_args()
    if args.epochs < 1 or args.batch_size < 1:
        parser.error("--epochs и --batch-size должны быть положительными.")
    if args.max_steps is not None and args.max_steps < 1:
        parser.error("--max-steps должен быть положительным.")
    if not 0 < args.learning_rate < float("inf"):
        parser.error("--learning-rate должен быть конечным положительным числом.")
    if args.output.exists():
        parser.error(f"Папка уже существует: {args.output}. Укажи другой --output.")
    try:
        report = train_and_evaluate(args.prepared, args.split, args.output, args.epochs, args.batch_size,
                                    max_steps=args.max_steps, validation_only=args.validation_only,
                                    initial_weights=args.initial_weights, learning_rate=args.learning_rate,
                                    augment=args.augment, decoder_name=args.decoder)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        parser.exit(1, f"Ошибка обучения. {exc}\n")

    print(f"Лучшая эпоха по валидации: {report['best_epoch']}")
    for name in ("train", "val", "test") if "test" in report else ("train", "val"):
        part = report[name]
        print(f"{name}: точных показаний {part['exact']}/{part['examples']}, "
              f"ошибок в символах {part['character_errors']}/{part['target_characters']}")


if __name__ == "__main__":
    main()
