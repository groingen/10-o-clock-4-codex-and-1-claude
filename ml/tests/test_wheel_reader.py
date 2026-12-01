import unittest

import torch
from PIL import Image, ImageDraw

from ml.wheel_ocr import TransferOCR, WheelOCR
from ml.precision_ocr import decode
from ml.wheel_reader import Reader, blend, needs_review, views


class WheelReaderTests(unittest.TestCase):
    def test_all_views_respect_orientation_before_cropping(self):
        image = Image.new('RGB', (193, 39), 'white')
        ImageDraw.Draw(image).rectangle((130, 5, 185, 26), fill='red')
        source = image.transpose(Image.Transpose.ROTATE_180)
        expected = views(image, False, 3)
        actual = views(source, True, 3)
        torch.testing.assert_close(expected, actual)

    def test_classifiers_preserve_eight_ordered_digits(self):
        with torch.inference_mode():
            for model in (WheelOCR(), TransferOCR()):
                logits = model.eval()(torch.zeros(2, 2, 40, 192))
                self.assertEqual(logits.shape, (2, 8, 10))
                self.assertTrue(logits.isfinite().all())

    def test_disagreement_or_low_confidence_requires_review(self):
        base = torch.zeros(4, 1, 5, 10)
        base[:, :, :, 0] = 0.95
        base[2, 0, 0, 0] = 0.6
        readings = ["00000", "00001", "00000", "00000"]
        flags = needs_review(base, readings, [0.9, 0.9, 0.9, 0.4], 0.8, 0.5)
        self.assertEqual(flags, [False, True, True, True])

    def test_fraction_disagreement_and_uncertainty_do_not_trigger_review(self):
        reader = Reader.__new__(Reader)
        base_scores = torch.full((1, 8, 10), 0.1)
        wheel_scores = base_scores.clone()
        for i, digit in enumerate((0, 0, 1, 2, 3)):
            base_scores[0, i, digit] = wheel_scores[0, i, digit] = 0.99
        wheel_scores[0, 7, 9] = 0.2
        reader.whole = lambda _: base_scores.log()
        reader.wheels = lambda _: wheel_scores.log()

        base, wheel = reader.scores(torch.zeros(1, 1, 2, 40, 192))
        reading, confidence = decode(blend(base, wheel, 1, 0.75, False))

        self.assertEqual(reading, ["00123"])
        self.assertEqual(needs_review(base, reading, confidence, 0.8, 0.8), [False])

    def test_zero_weight_and_one_view_reproduce_base(self):
        base = torch.randn(2, 3, 5, 10).softmax(-1)
        wheel = torch.randn_like(base).softmax(-1)
        torch.testing.assert_close(blend(base, wheel, 1, 0.0, True), base[:, 0])
