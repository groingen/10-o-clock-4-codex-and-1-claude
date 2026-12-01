from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from PIL import Image

from ml.photo_feedback import read_feedback, record_feedback, should_promote


class PhotoFeedbackTests(TestCase):
    def test_confirmed_correction_updates_existing_photo_and_keeps_its_split(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            photo = root / "counter.png"
            Image.new("RGB", (80, 60), "white").save(photo)
            store = root / "store"

            first = record_feedback(store, photo, "123", "branch-meter")
            corrected = record_feedback(store, photo, "124")

            self.assertEqual(first["photo_id"], corrected["photo_id"])
            self.assertEqual(first["split"], corrected["split"])
            self.assertEqual(read_feedback(store), [corrected])
            with self.assertRaises(ValueError):
                record_feedback(store, photo, "124.7")

    def test_photos_of_one_meter_share_the_same_split(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            photos = [root / name for name in ("first.png", "second.png")]
            for path, color in zip(photos, ("white", "black"), strict=True):
                Image.new("RGB", (80, 60), color).save(path)

            first, second = [record_feedback(root / "store", path, "42", "same-meter") for path in photos]
            self.assertNotEqual(first["photo_id"], second["photo_id"])
            self.assertEqual(first["split"], second["split"])

    def test_candidate_requires_an_improvement_on_new_photos_and_no_regression(self):
        better = {"previous_exact": 2, "candidate_exact": 3}
        tied = {"previous_exact": 2, "candidate_exact": 2}
        worse = {"previous_exact": 2, "candidate_exact": 1}

        self.assertTrue(should_promote(better, tied))
        self.assertFalse(should_promote(better, worse))
        self.assertFalse(should_promote(tied, better))
        self.assertFalse(should_promote({"previous_exact": 0, "candidate_exact": 0}, better))
