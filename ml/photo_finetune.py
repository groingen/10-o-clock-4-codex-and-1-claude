"""Adapt the digit reader to crops produced by the full-photo pipeline."""
import argparse
import math
from pathlib import Path

import torch
from PIL import Image
from torch.nn import functional as F
from torch.utils.data import DataLoader, TensorDataset

from .display_detector import display_geometry, load_detector, open_photo
from .display_refiner import load_refiner, refine
from .photo_reader import polygon_overlap, predict_box, rectified_crops
from .position_ocr import prepare_strip
from .prepare import display_points, read_annotations
from .split import read_manifest
from .wheel_ocr import TransferOCR, augment_batch, load_wheel
from .wheel_reader import WHOLE_DIGITS


@torch.inference_mode()
def prepare(args):
    detector = load_detector(args.detector)
    refiner = load_refiner(args.refiner)
    annotations = {row["photo_name"]: row for row in read_annotations(args.dataset)}
    cache = {}
    for key, path in (("train", args.train), ("validation", args.validation)):
        strips, targets, headings = [], [], []
        for index, row in enumerate(read_manifest(path), 1):
            name = row["source_photo"]
            if Path(name).name != name or Path(row["image"]).parent != Path("crops"):
                raise ValueError("Некорректный путь в манифесте.")
            image = open_photo(args.dataset / "images" / name)
            box = refine(refiner, image, predict_box(detector, image, 4))
            if key == "train":
                points = display_points(annotations[name]["location"], image.size)
                true_angle = display_geometry(points, row["rotate_180"])[4]
                with Image.open(args.prepared / row["image"]) as reference:
                    original = prepare_strip(reference, rotate_180=row["rotate_180"])
                flipped = math.cos(box[4] - true_angle) < 0
                # Keep a reference crop and use it when the detected region misses the display.
                if polygon_overlap(box, points, image.size) >= 0.50:
                    generated = [prepare_strip(crop, rotate_180=flipped) for crop in rectified_crops(image, box, 7)]
                else:
                    generated = [original] * 7
                strips.append(torch.stack([original] + generated).half())
            else:
                crops = rectified_crops(image, box, 3)
                strips.append(torch.stack([prepare_strip(crop, rotate_180=flipped)
                                           for flipped in (False, True) for crop in crops]).half())
                headings.append(box[6])
            targets.append(list(map(int, row["text"][:WHOLE_DIGITS])))
            if index % 100 == 0:
                print(f"{key}: {index} photos processed", flush=True)
        cache[key] = (torch.stack(strips), torch.tensor(targets), torch.tensor(headings))
        print(f"{key}: {len(strips)} photos", flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    candidate = args.output.with_suffix(".candidate.pt")
    torch.save(cache, candidate)
    candidate.replace(args.output)


@torch.inference_mode()
def validate(model, batches):
    model.eval()
    exact = errors = 0
    for strips, targets, headings in batches:
        batch = len(strips)
        scores = model(strips.flatten(0, 1).float())[:, :WHOLE_DIGITS].softmax(-1)
        scores = scores.reshape(batch, 2, 3, WHOLE_DIGITS, -1)
        weights = scores.amax(-1).clamp_min(1e-8).log().mean(-1).mul(7).softmax(-1)
        scores = (scores * weights[..., None, None]).sum(2)
        quality = scores.amax(-1).clamp_min(1e-8).log().mean(-1)
        quality[:, 0] += headings * 0.12
        reading = scores[torch.arange(batch), quality.argmax(1)].argmax(-1)
        wrong = reading.ne(targets)
        exact += (~wrong.any(1)).sum().item()
        errors += wrong.sum().item()
    return exact, -errors


def train(args, *, data=None, keep_initial=True):
    torch.manual_seed(args.seed)
    if data is None:
        data = torch.load(args.cache, map_location="cpu", weights_only=True)
    inputs, labels, _ = data["train"]
    batches = DataLoader(TensorDataset(inputs, labels), batch_size=24, shuffle=True)
    validation = DataLoader(TensorDataset(*data["validation"]), batch_size=12)
    model = load_wheel(args.initial)
    transfer = isinstance(model, TransferOCR)
    if transfer:
        parameters = [{"params": model.features.parameters(), "lr": 0.00009},
                      {"params": model.head.parameters()}, {"params": [model.prior]}]
    else:
        parameters = model.parameters()
    optimizer = torch.optim.AdamW(parameters, lr=0.00035, weight_decay=0.012)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, args.epochs, eta_min=0.00003)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    best = None
    for epoch in range(args.epochs + 1):
        if epoch:
            model.train()
            for strips, targets in batches:
                batch_size, variants = strips.shape[:2]
                selected = strips[torch.arange(batch_size), torch.randint(variants, (batch_size,))].float()
                # Retain some original examples, with milder augmentation than initial training.
                augmented = augment_batch(selected)
                selected = torch.lerp(selected, augmented, 0.55)
                optimizer.zero_grad()
                logits = model(selected)[:, :WHOLE_DIGITS]
                F.cross_entropy(logits.transpose(1, 2), targets, label_smoothing=0.015).backward()
                optimizer.step()
            scheduler.step()
        rank = validate(model, validation)
        if (keep_initial or epoch > 0) and (best is None or rank > best):
            best = rank
            candidate = args.output.with_suffix(".candidate.pt")
            torch.save({"model_state_dict": model.state_dict(), "transfer": transfer,
                        "epoch": epoch, "validation_exact": rank[0]}, candidate)
            candidate.replace(args.output)
        print(f"{epoch:2}: {rank[0]}/{len(validation.dataset)}, {-rank[1]} digit errors", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Дообучение OCR на автоматически вырезанных табло.")
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    for name in ("dataset", "prepared", "train", "validation", "detector", "refiner", "output"):
        prep.add_argument(f"--{name}", type=Path, required=True)
    fit = sub.add_parser("train")
    for name in ("cache", "initial", "output"):
        fit.add_argument(f"--{name}", type=Path, required=True)
    fit.add_argument("--epochs", type=int, default=24)
    fit.add_argument("--seed", type=int, default=761)
    args = parser.parse_args()
    if args.output.exists() or (args.command == "train" and args.epochs < 1):
        parser.error("Укажи новый выходной файл и положительное число эпох.")
    torch.set_num_threads(2)
    if args.command == "prepare":
        prepare(args)
    else:
        train(args)


if __name__ == "__main__":
    main()
