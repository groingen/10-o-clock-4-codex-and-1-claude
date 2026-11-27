import argparse
import json
import random
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
from PIL import Image, ImageEnhance, ImageFilter
from torch.utils.data import DataLoader, Dataset


IMAGE_HEIGHT = 48
DIGIT_COUNT = 8


class MeterDataset(Dataset):
    def __init__(self, manifest, image_root=None, *, augment=False):
        manifest = Path(manifest)
        self.root = manifest.parent if image_root is None else Path(image_root)
        self.augment = augment
        self.entries = []
        with manifest.open(encoding="utf-8") as labels:
            for line_number, line in enumerate(labels, 1):
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{manifest}:{line_number}: некорректная строка JSON.") from exc
                if not isinstance(entry, dict):
                    raise ValueError(f"{manifest}:{line_number}: ожидается запись с меткой.")
                image = entry.get("image")
                text = entry.get("text")
                rotate_180 = entry.get("rotate_180")
                if not isinstance(image, str) or Path(image).parent != Path("crops"):
                    raise ValueError(f"{manifest}:{line_number}: ожидается файл из папки crops/.")
                if not isinstance(text, str) or len(text) != DIGIT_COUNT or not re.fullmatch(r"[0-9]+", text):
                    raise ValueError(f"{manifest}:{line_number}: поле text должно содержать восемь цифр.")
                if not isinstance(rotate_180, bool):
                    raise ValueError(f"{manifest}:{line_number}: rotate_180 должен быть true или false.")
                self.entries.append((image, text, rotate_180))
        if not self.entries:
            raise ValueError(f"В {manifest} нет подтверждённых пар.")

    def __len__(self):
        return len(self.entries)

    def __getitem__(self, index):
        filename, text, rotate_180 = self.entries[index]
        with Image.open(self.root / filename) as source:
            image = source.convert("L")
        if rotate_180:
            image = image.transpose(Image.Transpose.ROTATE_180)
        if self.augment:
            edge = image.getpixel((0, image.height // 2))
            image = image.rotate(random.uniform(-3, 3), Image.Resampling.BILINEAR, expand=True, fillcolor=edge)
        width = max(1, round(image.width * IMAGE_HEIGHT / image.height))
        if self.augment:
            width = max(1, round(width * random.uniform(0.9, 1.2)))
        image = image.resize((width, IMAGE_HEIGHT), Image.Resampling.BILINEAR)
        if self.augment:
            image = ImageEnhance.Contrast(image).enhance(random.uniform(0.8, 1.25))
            image = ImageEnhance.Brightness(image).enhance(random.uniform(0.8, 1.2))
            image = image.filter(ImageFilter.GaussianBlur(random.uniform(0, 0.65)))
        pixels = torch.from_numpy(np.array(image, dtype=np.float32)).unsqueeze(0).div_(255)
        target = torch.tensor([int(digit) for digit in text], dtype=torch.long)
        return pixels, target, text


@dataclass
class MeterBatch:
    images: torch.Tensor
    image_widths: torch.Tensor
    targets: torch.Tensor
    target_lengths: torch.Tensor
    texts: tuple[str, ...]


def collate_meter_batch(samples):
    images, targets, texts = zip(*samples)
    widths = [image.shape[-1] for image in images]
    padded = images[0].new_ones((len(images), 1, IMAGE_HEIGHT, max(widths)))
    for destination, image, width in zip(padded, images, widths):
        destination[:, :, :width] = image
    return MeterBatch(
        images=padded,
        image_widths=torch.tensor(widths, dtype=torch.long),
        targets=torch.cat(targets),
        target_lengths=torch.tensor([target.numel() for target in targets], dtype=torch.long),
        texts=texts,
    )


def main():
    parser = argparse.ArgumentParser(description="Проверить первый батч подтверждённых табло.")
    parser.add_argument("manifest", type=Path, help="Путь к labels.jsonl.")
    parser.add_argument("--batch-size", type=int, default=16, help="Количество табло в батче.")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size должен быть положительным.")
    try:
        dataset = MeterDataset(args.manifest)
        batches = DataLoader(dataset, batch_size=args.batch_size, collate_fn=collate_meter_batch)
        batch = next(iter(batches))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Ошибка загрузки. {exc}\n")

    print(f"Пар в датасете: {len(dataset)}")
    print("Форма батча (табло, каналы, высота, ширина):", tuple(batch.images.shape))
    print("Ширины табло до дополнения:", batch.image_widths.tolist())
    print("Размер объединённого вектора меток:", batch.targets.numel())
    print("Длины меток:", batch.target_lengths.tolist())
    print("Метки:", ", ".join(batch.texts))


if __name__ == "__main__":
    main()
