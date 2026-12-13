"""Use PaddlePaddle's English PP-OCRv5 model to recover missing display fields."""

from collections import Counter
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .panel_fault import PROTECTION_PREFIX, protection_fault_code
from .read_itech_display import (
    FIELDS, READING_TOKEN, complete_reading, decode_displays, display_masks,
    find_displays, is_monochrome_display, recognize_displays, word_coordinates,
)


class PaddleDisplay:
    """Run the pretrained ONNX recognizer locally with OpenCV DNN."""

    def __init__(self, model_dir=Path(__file__).with_name("ppocr_en_v5")):
        # Source https://huggingface.co/PaddlePaddle/en_PP-OCRv5_mobile_rec_onnx
        path = Path(model_dir)
        self.labels = ["", *json.loads((path / "characters.json").read_text(encoding="utf-8")), " "]
        weights = path / "inference.onnx"
        try:
            self.net = cv2.dnn.readNetFromONNX(np.frombuffer(weights.read_bytes(), np.uint8))
        except cv2.error as error:
            raise ValueError(f"无法加载 PaddleOCR 权重 {weights}") from error

    def read_word(self, tile):
        width = min(320, max(1, round(48 * tile.shape[1] / tile.shape[0])))
        resized = cv2.resize(tile, (width, 48), interpolation=cv2.INTER_LINEAR)
        blob = np.zeros((1, 3, 48, 320), np.float32)
        blob[:, :, :, :width] = resized.astype(np.float32) / 127.5 - 1
        self.net.setInput(blob)
        output = self.net.forward()
        if output.ndim != 3 or output.shape[-1] != len(self.labels):
            raise ValueError("PaddleOCR 权重与字符表不匹配")
        labels = output[0].argmax(axis=1)
        keep = (labels != 0) & (labels != np.r_[-1, labels[:-1]])
        return "".join(self.labels[i] for i in labels[keep]).upper()

    def word_reader(self, gray, x, y, screen_shear, height):
        col, row, slant, tilt = word_coordinates(x, y, screen_shear)
        left, top = col.min(), row.min()
        margin = max(2, round(0.13 * height))
        mask = np.zeros((row.max() - top + 1 + 2 * margin, col.max() - left + 1 + 2 * margin), np.uint8)
        mask[row - top + margin, col - left + margin] = 255

        # Reverse the deskewing transform to sample the source grayscale values.
        dx = np.arange(left, col.max() + 1, dtype=np.float32)[None, :] - slant * y.mean()
        dy = np.arange(top, row.max() + 1, dtype=np.float32)[:, None] - tilt * x.mean()
        gray_word = cv2.remap(
            gray, ((dx + slant * dy) / (1 - slant * tilt)).astype(np.float32),
            ((dy + tilt * dx) / (1 - slant * tilt)).astype(np.float32), cv2.INTER_LINEAR,
        )
        gray_word = cv2.copyMakeBorder(
            gray_word, 3, 3, 4, 4, cv2.BORDER_CONSTANT, value=int(np.percentile(gray_word, 15)),
        )
        gray_word = cv2.normalize(gray_word, None, 0, 255, cv2.NORM_MINMAX)
        raw_votes = [self.read_word(tile) for tile in (gray_word, 255 - gray_word, mask, 255 - mask)]
        tokens = Counter()
        for text in raw_votes:
            if text in {"DC", "MODE", "DCMODE"}:
                tokens[text] += 1
            else:
                for match in READING_TOKEN.finditer(text):
                    tokens[match.group(0)] += 1
        candidates = [word for word, count in tokens.items() if count >= 2]
        return " ".join(candidates) if candidates else ""

    def read_protection_fault(self, image) -> str | None:
        """Scan full panel and horizontal halves for hardware protection codes (e.g. DA_OCOVP)."""
        preview = image.copy()
        preview.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
        gray = cv2.cvtColor(np.asarray(preview), cv2.COLOR_RGB2GRAY)
        h, _ = gray.shape
        strips = [gray]
        if h >= 24:
            strips.extend((gray[:h // 2], gray[h // 2:]))
        for strip in strips:
            if strip.size == 0 or int(strip.max()) - int(strip.min()) < 15:
                continue
            _, otsu = cv2.threshold(strip, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            for tile in (strip, 255 - strip, otsu, 255 - otsu):
                if not np.any(tile):
                    continue
                code = protection_fault_code(self.read_word(tile))
                if code:
                    return code
        return None

    def __call__(self, image):
        readings = recognize_displays(image)
        if len(readings) > 1 or (readings and complete_reading(readings[0])):
            return readings

        image = image.copy()
        image.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
        pixels = np.asarray(image)
        gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
        monochrome = is_monochrome_display(pixels)

        def read_word(x, y, tilt, height, _dense):
            return self.word_reader(gray, x, y, tilt, height)

        fields, mode = readings[0] if readings else (dict.fromkeys(FIELDS.values()), None)
        recovered = fields.copy()
        for recover, level_retry in ((False, True), (False, False), (True, True)):
            strong, lit = display_masks(pixels, monochrome, dense=True, recover=recover)
            decoded = list(decode_displays(find_displays(strong, lit, dense=True, level_retry=level_retry,
                                                         word_reader=read_word)))
            if len(decoded) != 1:
                continue
            _, _, candidates, modes = decoded[0]
            if len(modes) > 1:
                continue
            detected_mode = next(iter(modes), None)
            if mode and detected_mode and mode != detected_mode:
                continue
            mode = mode or detected_mode
            for key, value in recovered.items():
                matches = candidates.get(key, ())
                if value is None and len(matches) == 1 and (key != "pf" or mode == "AC"):
                    recovered[key] = next(iter(matches))
            if complete_reading((recovered, mode)):
                break
        if any(value is not None for value in recovered.values()):
            return [(recovered, mode)]
        if not readings:
            code = self.read_protection_fault(image)
            if code:
                return [(dict.fromkeys(FIELDS.values()), f'{PROTECTION_PREFIX}{code}')]
        return readings
