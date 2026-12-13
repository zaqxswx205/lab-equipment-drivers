"""Detect the flashing IT-M7722 interface-card warning in a rectified screen."""
from functools import lru_cache
from pathlib import Path
import re

import cv2
import numpy as np
from PIL import Image


INTERFACE_DISCONNECTED = 'Interface disconnected'
PROTECTION_PREFIX = 'PROTECTION:'


def is_protection_mode(mode) -> bool:
    return isinstance(mode, str) and mode.startswith(PROTECTION_PREFIX)


def protection_code(mode) -> str:
    return mode[len(PROTECTION_PREFIX):] if is_protection_mode(mode) else ''


def protection_fault_code(text: str) -> str | None:
    """Normalize OCR text and detect IT-M7722 hardware protection codes."""
    if not text:
        return None
    cleaned = re.sub(r'[^A-Z0-9_]+', '', str(text).upper())
    if not cleaned:
        return None
    no_sep = cleaned.replace('_', '')
    if re.search(r'(?:DA)?[O0]C[O0]VP', no_sep):
        return 'DA_OCOVP'
    if 'BUSOVP' in no_sep:
        return 'BUS_OVP'
    for code in ('OVP', 'OCP', 'OPP', 'OTP', 'UVP'):
        if code in no_sep:
            return code
    if 'PROTECT' in no_sep or no_sep == 'PROT':
        return 'PROTECT'
    return None


@lru_cache(maxsize=1)
def _lettering():
    with Image.open(Path(__file__).with_name('interface_disconnected.png')) as image:
        return np.array(image.convert('L'))


def interface_disconnected(gray):
    # The fixed dot-matrix font is sampled at the same panel-relative scale as
    # the reference. Search for the line rather than assuming its pixel origin.
    screen = cv2.resize(gray, (508, 96), interpolation=cv2.INTER_LINEAR)
    template = _lettering()
    scores = cv2.matchTemplate(screen, template, cv2.TM_CCOEFF_NORMED)
    _, best, _, (x, y) = cv2.minMaxLoc(scores)
    if best < .76:
        return False
    h, w = template.shape
    line = screen[y:y+h, x:x+w]
    # Demand evidence for both words; other faults can also say "disconnected".
    for columns in (slice(0, 170), slice(178, w)):
        score = cv2.matchTemplate(line[:, columns], template[:, columns], cv2.TM_CCOEFF_NORMED)
        if score.item() < .68:
            return False
    return True
