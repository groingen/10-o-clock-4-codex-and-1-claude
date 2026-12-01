import json
import tempfile
import unittest
from pathlib import Path

import torch
from PIL import Image, ImageDraw
from torch.utils.data import DataLoader

from ml.dataset import MeterDataset, collate_meter_batch


class DatasetTest(unittest.TestCase):
    def test_loader_rotates_and_pads_without_losing_zeros(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "crops").mkdir()
            narrow = Image.new("L", (4, 4))
            ImageDraw.Draw(narrow).rectangle((0, 0, 3, 1), fill=255)
            narrow.save(root / "crops" / "narrow.png")
            Image.new("L", (8, 4), color=0).save(root / "crops" / "wide.png")
            records = [
                {"image": "crops/narrow.png", "text": "00092027", "rotate_180": True},
                {"image": "crops/wide.png", "text": "00236245", "rotate_180": False},
            ]
            manifest = root / "labels.jsonl"
            manifest.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

            batches = DataLoader(MeterDataset(manifest), batch_size=2, collate_fn=collate_meter_batch)
            batch = next(iter(batches))
            self.assertEqual(tuple(batch.images.shape), (2, 1, 48, 96))
            self.assertEqual(batch.images.dtype, torch.float32)
            self.assertEqual(batch.image_widths.tolist(), [48, 96])
            self.assertEqual(batch.target_lengths.tolist(), [8, 8])
            self.assertEqual(batch.targets.tolist(), [0, 0, 0, 9, 2, 0, 2, 7, 0, 0, 2, 3, 6, 2, 4, 5])
            self.assertEqual(batch.texts, ("00092027", "00236245"))
            self.assertEqual((batch.images[0, 0, 0, 0].item(), batch.images[0, 0, -1, 0].item()), (0.0, 1.0))
            self.assertTrue(torch.all(batch.images[0, :, :, 48:] == 1))
            self.assertTrue(torch.all(batch.images[1] == 0))

    def test_loader_rejects_missing_digits_instead_of_padding_the_label(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "labels.jsonl"
            record = {"image": "crops/short.png", "text": "0092027", "rotate_180": False}
            manifest.write_text(json.dumps(record) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "восемь цифр"):
                MeterDataset(manifest)
