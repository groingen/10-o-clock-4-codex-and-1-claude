import unittest

import torch
from PIL import Image, ImageDraw

from ml.position_ocr import HEIGHT, WIDTH, prepare_strip, read_strip


class PositionOCRTests(unittest.TestCase):
    def test_rotates_strip_and_retains_contrast_of_red_digits(self):
        image = Image.new("RGB", (WIDTH, HEIGHT), (215, 215, 215))
        ImageDraw.Draw(image).rectangle((0, 0, 25, HEIGHT), fill=(215, 20, 40))

        strip = prepare_strip(image, rotate_180=True)

        self.assertEqual(strip.shape, (2, HEIGHT, WIDTH))
        self.assertGreater(strip[0, HEIGHT // 2, 5], strip[0, HEIGHT // 2, -5])
        self.assertLess(strip[1, HEIGHT // 2, 5], strip[1, HEIGHT // 2, -5])

    def test_read_strip_preserves_leading_zeros_and_repeated_digits(self):
        reading = "00117722"
        logits = torch.zeros((1, len(reading), 10))
        for position, digit in enumerate(reading):
            logits[0, position, int(digit)] = 1
        image = Image.new("L", (160, 30), 180)

        self.assertEqual(read_strip(lambda strip: logits, image), reading)


if __name__ == "__main__":
    unittest.main()
