"""Read the voltage, current, power and PF on one ITECH IT-M7722 display."""

import argparse
from contextlib import closing
import json
import re
import time

import cv2
import numpy as np
from PIL import Image

from .usb_camera import DEFAULT_CAMERA, UsbCamera
from .panel_locator import PanelLocator
from .panel_fault import INTERFACE_DISCONNECTED, interface_disconnected


# Each template lists the illuminated cells from top to bottom.
FONT = {
    "0": "01110 10001 10011 10101 11001 10001 01110",
    "1": "010 110 010 010 010 010 111",
    "2": "01110 10001 00001 00010 00100 01000 11111",
    "3": "11111 00010 00100 00010 00001 10001 01110",
    "4": "00010 00110 01010 10010 11111 00010 00010",
    "5": "11111 10000 11110 00001 00001 10001 01110",
    "6": "00110 01000 10000 11110 10001 10001 01110",
    "7": "11111 00001 00010 00100 01000 01000 01000",
    "8": "01110 10001 10001 01110 10001 10001 01110",
    "9": "01110 10001 10001 01111 00001 00010 01100",
    "A": "01110 10001 10001 10001 11111 10001 10001",
    "C": "01110 10001 10000 10000 10000 10001 01110",
    "D": "11100 10010 10001 10001 10001 10010 11100",
    "E": "11111 10000 10000 11110 10000 10000 11111",
    "F": "11111 10000 10000 11110 10000 10000 10000",
    "H": "10001 10001 10001 11111 10001 10001 10001",
    "I": "111 010 010 010 010 010 111",
    "M": "10001 11011 10101 10101 10001 10001 10001",
    "O": "01110 10001 10001 10001 10001 10001 01110",
    "P": "11110 10001 10001 11110 10000 10000 10000",
    "V": "10001 10001 10001 10001 10001 01010 00100",
    "W": "10001 10001 10001 10101 10101 10101 01010",
}
GLYPHS = {
    char: np.array([[cell == "1" for cell in row] for row in dots.split()])
    for char, dots in FONT.items()
}
FIELDS = {"V": "voltage_v", "A": "current_a", "W": "power_w", "PF": "pf"}
POWER_OFF = "OFF"
READING = re.compile(r"(-?\d+\.\d+)(V|A|W|PF)")
READING_TOKEN = re.compile(r"(?<![0-9A-Z.?])(-?\d+\.\d+)(V|A|W|PF)(?![A-Z])")
# Uneven coprime sampling avoids phase-lock with LED multiplex scan while keeping
# bursts short (~230 ms) to minimize mid-burst digit refresh ghosting.
SCAN_DELAYS = (0.029, 0.041, 0.033, 0.047, 0.037, 0.043)


def spans(active, gap=0):
    """Return half-open runs of active indexes, bridging small gaps."""
    indexes = np.flatnonzero(active)
    groups = np.split(indexes, np.flatnonzero(np.diff(indexes) > gap + 1) + 1)
    return [(int(group[0]), int(group[-1]) + 1) for group in groups if group.size]


def best_shear(primary, secondary, slopes):
    """Find the shear that aligns illuminated dots into rows or columns."""
    centered = secondary - secondary.mean()

    def projection_score(slope):
        indexes = np.rint(primary - slope * centered).astype(int)
        projection = np.bincount(indexes - indexes.min())
        return np.dot(projection, projection)

    return max(slopes, key=projection_score)


def screen_shear(y, x, width, scale):
    """Estimate tilt from nearby glyphs, avoiding alignment of unrelated rows."""
    columns = np.bincount(x, minlength=width)
    bands = spans(columns >= 3, max(14, round(64 * scale)))
    groups = []
    for left, right in bands:
        select = (x >= left) & (x < right)
        if right - left >= 24 and np.count_nonzero(select) >= 80:
            group_x = x[select]
            groups.append((y[select], group_x - group_x.mean()))
    slopes = np.linspace(-0.24, 0.24, 161)
    if len(groups) <= 1:
        return best_shear(y, x, slopes)

    def score(slope):
        total = 0.0
        for group_y, centered_x in groups:
            rows = np.rint(group_y - slope * centered_x).astype(int)
            counts = np.bincount(rows - rows.min())
            total += np.dot(counts, counts) / len(rows)
        return total

    return max(slopes, key=score)


