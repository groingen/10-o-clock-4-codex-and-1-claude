import unittest

import torch
from PIL import Image

from ml.position_ocr import PositionOCR, prepare_strip
from ml.precision_ocr import choose_review_threshold, combine_probabilities, decode


class PrecisionOCRTests(unittest.TestCase):
    def test_fraction_crop_produces_three_predictions(self):
        image = Image.new("RGB", (177, 31), (180, 160, 140))
        crop = prepare_strip(image, fraction=True).unsqueeze(0)
        with torch.inference_mode():
            self.assertEqual(PositionOCR(fraction=True).eval()(crop).shape, (1, 3, 10))

    def test_combines_only_specified_fraction_digits(self):
        whole = torch.nn.functional.one_hot(torch.tensor([[0, 0, 1, 2, 3, 4, 5, 6]]), 10).float()
        fraction = torch.nn.functional.one_hot(torch.tensor([[7, 8, 9]]), 10).float()

        probabilities = combine_probabilities(whole, fraction, (0.0, 0.25, 0.75))

        self.assertEqual(decode(probabilities), (["00123459"], [0.75]))

    def test_threshold_handles_tied_confidences_as_one_group(self):
        predictions = [
            {"confidence": 0.9, "exact": True},
            {"confidence": 0.8, "exact": True},
            {"confidence": 0.7, "exact": True},
            {"confidence": 0.7, "exact": False},
        ]

        self.assertEqual(choose_review_threshold(predictions, minimum=2, target=1), 0.8)
        self.assertIsNone(choose_review_threshold(predictions, minimum=3, target=1))


if __name__ == "__main__":
    unittest.main()
