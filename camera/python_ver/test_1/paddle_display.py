"""Use PaddlePaddle's English PP-OCRv5 model to recover missing display fields."""

from collections import Counter
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from read_itech_display import (
    FIELDS, READING, complete_reading, decode_displays, display_masks,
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
        votes = Counter(self.read_word(tile) for tile in (gray_word, 255 - gray_word, mask, 255 - mask))
        candidates = [word for word, count in votes.items()
                      if count >= 2 and (READING.fullmatch(word) or word in {"DC", "MODE"})]
        return candidates[0] if len(candidates) == 1 else ""

    def __call__(self, image):
        readings = recognize_displays(image)
        if len(readings) > 1 or (readings and complete_reading(readings[0])):
            return readings

        image = image.copy()
        image.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
        pixels = np.asarray(image)
        gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
        strong, lit = display_masks(pixels, is_monochrome_display(pixels), dense=True, recover=False)

        def read_word(x, y, tilt, height, _dense):
            return self.word_reader(gray, x, y, tilt, height)

        decoded = list(decode_displays(find_displays(strong, lit, dense=True, word_reader=read_word)))
        if len(decoded) != 1:
            return readings
        _, _, candidates, modes = decoded[0]
        if len(modes) > 1:
            return readings

        fields, mode = readings[0] if readings else (dict.fromkeys(FIELDS.values()), None)
        detected_mode = next(iter(modes), None)
        if mode and detected_mode and mode != detected_mode:
            return readings
        mode = mode or detected_mode
        recovered = fields.copy()
        for key, value in fields.items():
            matches = candidates.get(key, ())
            if value is None and len(matches) == 1 and (key != "pf" or mode == "AC"):
                recovered[key] = next(iter(matches))
        return [(recovered, mode)] if any(value is not None for value in recovered.values()) else readings