def recognize_glyph(tile, row_height, baseline, dense):
    height, width = tile.shape
    # A narrow decimal mark can share its column with a thin reflection.
    if width < row_height * (0.34 if dense else 0.28):
        lower = tile[max(0, baseline - round(0.30 * row_height)):baseline]
        if np.count_nonzero(lower) > 0.78 * np.count_nonzero(tile):
            return "."
    vertical = spans(tile.sum(axis=1) >= max(2, round(0.13 * width)), height)
    if not vertical:
        return "?"
    top, bottom = vertical[0]
    glyph_height = bottom - top
    center = (top + bottom) / 2
    if glyph_height < row_height * 0.35:
        if width >= row_height * 0.30 and abs(center - baseline + row_height / 2) < 0.22 * row_height:
            return "-"
        return "?"

    columns = 3 if width < 0.37 * glyph_height else 5
    if glyph_height < 7 or width < columns:
        return "?"
    x_edges = np.rint(np.linspace(0, width, columns + 1)).astype(int)
    y_edges = np.rint(np.linspace(top, bottom, 8)).astype(int)
    coverage = np.array([
        [tile[y0:y1, x0:x1].mean() for x0, x1 in zip(x_edges, x_edges[1:])]
        for y0, y1 in zip(y_edges, y_edges[1:])
    ])
    # Extra or missing ink in a cell counts against the matching template.
    ink = np.clip(coverage / (0.78 if dense else 0.44), 0, 1)
    ranked = sorted(
        (np.abs(ink - pattern).mean(), char)
        for char, pattern in GLYPHS.items()
        if pattern.shape == ink.shape
    )
    (error, char), (next_error, _) = ranked[:2]
    if error > 0.29 or next_error - error < 0.016:
        return "?"
    return char


def word_coordinates(x, y, screen_shear):
    """Estimate the two shears needed to straighten a word."""
    tilt = best_shear(y, x, np.linspace(screen_shear - 0.035, screen_shear + 0.035, 37))
    slant = best_shear(x, y, np.linspace(-0.32, 0.32, 129))
    column = np.rint(x - slant * (y - y.mean())).astype(int)
    row = np.rint(y - tilt * (x - x.mean())).astype(int)
    return column, row, slant, tilt


def recognize_word(x, y, screen_shear, estimated_height, dense):
    """Straighten the word before separating and matching its characters."""
    column, row, _, _ = word_coordinates(x, y, screen_shear)
    column -= column.min()
    row -= row.min()
    raster = np.zeros((row.max() + 1, column.max() + 1), dtype=bool)
    raster[row, column] = True

    # Trim stray lit pixels before deriving the scale and baseline.
    extent = spans(raster.sum(axis=1) >= max(3, round(0.035 * raster.shape[1])), len(raster))
    if not extent:
        return ""
    top, bottom = extent[0]
    height = min(bottom - top, max(1, round(1.12 * estimated_height)))
    if height < 12:
        return ""
    min_ink = 0.10 if dense else 0.08
    dot_gap = 0.10 if dense else 0.155
    letters = spans(raster.sum(axis=0) >= max(2, round(min_ink * height)), round(dot_gap * height))
    return "".join(
        recognize_glyph(raster[:, left:right], height, bottom, dense)
        for left, right in letters
        if not dense or right - left >= 0.11 * height
    )


def local_brightness(gray):
    """Measure bright strokes relative to their nearby background."""
    kernel_size = max(11, min(31, round(max(gray.shape) / 48) | 1))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel_size, kernel_size))
    return cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, kernel)


