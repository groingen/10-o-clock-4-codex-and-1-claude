import unittest
from collections import defaultdict
from itertools import groupby, product

import torch

from ml.decoding import decode_fixed_length
from ml.model import CTC_BLANK, decode_greedy


class FixedLengthDecodingTest(unittest.TestCase):
    def test_reads_repeated_digits_and_selects_a_non_greedy_character(self):
        scores = torch.full((5, 1, 11), -torch.inf)
        for step, token in enumerate((0, CTC_BLANK, 0, CTC_BLANK, 1)):
            scores[step, 0, token] = 0
        scores[3, 0, 9] = -0.25
        length = torch.tensor([4])
        self.assertEqual(decode_greedy(scores, length), ("00",))
        self.assertEqual(decode_fixed_length(scores, length, target_length=3), ("009",))
        self.assertEqual(decode_fixed_length(scores, torch.tensor([2]), target_length=3), ("",))

    def test_ranking_matches_sum_over_all_ctc_alignments(self):
        symbols = (0, 1, CTC_BLANK)
        probabilities = ((0.45, 0.25, 0.30), (0.25, 0.30, 0.45), (0.45, 0.14, 0.41))
        scores = torch.full((3, 1, 11), -torch.inf)
        for index, values in enumerate(probabilities):
            scores[index, 0, list(symbols)] = torch.tensor(values).log()

        expected = defaultdict(float)
        for path in product(range(3), repeat=3):
            digits = tuple(symbols[token] for token, _ in groupby(path) if symbols[token] != CTC_BLANK)
            if len(digits) == 2:
                a, b, c = path
                expected[digits] += probabilities[0][a] * probabilities[1][b] * probabilities[2][c]
        winner = "".join(map(str, max(expected, key=expected.get)))
        self.assertEqual(decode_fixed_length(scores, torch.tensor([3]), target_length=2), (winner,))
