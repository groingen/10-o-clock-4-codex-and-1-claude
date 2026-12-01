"""Refine the location of a display in a cropped region of a photograph."""
import argparse
import math
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, TensorDataset

from .display_detector import crop_rectangle, display_geometry, open_photo
from .position_ocr import conv_block
from .prepare import display_points, read_annotations
from .split import read_manifest

CROP_SIZE = (128, 64)
CONTEXT_WIDTH = 1.65
CONTEXT_HEIGHT = 2.7


class DisplayRefiner(nn.Sequential):
    def __init__(self):
        super().__init__(conv_block(3, 16, 2), conv_block(16, 24, 2), conv_block(24, 32, 2),
                         conv_block(32, 48), conv_block(48, 48), nn.AdaptiveAvgPool2d((4, 8)),
                         nn.Flatten(), nn.Linear(48 * 4 * 8, 128), nn.LayerNorm(128),
                         nn.SiLU(), nn.Linear(128, 5))


def context_crop(image, box):
    x, y, width, height, angle = box[:5]
    crop = crop_rectangle(image, (x, y, width * CONTEXT_WIDTH, height * CONTEXT_HEIGHT, angle), CROP_SIZE)
    return torch.from_numpy(np.array(crop)).permute(2, 0, 1)


def load_examples(dataset, manifest, annotations, seed, count):
    pixels, labels = [], []
    random = np.random.default_rng(seed)
    for row in read_manifest(manifest):
        name = row["source_photo"]
        image = open_photo(dataset / "images" / name)
        x, y, width, height, angle = display_geometry(
            display_points(annotations[name]["location"], image.size), row["rotate_180"],
        )
        for _ in range(count):
            shift_x, shift_y, width_error, height_error, rotation_error = random.uniform(-1, 1, 5)
            direction = angle + math.pi * random.integers(2)
            da = rotation_error * 0.16
            proposal_angle = direction + da
            dx, dy = shift_x * width * 0.19, shift_y * height * 0.57
            cos, sin = math.cos(proposal_angle), math.sin(proposal_angle)
            w, h = width * math.exp(0.28 * width_error), height * math.exp(0.36 * height_error)
            box = (x + dx * cos - dy * sin, y + dx * sin + dy * cos, w, h, proposal_angle)
            pixels.append(context_crop(image, box))
            labels.append((-dx / w, -dy / h, -0.28 * width_error, -0.36 * height_error, -da))
    return TensorDataset(torch.stack(pixels), torch.tensor(labels, dtype=torch.float32))


def refine(model, image, box):
    x, y, width, height, angle, confidence, heading = box
    with torch.inference_mode():
        pixels = context_crop(image, box).unsqueeze(0).float().div_(127.5).sub_(1)
        dx, dy, log_w, log_h, da = model(pixels)[0].clamp(-0.6, 0.6).tolist()
    cos, sin = math.cos(angle), math.sin(angle)
    return (x + dx * width * cos - dy * height * sin, y + dx * width * sin + dy * height * cos,
            width * math.exp(log_w), height * math.exp(log_h), angle + da, confidence, heading)


def load_refiner(path):
    model = DisplayRefiner()
    model.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
    return model.eval()


def train(args):
    torch.manual_seed(2481)
    annotations = {row["photo_name"]: row for row in read_annotations(args.dataset)}
    training = DataLoader(load_examples(args.dataset, args.train, annotations, 731, 7), batch_size=64, shuffle=True)
    validation = DataLoader(load_examples(args.dataset, args.validation, annotations, 732, 3), batch_size=64)
    model = DisplayRefiner()
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.0013)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, args.epochs, eta_min=0.00008)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(exist_ok=False)
    best = math.inf
    for epoch in range(1, args.epochs + 1):
        model.train()
        for pixels, labels in training:
            images = pixels.float().div_(127.5).sub_(1)
            images *= 1 + 0.45 * (torch.rand(len(images), 1, 1, 1) - 0.5)
            images += 0.12 * (torch.rand(len(images), 1, 1, 1) - 0.5)
            optimizer.zero_grad()
            F.smooth_l1_loss(model(images), labels, beta=0.08).backward()
            optimizer.step()
        schedule.step()
        model.eval()
        total = 0.
        with torch.inference_mode():
            for pixels, labels in validation:
                scores = model(pixels.float().div_(127.5).sub_(1))
                total += F.l1_loss(scores, labels, reduction="sum").item()
        error = total / (len(validation.dataset) * 5)
        if error < best:
            best = error
            candidate = args.output / "candidate.pt"
            torch.save(model.state_dict(), candidate)
            candidate.replace(args.output / "best.pt")
        print(f"{epoch:2}: validation error {error:.4f}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Обучение уточнения границ табло.")
    for name in ("dataset", "train", "validation", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=20)
    args = parser.parse_args()
    if args.epochs < 1 or args.output.exists():
        parser.error("Укажи положительное число эпох и новую папку для весов.")
    torch.set_num_threads(3)
    train(args)