def display_masks(pixels, monochrome, dense, recover):
    if monochrome:
        gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
        # Remove broad highlights so white chassis and reflections do not join text rows.
        contrast = local_brightness(gray) >= 22
        highlights = gray[contrast]
        cutoff = int(np.clip(np.percentile(highlights, 97) - 27, 130, 225)) if highlights.size else 225
        lit = contrast & (gray >= cutoff - (12 if recover else 0))
        return lit, lit

    red, green, blue = cv2.split(pixels)
    green_red = cv2.subtract(green, red)
    blue_red = cv2.subtract(blue, red)
    blue_green = cv2.subtract(blue, green)
    if recover:
        # A softer frame spreads lit strokes into adjacent character gaps.
        sigma = min(4.5, max(1.8, max(green.shape) / 410))
        smooth = cv2.GaussianBlur(green, (0, 0), sigma)
        green = cv2.addWeighted(green, 2.2, smooth, -1.2, 0)
    floor = 148 if recover else 155
    strong = (green >= floor) & (green_red >= 14) & (blue_red >= 7) & (blue_green <= 2)
    # Bright webcam dots can clip near white while neighboring strokes stay dim.
    bright = cv2.inRange(green, 175, 255) != 0
    if dense:
        lit = bright & (green >= red) & (blue_green <= 15)
    else:
        lit = bright & (green_red >= 4) & (blue_red >= 1) & (blue_green <= 5)
    return strong, lit


def find_displays(strong, lit, dense, level_retry=False, word_reader=recognize_word):
    """Yield each screen's vertical span and the recognized words within it."""
    width = strong.shape[1]
    scale = max(strong.shape) / 2200
    screen_gap = max(12, round(50 * scale))
    for top, bottom in spans(strong.sum(axis=1) >= max(5, round(12 * scale)), screen_gap):
        y, x = np.nonzero(strong[top:bottom])
        if len(x) < max(120, round(450 * scale**2)):
            continue
        y += top
        tilt = screen_shear(y, x, width, scale)
        if level_retry and abs(tilt) <= 0.06:
            # A small tilt error can merge two closely spaced rows in a rectified/level shot.
            tilt = 0
        center = x.mean()
        row = np.rint(y - tilt * (x - center)).astype(int)
        first_row = row.min()
        projection = np.bincount(row - first_row)

        margin = max(3, round(12 * scale))
        crop_top = max(0, top - margin)
        lit_y, lit_x = np.nonzero(lit[crop_top:bottom + margin])
        lit_y += crop_top
        lit_row = np.rint(lit_y - tilt * (lit_x - center)).astype(int)
        lines = []
        for start, end in spans(projection >= max(7, round(15 * scale)), max(3, round(7 * scale))):
            height = end - start
            if height < max(12, round(16 * scale)):
                continue
            in_row = (lit_row >= start + first_row) & (lit_row < end + first_row)
            line = []
            word_projection = np.bincount(lit_x[in_row], minlength=width)
            for left, right in spans(word_projection >= max(2, round(3 * scale)), round(0.56 * height)):
                if right - left < 0.45 * height or left == 0 or right == width:
                    continue
                padding = max(2, round(0.10 * height))
                select = (
                    (lit_row >= start + first_row - padding)
                    & (lit_row < end + first_row + padding)
                    & (lit_x >= left - padding)
                    & (lit_x < right + padding)
                )
                if np.count_nonzero(select) >= max(30, round(70 * scale**2)):
                    line.append(word_reader(lit_x[select], lit_y[select], tilt, height, dense))
            if line:
                lines.append(line)
        if lines:
            yield top, bottom, lines


def decode_displays(screens):
    for top, bottom, lines in screens:
        fields = {}
        for line in lines:
            for word in line:
                for match in READING_TOKEN.finditer(word):
                    value, suffix = match.groups()
                    # On this display these fields have two decimal positions.
                    # A scan fragment can otherwise look like a complete shorter value.
                    if suffix != "V" and len(value.rsplit(".", 1)[1]) != 2:
                        continue
                    fields.setdefault(FIELDS[suffix], set()).add(value)
        if not fields:
            continue
        dc_mode = any("DC" in line or "DCMODE" in "".join(line) for line in lines)
        modes = set()
        if dc_mode:
            modes.add("DC")
        if fields.get("pf"):
            modes.add("AC")
        yield top, bottom, fields, modes


