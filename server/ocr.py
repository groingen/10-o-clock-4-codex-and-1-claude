"""Run the water-meter photo reader with model files supplied by the operator."""

import os
import re
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from pickle import UnpicklingError
from threading import Lock

from .imports import InputError

PHOTO_BYTES = 3_500_000
PHOTO_PIXELS = 16_000_000
MIN_DISPLAY_CONFIDENCE = 0.40


class OcrUnavailable(RuntimeError):
    pass


class OcrBusy(RuntimeError):
    pass


class WaterMeterOCR:
    def __init__(self, directory):
        directory = Path(os.getenv("ENERGY_OCR_MODEL_DIR") or directory)
        self.detector = Path(os.getenv("ENERGY_OCR_DETECTOR") or directory / "detector.pt")
        self.recipe = Path(os.getenv("ENERGY_OCR_READER") or directory / "reader.json")
        refiner = os.getenv("ENERGY_OCR_REFINER")
        self.refiner = Path(refiner) if refiner else directory / "refiner.pt"
        self.refiner_required = bool(refiner)
        self.models = None
        self.lock = Lock()

    @property
    def available(self):
        return (self.detector.is_file() and self.recipe.is_file() and
                (not self.refiner_required or self.refiner.is_file()) and
                all(find_spec(name) for name in ("torch", "PIL", "numpy")))

    def read(self, file):
        if not self.available:
            raise OcrUnavailable
        if file is None or not file.filename:
            raise InputError("Выберите фотографию счётчика.")
        payload = file.stream.read(PHOTO_BYTES + 1)
        if len(payload) > PHOTO_BYTES:
            raise InputError("Фото превышает 3,5 МБ. Обрежьте его до табло или уменьшите качество.")
        if not self.lock.acquire(blocking=False):
            raise OcrBusy
        try:
            return self._read(payload)
        finally:
            self.lock.release()

    def _read(self, payload):
        try:
            from PIL import Image, ImageOps
        except ImportError as exc:
            raise OcrUnavailable from exc

        try:
            with Image.open(BytesIO(payload)) as raw:
                if raw.format not in {"JPEG", "PNG", "WEBP"} or raw.width * raw.height > PHOTO_PIXELS:
                    raise InputError("Используйте фото JPEG, PNG или WebP размером до 16 мегапикселей.")
                image = ImageOps.exif_transpose(raw).convert("RGB")
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise InputError("Не удалось открыть фото. Выберите другой снимок.") from exc

        try:
            import torch

            from ml.display_detector import load_detector
            from ml.display_refiner import load_refiner
            from ml.photo_reader import load_photo_recipe, read_photo

            if self.models is None:
                torch.set_num_threads(2)
                reader, config = load_photo_recipe(self.recipe)
                detector = load_detector(self.detector)
                refiner = load_refiner(self.refiner) if self.refiner.is_file() else None
                self.models = detector, reader, config, refiner
            detector, reader, config, refiner = self.models
            result = read_photo(detector, reader, config, image, refiner=refiner,
                                crop_views=3 if refiner else 1, include_initial_crop=refiner is not None)
        except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError, UnpicklingError) as exc:
            raise OcrUnavailable from exc

        if result["detection_confidence"] < MIN_DISPLAY_CONFIDENCE:
            raise InputError("Табло счётчика не найдено. Снимите его крупнее или введите показание вручную.")
        reading = result.get("reading", "")
        if not isinstance(reading, str) or re.fullmatch(r"[0-9]{5}", reading) is None:
            raise InputError("На снимке не удалось прочитать показание. Снимите табло крупнее или введите число вручную.")
        return {"reading": reading, "unit": "м³", "review_required": True,
                "low_confidence": bool(result["low_confidence"])}
