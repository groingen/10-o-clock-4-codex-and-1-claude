"""Detect, straighten and read a display from an original photograph."""
import argparse
import json
import math
from pathlib import Path

import numpy as np
import torch
from PIL import Image, ImageDraw

from .display_detector import SIZE, crop_rectangle, decode as decode_detector, display_geometry, letterbox, load_detector, open_photo
from .display_refiner import load_refiner, refine
from .precision_ocr import decode, write_json
from .prepare import display_points, read_annotations
from .split import read_manifest
from .wheel_reader import WHOLE_DIGITS, Reader, blend, needs_review, views


def predict_box(detector, image, quarter_turns):
    pixels, (scale, left, top) = letterbox(image)
    batch = torch.stack([torch.rot90(pixels, index, (1, 2)) for index in range(quarter_turns)])
    with torch.inference_mode():
        estimates = decode_detector(detector(batch.float().div_(127.5).sub_(1)))
    boxes = []
    for index, (x, y, width, height, angle, confidence, heading) in enumerate(estimates):
        for _ in range(index):
            x, y = SIZE - y, x
        boxes.append(np.array([x, y, width, height, angle + index * math.pi / 2, confidence, heading]))
    # Average estimates of the same region and direction, excluding distant peaks on other text.
    def neighbors(reference):
        return [box for box in boxes if np.linalg.norm(box[:2] - reference[:2]) <= max(10, reference[2] * 0.22)]

    reference = max(boxes, key=lambda box: sum(other[5] for other in neighbors(box)))
    cluster = neighbors(reference)
    weights = [box[5] for box in cluster]
    x, y, width, height = np.average([box[:4] for box in cluster], axis=0, weights=weights)
    direction = sum(weight * np.exp(2j * box[4]) for weight, box in zip(weights, cluster, strict=True))
    angle = np.angle(direction) / 2
    heading = sum(box[5] * box[6] * math.cos(box[4] - angle) for box in cluster) / sum(weights)
    if heading < 0:
        angle += math.pi
    return (float((x - left) / scale), float((y - top) / scale), float(width / scale), float(height / scale),
            float(angle), float(np.mean(weights)), float(abs(heading)))


def rectified_crops(image, box, crop_views):
    center_x, center_y, width, height, angle = box[:5]
    margins = (
        (1.04, 1.18, 0, 0), (1.12, 1.32, 0, 0), (0.99, 1.05, 0, 0),
        (1.07, 1.20, -0.10, -0.025), (1.07, 1.20, 0.10, 0.025),
        (1.18, 1.16, 0, -0.045), (1.00, 1.23, 0, 0.045),
    )
    crops = []
    for width_margin, height_margin, dy, tilt in margins[:crop_views]:
        fit = (center_x - math.sin(angle) * height * dy, center_y + math.cos(angle) * height * dy,
               width * width_margin, height * height_margin, angle + tilt)
        size = (max(16, min(1024, round(fit[2]))), max(8, min(320, round(fit[3]))))
        crops.append(crop_rectangle(image, fit, size))
    return crops


def read_box(reader, config, image, box, crop_views, alternate_box=None):
    # Both orientations are checked, even when the detector estimates a heading.
    crops = rectified_crops(image, box, crop_views)
    if alternate_box is not None:
        crops.extend(rectified_crops(image, alternate_box, 1))
    crop_count = len(crops)
    heading = box[6]
    count = config["count"]
    input_views = torch.stack([views(crop, flipped, count) for flipped in (False, True) for crop in crops])
    base, wheel = reader.scores(input_views)
    settings = {key: config[key] for key in ("count", "adaptive", "wheel_weight")}
    scores = blend(base, wheel, **settings)
    scores = scores.reshape(2, crop_count, WHOLE_DIGITS, -1)
    quality_by_crop = scores.amax(-1).clamp_min(1e-8).log().mean(-1)
    weights = (quality_by_crop * 7).softmax(dim=1)
    scores = (scores * weights[:, :, None, None]).sum(dim=1)
    readings, confidence = decode(scores)
    quality = scores.amax(-1).clamp_min(1e-8).log().mean(-1)
    quality[0] += heading * 0.12
    index = int(quality.argmax())
    base = base.reshape(2, crop_count, count, WHOLE_DIGITS, -1)
    base = (base * weights[:, :, None, None, None]).sum(dim=1)
    low_confidence = needs_review(base, readings, confidence, reader.base_threshold, config["threshold"])
    return {"reading": readings[index], "confidence": confidence[index],
            "review_required": True, "low_confidence": low_confidence[index], "rotated_180": bool(index),
            "orientation_margin": abs(float(quality[0] - quality[1]))}