def crop_roi(frame, roi):
    if roi is None:
        raise ValueError("请先框选 ROI")
    left, top, right, bottom = roi
    if not (0 <= left < right <= frame.width and 0 <= top < bottom <= frame.height):
        raise ValueError("ROI 超出画面或尺寸无效")
    return frame.crop(roi).convert("RGB")


def inspect_displays(frame, roi):
    """Read all displays inside one pixel ROI, ordered from top to bottom."""
    return recognize_displays(crop_roi(frame, roi))


def is_monochrome_display(pixels):
    # Test the highlights for the display's cyan signature. A colored border or
    # background can coexist with neutral white digits.
    red, green, blue = cv2.split(pixels)
    bright = green >= 155
    cyan = bright & (cv2.subtract(green, red) >= 14) & (cv2.subtract(blue, red) >= 7)
    cyan &= cv2.subtract(blue, green) <= 2
    return np.count_nonzero(cyan) < max(12, 0.01 * np.count_nonzero(bright))


def recognize_displays(image):
    image = image.copy()
    image.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
    pixels = np.asarray(image)
    monochrome = is_monochrome_display(pixels)

    def scan(dense, recover, level_retry=False):
        strong, lit = display_masks(pixels, monochrome, dense, recover)
        return list(decode_displays(find_displays(strong, lit, dense, level_retry)))

    displays = scan(dense=True, recover=False)
    complete = (
        len(modes) == 1
        and all(len(fields.get(field, ())) == 1 for field in ("voltage_v", "current_a", "power_w"))
        and ("DC" in modes or len(fields.get("pf", ())) == 1)
        for _, _, fields, modes in displays
    )
    if len(displays) < 2 or not all(complete):
        retries = [(True, False, True), (True, True, False), (True, True, True), (False, False, False)]
        for retry in retries:
            for top, bottom, fields, modes in scan(*retry):
                matches = [
                    (other_fields, other_modes)
                    for start, end, other_fields, other_modes in displays
                    if min(bottom, end) - max(top, start) >= 0.5 * max(bottom - top, end - start)
                ]
                if len(matches) == 1:
                    current_fields, current_modes = matches[0]
                    for field, values in fields.items():
                        current_fields.setdefault(field, set()).update(values)
                    current_modes.update(modes)
                elif not matches and not any(top < end and start < bottom for start, end, _, _ in displays):
                    displays.append((top, bottom, fields, modes))

    results = []
    for _, _, fields, modes in sorted(displays, key=lambda item: item[0]):
        mode = next(iter(modes)) if len(modes) == 1 else None
        result = {}
        for field in FIELDS.values():
            readings = fields.get(field, ())
            result[field] = next(iter(readings)) if len(readings) == 1 else None
        if "DC" in modes:
            result["pf"] = None
        if any(value is not None for value in result.values()):
            results.append((result, mode))
    return results


def complete_reading(reading):
    fields, mode = reading
    return mode == POWER_OFF or bool(mode) and all(
        value is not None or (key == "pf" and mode == "DC")
        for key, value in fields.items()
    )


def display_signature(rgb):
    """Build a comparable mask of illuminated strokes from a rectified image."""
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    interpolation = cv2.INTER_AREA if gray.shape[1] > 512 else cv2.INTER_LINEAR
    gray = cv2.resize(gray, (512, 96), interpolation=interpolation)
    contrast = local_brightness(gray) >= 25
    highlights = gray[contrast]
    if not highlights.size:
        return np.zeros_like(gray)
    # Include dimmer strokes that may be recovered by the contrast pass.
    cutoff = np.clip(np.percentile(highlights, 97) - 70, 105, 190)
    return np.uint8(contrast & (gray >= cutoff)) * 255


