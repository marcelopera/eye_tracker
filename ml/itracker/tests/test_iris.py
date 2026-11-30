import cv2
import numpy as np
import pytest

from iris import EYELIDS, IRIS_LANDMARKS, IrisDetector


def eye_points(name, origin, *, aperture_height=24):
    points = np.zeros((478, 2))
    center = np.array([40, 32])
    contour = np.array([[13, 0], [0, 13], [-13, 0], [0, -13]])
    points[IRIS_LANDMARKS[name]] = np.vstack((center, center + contour)) + origin
    angles = np.linspace(0, 2 * np.pi, len(EYELIDS[name]), endpoint=False)
    points[EYELIDS[name]] = np.column_stack((33 * np.cos(angles), aperture_height * np.sin(angles))) + center + origin
    return points


@pytest.mark.parametrize('name', ['left', 'right'])
def test_refinement_uses_outer_iris_edge_in_native_crop_coordinates(name):
    eye = np.full((64, 80, 3), 205, dtype=np.uint8)
    cv2.ellipse(eye, (42, 31), (13, 11), 18, 0, 360, (75, 75, 75), -1)
    cv2.circle(eye, (42, 31), 4, (20, 20, 20), -1)
    origin = [135, 82]
    result = IrisDetector().detect(name, eye, eye_points(name, origin), origin)

    assert result['mediapipe'] == {'center_px': [40, 32], 'radius_px': 13}
    assert result['refined']['center_px'] == pytest.approx([42, 31], abs=1)
    assert sorted(result['refined']['diameters_px']) == pytest.approx([22, 26], abs=2)


def test_missing_edges_use_mediapipe_and_closed_eye_has_no_measurement():
    eye = np.full((64, 80, 3), 140, dtype=np.uint8)
    detector = IrisDetector()
    origin = [0, 0]
    result = detector.detect('left', eye, eye_points('left', origin), origin)

    assert result == {'mediapipe': {'center_px': [40, 32], 'radius_px': 13}, 'refined': None}
    assert detector.detect('left', eye, eye_points('left', origin, aperture_height=0), origin) is None


def test_eyelid_edges_cannot_supply_an_iris_contour():
    eye = np.full((64, 80, 3), 205, dtype=np.uint8)
    points = eye_points('left', [0, 0], aperture_height=5)
    cv2.fillPoly(eye, [np.rint(points[EYELIDS['left']]).astype(np.int32)], (75, 75, 75))

    result = IrisDetector().detect('left', eye, points, [0, 0])
    assert result['refined'] is None
