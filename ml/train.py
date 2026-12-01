import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import torch
from torch import nn
from torch.utils.data import DataLoader

from .dataset import MeterDataset, collate_meter_batch
from .model import CTC_BLANK, MeterCRNN, decode_greedy


MAX_EXAMPLES = 32


@torch.no_grad()
def read_batch(model, batch):
    log_probs, lengths = model(batch.images, batch.image_widths)
    return decode_greedy(log_probs, lengths)


def training_step(model, batch, optimizer, criterion):
    optimizer.zero_grad()
    log_probs, lengths = model(batch.images, batch.image_widths)
    loss = criterion(log_probs, batch.targets, lengths, batch.target_lengths)
    if not torch.isfinite(loss):
        raise ValueError("CTC вернул неконечную ошибку. Проверь ширину табло и длины меток.")
    loss.backward()
    optimizer.step()
    return loss.item()


def overfit_batch(model, batch, epochs):
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.001)
    criterion = nn.CTCLoss(blank=CTC_BLANK)

    for epoch in range(1, epochs + 1):
        model.train()
        loss = training_step(model, batch, optimizer, criterion)

        if epoch == 1 or epoch % 10 == 0 or epoch == epochs:
            model.eval()
            predictions = read_batch(model, batch)
            correct = sum(predicted == expected for predicted, expected in zip(predictions, batch.texts))
            print(f"Эпоха {epoch}: CTC {loss:.4f}, совпадений на обучении {correct}/{len(batch.texts)}",
                  flush=True)
            if correct == len(batch.texts):
                break
    return epoch, predictions, correct


def save_checkpoint(model, output, epoch, correct, total):
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".checkpoint-", dir=output.parent) as temporary:
        checkpoint = Path(temporary) / "checkpoint.pt"
        torch.save({"model_state_dict": model.state_dict(), "epoch": epoch,
                    "train_correct": correct, "train_examples": total}, checkpoint)
        output.hardlink_to(checkpoint)


def main():
    parser = argparse.ArgumentParser(description="Проверить, может ли CRNN выучить один небольшой батч.")
    parser.add_argument("manifest", type=Path, help="Путь к labels.jsonl с проверочными примерами.")
    parser.add_argument("--output", type=Path, required=True, help="Новый файл для весов модели.")
    parser.add_argument("--epochs", type=int, default=400, help="Максимальное число эпох на одном батче.")
    args = parser.parse_args()
    if args.epochs < 1:
        parser.error("--epochs должен быть положительным.")
    if args.output.exists():
        parser.error(f"Файл уже существует: {args.output}. Укажи другой --output.")

    try:
        dataset = MeterDataset(args.manifest)
        count = len(dataset)
        if count > MAX_EXAMPLES:
            raise ValueError(f"Для проверки одного батча выбери до {MAX_EXAMPLES} примеров.")
        torch.set_num_threads(2)
        torch.manual_seed(42)
        loader = DataLoader(dataset, batch_size=count, collate_fn=collate_meter_batch)
        batch = next(iter(loader))
        model = MeterCRNN()
        epoch, predictions, correct = overfit_batch(model, batch, args.epochs)
        save_checkpoint(model, args.output, epoch, correct, count)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Ошибка проверочного обучения. {exc}\n")

    for expected, prediction in zip(batch.texts, predictions):
        print(f"Ожидалось {expected}, прочитано {prediction or '—'}")
    print(f"Веса сохранены в {args.output}. Совпадений на обучении: {correct}/{count}.")
    if correct < count:
        parser.exit(1, "Проверка пока не пройдена. Модель прочитала не все учебные табло.\n")


if __name__ == "__main__":
    main()
