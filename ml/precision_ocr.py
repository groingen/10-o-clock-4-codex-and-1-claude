import argparse
import json
import os
from itertools import groupby
from pathlib import Path

import torch
from PIL import Image
from torch import nn
from torch.utils.data import DataLoader

from .dataset import DIGIT_COUNT, MeterDataset
from .position_ocr import (
    FRACTION_DIGITS,
    PositionEnsemble,
    PositionOCR,
    load_checkpoint,
    load_model,
    prepare_strip,
    summarize_predictions,
)


class DisplayDataset(MeterDataset):
    def __getitem__(self, index):
        filename, text, rotate_180 = self.entries[index]
        with Image.open(self.root / filename) as image:
            whole = prepare_strip(image, rotate_180=rotate_180)
            fraction = prepare_strip(image, rotate_180=rotate_180, fraction=True)
        return whole, fraction, torch.tensor([int(digit) for digit in text]), filename


def checkpoint_views(paths, *, fraction=False, scale_views=False):
    models = [load_checkpoint(PositionOCR(fraction=True), path) if fraction else load_model(path) for path in paths]
    return PositionEnsemble(models, shift_views=True, scale_views=scale_views).eval()


def combine_probabilities(whole, fraction, fraction_mix):
    if fraction is None:
        return whole
    weights = whole.new_tensor(fraction_mix).view(1, FRACTION_DIGITS, 1)
    decimal_digits = torch.lerp(whole[:, -FRACTION_DIGITS:], fraction, weights)
    return torch.cat((whole[:, :-FRACTION_DIGITS], decimal_digits), dim=1)


def decode(probabilities):
    confidence, digits = probabilities.max(dim=-1)
    return ["".join(map(str, row)) for row in digits.tolist()], confidence.amin(dim=-1).tolist()


def choose_review_threshold(predictions, *, minimum=20, target=0.98):
    best = None
    count = exact = 0
    ranked = sorted(predictions, key=lambda row: row["confidence"], reverse=True)
    for threshold, same_confidence in groupby(ranked, key=lambda row: row["confidence"]):
        for row in same_confidence:
            count += 1
            exact += row["exact"]
        if count >= minimum and exact / count >= target:
            best = threshold
    return best


def evaluate_scores(probabilities, targets, filenames, *, threshold=None):
    readings, confidences = decode(probabilities)
    predictions = []
    for digits, filename, reading, confidence in zip(targets.tolist(), filenames, readings, confidences, strict=True):
        expected = "".join(map(str, digits))
        predictions.append({"image": filename, "expected": expected, "predicted": reading,
                            "exact": expected == reading, "confidence": confidence})
    loss = nn.functional.nll_loss(
        probabilities.clamp_min(torch.finfo(probabilities.dtype).tiny).log().flatten(0, 1),
        targets.flatten(), reduction="sum",
    ).item()
    report = summarize_predictions(predictions, loss)
    accepted = [row for row in predictions if threshold is not None and row["confidence"] >= threshold]
    for row in predictions:
        row["review_required"] = threshold is None or row["confidence"] < threshold
    report["automatic"] = {"threshold": threshold, "examples": len(accepted), "exact": sum(row["exact"] for row in accepted)}
    return report, predictions


@torch.inference_mode()
def collect_scores(models, batches, *, fractions=()):
    whole_scores = [[] for _ in models]
    fraction_scores = [[] for _ in fractions]
    labels = []
    filenames = []
    for whole, fraction, targets, names in batches:
        for result, model in zip(whole_scores, models, strict=True):
            result.append(model(whole).exp())
        for result, model in zip(fraction_scores, fractions, strict=True):
            result.append(model(fraction).exp())
        labels.append(targets)
        filenames.extend(names)
    return ([torch.cat(result) for result in whole_scores],
            [torch.cat(result) for result in fraction_scores], torch.cat(labels), filenames)


def write_json(path, result):
    with path.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2)
        output.write("\n")


def select_recipe(batches, baseline, updated, fraction, output, trace, *, scale_views=False):
    groups = [baseline, updated, baseline + updated]
    mixes = [(0, 0, 0), (0, 0, 0.45), (0, 0.25, 0.25), (0, 0.35, 0.55),
             (0.2, 0.4, 0.6), (0.25, 0.5, 0.75), (0.5, 0.5, 0.5)]
    whole_scores, fraction_scores, labels, filenames = collect_scores(
        [checkpoint_views(group, scale_views=scale_views) for group in groups], batches,
        fractions=[checkpoint_views(fraction, fraction=True, scale_views=scale_views)],
    )
    best_key = None
    results = []
    for group, whole in zip(groups, whole_scores, strict=True):
        for mix in mixes:
            probabilities = combine_probabilities(whole, fraction_scores[0] if any(mix) else None, mix)
            report, predictions = evaluate_scores(probabilities, labels, filenames)
            row = {"whole_weights": list(map(str, group)), "fraction_mix": mix, **report}
            results.append(row)
            key = (report["exact"], -report["character_errors"], -report["loss"])
            if best_key is None or key > best_key:
                best_key = key
                best_group = group
                best_mix = mix
                best_report = row
                best_predictions = predictions
    threshold = choose_review_threshold(best_predictions)
    accepted = [row for row in best_predictions if threshold is not None and row["confidence"] >= threshold]
    recipe = {
        "whole_weights": [os.path.relpath(path, output.parent) for path in best_group],
        "fraction_weights": [os.path.relpath(path, output.parent) for path in fraction] if any(best_mix) else [],
        "fraction_mix": best_mix,
        "scale_views": scale_views,
        "review_threshold": threshold,
    }
    best_report = best_report | {"automatic": {"threshold": threshold,
                                               "examples": len(accepted), "exact": sum(row["exact"] for row in accepted)}}
    write_json(output, recipe)
    write_json(trace, {"chosen": best_report, "candidates": results})
    return best_report


