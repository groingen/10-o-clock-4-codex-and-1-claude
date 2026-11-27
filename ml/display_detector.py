"""Locate and orient a mechanical meter display in a full photograph."""
import argparse
import math
from pathlib import Path

import numpy as np
import torch
from PIL import Image, ImageOps
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, TensorDataset

from .position_ocr import conv_block
from .prepare import display_points, read_annotations
from .split import read_manifest

SIZE = 224
STRIDE = 4
GRID = SIZE // STRIDE


def crop_rectangle(image, box, size):
    x, y, width, height, angle = box[:5]
    cos, sin = math.cos(angle), math.sin(angle)
    left = x - cos * width / 2 + sin * height / 2
    top = y - sin * width / 2 - cos * height / 2
    return image.transform(size, Image.Transform.AFFINE,
                           (cos * width / size[0], -sin * height / size[1], left,
                            sin * width / size[0], cos * height / size[1], top),
                           Image.Resampling.BICUBIC, fillcolor=(255, 255, 255))


def open_photo(path):
    with Image.open(path) as image:
        return ImageOps.exif_transpose(image).convert("RGB")


def letterbox(image):
    scale = SIZE / max(image.size)
    width, height = (max(1, round(side * scale)) for side in image.size)
    x, y = (SIZE - width) // 2, (SIZE - height) // 2
    canvas = Image.new("RGB", (SIZE, SIZE), (128, 128, 128))
    canvas.paste(image.resize((width, height), Image.Resampling.BILINEAR), (x, y))
    return torch.from_numpy(np.array(canvas)).permute(2, 0, 1), (scale, x, y)


def display_geometry(points, rotate):
    points = np.asarray(points)
    delta = points - points.mean(axis=0)
    xx, yy = (delta ** 2).sum(axis=0)
    angle = 0.5 * math.atan2(2 * (delta[:, 0] * delta[:, 1]).sum(), xx - yy)
    along = np.array([math.cos(angle), math.sin(angle)])
    across = np.array([-along[1], along[0]])
    axes = np.stack((along, across))
    uv = points @ axes.T
    low, high = uv.min(axis=0), uv.max(axis=0)
    center = ((low + high) / 2) @ axes
    width, height = high - low
    return *center, width, height, angle + math.pi * rotate


def load_inputs(dataset, manifest, annotations):
    images, boxes = [], []
    for row in read_manifest(manifest):
        name = row["source_photo"]
        image = open_photo(dataset / "images" / name)
        pixels, (scale, x, y) = letterbox(image)
        cx, cy, width, height, angle = display_geometry(
            display_points(annotations[name]["location"], image.size), row["rotate_180"],
        )
        boxes.append((cx * scale + x, cy * scale + y, width * scale, height * scale, angle))
        images.append(pixels)
    return TensorDataset(torch.stack(images), torch.tensor(boxes, dtype=torch.float32))


def augment(images, boxes):
    batch = len(images)
    sampled = torch.rand(batch, 5) * 2 - 1
    angle = sampled[:, 0] * 0.19 + torch.randint(0, 4, (batch,)) * (math.pi / 2)
    scale = 1 + sampled[:, 1] * 0.22
    cos, sin = angle.cos(), angle.sin()
    shift = sampled[:, 2:4] * 0.13
    forward = torch.stack((cos, -sin, sin, cos), dim=1).reshape(batch, 2, 2)
    inverse = forward.transpose(1, 2) / scale[:, None, None]
    matrix = torch.cat((inverse, -inverse @ shift.unsqueeze(-1)), dim=2)
    grid = F.affine_grid(matrix, images.shape, align_corners=False)
    images = F.grid_sample(images, grid, align_corners=False)
    images = images * (1 + sampled[:, 4, None, None, None] * 0.28)
    centers = ((forward @ (boxes[:, :2] / SIZE * 2 - 1).unsqueeze(-1)).squeeze(-1) * scale[:, None] + shift + 1) * SIZE / 2
    boxes = torch.cat((centers, boxes[:, 2:4] * scale[:, None], (boxes[:, 4] + angle)[:, None]), dim=1)
    valid = ((centers > 1) & (centers < SIZE - 1)).all(dim=1)
    return images[valid], boxes[valid]


class DisplayDetector(nn.Module):
    def __init__(self):
        super().__init__()
        self.stem = nn.Sequential(conv_block(3, 16, 2), conv_block(16, 32, 2), conv_block(32, 32))
        self.middle = nn.Sequential(conv_block(32, 48, 2), conv_block(48, 48), conv_block(48, 48))
        self.deep = nn.Sequential(conv_block(48, 64, 2), conv_block(64, 64), conv_block(64, 64))
        self.fusion = nn.Sequential(conv_block(144, 48), conv_block(48, 32))
        self.output = nn.Conv2d(32, 9, 1)
        self.output.bias.data[0] = -3

    def forward(self, images):
        fine = self.stem(images)
        mid = self.middle(fine)
        deep = self.deep(mid)
        features = [fine] + [F.interpolate(item, size=fine.shape[-2:], mode="bilinear", align_corners=False)
                             for item in (mid, deep)]
        return self.output(self.fusion(torch.cat(features, dim=1)))


