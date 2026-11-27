import argparse
import json
import math
import random
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import torch
from PIL import Image, ImageFilter
from torch import nn
from torch.utils.data import DataLoader

from .dataset import DIGIT_COUNT, MeterDataset


HEIGHT = 40
WIDTH = DIGIT_COUNT * 24
FRACTION_DIGITS = 3


def prepare_strip(image, *, rotate_180=False, augment=False, fraction=False):
    if rotate_180:
        image = image.transpose(Image.Transpose.ROTATE_180)
    if fraction:
        # Keep one integer wheel on the left so the classifier has local context.
        image = image.crop((image.width // 2, 0, image.width, image.height))
    width, height = (128, 64) if fraction else (WIDTH, HEIGHT)
    image = image.convert("RGB").resize((width, height), Image.Resampling.BILINEAR)
    if augment:
        scale_x = random.uniform(0.94, 1.06)
        scale_y = random.uniform(0.88, 1.12)
        shear = random.uniform(-0.05, 0.05)
        shift_x = random.uniform(-3, 3)
        shift_y = random.uniform(-2, 2)
        background = image.getpixel((0, height // 2))
        image = image.transform(
            image.size,
            Image.Transform.AFFINE,
            (scale_x, 0, (1 - scale_x) * width / 2 + shift_x,
             shear, scale_y, (1 - scale_y) * height / 2 - shear * width / 2 + shift_y),
            Image.Resampling.BILINEAR,
            fillcolor=background,
        )
        image = image.filter(ImageFilter.GaussianBlur(random.uniform(0, 0.65)))
    pixels = np.asarray(image, dtype=np.float32) / 255
    red, green, blue = pixels.transpose(2, 0, 1)
    # Green retains contrast between red ink and a light background.
    low, high = np.quantile(green, (0.04, 0.96))
    contrast = (green - (low + high) / 2) / max(high - low, 0.15)
    chroma = red - (green + blue) / 2
    if augment:
        contrast = contrast * random.uniform(0.7, 1.3) + random.uniform(-0.16, 0.16)
        chroma = chroma * random.uniform(0.25, 1.4) + random.uniform(-0.11, 0.11)
    return torch.from_numpy(np.stack((contrast, chroma)).astype(np.float32))


class StripDataset(MeterDataset):
    def __init__(self, manifest, image_root=None, *, augment=False, fraction=False):
        super().__init__(manifest, image_root, augment=augment)
        self.fraction = fraction

    def __getitem__(self, index):
        filename, text, rotate_180 = self.entries[index]
        with Image.open(self.root / filename) as source:
            strip = prepare_strip(source, rotate_180=rotate_180, augment=self.augment, fraction=self.fraction)
        if self.fraction:
            text = text[-FRACTION_DIGITS:]
        return strip, torch.tensor([int(digit) for digit in text], dtype=torch.long), filename


def conv_block(in_channels, out_channels, stride=1):
    return nn.Sequential(
        nn.Conv2d(in_channels, out_channels, 3, stride=stride, padding=1, bias=False),
        nn.BatchNorm2d(out_channels),
        nn.SiLU(),
    )


class PositionOCR(nn.Module):
    def __init__(self, *, fraction=False):
        super().__init__()
        self.reading_digits = FRACTION_DIGITS if fraction else DIGIT_COUNT
        window_count = FRACTION_DIGITS + 1 if fraction else DIGIT_COUNT
        pool = nn.AdaptiveAvgPool2d((5, 32)) if fraction else nn.AvgPool2d((2, 1))
        self.features = nn.Sequential(
            conv_block(2, 24, 2),
            conv_block(24, 40, 2),
            conv_block(40, 64),
            conv_block(64, 64),
            pool,
        )
        # Overlapping windows are centered on the visible wheels.
        window_width = 10 if fraction else 8
        window_stride = 8 if fraction else 6
        self.windows = nn.Sequential(
            nn.Conv2d(64, 96, (5, window_width), stride=(1, window_stride), padding=(0, 1), bias=False),
            nn.BatchNorm2d(96),
            nn.SiLU(),
        )
        self.position = nn.Parameter(torch.zeros(1, 96, window_count))
        self.context = nn.Sequential(nn.Conv1d(96, 96, 3, padding=1), nn.SiLU())
        self.classifier = nn.Sequential(nn.Dropout(0.15), nn.Conv1d(96, 10, 1))

    def forward(self, strips):
        features = self.windows(self.features(strips)).squeeze(2) + self.position
        logits = self.classifier(features + self.context(features))
        return logits[:, :, -self.reading_digits:].transpose(1, 2)


class PositionEnsemble(nn.Module):
    def __init__(self, models, *, shift_views, scale_views=False):
        super().__init__()
        self.models = nn.ModuleList(models)
        self.transforms = []
        if shift_views:
            self.transforms.extend((1, 1, dx, dy) for dx, dy in ((-0.017, 0), (0.017, 0), (0, -0.065), (0, 0.065)))
        if scale_views:
            self.transforms.extend(((0.96, 0.92, 0, 0), (1.04, 1.08, 0, 0)))

    def forward(self, strips):
        views = [strips]
        for sx, sy, dx, dy in self.transforms:
            transform = strips.new_tensor([[sx, 0, dx], [0, sy, dy]])
            grid = nn.functional.affine_grid(
                transform.expand(len(strips), -1, -1), strips.shape, align_corners=False,
            )
            views.append(nn.functional.grid_sample(strips, grid, padding_mode="border", align_corners=False))
        scores = torch.stack([model(view).log_softmax(-1) for model in self.models for view in views])
        return scores.logsumexp(dim=0) - math.log(len(scores))


@torch.inference_mode()
def evaluate(model, batches):
    model.eval()
    predictions = []
    loss_total = 0
    for strips, targets, filenames in batches:
        logits = model(strips)
        loss_total += nn.functional.cross_entropy(logits.flatten(0, 1), targets.flatten(), reduction="sum").item()
        for filename, target, reading in zip(filenames, targets.tolist(), logits.argmax(-1).tolist()):
            expected = "".join(map(str, target))
            predicted = "".join(map(str, reading))
            predictions.append({"image": filename, "expected": expected, "predicted": predicted})
    return summarize_predictions(predictions, loss_total), predictions


def summarize_predictions(predictions, loss_total):
    digit_count = len(predictions[0]["expected"])
    errors = [sum(row["expected"][i] != row["predicted"][i] for row in predictions) for i in range(digit_count)]
    characters = len(predictions) * digit_count
    return {
        "examples": len(predictions),
        "exact": sum(row["expected"] == row["predicted"] for row in predictions),
        "character_errors": sum(errors),
        "target_characters": characters,
        "errors_by_position": errors,
        "loss": loss_total / characters,
    }


def train(prepared, train_manifest, validation_manifest, output, *,
          epochs, batch_size, seed, initial_weights=None, learning_rate=0.002,
          fraction_weight=1, fraction=False):
    torch.manual_seed(seed)
    random.seed(seed)
    training = StripDataset(train_manifest, prepared, augment=True, fraction=fraction)
    validation = StripDataset(validation_manifest, prepared, fraction=fraction)
    training_batches = DataLoader(training, batch_size=batch_size, shuffle=True)
    validation_batches = DataLoader(validation, batch_size=batch_size)
    model = PositionOCR(fraction=fraction)
    if initial_weights:
        load_checkpoint(model, initial_weights)
    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate, weight_decay=0.015)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, epochs, eta_min=min(learning_rate / 5, 0.0001))
    weights = torch.ones(FRACTION_DIGITS if fraction else DIGIT_COUNT)
    weights[-2:] = fraction_weight
    weights /= weights.mean()
    best_score = None
    for epoch in range(0 if initial_weights else 1, epochs + 1):
        if epoch:
            model.train()
            for strips, targets, _ in training_batches:
                optimizer.zero_grad()
                logits = model(strips)
                loss = nn.functional.cross_entropy(logits.transpose(1, 2), targets, reduction="none")
                (loss * weights).mean().backward()
                optimizer.step()
            schedule.step()
        metrics, predictions = evaluate(model, validation_batches)
        score = (metrics["exact"], -metrics["character_errors"], -metrics["loss"])
        if best_score is None or score > best_score:
            best_score = score
            best_state = {name: value.detach().clone() for name, value in model.state_dict().items()}
            best_report = {"best_epoch": epoch, "seed": seed, "train_examples": len(training),
                           "initial_weights": str(initial_weights) if initial_weights else None,
                           "learning_rate": learning_rate, "fraction_weight": fraction_weight,
                           "fraction_only": fraction,
                           **metrics, "predictions": predictions}
        if epoch <= 1 or epoch % 10 == 0 or epoch == epochs:
            print(f"Эпоха {epoch}: {metrics['exact']}/{metrics['examples']}, "
                  f"ошибок в цифрах {metrics['character_errors']}", flush=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".position-", dir=output.parent) as temporary:
        folder = Path(temporary) / "result"
        folder.mkdir()
        torch.save({"model_state_dict": best_state, "best_epoch": best_report["best_epoch"],
                    "fraction_only": fraction}, folder / "best.pt")
        (folder / "validation.json").write_text(json.dumps(best_report, indent=2) + "\n", encoding="utf-8")
        folder.rename(output)
    return best_report


def load_checkpoint(model, weights):
    model.load_state_dict(torch.load(weights, map_location="cpu", weights_only=True)["model_state_dict"])
    return model.eval()


def load_model(weights):
    return load_checkpoint(PositionOCR(), weights)


def load_reader(weights, *, shift_views=False):
    models = [load_model(path) for path in weights]
    if len(models) == 1 and not shift_views:
        return models[0]
    return PositionEnsemble(models, shift_views=shift_views).eval()


@torch.inference_mode()
def read_strip(model, image, *, rotate_180=False):
    strip = prepare_strip(image, rotate_180=rotate_180)
    digits = model(strip.unsqueeze(0)).argmax(-1)[0].tolist()
    return "".join(map(str, digits))


def main():
    parser = argparse.ArgumentParser(description="Обучить или проверить модель чтения восьми разрядов.")
    commands = parser.add_subparsers(dest="command", required=True)
    trainer = commands.add_parser("train")
    trainer.add_argument("--train", type=Path, required=True)
    trainer.add_argument("--validation", type=Path, required=True)
    trainer.add_argument("--epochs", type=int, default=80)
    trainer.add_argument("--seed", type=int, default=42)
    trainer.add_argument("--initial-weights", type=Path)
    trainer.add_argument("--learning-rate", type=float, default=0.002)
    trainer.add_argument("--fraction-weight", type=float, default=1.0,
                         help="Относительный вес ошибки в каждом из двух последних разрядов.")
    trainer.add_argument("--fraction-only", action="store_true", help="Обучить модель на правой половине табло.")
    evaluator = commands.add_parser("evaluate")
    evaluator.add_argument("--manifest", type=Path, required=True)
    predictor = commands.add_parser("predict", help="Прочитать одно вырезанное табло.")
    predictor.add_argument("image", type=Path, help="Изображение горизонтального табло из восьми разрядов.")
    predictor.add_argument("--rotate-180", action="store_true")
    for command in (evaluator, predictor):
        command.add_argument("--weights", type=Path, nargs="+", required=True)
        command.add_argument("--shift-views", action="store_true", help="Усреднить ответы при небольших сдвигах табло.")
    for command in (trainer, evaluator):
        command.add_argument("--prepared", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
        command.add_argument("--batch-size", type=int, default=32)
    args = parser.parse_args()
    if args.command != "predict" and (args.batch_size < 1 or (args.command == "train" and args.epochs < 1)):
        parser.error("Размер батча и число эпох должны быть положительными.")
    if args.command != "predict" and args.output.exists():
        parser.error("Выбери новый путь для результата.")
    if args.command == "train" and not all(0 < value < math.inf for value in (args.learning_rate, args.fraction_weight)):
        parser.error("Скорость обучения и вес последних разрядов должны быть положительными конечными числами.")
    torch.set_num_threads(2)
    try:
        if args.command == "predict":
            with Image.open(args.image) as image:
                model = load_reader(args.weights, shift_views=args.shift_views)
                print(read_strip(model, image, rotate_180=args.rotate_180))
            return
        if args.command == "train":
            report = train(args.prepared, args.train, args.validation, args.output,
                           epochs=args.epochs, batch_size=args.batch_size, seed=args.seed,
                           initial_weights=args.initial_weights, learning_rate=args.learning_rate,
                           fraction_weight=args.fraction_weight, fraction=args.fraction_only)
        else:
            batches = DataLoader(StripDataset(args.manifest, args.prepared), batch_size=args.batch_size)
            model = load_reader(args.weights, shift_views=args.shift_views)
            report, predictions = evaluate(model, batches)
            report.update(weights=[str(path) for path in args.weights], shift_views=args.shift_views,
                          manifest=str(args.manifest), predictions=predictions)
            with args.output.open("x", encoding="utf-8") as file:
                file.write(json.dumps(report, indent=2) + "\n")
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        parser.exit(1, f"Ошибка распознавания. {exc}\n")
    print(f"Точных показаний {report['exact']}/{report['examples']}, "
          f"ошибок в цифрах {report['character_errors']}/{report['target_characters']}.")


if __name__ == "__main__":
    main()