def load_recipe(path, *, include_fraction=True):
    with path.open(encoding="utf-8") as source:
        recipe = json.load(source)
    whole_paths = [path.parent / weight for weight in recipe["whole_weights"]]
    fraction_paths = [path.parent / weight for weight in recipe["fraction_weights"]]
    mix = recipe["fraction_mix"]
    threshold = recipe["review_threshold"]
    if len(mix) != FRACTION_DIGITS or not all(0 <= number <= 1 for number in mix):
        raise ValueError("Неверный вес модели дробной части.")
    if not whole_paths or (bool(fraction_paths) != any(mix)):
        raise ValueError("В конфигурации не хватает весов модели.")
    if threshold is not None and not 0 <= threshold <= 1:
        raise ValueError("Порог уверенности должен лежать между нулём и единицей.")
    scale_views = recipe.get("scale_views", False)
    whole = checkpoint_views(whole_paths, scale_views=scale_views)
    fraction = (
        checkpoint_views(fraction_paths, fraction=True, scale_views=scale_views)
        if include_fraction and fraction_paths else None
    )
    return whole, fraction, mix, threshold


@torch.inference_mode()
def predict(recipe, image, *, rotate_180=False):
    whole, fraction, mix, threshold = recipe
    whole_scores = whole(prepare_strip(image, rotate_180=rotate_180).unsqueeze(0)).exp()
    fraction_scores = None
    if fraction is not None:
        strip = prepare_strip(image, rotate_180=rotate_180, fraction=True)
        fraction_scores = fraction(strip.unsqueeze(0)).exp()
    readings, confidence = decode(combine_probabilities(whole_scores, fraction_scores, mix))
    return {"reading": readings[0], "confidence": confidence[0],
            "review_required": threshold is None or confidence[0] < threshold}


def main():
    parser = argparse.ArgumentParser(description=f"Чтение табло из {DIGIT_COUNT} цифр.")
    commands = parser.add_subparsers(dest="command", required=True)
    selector = commands.add_parser("select", help="Выбрать конфигурацию по валидационной выборке.")
    for group in ("baseline", "updated", "fraction"):
        selector.add_argument(f"--{group}", type=Path, nargs="+", required=True)
    selector.add_argument("--trace", type=Path, required=True)
    selector.add_argument("--scale-views", action="store_true", help="Добавить два варианта масштаба табло.")
    evaluator = commands.add_parser("evaluate")
    predictor = commands.add_parser("predict")
    predictor.add_argument("image", type=Path)
    predictor.add_argument("--rotate-180", action="store_true")
    for command in (evaluator, predictor):
        command.add_argument("--recipe", type=Path, required=True)
    for command in (selector, evaluator):
        command.add_argument("--prepared", type=Path, required=True)
        command.add_argument("--manifest", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    outputs = [args.output] if args.command != "predict" else []
    if args.command == "select":
        outputs.append(args.trace)
    if len(set(outputs)) != len(outputs) or any(path.exists() for path in outputs):
        parser.error("Укажи разные новые пути для результатов.")
    torch.set_num_threads(2)
    try:
        if args.command == "predict":
            with Image.open(args.image) as image:
                row = predict(load_recipe(args.recipe), image, rotate_180=args.rotate_180)
            print(json.dumps(row))
            return
        batches = DataLoader(DisplayDataset(args.manifest, args.prepared), batch_size=16)
        if args.command == "select":
            report = select_recipe(batches, args.baseline, args.updated, args.fraction, args.output, args.trace,
                                   scale_views=args.scale_views)
        else:
            whole, fraction, mix, threshold = load_recipe(args.recipe)
            whole_scores, fraction_scores, labels, filenames = collect_scores(
                [whole], batches, fractions=[fraction] if fraction is not None else [],
            )
            probabilities = combine_probabilities(whole_scores[0], fraction_scores[0] if fraction_scores else None, mix)
            report, predictions = evaluate_scores(probabilities, labels, filenames, threshold=threshold)
            write_json(args.output, report | {"recipe": str(args.recipe), "predictions": predictions})
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        parser.exit(1, f"Ошибка распознавания. {exc}\n")
    print(f"Точных показаний {report['exact']}/{report['examples']}, ошибок в цифрах {report['character_errors']}.")
    automatic = report["automatic"]
    print(f"Выше порога уверенности: {automatic['examples']}/{report['examples']}; из них точных: {automatic['exact']}.")


if __name__ == "__main__":
    main()