def cost(outputs, boxes):
    centers = boxes[:, :2] / STRIDE
    yy, xx = torch.meshgrid(torch.arange(GRID), torch.arange(GRID), indexing="ij")
    offset_x, offset_y = centers[:, 0, None, None] - xx, centers[:, 1, None, None] - yy
    distance = offset_x.square() + offset_y.square()
    heat_target = (-distance / 5).exp()
    score = outputs[:, 0]
    foreground = distance <= 4
    weights = torch.where(foreground, 1.0, 0.05 + score.sigmoid().detach().square())
    heat_loss = (F.binary_cross_entropy_with_logits(score, heat_target, reduction="none") * weights).sum() / foreground.sum()
    angle = boxes[:, 4]
    shape = torch.cat(((boxes[:, 2:4] / STRIDE).log(),
                       torch.stack(((2 * angle).cos(), (2 * angle).sin(), angle.cos(), angle.sin()), dim=1)), dim=1)
    targets = torch.cat((torch.stack((offset_x, offset_y), dim=1) / 2,
                         shape[:, :, None, None].expand(-1, -1, GRID, GRID)), dim=1)
    error = F.smooth_l1_loss(outputs[:, 1:].permute(0, 2, 3, 1)[foreground],
                             targets.permute(0, 2, 3, 1)[foreground], reduction="none", beta=0.15)
    return heat_loss + error[:, :6].mean() * 3 + error[:, 6:].mean() * 0.45


def decode(outputs):
    found = []
    for output in outputs:
        index = int(output[0].argmax())
        y, x = divmod(index, GRID)
        peak = output[0, y, x].sigmoid().item()
        dx, dy, log_w, log_h, cos2, sin2, hx, hy = output[1:, y, x].tolist()
        angle = math.atan2(sin2, cos2) / 2
        heading = math.cos(angle) * hx + math.sin(angle) * hy
        if heading < 0:
            angle += math.pi
        dimensions = [math.exp(min(max(length, 0), math.log(GRID))) * STRIDE for length in (log_w, log_h)]
        found.append(((x + dx * 2) * STRIDE, (y + dy * 2) * STRIDE,
                      *dimensions, angle, peak, abs(heading)))
    return found


def load_detector(path):
    model = DisplayDetector()
    model.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))
    return model.eval()


def validation_metrics(model, batches):
    center, angle, width, height, count = 0., 0., 0., 0., 0
    with torch.inference_mode():
        for images, labels in batches:
            predictions = decode(model(images.float().div_(127.5).sub_(1)))
            for (x, y, w, h, a, *_), (tx, ty, tw, th, ta) in zip(predictions, labels.tolist(), strict=True):
                center += math.hypot(x - tx, y - ty)
                angle += abs(math.sin(a - ta))
                width += abs(math.log(w / tw))
                height += abs(math.log(h / th))
                count += 1
    return tuple(value / count for value in (center, angle, width, height))


def train(args):
    torch.manual_seed(args.seed)
    annotations = {row["photo_name"]: row for row in read_annotations(args.dataset)}
    training = DataLoader(load_inputs(args.dataset, args.train, annotations), batch_size=16, shuffle=True)
    validation = DataLoader(load_inputs(args.dataset, args.validation, annotations), batch_size=24)
    model = DisplayDetector()
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.0015)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, args.epochs, eta_min=0.00008)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(exist_ok=False)
    best = math.inf
    for epoch in range(1, args.epochs + 1):
        model.train()
        for images, boxes in training:
            images, boxes = augment(images.float().div_(127.5).sub_(1), boxes)
            if not len(images):
                continue
            optimizer.zero_grad()
            cost(model(images), boxes).backward()
            optimizer.step()
        schedule.step()
        model.eval()
        center, angle, width, height = validation_metrics(model, validation)
        error = center * 0.03 + angle + (width + height) * 0.5
        if error < best:
            best = error
            temp = args.output / "candidate.pt"
            torch.save(model.state_dict(), temp)
            temp.replace(args.output / "best.pt")
        print(f"{epoch:2}: center {center:.2f} px, axis {angle:.3f}, width {width:.3f}, height {height:.3f}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Обучение поиска табло на полной фотографии.")
    for name in ("dataset", "train", "validation", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=35)
    parser.add_argument("--seed", type=int, default=1729)
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()
    if min(args.epochs, args.threads) < 1 or args.output.exists():
        parser.error("Укажи положительное число эпох и потоков, а также новую папку для весов.")
    torch.set_num_threads(args.threads)
    train(args)
