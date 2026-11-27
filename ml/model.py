from itertools import groupby

from torch import nn
from torch.nn.utils.rnn import pack_padded_sequence, pad_packed_sequence


CTC_BLANK = 10
WIDTH_REDUCTION = 8


class MeterCRNN(nn.Module):
    def __init__(self):
        super().__init__()
        self.encoder = nn.Sequential(
            nn.Conv2d(1, 16, kernel_size=3, padding=1),
            nn.BatchNorm2d(16),
            nn.ReLU(),
            nn.MaxPool2d(2),
            nn.Conv2d(16, 32, kernel_size=3, padding=1),
            nn.BatchNorm2d(32),
            nn.ReLU(),
            nn.MaxPool2d(2),
            nn.Conv2d(32, 48, kernel_size=3, padding=1),
            nn.BatchNorm2d(48),
            nn.ReLU(),
            nn.MaxPool2d((3, 2)),
        )
        self.sequence = nn.LSTM(48 * 4, 64, batch_first=True, bidirectional=True)
        self.classifier = nn.Linear(2 * 64, CTC_BLANK + 1)

    def forward(self, images, image_widths):
        lengths = image_widths.to("cpu") // WIDTH_REDUCTION
        if (lengths < 1).any():
            raise ValueError("Для CRNN ширина табло должна быть не меньше восьми пикселей.")
        # Turn each column of the feature map into one step for the LSTM.
        features = self.encoder(images).permute(0, 3, 1, 2).flatten(start_dim=2)
        packed = pack_padded_sequence(features, lengths, batch_first=True, enforce_sorted=False)
        sequence, _ = self.sequence(packed)
        sequence, _ = pad_packed_sequence(sequence, batch_first=True)
        log_probs = self.classifier(sequence).log_softmax(dim=-1).transpose(0, 1)
        return log_probs, lengths


def decode_greedy(log_probs, lengths):
    paths = log_probs.argmax(dim=-1).transpose(0, 1).tolist()
    return tuple(
        "".join(str(digit) for digit, _ in groupby(path[:length]) if digit != CTC_BLANK)
        for path, length in zip(paths, lengths.tolist())
    )
