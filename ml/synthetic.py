import argparse
import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont


FONT_ROOT = Path("/usr/share/fonts/truetype")
DEFAULT_FONTS = [
    FONT_ROOT / "dejavu/DejaVuSansCondensed.ttf",
    FONT_ROOT / "dejavu/DejaVuSansCondensed-Bold.ttf",
    FONT_ROOT / "dejavu/DejaVuSansMono.ttf",
    FONT_ROOT / "liberation2/LiberationSans-Regular.ttf",
    FONT_ROOT / "liberation2/LiberationSans-Bold.ttf",
    FONT_ROOT / "noto/NotoSans-CondensedMedium.ttf",
]
DIGITS = "0123456789"
PALETTES = (
    ((207, 26), (158, 49)),
    ((205, 29), (109, 229)),
    ((47, 216), (101, 232)),
    ((180, 47), (153, 60)),
    ((220, 51), (172, 83)),
)


def glyphs_for(font_path=None):
    font = ImageFont.truetype(font_path, 48) if font_path else ImageFont.load_default(size=48)
    masks = {}
    for digit in DIGITS:
        left, top, right, bottom = font.getbbox(digit)
        mask = Image.new("L", (right - left, bottom - top))
        ImageDraw.Draw(mask).text((-left, -top), digit, font=font, fill=255)
        masks[digit] = mask.crop(mask.getbbox())
    return masks


def sample_label(rng):
    leading = rng.randint(1, 4) if rng.random() < 0.55 else 0
    return "0" * leading + "".join(rng.choices(DIGITS, k=8 - leading))


def intensity(value):
    return max(0, min(255, round(value)))


def render_meter(text, masks, rng, noise):
    height = 48
    gap = rng.randint(0, 4)
    left = rng.randint(3, 10)
    cell_width = rng.randint(19, 29)
    width = left * 2 + (cell_width + gap) * 8 + rng.randint(0, 12)
    normal, fraction = rng.choice(PALETTES)
    panel = Image.new("L", (width, height), intensity(normal[0] + rng.randint(-34, 18)))
    draw = ImageDraw.Draw(panel)
    glyph_height = rng.randint(27, 36)
    glyph_scale = rng.uniform(0.75, 1.15)
    top = rng.randint(1, 5)

    for index, digit in enumerate(text):
        x = left + index * (cell_width + gap)
        background, foreground = fraction if index >= 5 else normal
        background = intensity(background + rng.randint(-15, 15))
        foreground = intensity(foreground + rng.randint(-15, 15))
        wheel = Image.new("L", (cell_width, height - 2 * top), background)
        y = (wheel.height - glyph_height) // 2 + rng.randint(-3, 3)
        neighbors = rng.random() < 0.45
        for offset in (-1, 0, 1) if neighbors else (0,):
            glyph = masks[str((int(digit) + offset) % 10)]
            glyph_width = min(cell_width - 3, round(glyph.width / glyph.height * glyph_height * glyph_scale))
            glyph = glyph.resize((max(3, glyph_width), glyph_height), Image.Resampling.BILINEAR)
            wheel.paste(foreground, ((cell_width - glyph.width) // 2, y + offset * (glyph_height + 1)), glyph)
        if rng.random() < 0.7:
            frame = intensity(background - 25)
            ImageDraw.Draw(wheel).rectangle((0, 0, cell_width - 1, wheel.height - 1), outline=frame)
        panel.paste(wheel, (x, top))

    if gap > 1 and rng.random() < 0.5:
        separator = left + 5 * (cell_width + gap) - gap // 2
        draw.line((separator, height - top - 5, separator - 1, height - top - 1), fill=normal[1], width=1)

    if rng.random() < 0.85:
        panel = panel.rotate(rng.uniform(-3.5, 3.5), Image.Resampling.BILINEAR, fillcolor=normal[0])
    if rng.random() < 0.8:
        panel = panel.filter(ImageFilter.GaussianBlur(rng.uniform(0.1, 1.2)))
    values = np.asarray(panel, dtype=np.float32)
    values = 128 + (values - 128) * rng.uniform(0.6, 1.15) + rng.uniform(-30, 30)
    values += np.linspace(rng.uniform(-33, 33), rng.uniform(-33, 33), width, dtype=np.float32)
    values += noise.normal(0, rng.uniform(0.5, 7), size=values.shape)
    return Image.fromarray(values.clip(0, 255).astype(np.uint8))


def generate(output, train_count, val_count, fonts, seed):
    glyph_sets = [glyphs_for(path) for path in fonts]
    if not glyph_sets:
        glyph_sets = [glyphs_for()]
    rng = random.Random(seed)
    noise = np.random.default_rng(seed)
    used_labels = set()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".synthetic-", dir=output.parent) as temporary:
        folder = Path(temporary) / "result"
        (folder / "crops").mkdir(parents=True)
        for name, count in (("train", train_count), ("val", val_count)):
            with (folder / f"{name}.jsonl").open("w", encoding="utf-8") as manifest:
                for i in range(1, count + 1):
                    digits = sample_label(rng)
                    while digits in used_labels:
                        digits = sample_label(rng)
                    used_labels.add(digits)
                    image_path = f"crops/{name}-{i:05d}.png"
                    render_meter(digits, rng.choice(glyph_sets), rng, noise).save(folder / image_path)
                    manifest.write(json.dumps({"image": image_path, "text": digits, "rotate_180": False}) + "\n")
        folder.rename(output)


def main():
    parser = argparse.ArgumentParser(description="Создать синтетические табло водосчётчиков с точными метками.")
    parser.add_argument("output", type=Path, help="Новая папка для crops/, train.jsonl и val.jsonl.")
    parser.add_argument("--train", type=int, default=2400, help="Число учебных примеров.")
    parser.add_argument("--val", type=int, default=240, help="Число валидационных примеров.")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--font", type=Path, action="append", help="Дополнительный или альтернативный TTF/OTF.")
    args = parser.parse_args()
    if min(args.train, args.val) < 1 or args.seed < 0:
        parser.error("Размеры выборок должны быть положительными, а seed неотрицательным.")
    if args.output.exists():
        parser.error(f"Папка уже существует: {args.output}. Укажи другой путь.")
    fonts = args.font or [path for path in DEFAULT_FONTS if path.is_file()]
    try:
        generate(args.output, args.train, args.val, fonts, args.seed)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Ошибка генерации. {exc}\n")
    print(f"Сгенерировано табло: {args.train} для обучения и {args.val} для валидации. Папка: {args.output}")


if __name__ == "__main__":
    main()
