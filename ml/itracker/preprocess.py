"""Experimental MediaPipe crops; not equivalent to Apple's training detector."""
import math

import cv2
import numpy as np
from scipy.io import loadmat

from config import FrameUpscale, SuperResolution
from model_assets import LANDMARKER_SHA256, SUPER_RESOLUTION_MODELS, SUPER_RESOLUTION_SCALE, digest, verify
from video import MAX_FRAME_PIXELS

CROP_SIDE = 224
FACE_LANDMARK_COUNT = 468


class DetectionFailure(ValueError):
    pass


def square(points, factor):
    low, high = points.min(axis=0), points.max(axis=0)
    side = int(math.ceil(max(high - low) * factor))
    if side < 2:
        raise DetectionFailure("invalid_crop")
    center = (low + high) / 2
    return [int(math.floor(center[0] - side / 2)), int(math.floor(center[1] - side / 2)), side, side]


def crop(image, box):
    x, y, w, h = box
    height, width = image.shape[:2]
    if w < 2 or h < 2 or w > 2 * width or h > 2 * height or x >= width or y >= height or x + w <= 0 or y + h <= 0:
        raise DetectionFailure("invalid_crop")
    padded = cv2.copyMakeBorder(image, max(0, -y), max(0, y + h - height),
                               max(0, -x), max(0, x + w - width), cv2.BORDER_REPLICATE)
    return padded[max(0, y):max(0, y) + h, max(0, x):max(0, x) + w]


def face_grid(box, width, height):
    # MATLAB round (half away from zero), then the reference's clamped inclusive bounds.
    def rounded(value):
        return int(np.sign(value) * np.floor(abs(value) + .5))
    x, y, w, h = box
    lo_x, lo_y = rounded(x * 25 / width), rounded(y * 25 / height)
    hi_x, hi_y = lo_x + rounded(w * 25 / width) - 1, lo_y + rounded(h * 25 / height) - 1
    lo_x, hi_x, lo_y, hi_y = [min(24, max(0, v)) for v in (lo_x, hi_x, lo_y, hi_y)]
    grid = np.zeros((25, 25), np.float32)
    grid[lo_y:hi_y + 1, lo_x:hi_x + 1] = 1
    return grid.reshape(1, 625)


def load_super_resolution(directory, method):
    weights = SUPER_RESOLUTION_MODELS[method]
    verify(directory, (weights,))
    network = cv2.dnn_superres.DnnSuperResImpl_create()
    network.readModel(str(directory / weights))
    network.setModel(method, SUPER_RESOLUTION_SCALE)
    return network


class FrameUpscaler:
    def __init__(self, directory, method: FrameUpscale):
        self.method = method
        self.scale = 1 if method == "original" else SUPER_RESOLUTION_SCALE
        self.model = SUPER_RESOLUTION_MODELS.get(method)
        self.network = load_super_resolution(directory, method) if self.model else None

    def upscale(self, image):
        if self.scale == 1:
            return image
        height, width = image.shape[:2]
        size = (width * self.scale, height * self.scale)
        if size[0] * size[1] > MAX_FRAME_PIXELS:
            raise ValueError("A ampliação 2× do quadro da câmera excede o limite de 16 megapixels.")
        if self.network is not None:
            return self.network.upsample(image)
        return cv2.resize(image, size, interpolation=cv2.INTER_LANCZOS4)

    def original_boxes(self, boxes):
        """Report boxes in the coordinates of the source video used by the renderer."""
        scale = self.scale
        if scale == 1:
            return boxes
        original = {}
        for name, (x, y, width, height) in boxes.items():
            left, top = x // scale, y // scale
            right = (x + width + scale - 1) // scale
            bottom = (y + height + scale - 1) // scale
            original[name] = [left, top, max(2, right - left), max(2, bottom - top)]
        return original


class CropResizer:
    def __init__(self, directory, settings: SuperResolution):
        self.regions = {"eyes": ("left", "right"), "face": ("face",), "all": ("face", "left", "right")}[settings.region]
        self.interpolation = cv2.INTER_CUBIC if settings.method == "bicubic" else cv2.INTER_LINEAR
        self.network = (load_super_resolution(directory, settings.method)
                        if settings.method in SUPER_RESOLUTION_MODELS else None)

    def resize(self, name, image):
        interpolation = cv2.INTER_LINEAR
        if name in self.regions and max(image.shape[:2]) < CROP_SIDE:
            interpolation = self.interpolation
            if self.network is not None:
                image = self.network.upsample(image)
        return cv2.resize(image, (CROP_SIDE, CROP_SIDE), interpolation=interpolation)


class Preprocessor:
    def __init__(self, directory, *, super_resolution: SuperResolution | None = None):
        import mediapipe as mp
        task = directory / "face_landmarker.task"
        if not task.is_file() or digest(task) != LANDMARKER_SHA256:
            raise ValueError("Face Landmarker ausente ou alterado; execute download-detector")
        verify(directory, [f"mean_{name}_224.mat" for name in ("face", "left", "right")])
        self.means = {name: loadmat(directory / f"mean_{name}_224.mat")["image_mean"].astype(np.float32)
                      for name in ("face", "left", "right")}
        if any(a.shape != (CROP_SIDE, CROP_SIDE, 3) or not np.isfinite(a).all() for a in self.means.values()):
            raise ValueError("Médias incompatíveis")
        self.resizer = CropResizer(directory, super_resolution or SuperResolution())
        self.mp = mp
        self.detector = mp.tasks.vision.FaceLandmarker.create_from_options(
            mp.tasks.vision.FaceLandmarkerOptions(
                base_options=mp.tasks.BaseOptions(model_asset_path=str(task)),
                running_mode=mp.tasks.vision.RunningMode.IMAGE, num_faces=2))

    def close(self):
        self.detector.close()

    def prepare(self, image):
        result = self.detector.detect(self.mp.Image(image_format=self.mp.ImageFormat.SRGB,
                                                    data=cv2.cvtColor(image, cv2.COLOR_BGR2RGB)))
        if len(result.face_landmarks) != 1:
            raise DetectionFailure("no_face" if not result.face_landmarks else "multiple_faces")
        height, width = image.shape[:2]
        landmarks = result.face_landmarks[0][:FACE_LANDMARK_COUNT]
        points = np.array([[p.x * width, p.y * height] for p in landmarks])
        if len(points) != FACE_LANDMARK_COUNT or not np.isfinite(points).all():
            raise DetectionFailure("invalid_landmarks")
        # Anatomical left appears on the right in the upright, unmirrored image.
        boxes = {"face": square(points, 1.1),
                 "left": square(points[[362, 385, 387, 263, 373, 380]], 1.8),
                 "right": square(points[[33, 160, 158, 133, 153, 144]], 1.8)}
        crops = {name: self.resizer.resize(name, crop(image, box)) for name, box in boxes.items()}
        inputs = {name: (value.astype(np.float32) - self.means[name]).transpose(2, 0, 1)[None].copy()
                  for name, value in crops.items()}
        inputs["grid"] = face_grid(boxes["face"], width, height)
        return inputs, boxes, crops
