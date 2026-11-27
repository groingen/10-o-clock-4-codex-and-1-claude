"""Record confirmed water readings and validate updates to the photo OCR model."""
import argparse
from contextlib import closing
import fcntl
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile, mkdtemp
import time
from types import SimpleNamespace

import torch
from PIL import Image

from .display_detector import load_detector, open_photo
from .display_refiner import load_refiner, refine
from .photo_finetune import train
from .photo_reader import load_photo_recipe, predict_box, read_photo, rectified_crops
from .position_ocr import prepare_strip
from .split import read_manifest
from .wheel_reader import WHOLE_DIGITS

OUTPUTS = Path(__file__).resolve().parent / "outputs"
PHOTO_OUTPUTS = OUTPUTS / "full-photo"
REFERENCE_MANIFESTS = (
    OUTPUTS / "wheels/audit.jsonl",
    OUTPUTS / "precision-ocr/data/test.jsonl",
    PHOTO_OUTPUTS / "adapted/prefix-audit.jsonl",
)
HISTORY_MANIFESTS = (
    OUTPUTS / "precision-ocr/data/train.jsonl",
    OUTPUTS / "precision-ocr/data/dev.jsonl",
)
PHOTO_OPTIONS = {"crop_views": 3, "include_initial_crop": True}


def normalize_reading(value):
    digits = value.strip()
    if not re.fullmatch(rf"[0-9]{{1,{WHOLE_DIGITS}}}", digits):
        raise ValueError("Укажи целые кубометры, от одной до пяти цифр.")
    return digits.zfill(WHOLE_DIGITS)


def image_id(image):
    digest = hashlib.sha256(f"{image.width}x{image.height}:".encode())
    digest.update(image.tobytes())
    return digest.hexdigest()