def screen_is_dark(rgb):
    """Check for both absolute brightness and faint strokes on a located screen."""
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    speckle_limit = max(4, gray.size // 400)
    bright = cv2.countNonZero(cv2.inRange(gray, 100, 255))
    contrast = cv2.countNonZero(cv2.inRange(local_brightness(gray), 24, 255))
    return bright <= speckle_limit and contrast <= speckle_limit


def strokes_changed(previous, current):
    """Allow one pixel of alignment jitter and discard isolated differences."""
    if np.array_equal(previous, current):
        return False
    neighborhood = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))
    added = cv2.subtract(current, cv2.dilate(previous, neighborhood))
    removed = cv2.subtract(previous, cv2.dilate(current, neighborhood))
    difference = cv2.bitwise_or(added, removed)
    _, _, stats, _ = cv2.connectedComponentsWithStats(difference, connectivity=8)
    return bool(np.any(stats[1:, cv2.CC_STAT_AREA] >= 4))


def same_panel(quad, other):
    overlap, _ = cv2.intersectConvexConvex(quad, other)
    return overlap > 0.5 * max(cv2.contourArea(quad), cv2.contourArea(other))


class ScanBurst:
    """Add newly lit strokes from aligned frames and retain their dark baseline."""

    def __init__(self, rgb, *, check_fault=False):
        self.composite = rgb.copy()
        self.baseline = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        self.frames = [rgb.copy()]
        self.check_fault = check_fault
        self.fault_frame = rgb.copy() if check_fault and interface_disconnected(self.baseline) else None

    @property
    def size(self):
        height, width = self.composite.shape[:2]
        return width, height

    @staticmethod
    def _merge_frame(composite, baseline, rgb):
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        current = cv2.cvtColor(composite, cv2.COLOR_RGB2GRAY)
        increase = cv2.subtract(gray, current)
        new_strokes = cv2.bitwise_and(
            cv2.inRange(increase, 12, 255),
            cv2.inRange(local_brightness(gray), 16, 255),
        )
        missing = cv2.subtract(rgb, composite)
        cv2.add(composite, missing, dst=composite, mask=new_strokes)
        cv2.min(baseline, gray, dst=baseline)

    def add(self, rgb):
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        if self.check_fault and self.fault_frame is None and interface_disconnected(gray):
            self.fault_frame = rgb.copy()
        self.frames.append(rgb.copy())
        self._merge_frame(self.composite, self.baseline, rgb)

    def _sub_composite(self, frames):
        comp = frames[0].copy()
        base = cv2.cvtColor(comp, cv2.COLOR_RGB2GRAY)
        for frame in frames[1:]:
            self._merge_frame(comp, base, frame)
        return Image.fromarray(comp)

    def enhance(self):
        gray = cv2.cvtColor(self.composite, cv2.COLOR_RGB2GRAY)
        change = cv2.subtract(gray, self.baseline)
        # Enhance bright structures that vary with the scan. A local opening
        # removes broad background gradients before the bounded addition.
        signal = cv2.min(change, local_brightness(gray))
        if not np.any(signal >= 24):
            return None
        gain = cv2.convertScaleAbs(np.clip(signal, 0, 110), alpha=0.35)
        gain[signal < 24] = 0
        return Image.fromarray(cv2.add(self.composite, cv2.cvtColor(gain, cv2.COLOR_GRAY2RGB)))

    def _merge_single(self, readings, alternatives):
        if not alternatives:
            return readings, False
        if not readings:
            return alternatives, True
        if len(readings) != 1 or len(alternatives) != 1:
            return readings, False
        fields, mode = readings[0]
        extra, extra_mode = alternatives[0]
        if mode and extra_mode and mode != extra_mode:
            return readings, False
        if any(value is not None and extra.get(key) not in (None, value)
               for key, value in fields.items()):
            return readings, False
        merged = ({key: value if value is not None else extra.get(key)
                   for key, value in fields.items()}, mode or extra_mode)
        return ([merged], True) if merged != readings[0] else (readings, False)

    def recognize(self, single_panel=False, recognizer=None):
        recognize = recognizer if recognizer is not None else recognize_displays
        preview = Image.fromarray(self.composite)
        readings = recognize(preview)
        if readings and (not single_panel or complete_reading(readings[0])):
            return preview, readings

        candidates = []
        enhanced = self.enhance()
        if enhanced is not None:
            candidates.append(enhanced)
        if single_panel and len(self.frames) >= 4:
            # If digits refreshed mid-burst and ghosted, a half-burst is often clean.
            mid = len(self.frames) // 2
            candidates.append(self._sub_composite(self.frames[mid:]))
            candidates.append(self._sub_composite(self.frames[:mid + 1]))

        best_preview = preview
        for image in candidates:
            alternatives = recognize(image)
            readings, improved = self._merge_single(readings, alternatives)
            if improved:
                best_preview = image
                if readings and (not single_panel or complete_reading(readings[0])):
                    return best_preview, readings
        return best_preview, readings


