import json
import secrets

from .imports import InputError

MAX_SITE_FILE = 3_000_000


def load_photo_credits(root):
    return json.loads((root / "data/site_photos.json").read_text(encoding="utf-8"))


def store_site_file(upload, directory, *, plan=False):
    if upload is None or not upload.filename:
        return None
    name = "План" if plan else "Фото"
    data = upload.read(MAX_SITE_FILE + 1)
    if len(data) > MAX_SITE_FILE:
        raise InputError(f"{name}: максимальный размер файла 3 МБ.")
    if data.startswith(b"\xff\xd8\xff"):
        extension = "jpg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        extension = "png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        extension = "webp"
    elif plan and data.startswith(b"%PDF-"):
        extension = "pdf"
    else:
        formats = "PDF, JPEG, PNG или WebP" if plan else "JPEG, PNG или WebP"
        raise InputError(f"{name} можно загрузить в формате {formats}.")
    path = directory / f"{secrets.token_hex(16)}.{extension}"
    try:
        path.write_bytes(data)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return path


def demo_floor_plan(area, floors, type_code, floor):
    # Typical arrangement for a postal counter: public access first, sorting and storage behind it.
    floor_area = area / floors
    if floor > 1:
        labels = ("Сортировка", "Хранение", "Комната персонала", "Проход и лестница")
        public_share, split = 0.39, (0.33, 0.42, 0.25)
    else:
        labels = ("Зал клиентов", "Операционные окна", "Сортировка и хранение", "Служебная зона")
        default = 0.46 if area >= 350 else 0.37 if area < 120 else 0.42
        public_share = {"site-1": 0.48, "site-2": 0.43, "site-3": 0.37}.get(type_code, default)
        service_share = max(0.18, min(0.28, 0.23 + (floor_area - 140) / 1200))
        split = (0.28, 0.72 - service_share, service_share)
    public_share += max(-0.032, min(0.035, (floor_area - 170) / 4600))
    y = 0.0
    parts = [(0.0, 0.0, public_share, 1.0)]
    for height in split:
        parts.append((public_share, y, 1 - public_share, height))
        y += height
    zones = [{"label": label, "x": x * 640 + 2, "y": y * 244 + 2,
              "w": width * 640 - 4, "h": height * 244 - 4, "area": floor_area * width * height}
             for label, (x, y, width, height) in zip(labels, parts)]
    return {"area": floor_area, "zones": zones}
