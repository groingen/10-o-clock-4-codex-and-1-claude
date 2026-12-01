import unittest

import torch
from torch import nn
from torch.nn.functional import one_hot

from ml.model import CTC_BLANK, MeterCRNN, decode_greedy


class ModelTest(unittest.TestCase):
    def test_forward_preserves_widths_and_supports_ctc_backward(self):
        model = MeterCRNN()
        images = torch.rand(2, 1, 48, 109)
        log_probs, lengths = model(images, torch.tensor([96, 109]))
        self.assertEqual(tuple(log_probs.shape), (13, 2, 11))
        self.assertEqual(lengths.tolist(), [12, 13])
        self.assertTrue(torch.allclose(log_probs.exp().sum(dim=-1), torch.ones(13, 2)))

        targets = torch.tensor([0, 0, 0, 9, 2, 0, 2, 7, 0, 0, 2, 6, 3, 1, 5, 6])
        loss = nn.CTCLoss(blank=CTC_BLANK)(log_probs, targets, lengths, torch.tensor([8, 8]))
        loss.backward()
        self.assertTrue(torch.isfinite(loss))
        self.assertTrue(torch.isfinite(model.classifier.weight.grad).all())

    def test_decode_keeps_repeated_digits_separated_by_blank_and_ignores_padding(self):
        path = torch.tensor([
            [0, 0], [0, CTC_BLANK], [CTC_BLANK, 0], [0, 0],
            [9, CTC_BLANK], [9, 7], [2, 8],
        ])
        scores = one_hot(path, num_classes=11).float()
        self.assertEqual(decode_greedy(scores, torch.tensor([6, 6])), ("009", "007"))
