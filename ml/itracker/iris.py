"""Refine MediaPipe iris estimates on the original eye crops."""
from collections import Counter

import cv2
import numpy as np


# Each group starts with the iris center, then four contour landmarks.
IRIS_LANDMARKS = {"left": [473, 474, 475, 476, 477], "right": [468, 469, 470, 471, 472]}
EYELIDS = {
    "left": [263, 249, 390, 373, 374, 380, 381, 382, 362, 398, 384, 385, 386, 387, 388, 466],
    "right": [33, 7, 163, 144, 145, 153, 154, 155, 133, 173, 157, 158, 159, 160, 161, 246],
}


class IrisDetector:
    def __init__(self):
        self.contrast = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
        self.eyelid_margin = np.ones((3, 3), dtype=np.uint8)

    def detect(self, name, image, points, origin):
        if len(points) < 478:
            return None
        iris = points[IRIS_LANDMARKS[name]] - origin
        eyelids = (points[EYELIDS[name]] - origin).astype(np.float32)
        center = tuple(iris[0].tolist())
        radius = float(np.median(np.linalg.norm(iris[1:] - iris[0], axis=1)))
        height, width = image.shape[:2]
        if radius <= 0 or not (0 <= center[0] < width and 0 <= center[1] < height):
            return None
        if cv2.pointPolygonTest(eyelids, center, True) <= max(0.5, 0.15 * radius):
            return None

        result = {"mediapipe": {"center_px": list(center), "radius_px": radius}, "refined": None}
        if radius >= 4 and min(height, width) >= 16:
            result["refined"] = self.refine(image, eyelids, iris[0], radius)
        return result

    def refine(self, image, eyelids, center, radius):
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        filtered = self.contrast.apply(cv2.GaussianBlur(gray, (3, 3), .6))
        edges = cv2.Canny(filtered, 40, 100, L2gradient=True)

        aperture = np.zeros(gray.shape, dtype=np.uint8)
        cv2.fillPoly(aperture, [np.rint(eyelids).astype(np.int32)], 1)
        aperture = cv2.erode(aperture, self.eyelid_margin, borderType=cv2.BORDER_CONSTANT, borderValue=0)
        y, x = np.nonzero(edges * aperture)
        candidates = np.column_stack((x, y))
        offsets = candidates - center
        distances = np.linalg.norm(offsets, axis=1)
        ring = (distances >= .65 * radius) & (distances <= 1.35 * radius)
        candidates, offsets, distances = candidates[ring], offsets[ring], distances[ring]
        if len(candidates) < 8:
            return None

        # The outer iris usually transitions from darker iris to lighter sclera.
        x, y = candidates.T
        gradients = np.column_stack((cv2.Sobel(filtered, cv2.CV_32F, 1, 0)[y, x],
                                     cv2.Sobel(filtered, cv2.CV_32F, 0, 1)[y, x]))
        outward = np.sum(gradients * offsets, axis=1) / distances
        aligned = outward > .55 * np.linalg.norm(gradients, axis=1)
        candidates, offsets = candidates[aligned], offsets[aligned]
        sectors = ((np.arctan2(offsets[:, 1], offsets[:, 0]) + np.pi) / (np.pi / 4)).astype(int) % 8
        if len(candidates) < 8 or len(np.unique(sectors)) < 4:
            return None

        try:
            fitted, diameters, angle = cv2.fitEllipse(candidates.astype(np.float32))
        except cv2.error:
            return None
        if not np.isfinite([*fitted, *diameters, angle]).all():
            return None
        if (min(diameters) < 1.2 * radius or max(diameters) > 2.8 * radius or
                max(diameters) > 1.8 * min(diameters) or
                np.linalg.norm(fitted - center) > .35 * radius or
                cv2.pointPolygonTest(eyelids, fitted, False) < 0):
            return None
        return {"center_px": list(fitted), "diameters_px": list(diameters), "angle_degrees": angle}


def iris_counts(rows):
    result = {}
    for eye in IRIS_LANDMARKS:
        counts = Counter(refined=0, mediapipe_only=0, unavailable=0)
        for row in rows:
            measurement = (row["iris"] or {}).get(eye)
            if measurement is None:
                counts["unavailable"] += 1
            elif measurement["refined"] is None:
                counts["mediapipe_only"] += 1
            else:
                counts["refined"] += 1
        result[eye] = dict(counts)
    return result