def connect(store):
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(store / "feedback.sqlite3")
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS feedback (
            photo_id TEXT PRIMARY KEY,
            image BLOB NOT NULL,
            reading TEXT NOT NULL,
            split TEXT NOT NULL,
            meter_id TEXT
        )
    """)
    return db


def record_feedback(store, path, reading, meter_id=None):
    reading = normalize_reading(reading)
    image = open_photo(path)
    key = image_id(image)
    contents = BytesIO()
    image.save(contents, "PNG")
    with closing(connect(store)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT split, meter_id FROM feedback WHERE photo_id = ?", (key,)).fetchone()
        if previous:
            if meter_id and meter_id != previous["meter_id"]:
                raise ValueError("Используй тот же идентификатор счётчика, что при первой записи фото.")
            split, meter_id = previous
        else:
            group = key if meter_id is None else hashlib.sha256(meter_id.encode()).hexdigest()
            split = "validation" if int(group[:8], 16) % 5 == 0 else "train"
        db.execute("""
            INSERT INTO feedback VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(photo_id) DO UPDATE SET reading = excluded.reading
        """, (key, contents.getvalue(), reading, split, meter_id))
    return {"photo_id": key, "reading": reading, "split": split}


def read_feedback(store):
    with closing(connect(store)) as db:
        return [dict(row) for row in db.execute("SELECT photo_id, reading, split FROM feedback ORDER BY photo_id")]


def feedback_image(db, photo_id):
    row = db.execute("SELECT image FROM feedback WHERE photo_id = ?", (photo_id,)).fetchone()
    with Image.open(BytesIO(row["image"])) as image:
        return image.convert("RGB")


def atomic_json(path, value):
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        file.write(text)
        pending = Path(file.name)
    pending.replace(path)


@torch.inference_mode()
def training_data(records, db, reader, detector, refiner, cache):
    originals = torch.load(cache, map_location="cpu", weights_only=True)
    replay, labels, headings = originals["train"]
    # Revisit earlier images alongside the confirmed workplace examples.
    random = torch.Generator().manual_seed(761)
    count = min(len(replay), max(48, 3 * len(records)))
    chosen = torch.randperm(len(replay), generator=random)[:count]
    samples, targets = [], []
    for row in records:
        image = feedback_image(db, row["photo_id"])
        box = refine(refiner, image, predict_box(detector, image, 4))
        crops = rectified_crops(image, box, 7)
        strips = torch.stack([torch.stack([prepare_strip(crop, rotate_180=flipped) for crop in crops])
                              for flipped in (False, True)])
        target = torch.tensor(list(map(int, row["reading"])))
        base, wheel = reader.scores(strips)
        scores = (base + wheel) / 2
        index = target.view(1, 1, -1, 1).expand(scores.shape[0], scores.shape[1], -1, -1)
        direction = scores.gather(-1, index).clamp_min(1e-8).log().mean((1, 2, 3)).argmax()
        strip = strips[direction]
        # The replay cache contains eight views per photo.
        samples.append(torch.cat((strip[:1], strip), dim=0).half())
        targets.append(target)
    repeats = max(1, count // (len(samples) * 3))
    inputs = torch.cat((replay[chosen], torch.stack(samples).repeat(repeats, 1, 1, 1, 1)))
    all_labels = torch.cat((labels[chosen], torch.stack(targets).repeat(repeats, 1)))
    return {"train": (inputs, all_labels, headings), "validation": originals["validation"]}


def references(dataset, paths):
    rows = {}
    for path in paths:
        for row in read_manifest(path):
            name = row["source_photo"]
            if Path(name).name != name:
                raise ValueError("Некорректное имя снимка в контрольном манифесте.")
            rows[name] = normalize_reading(row["text"][:WHOLE_DIGITS])
    result = [(dataset / "images" / name, reading) for name, reading in rows.items()]
    if not result:
        raise ValueError("Контрольная выборка пуста.")
    return result


def score_pair(examples, previous, candidate, detector, refiner):
    correct = [0, 0]
    count = 0
    for image, expected in examples:
        count += 1
        for i, (reader, config) in enumerate((previous, candidate)):
            result = read_photo(detector, reader, config, image, refiner=refiner, **PHOTO_OPTIONS)
            correct[i] += result["reading"] == expected
    return {"examples": count, "previous_exact": correct[0], "candidate_exact": correct[1]}


def should_promote(feedback, reference):
    return (feedback["candidate_exact"] > feedback["previous_exact"]
            and reference["candidate_exact"] >= reference["previous_exact"])


def update(args):
    args.store.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.store / "update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return update_snapshot(args)


def update_snapshot(args):
    active = args.store / "active-reader.json"
    old_path = active if active.is_file() else args.reader
    snapshot = read_feedback(args.store)
    if not snapshot:
        return {"status": "no_feedback"}
    digest = hashlib.sha256(json.dumps([(r["photo_id"], r["reading"], r["split"]) for r in snapshot]).encode()).hexdigest()
    latest = args.store / "last-update.json"
    if latest.exists():
        previous_run = json.loads(latest.read_text())
        if previous_run["feedback_digest"] == digest:
            return {"status": "already_processed", "report": previous_run["report"]}

    reference = references(args.dataset, args.reference_manifests)
    reserved = {image_id(open_photo(path)) for path, _ in reference}
    learning = [row for row in snapshot if row["split"] == "train" and row["photo_id"] not in reserved]
    proposed_holdout = [row for row in snapshot if row["split"] == "validation" and row["photo_id"] not in reserved]
    replay_ids = set()
    if proposed_holdout:
        replay_ids = {image_id(open_photo(path)) for path, _ in references(args.dataset, args.history_manifests)}
    holdout = [row for row in proposed_holdout if row["photo_id"] not in replay_ids]
    if not learning:
        return {"status": "no_training_feedback", "validation_examples": len(holdout)}

    old_reader, config = load_photo_recipe(old_path)
    detector, refiner = load_detector(args.detector), load_refiner(args.refiner)
    work = args.store / "runs"
    work.mkdir(exist_ok=True)
    run = Path(mkdtemp(prefix="update-", dir=work))
    weights = [(old_path.parent / value).resolve() for value in config["wheels"]]
    weights_index = len(weights) - 1
    candidate_weights = run / "candidate.pt"
    previous_config = config | {"base": str((old_path.parent / config["base"]).resolve()),
                                "wheels": list(map(str, weights))}
    previous_path = run / "previous-reader.json"
    atomic_json(previous_path, previous_config)
    with closing(connect(args.store)) as db:
        data = training_data(learning, db, old_reader, detector, refiner, args.replay)
    train(SimpleNamespace(seed=761, initial=weights[weights_index], output=candidate_weights, epochs=args.epochs),
          data=data, keep_initial=False)
    weights[weights_index] = candidate_weights.resolve()
    candidate_config = previous_config | {"wheels": list(map(str, weights))}
    candidate_path = run / "reader.json"
    atomic_json(candidate_path, candidate_config)
    candidate_reader = load_photo_recipe(candidate_path)

    reference_score = score_pair(((open_photo(path), reading) for path, reading in reference),
                                 (old_reader, config), candidate_reader, detector, refiner)
    with closing(connect(args.store)) as db:
        new_examples = ((feedback_image(db, row["photo_id"]), row["reading"]) for row in holdout)
        feedback_score = score_pair(new_examples, (old_reader, config), candidate_reader, detector, refiner)
    promoted = should_promote(feedback_score, reference_score)
    report_path = run / "report.json"
    report = {
        "status": "promoted" if promoted else "candidate_only",
        "training_feedback_examples": len(learning), "feedback_validation": feedback_score,
        "reference_validation": reference_score,
        "reference_duplicates_excluded": sum(row["photo_id"] in reserved for row in snapshot),
        "replay_duplicates_excluded_from_validation": len(proposed_holdout) - len(holdout),
        "previous_reader": str(previous_path.resolve()), "candidate_reader": str(candidate_path.resolve()),
        "report": str(report_path.resolve()),
    }
    atomic_json(report_path, report)
    if promoted:
        atomic_json(active, candidate_config)
    atomic_json(latest, {"feedback_digest": digest, "report": str(report_path.resolve())})
    return report


def main():
    parser = argparse.ArgumentParser(description="Подтверждение показаний и дообучение распознавания по фото.")
    parser.add_argument("--store", type=Path, default=PHOTO_OUTPUTS / "feedback")
    commands = parser.add_subparsers(dest="action", required=True)
    record = commands.add_parser("confirm", help="Сохранить фото и показание после проверки сотрудником.")
    record.add_argument("image", type=Path)
    record.add_argument("reading")
    record.add_argument("--meter-id", help="Объединяет фото одного счётчика в одной выборке.")
    refresh = commands.add_parser("update", help="Дообучить кандидата и сравнить его с рабочей моделью.")
    refresh.add_argument("--epochs", type=int, default=8)
    refresh.add_argument("--reader", type=Path, default=PHOTO_OUTPUTS / "adapted/recipe-mixed.json")
    refresh.add_argument("--detector", type=Path, default=PHOTO_OUTPUTS / "detector/best.pt")
    refresh.add_argument("--refiner", type=Path, default=PHOTO_OUTPUTS / "refiner/best.pt")
    refresh.add_argument("--replay", type=Path, default=PHOTO_OUTPUTS / "adapted/crops.pt")
    refresh.add_argument("--dataset", type=Path, default=Path.home() / "Downloads/water-meters/WaterMeters")
    refresh.add_argument("--reference-manifests", type=Path, nargs="+", default=REFERENCE_MANIFESTS)
    refresh.add_argument("--history-manifests", type=Path, nargs="+", default=HISTORY_MANIFESTS)
    refresh.add_argument("--every-minutes", type=int, help="Запускать проверку новых данных с этим интервалом.")
    args = parser.parse_args()
    errors = (OSError, ValueError, RuntimeError, sqlite3.Error)
    if args.action == "confirm":
        try:
            result = record_feedback(args.store, args.image, args.reading, args.meter_id)
        except errors as exc:
            parser.exit(1, f"Не удалось сохранить подтверждение. {exc}\n")
        print(json.dumps(result, ensure_ascii=False))
        return

    if args.epochs < 1 or (args.every_minutes is not None and args.every_minutes < 1):
        parser.error("Укажи положительное число эпох и интервал.")
    torch.set_num_threads(2)
    while True:
        try:
            print(json.dumps(update(args), ensure_ascii=False), flush=True)
        except errors as exc:
            message = f"Не удалось дообучить модель. {exc}"
            if args.every_minutes is None:
                parser.exit(1, message + "\n")
            print(message, file=sys.stderr, flush=True)
        if args.every_minutes is None:
            return
        try:
            time.sleep(args.every_minutes * 60)
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
