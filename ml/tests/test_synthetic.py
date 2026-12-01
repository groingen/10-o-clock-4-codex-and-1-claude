import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from ml.synthetic import DEFAULT_FONTS, generate


class SyntheticTest(unittest.TestCase):
    def test_generation_is_reproducible_and_splits_have_distinct_labels(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fonts = [path for path in DEFAULT_FONTS if path.is_file()]
            first = root / "first"
            second = root / "second"
            for output in (first, second):
                generate(output, train_count=4, val_count=3, fonts=fonts, seed=42)

            labels = set()
            for name, count in (("train", 4), ("val", 3)):
                manifest = f"{name}.jsonl"
                self.assertEqual((first / manifest).read_bytes(), (second / manifest).read_bytes())
                rows = [json.loads(line) for line in (first / manifest).read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(rows), count)
                for row in rows:
                    self.assertRegex(row["text"], r"^[0-9]{8}$")
                    self.assertNotIn(row["text"], labels)
                    labels.add(row["text"])
                    self.assertEqual((first / row["image"]).read_bytes(), (second / row["image"]).read_bytes())
                    with Image.open(first / row["image"]) as image:
                        self.assertEqual((image.mode, image.height), ("L", 48))
                        self.assertGreater(image.width, image.height)