def read_camera_displays(camera, roi, frame):
    """Reconstruct the selected screens from a short burst of camera frames."""
    size = frame.size
    burst = ScanBurst(np.asarray(crop_roi(frame, roi)))
    for delay in SCAN_DELAYS:
        time.sleep(delay)
        frame = camera.read()
        if frame.size != size:
            return frame, []
        burst.add(np.asarray(crop_roi(frame, roi)))
    _, readings = burst.recognize()
    return frame, readings


def read_auto_displays(camera, locator, cache=None, recognizer=None, recent_faults=None):
    """Locate each panel independently, then combine only its rectified display pixels."""
    frame = camera.read()
    rgb = np.asarray(frame)
    initial = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    panels = locator.locate(initial)
    active = [(p, p, ScanBurst(p.extract(rgb, p.output_size()), check_fault=True)) for p in panels]
    for delay in SCAN_DELAYS:
        if not active:
            break
        time.sleep(delay)
        frame = camera.read()
        rgb = np.asarray(frame)
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        if gray.shape != initial.shape:
            if cache is not None:
                cache.clear()
            return frame, []
        tracked = []
        for first, _, burst in active:
            panel = locator.track(initial, gray, first)
            if panel is not None:
                burst.add(panel.extract(rgb, burst.size))
                tracked.append((first, panel, burst))
        active = tracked
    detections = []
    next_cache = []
    now = time.monotonic()
    if recent_faults is not None:
        recent_faults[:] = [(size, quad, at) for size, quad, at in recent_faults
                            if size == frame.size and now-at < 6.]
    for _, panel, burst in active:
        held = [] if recent_faults is None else [item for item in recent_faults if same_panel(panel.quad, item[1])]
        if burst.fault_frame is not None or len(held) == 1:
            if burst.fault_frame is not None and recent_faults is not None:
                recent_faults[:] = [item for item in recent_faults if not same_panel(panel.quad, item[1])]
                recent_faults.append((frame.size, panel.quad.copy(), now))
            preview = burst.composite if burst.fault_frame is None else burst.fault_frame
            detections.append((panel.quad, Image.fromarray(preview), (dict.fromkeys(FIELDS.values()), INTERFACE_DISCONNECTED)))
            continue
        if screen_is_dark(burst.composite):
            # Check before cache lookup. A screen going dark invalidates its readings.
            reading = (dict.fromkeys(FIELDS.values()), POWER_OFF)
            detections.append((panel.quad, Image.fromarray(burst.composite), reading))
            continue
        signature = display_signature(burst.composite) if cache is not None else None
        matches = [(reference, reading) for size, quad, reference, reading in cache
                   if frame.size == size and same_panel(panel.quad, quad)] if cache else []
        if len(matches) == 1 and not strokes_changed(matches[0][0], signature):
            # Compare future frames to the last image that actually ran OCR.
            # Comparing to the newest frame would let gradual changes accumulate.
            signature, reading = matches[0]
            preview = Image.fromarray(burst.composite)
        else:
            preview, readings = burst.recognize(single_panel=True, recognizer=recognizer)
            reading = readings[0] if len(readings) == 1 else (dict.fromkeys(FIELDS.values()), None)
        detections.append((panel.quad, preview, reading))
        if signature is not None and np.any(signature) and complete_reading(reading):
            next_cache.append((frame.size, panel.quad, signature, reading))
    if cache is not None:
        cache[:] = next_cache
    return frame, detections


