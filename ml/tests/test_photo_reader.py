import math
import unittest
from types import SimpleNamespace

import numpy as np
import torch
from PIL import Image, ImageDraw

from ml.display_detector import crop_rectangle, display_geometry
from ml.photo_reader import polygon_overlap, read_box, rectified_crops


class PhotoReaderTests(unittest.TestCase):
    def test_alignment_variants_keep_the_first_three_crops(self):
        image = Image.new("RGB", (40, 40), "white")
        ImageDraw.Draw(image).rectangle((11, 14, 30, 24), fill="blue")
        box = (20, 20, 20, 10, 0, 1, 1)

        standard = rectified_crops(image, box, 3)
        extended = rectified_crops(image, box, 7)

        self.assertEqual(len(extended), 7)
        for original, same in zip(standard, extended[:3], strict=True):
            np.testing.assert_array_equal(original, same)

    def test_crop_straightens_a_vertical_display_to_read_left_to_right(self):
        image = Image.new("RGB", (40, 40), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((15, 10, 24, 19), fill="red")
        draw.rectangle((15, 20, 24, 29), fill="blue")

        crop = crop_rectangle(image, (20, 20, 20, 10, math.pi / 2), (20, 10))

        self.assertEqual(crop.getpixel((3, 4)), (255, 0, 0))
        self.assertEqual(crop.getpixel((16, 4)), (0, 0, 255))

    def test_polygon_overlap_accepts_python_serialization_types(self):
        points = [(10, 20), (30, 20), (30, 30), (10, 30)]
        box = display_geometry(points, False)

        np.testing.assert_allclose(box, (20, 25, 20, 10, 0))
        overlap = polygon_overlap(box, points, (80, 80))
        self.assertIs(type(overlap), float)
        self.assertEqual(overlap, 1.0)

    def test_even_high_confidence_requires_human_confirmation(self):
        scores = torch.zeros(2, 1, 5, 10)
        scores[..., 0] = 1
        reader = SimpleNamespace(scores=lambda _: (scores, scores), base_threshold=0.8)
        config = {"count": 1, "adaptive": False, "wheel_weight": 0.75, "threshold": 0.8}
        image = Image.new("RGB", (40, 40), "white")

        result = read_box(reader, config, image, (20, 20, 20, 10, 0, 1, 1), crop_views=1)

        self.assertEqual(result["reading"], "00000")
        self.assertFalse(result["low_confidence"])
        self.assertTrue(result["review_required"])
