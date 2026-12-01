import json
import random
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from ml.split import extend_train, group_photos, split_groups, write_split
from ml.train_split import edit_distance, train_and_evaluate


class SplitTest(unittest.TestCase):
    def test_rotated_duplicate_and_previously_seen_image_stay_in_train(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            random_source = random.Random(11)
            names = ["used.png", "rotated.png", "other.png", "independent.png"]
            first = Image.frombytes("L", (9, 8), random_source.randbytes(72))
            first.save(directory / names[0])
            first.transpose(Image.Transpose.ROTATE_180).save(directory / names[1])
            for name in names[2:]:
                Image.frombytes("L", (9, 8), random_source.randbytes(72)).save(directory / name)
            rows = [{"source_photo": name} for name in names]

            groups = group_photos(rows, directory)
            self.assertEqual(len(groups), 3)
            parts = split_groups(groups, {names[0]}, seed=42)
            self.assertEqual([row["source_photo"] for row in parts["train"]], names[:2])
            self.assertEqual({parts["val"][0]["source_photo"], parts["test"][0]["source_photo"]}, set(names[2:]))

    def test_character_errors_include_missing_and_extra_digits(self):
        self.assertEqual(edit_distance("00092027", "00092027"), 0)
        self.assertEqual(edit_distance("00092027", "0092021"), 2)
        self.assertEqual(edit_distance("00092027", "000092027"), 1)

    def test_extension_preserves_holdouts_and_excludes_similar_photos(self):
        with tempfile.TemporaryDirectory() as temporary:
            original = Path(temporary) / "original"
            train, val, test, new, similar = (
                {"source_photo": name + ".png"} for name in ("train", "val", "test", "new", "similar")
            )
            write_split(original, {"train": [train], "val": [val], "test": [test]})
            parts, excluded = extend_train([[train, new], [val, similar], [test]], original)
            self.assertEqual(parts, {"train": [train, new], "val": [val], "test": [test]})
            self.assertEqual(excluded, [similar])

    def test_training_can_stop_at_a_step_budget_without_reading_test(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "crops").mkdir()
            Image.new("L", (120, 48), color=128).save(root / "crops" / "train.png")
            Image.new("L", (120, 48), color=192).save(root / "crops" / "val.png")
            split = root / "split"
            split.mkdir()
            for name in ("train", "val"):
                row = {"image": f"crops/{name}.png", "text": "00092027", "rotate_180": False}
                (split / f"{name}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
            output = root / "run"
            report = train_and_evaluate(root, split, output, 10, 1, max_steps=2, validation_only=True)
            self.assertEqual((report["optimizer_steps"], report["trained_epochs"]), (2, 2))
            self.assertNotIn("test", report)
            self.assertTrue((output / "val_predictions.jsonl").is_file())
            self.assertFalse((output / "test_predictions.jsonl").exists())

            weights = output / "best.pt"
            finetune = train_and_evaluate(root, split, root / "finetune", 1, 1, validation_only=True,
                                          initial_weights=weights, learning_rate=0.0003)
            self.assertEqual(finetune["val_before_training"], report["val"])
            self.assertEqual(finetune["initial_weights"], str(weights))
            self.assertEqual(finetune["learning_rate"], 0.0003)
