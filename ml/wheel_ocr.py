"""Shared digit classifier for an eight-wheel mechanical counter."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import torch
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, TensorDataset

from .position_ocr import DIGIT_COUNT, StripDataset, conv_block


class WheelOCR(nn.Module):
    def __init__(self):
        super().__init__()
        self.align = nn.Sequential(conv_block(2, 12, 2), conv_block(12, 16, 2),
                                   nn.AdaptiveAvgPool2d((2, 8)), nn.Flatten(), nn.Linear(256, 4))
        nn.init.zeros_(self.align[-1].weight)
        nn.init.zeros_(self.align[-1].bias)
        self.encoder = nn.Sequential(conv_block(3, 24, 2), conv_block(24, 40, 2),
                                     conv_block(40, 64, 2), conv_block(64, 64),
                                     nn.AdaptiveAvgPool2d((3, 3)), nn.Flatten(),
                                     nn.Linear(64 * 9, 96), nn.LayerNorm(96), nn.SiLU())
        self.classifier = nn.Linear(96, 10)
        self.last_digit = nn.Linear(96, 10)
        self.prior = nn.Parameter(torch.zeros(DIGIT_COUNT, 10))

    def forward(self, images):
        batch = len(images)
        sx, sy, dx, dy = self.align(images).tanh().unbind(1)
        zero = torch.zeros_like(sx)
        matrix = torch.stack((1 + 0.18 * sx, zero, 0.10 * dx, zero, 1 + 0.2 * sy, 0.25 * dy), 1)
        grid = F.affine_grid(matrix.reshape(batch, 2, 3), images.shape, align_corners=False)
        aligned = F.grid_sample(images, grid, padding_mode="border", align_corners=False)
        # Each wheel occupies roughly 24 columns. Include six columns of context on each side.
        windows = F.pad(aligned, (6, 6, 0, 0), mode="replicate").unfold(-1, 36, 24)
        patches = windows.permute(0, 3, 1, 2, 4).reshape(batch * DIGIT_COUNT, 2, 40, 36)
        green = patches[:, :1]
        local = (green - green.mean((2, 3), keepdim=True)) / green.std((2, 3), keepdim=True).clamp_min(0.15)
        features = self.encoder(torch.cat((patches, local), 1)).reshape(batch, DIGIT_COUNT, -1)
        logits = self.classifier(features) + self.prior
        return torch.cat((logits[:, :-1], logits[:, -1:] + self.last_digit(features[:, -1:])), 1)


class Fire(nn.Module):
    def __init__(self, channels, squeeze, expand):
        super().__init__()
        self.squeeze = nn.Conv2d(channels, squeeze, 1)
        self.expand1x1 = nn.Conv2d(squeeze, expand, 1)
        self.expand3x3 = nn.Conv2d(squeeze, expand, 3, padding=1)

    def forward(self, x):
        compact = F.relu(self.squeeze(x))
        return torch.cat((F.relu(self.expand1x1(compact)), F.relu(self.expand3x3(compact))), 1)


class TransferOCR(nn.Module):
    """First three Fire modules of SqueezeNet 1.1 with a wheel classification head."""

    def __init__(self):
        super().__init__()
        self.features = nn.Sequential(nn.Conv2d(3, 64, 3, stride=2), nn.ReLU(),
                                      nn.MaxPool2d(3, 2, ceil_mode=True), Fire(64, 16, 64),
                                      Fire(128, 16, 64), nn.MaxPool2d(3, 2, ceil_mode=True),
                                      Fire(128, 32, 128))
        self.head = nn.Sequential(nn.Conv2d(256, 64, 1, bias=False), nn.BatchNorm2d(64), nn.SiLU(),
                                  nn.AdaptiveAvgPool2d((5, 40)), nn.Conv2d(64, 96, (5, 7),
                                  stride=(1, 5), padding=(0, 1)), nn.BatchNorm2d(96), nn.SiLU(),
                                  nn.Dropout(0.15), nn.Conv2d(96, 10, 1))
        self.prior = nn.Parameter(torch.zeros(1, 8, 10))

    def forward(self, images):
        gray, red = images.unbind(1)
        rgb = torch.stack((gray + red, gray, gray - red * 0.5), 1) * 2
        rgb = F.interpolate(rgb, size=(48, 240), mode="bilinear", align_corners=False)
        logits = self.head(self.features(rgb)).squeeze(2).transpose(1, 2)
        return logits + self.prior


def load_wheel(path):
    saved = torch.load(path, map_location="cpu", weights_only=True)
    model = TransferOCR() if saved.get("transfer") else WheelOCR()
    model.load_state_dict(saved["model_state_dict"])
    return model.eval()


def augment_batch(images):
    batch = len(images)
    offsets = torch.rand(batch, 6) * 2 - 1
    sx, sy, skew, dx, dy, contrast = offsets.unbind(1)
    zero = torch.zeros_like(sx)
    matrix = torch.stack((1 + 0.065 * sx, zero, 0.025 * dx, 0.16 * skew, 1 + 0.13 * sy, 0.12 * dy), 1)
    grid = F.affine_grid(matrix.reshape(batch, 2, 3), images.shape, align_corners=False)
    shifted = F.grid_sample(images, grid, padding_mode="border", align_corners=False)
    return shifted * (1 + 0.35 * contrast[:, None, None, None]) + 0.045 * torch.randn_like(shifted)


def tensors(path, prepared):
    dataset = StripDataset(path, prepared)
    images, digits, _ = zip(*dataset)
    return TensorDataset(torch.stack(images), torch.stack(digits))


def train(args):
    torch.manual_seed(args.seed)
    training = DataLoader(tensors(args.train, args.prepared), batch_size=32, shuffle=True)
    validation = DataLoader(tensors(args.validation, args.prepared), batch_size=32)
    if args.backbone:
        model = TransferOCR()
        saved = torch.load(args.backbone, map_location="cpu", weights_only=True)
        model.features.load_state_dict({k: saved[f"features.{k}"] for k in model.features.state_dict()})
        parameters = [{"params": model.features.parameters(), "lr": 0.0002},
                      {"params": model.head.parameters()}, {"params": [model.prior]}]
    else:
        model = WheelOCR()
        parameters = model.parameters()
    optimizer = torch.optim.AdamW(parameters, lr=0.0015)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, args.epochs, eta_min=0.00008)
    best = None
    for epoch in range(1, args.epochs + 1):
        model.train()
        for images, digits in training:
            optimizer.zero_grad()
            logits = model(augment_batch(images))
            loss = F.cross_entropy(logits.transpose(1, 2), digits, reduction="none")
            (loss.mean() + 0.35 * loss[:, -2:].mean()).backward()
            optimizer.step()
        schedule.step()
        model.eval()
        exact = errors = 0
        with torch.inference_mode():
            for images, digits in validation:
                missed = model(images).argmax(-1) != digits
                exact += (~missed.any(1)).sum().item()
                errors += missed.sum().item()
        if best is None or (exact, -errors) > best:
            best = (exact, -errors)
            weights = {name: t.detach().clone() for name, t in model.state_dict().items()}
            report = {"epoch": epoch, "exact": exact, "character_errors": errors, "examples": len(validation.dataset)}
        if epoch == 1 or epoch % 10 == 0:
            print(epoch, exact, errors, flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent) as tmp:
        folder = Path(tmp) / "result"
        folder.mkdir()
        torch.save({"model_state_dict": weights, "transfer": bool(args.backbone)}, folder / "best.pt")
        (folder / "validation.json").write_text(json.dumps(report, indent=2))
        folder.rename(args.output)
    print(report, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Обучение классификатора барабанов с общими весами.")
    for name in ("train", "validation", "prepared", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=50)
    parser.add_argument("--backbone", type=Path, help="Официальные веса SqueezeNet 1.1 для переноса обучения.")
    parser.add_argument("--seed", type=int, default=507)
    args = parser.parse_args()
    if args.epochs < 1 or args.output.exists():
        parser.error("Нужны положительное число эпох и новая папка для результата.")
    torch.set_num_threads(2)
    train(args)