def confirm_panels(previous, current):
    """Match the same physical screen before confirming across two scan bursts."""
    confirmed = []
    for quad, _, reading in current:
        matches = []
        for old_quad, _, old_reading in previous:
            if same_panel(quad, old_quad):
                matches.append(old_reading)
        confirmed.extend(confirm_readings(matches if len(matches) == 1 else [], [reading]))
    return confirmed


def values_agree(field, current, earlier):
    """Confirm identical values or tiny live ripple while keeping zero exact."""
    if current is None or earlier is None:
        return False
    if current == earlier:
        return True
    if ("." in current) != ("." in earlier):
        return False
    if "." in current and len(current.rsplit(".", 1)[1]) != len(earlier.rsplit(".", 1)[1]):
        return False
    try:
        curr, prev = float(current), float(earlier)
    except ValueError:
        return False
    if curr == 0.0 or prev == 0.0:
        return curr == prev
    if field == "pf":
        return abs(curr - prev) <= 0.02 + 1e-9
    limit = max(0.03, 0.005 * min(abs(curr), abs(prev)))
    return abs(curr - prev) <= limit + 1e-9


def confirm_readings(previous, current):
    """Publish each field only after agreement in consecutive bursts."""
    results = []
    for i, (values, mode) in enumerate(current):
        earlier, earlier_mode = previous[i] if len(previous) == len(current) else ({}, None)
        confirmed = {
            field: value if mode == earlier_mode and values_agree(field, value, earlier.get(field)) else None
            for field, value in values.items()
        }
        confirmed_mode = None if mode == POWER_OFF and earlier_mode != POWER_OFF else mode
        results.append((confirmed, confirmed_mode))
    return results


def inspect_roi(frame, roi, device=None):
    """Return one display for callers that explicitly select a single screen."""
    if device not in (None, "top", "bottom"):
        raise ValueError("device must be 'top' or 'bottom'")
    results = inspect_displays(frame, roi)
    if not results:
        raise ValueError("框内未读到电参数")
    if len(results) > 1 and device is None:
        raise ValueError("框内有多组读数，请使用 inspect_displays")
    return results[-1 if device == "bottom" else 0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera", type=int, default=DEFAULT_CAMERA,
                        help=f"local camera index (default: {DEFAULT_CAMERA})")
    parser.add_argument("--device", choices=("top", "bottom"),
                        help="return just the selected display (default: all displays)")
    parser.add_argument("--roi", nargs=4, type=int, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
                        help="optional explicit rectangle (default: automatically locate front panels)")
    args = parser.parse_args()
    try:
        with closing(UsbCamera(args.camera)) as camera:
            if args.roi:
                _, previous = read_camera_displays(camera, args.roi, camera.read())
                _, current = read_camera_displays(camera, args.roi, camera.read())
                displays = confirm_readings(previous, current)
            else:
                from .paddle_display import PaddleDisplay
                recognizer = PaddleDisplay()
                locator = PanelLocator()
                displays = []
                previous = []
                cache = []
                # Freshly opened USB cameras can deliver dark startup frames.
                for _ in range(8):
                    _, current = read_auto_displays(camera, locator, cache, recognizer)
                    displays = confirm_panels(previous, current)
                    previous = current
                    if displays and all(map(complete_reading, displays)):
                        break
        if args.device:
            if not displays:
                raise ValueError("框内未读到电参数")
            fields, mode = displays[-1 if args.device == "bottom" else 0]
            result = {"status": "off", **fields} if mode == POWER_OFF else fields
        else:
            result = [
                {"mode": None, "status": "off", **values} if mode == POWER_OFF else {"mode": mode, **values}
                for values, mode in displays
            ]
    except (OSError, ValueError, cv2.error) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