def polygon_overlap(box, points, image_size):
    scale = 600 / max(image_size)
    size = tuple(max(1, round(side * scale)) for side in image_size)
    estimated = Image.new("1", size)
    labeled = Image.new("1", size)
    x, y, w, h, angle = box[:5]
    cos, sin = math.cos(angle), math.sin(angle)
    xy = [(scale * (x + dx * cos - dy * sin), scale * (y + dx * sin + dy * cos))
          for dx, dy in [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]]
    ImageDraw.Draw(estimated).polygon(xy, fill=1)
    ImageDraw.Draw(labeled).polygon([(px * scale, py * scale) for px, py in points], fill=1)
    a, b = np.asarray(estimated), np.asarray(labeled)
    union = np.count_nonzero(a | b)
    return float(np.count_nonzero(a & b) / union) if union else 0.


def read_photo(detector, reader, config, image, *, refiner=None, rotations=4, crop_views=1,
               refine_passes=1, include_initial_crop=False):
    box = predict_box(detector, image, rotations)
    alternate_box = box if refiner is not None and include_initial_crop else None
    if refiner is not None:
        for _ in range(refine_passes):
            box = refine(refiner, image, box)
    result = read_box(reader, config, image, box, crop_views, alternate_box)
    return result | {"box": list(box[:5]), "detection_confidence": box[5]}


def load_photo_recipe(path):
    config = json.loads(path.read_text())
    reader = Reader(path.parent / config["base"], [path.parent / p for p in config["wheels"]])
    return reader, config


def evaluate(args, detector, reader, config, refiner):
    annotations = {row["photo_name"]: row for row in read_annotations(args.dataset)}
    results = []
    for row in read_manifest(args.manifest):
        name = row["source_photo"]
        if Path(name).name != name:
            raise ValueError("Ожидается имя исходной фотографии.")
        image = open_photo(args.dataset / "images" / name)
        result = read_photo(detector, reader, config, image, refiner=refiner, rotations=args.views,
                            crop_views=args.crop_views, refine_passes=args.refine_passes,
                            include_initial_crop=args.include_initial_crop)
        box = result["box"]
        expected = row["text"][:WHOLE_DIGITS]
        points = display_points(annotations[name]["location"], image.size)
        true_angle = display_geometry(points, row["rotate_180"])[4]
        angle = box[4] + (math.pi if result["rotated_180"] else 0)
        results.append(result | {"source_photo": name, "image": row["image"], "expected": expected,
                                 "exact": result["reading"] == expected,
                                 "display_iou": polygon_overlap(box, points, image.size),
                                 "orientation_correct": math.cos(angle - true_angle) > 0})
    high_confidence = [row for row in results if not row["low_confidence"]]
    report = {
        "examples": len(results),
        "exact": sum(row["exact"] for row in results),
        "displays_with_iou_at_least_0_5": sum(row["display_iou"] >= 0.5 for row in results),
        "correct_orientation": sum(row["orientation_correct"] for row in results),
        "review_required": sum(row["review_required"] for row in results),
        "high_confidence": {"examples": len(high_confidence), "exact": sum(row["exact"] for row in high_confidence)},
        "settings": {"detector": str(args.detector), "refiner": str(args.refiner) if args.refiner else None,
                     "reader": str(args.reader), "rotations": args.views, "crop_views": args.crop_views,
                     "refine_passes": args.refine_passes, "include_initial_crop": args.include_initial_crop},
    }
    write_json(args.output, report | {"predictions": results})
    print(json.dumps(report, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description="Распознавание целых кубометров на исходных фотографиях.")
    commands = parser.add_subparsers(dest="action", required=True)
    predict = commands.add_parser("predict")
    predict.add_argument("image", type=Path)
    validate = commands.add_parser("evaluate")
    for name in ("dataset", "manifest", "output"):
        validate.add_argument(f"--{name}", type=Path, required=True)
    for command in (predict, validate):
        command.add_argument("--detector", type=Path, required=True)
        command.add_argument("--refiner", type=Path)
        command.add_argument("--refine-passes", type=int, choices=(1, 2), default=1)
        command.add_argument("--include-initial-crop", action="store_true")
        command.add_argument("--reader", type=Path, required=True)
        command.add_argument("--feedback-store", type=Path)
        command.add_argument("--views", type=int, choices=(1, 4), default=4)
        command.add_argument("--crop-views", type=int, choices=(1, 3, 7), default=1)
    args = parser.parse_args()
    torch.set_num_threads(2)
    if args.action == "evaluate" and args.output.exists():
        parser.error("Укажи новый файл отчёта.")
    detector = load_detector(args.detector)
    refiner = load_refiner(args.refiner) if args.refiner else None
    active = args.feedback_store / "active-reader.json" if args.feedback_store else None
    if active is not None and active.is_file():
        args.reader = active
    reader, config = load_photo_recipe(args.reader)
    if args.action == "evaluate":
        evaluate(args, detector, reader, config, refiner)
    else:
        image = open_photo(args.image)
        print(json.dumps(read_photo(detector, reader, config, image, refiner=refiner,
                                    rotations=args.views, crop_views=args.crop_views,
                                    refine_passes=args.refine_passes,
                                    include_initial_crop=args.include_initial_crop)))


if __name__ == "__main__":
    main()
