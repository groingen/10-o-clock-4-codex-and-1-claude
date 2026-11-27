"""Read whole cubic metres from an eight-wheel mechanical counter."""
import argparse
import json
import os
from pathlib import Path

import torch
from PIL import Image
from torch.utils.data import DataLoader

from .dataset import DIGIT_COUNT, MeterDataset
from .position_ocr import FRACTION_DIGITS, PositionEnsemble, prepare_strip
from .precision_ocr import choose_review_threshold, decode, evaluate_scores, load_recipe, write_json
from .wheel_ocr import load_wheel


# Crop boundaries as fractions of the original counter strip.
BOUNDS = ((0, 0, 1, 1), (0.025, 0.08, 0.975, 0.92), (0.045, 0.15, 0.955, 0.9))
WHOLE_DIGITS = DIGIT_COUNT - FRACTION_DIGITS


def views(image, rotate_180, count):
    if rotate_180:
        image = image.transpose(Image.Transpose.ROTATE_180)
    strips = []
    for left, top, right, bottom in BOUNDS[:count]:
        box = (round(left * image.width), round(top * image.height),
               round(right * image.width), round(bottom * image.height))
        crop = image.crop(box)
        strips.append(prepare_strip(crop))
    return torch.stack(strips)


class ViewDataset(MeterDataset):
    def __init__(self, path, prepared, count):
        super().__init__(path, prepared)
        self.count = count

    def __getitem__(self, index):
        filename, reading, rotate = self.entries[index]
        with Image.open(self.root / filename) as image:
            strips = views(image, rotate, self.count)
        return strips, torch.tensor(list(map(int, reading[:WHOLE_DIGITS]))), filename


class Reader:
    def __init__(self, base, wheels):
        self.whole, _, _, self.base_threshold = load_recipe(base, include_fraction=False)
        self.wheels = PositionEnsemble([load_wheel(path) for path in wheels], shift_views=True).eval()

    @torch.inference_mode()
    def scores(self, strips):
        batch, count = strips.shape[:2]
        strips = strips.flatten(0, 1)
        base = self.whole(strips)[:, :WHOLE_DIGITS].exp()
        wheel = self.wheels(strips)[:, :WHOLE_DIGITS].exp()
        return base.reshape(batch, count, WHOLE_DIGITS, -1), wheel.reshape(batch, count, WHOLE_DIGITS, -1)


def blend(base, wheel, count, wheel_weight, adaptive):
    scores = torch.lerp(base[:, :count], wheel[:, :count], wheel_weight)
    if adaptive:
        # One score per view: a poorly centered strip tends to obscure several wheels.
        quality = scores.amax(-1).clamp_min(1e-8).log().mean(-1)
        return (scores * (quality * 8).softmax(1)[:, :, None, None]).sum(1)
    return scores.mean(1)


def needs_review(base, reading, confidence, base_threshold, threshold):
    previous, certainty = decode(base[:, 0])
    return [threshold is None or base_threshold is None or score < threshold or old_score < base_threshold
            or old != new for old, old_score, new, score in zip(previous, certainty, reading, confidence, strict=True)]


def collect(reader, dataset):
    base, wheel, targets, filenames = [], [], [], []
    for strips, digits, names in DataLoader(dataset, batch_size=8):
        before, local = reader.scores(strips)
        base.append(before)
        wheel.append(local)
        targets.append(digits)
        filenames.extend(names)
    return torch.cat(base), torch.cat(wheel), torch.cat(targets), filenames


def choose(base, wheel, targets, filenames):
    best = None
    trials = []
    for count in (1, 2, 3):
        for weight in (0, 0.25, 0.5, 0.75, 1):
            for adaptive in ((False, True) if count > 1 else (False,)):
                scores = blend(base, wheel, count, weight, adaptive)
                report, rows = evaluate_scores(scores, targets, filenames)
                settings = dict(count=count, wheel_weight=weight, adaptive=adaptive)
                trials.append(settings | report)
                rank = (report['exact'], -report['character_errors'], -report['loss'])
                if best is None or rank > best:
                    best = rank
                    config = settings | {'threshold': choose_review_threshold(rows)}
    return config, trials


def main():
    parser = argparse.ArgumentParser(description="Распознавание целых кубометров на восьмизначном табло.")
    subs = parser.add_subparsers(dest="action", required=True)
    select = subs.add_parser("select")
    select.add_argument("--base", type=Path, required=True)
    select.add_argument("--wheels", type=Path, nargs="+", required=True)
    evaluate = subs.add_parser("evaluate")
    predict = subs.add_parser("predict")
    predict.add_argument("image", type=Path)
    predict.add_argument("--rotate-180", action="store_true")
    for command in (select, evaluate):
        command.add_argument("--manifest", required=True, type=Path)
        command.add_argument("--prepared", required=True, type=Path)
        command.add_argument("--output", required=True, type=Path)
    for command in (evaluate, predict):
        command.add_argument("--recipe", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(2)
    if args.action != "predict" and args.output.exists():
        parser.error("Выбери новый файл для результата.")
    if args.action == "select":
        data = ViewDataset(args.manifest, args.prepared, len(BOUNDS))
        config, trials = choose(*collect(Reader(args.base, args.wheels), data))
        config.update(base=os.path.relpath(args.base, args.output.parent),
                      wheels=[os.path.relpath(p, args.output.parent) for p in args.wheels], validation=trials)
        write_json(args.output, config)
        return
    config = json.loads(args.recipe.read_text())
    root = args.recipe.parent
    reader = Reader(root / config['base'], [root / p for p in config['wheels']])
    settings = {k: config[k] for k in ('count', 'wheel_weight', 'adaptive')}
    threshold = config['threshold']
    if args.action == "predict":
        with Image.open(args.image) as image:
            strips = views(image, args.rotate_180, settings['count'])
        base, wheel = reader.scores(strips.unsqueeze(0))
        scores = blend(base, wheel, **settings)
        digits, confidence = decode(scores)
        print(json.dumps(dict(reading=digits[0], confidence=confidence[0],
                              review_required=needs_review(base, digits, confidence, reader.base_threshold, threshold)[0])))
        return
    dataset = ViewDataset(args.manifest, args.prepared, settings['count'])
    base, wheel, targets, names = collect(reader, dataset)
    scores = blend(base, wheel, **settings)
    report, rows = evaluate_scores(scores, targets, names, threshold=threshold)
    readings, confidence = decode(scores)
    flags = needs_review(base, readings, confidence, reader.base_threshold, threshold)
    for row, flag in zip(rows, flags, strict=True):
        row["review_required"] = flag
    accepted = [row for row in rows if not row["review_required"]]
    report["automatic"] = {"threshold": threshold, "base_threshold": reader.base_threshold,
                           "requires_agreement": True, "examples": len(accepted),
                           "exact": sum(row["exact"] for row in accepted)}
    write_json(args.output, report | {"predictions": rows})
    print(report)


if __name__ == '__main__':
    main()
