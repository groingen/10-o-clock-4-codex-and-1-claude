import csv
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from ml.export_labels import export_labels
from ml.prepare import REVIEW_FIELDS, prepare, reading_and_suggestion


class PrepareTest(unittest.TestCase):
    def test_crop_uses_exif_orientation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "dataset"
            (dataset / "images").mkdir(parents=True)
            photo = Image.new("RGB", (100, 160), (60, 60, 60))
            ImageDraw.Draw(photo).rectangle((10, 24, 89, 41), fill=(240, 25, 25))
            exif = Image.Exif()
            exif[274] = 6
            photo.transpose(Image.Transpose.ROTATE_90).save(
                dataset / "images" / "photo.jpg", exif=exif, quality=100, subsampling=0
            )
            location = {"type": "polygon", "data": [
                {"x": 0.1, "y": 0.15}, {"x": 0.89, "y": 0.15},
                {"x": 0.89, "y": 0.25625}, {"x": 0.1, "y": 0.25625},
            ]}
            with (dataset / "data.csv").open("w", newline="", encoding="utf-8") as source:
                writer = csv.writer(source)
                writer.writerow(("photo_name", "value", "location"))
                writer.writerow(("photo.jpg", "92.027", str(location)))

            output = root / "prepared"
            self.assertEqual(prepare(dataset, output, limit=None, seed=42), 1)
            with Image.open(output / "crops" / "0001.png") as cropped:
                red, green, _ = cropped.getpixel((cropped.width // 2, cropped.height // 2))
                self.assertGreater(red, 200)
                self.assertLess(green, 50)
                self.assertGreater(cropped.width, cropped.height * 2)
            with (output / "review.tsv").open(newline="", encoding="utf-8") as table:
                row, = csv.DictReader(table, delimiter="\t")
            self.assertEqual((row["suggested_digits"], row["digits"], row["status"]),
                             ("00092027", "", "pending"))
            with self.assertRaisesRegex(ValueError, "Папка уже существует"):
                prepare(dataset, output, limit=None, seed=42)

    def test_suggestions_keep_leading_zeros_and_require_three_decimal_places(self):
        self.assertEqual(reading_and_suggestion("305.16200000000003"), ("305.162", "00305162"))
        self.assertEqual(reading_and_suggestion("0.0"), ("0.000", "00000000"))
        self.assertEqual(reading_and_suggestion("45.2676"), ("45.2676", ""))
        self.assertEqual(reading_and_suggestion("100000"), ("100000", ""))

    def test_manifest_contains_only_confirmed_labels_and_preserves_orientation(self):
        with tempfile.TemporaryDirectory() as directory:
            prepared = Path(directory)
            (prepared / "crops").mkdir()
            Image.new("RGB", (100, 24)).save(prepared / "crops" / "0001.png")
            table = prepared / "review.tsv"
            with table.open("w", newline="", encoding="utf-8") as file:
                writer = csv.DictWriter(file, fieldnames=REVIEW_FIELDS, delimiter="\t")
                writer.writeheader()
                writer.writerow({"status": "pending", "suggested_digits": "00305162"})
                writer.writerow({"status": "rejected", "suggested_digits": "00809000"})
                writer.writerow({"status": "heldout", "digits": "00768205", "rotate_180": "0"})
                writer.writerow({"status": "accepted", "image": "crops/0001.png", "source_photo": "original.jpg",
                                 "digits": "00092027", "rotate_180": "1"})
            self.assertEqual(export_labels(prepared), 1)
            row = json.loads((prepared / "labels.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(row, {"image": "crops/0001.png", "text": "00092027",
                                   "rotate_180": True, "source_photo": "original.jpg"})
