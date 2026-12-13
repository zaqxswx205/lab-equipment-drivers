"""Locate IT-M7722 displays using only fixed features on the front panel."""

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np


# Coordinates in the bundled front-panel photograph. The glass was blanked
# before saving the reference; only printed legends, logo and controls match.
SCREEN = np.float32([(140, 56), (648, 56), (648, 152), (140, 152)])


def project(points, transform):
    return cv2.perspectiveTransform(points.reshape(-1, 1, 2), transform).reshape(-1, 2)


@dataclass
class LocatedPanel:
    quad: np.ndarray
    anchors: np.ndarray

    def extract(self, rgb, size):
        width, height = size
        target = np.float32([(0, 0), (width-1, 0), (width-1, height-1), (0, height-1)])
        transform = cv2.getPerspectiveTransform(self.quad, target)
        return cv2.warpPerspective(rgb, transform, size)

    def output_size(self):
        width = int(np.clip(np.linalg.norm(self.quad[1] - self.quad[0]), 200, 1800))
        return width, round(width * 96 / 508)


def valid_quad(quad, shape):
    h, w = shape
    if not np.isfinite(quad).all() or not cv2.isContourConvex(quad):
        return False
    if (quad < 0).any() or (quad[:, 0] > w-1).any() or (quad[:, 1] > h-1).any():
        return False
    edges = np.roll(quad, -1, axis=0) - quad
    lengths = np.linalg.norm(edges, axis=1)
    if lengths.min() < 18 or not 2.7 < lengths[0] / lengths[1] < 9:
        return False
    if not (0.65 < lengths[0]/lengths[2] < 1.55 and 0.55 < lengths[1]/lengths[3] < 1.8):
        return False
    return abs(np.dot(edges[0], edges[1])) < 0.64 * lengths[0] * lengths[1]


class PanelLocator:
    def __init__(self):
        self.sift = cv2.SIFT_create(nfeatures=3500, contrastThreshold=0.025)
        points, descriptors = [], []
        for filename in ("it_m7722_panel.jpg", "it_m7722_panel_detail.jpg"):
            path = Path(__file__).with_name(filename)
            reference = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_GRAYSCALE)
            mask = np.full(reference.shape, 255, np.uint8)
            mask[43:160, 123:665] = 0
            if filename.endswith("_detail.jpg"):
                mask[:, 818:] = 0
            keys, desc = self.sift.detectAndCompute(reference, mask)
            points.extend(key.pt for key in keys)
            descriptors.append(desc)
        self.points = np.float32(points)
        self.descriptors = np.vstack(descriptors)
        self.matcher = cv2.BFMatcher(cv2.NORM_L2)

    def locate(self, gray):
        scale = min(1.0, 1440 / max(gray.shape))
        small = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else gray
        keys, descriptors = self.sift.detectAndCompute(small, None)
        if descriptors is None:
            return []
        pairs = self.matcher.knnMatch(descriptors, self.descriptors, k=2)
        good = [a for a, b in pairs if a.distance < 0.78 * b.distance]
        ref = np.float32([self.points[m.trainIdx] for m in good])
        scene = np.float32([keys[m.queryIdx].pt for m in good])
        found = []
        # Scene-to-reference matching lets both physical devices use the same template.
        for _ in range(6):
            if len(scene) < 10:
                break
            matrix, inliers = cv2.findHomography(ref, scene, cv2.RANSAC, 3.0, maxIters=3000)
            if matrix is None:
                break
            keep = inliers.ravel().astype(bool)
            if keep.sum() < 10:
                break
            anchors = scene[keep] / scale
            support = ref[keep]
            ref, scene = ref[~keep], scene[~keep]
            if np.ptp(support[:, 0]) < 240 or np.ptp(support[:, 1]) < 38:
                continue
            quad = project(SCREEN, matrix) / scale
            if valid_quad(quad, gray.shape) and not any(
                cv2.pointPolygonTest(other.quad, tuple(map(float, quad.mean(axis=0))), False) >= 0
                for other in found
            ):
                # SIFT orders features by scale. Sample across that list to bound
                # optical-flow cost without retaining only one size of letter.
                step = max(1, (len(anchors) + 159) // 160)
                found.append(LocatedPanel(quad, anchors[::step].copy()))
        return sorted(found, key=lambda panel: panel.quad[:, 1].mean())

    def track(self, initial, gray, panel):
        # Follow only the original fixed-panel inliers during the short LED scan burst.
        src = panel.anchors
        points, status, error = cv2.calcOpticalFlowPyrLK(initial, gray, src, None)
        valid = (status.ravel() != 0) & (error.ravel() < 24)
        if valid.sum() < 8:
            return None
        matrix, good = cv2.findHomography(src[valid], points.reshape(-1, 2)[valid], cv2.RANSAC, 2.5)
        if matrix is None or good.sum() < max(8, 0.6 * len(src)):
            return None
        quad = project(panel.quad, matrix)
        if valid_quad(quad, gray.shape):
            return LocatedPanel(quad, points.reshape(-1, 2)[valid][good.ravel().astype(bool)])
        return None
