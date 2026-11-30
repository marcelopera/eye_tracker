import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from analysis import Timeline, calibrate, evaluate, screen_point, stimulus_point
from config import ProcessingConfig, SuperResolution
from model_assets import SUPER_RESOLUTION_MODELS
from preprocess import CropResizer, crop, face_grid, DetectionFailure


def config(**values):
    return ProcessingConfig.model_validate({"schema_version": 1, "capture": {"rotation_degrees": 0, "mirrored": False}, **values})


def sync(**values):
    return {"method": "synthetic measured anchors", "evidence": "test only", "event_clock": "test_clock",
            "anchors": [{"camera_ns": t, "event_ns": 1000000000000000 + t * 1.00001} for t in (0, 1000000000, 2000000000)],
            "measurement_error_ms": .1, "max_error_ms": .2,
            "presented_frames": [{"event_ns": 1000000000000000, "media_time_ms": 40, "duration_ms": 20}], **values}


def test_timeline_uses_bounded_measured_mapping_and_presented_frames():
    timeline = Timeline(config(synchronization=sync()).synchronization)
    assert timeline.report["status"] == "available"
    assert timeline.report["drift_ppm"] == pytest.approx(10, abs=.001)
    assert timeline.event_time(-1) is None
    assert timeline.event_time(2000000001) is None
    assert timeline.stimulus_time(timeline.event_time(10000000)) == (40, None)
    assert timeline.stimulus_time(timeline.event_time(50000000))[0] is None
    rejected = Timeline(config(synchronization=sync(measurement_error_ms=1)).synchronization)
    assert rejected.report["status"] == "rejected" and rejected.event_time(10) is None


def test_geometry_preserves_points_outside_video_and_non_square_physical_scale():
    g = config(geometry={"screen_width_px": 1000, "screen_height_px": 2000,
                        "screen_width_mm": 100, "screen_height_mm": 200,
                        "camera_x_mm": 50, "camera_y_mm": -5, "model_axes": [[1, 0], [0, -1]],
                        "measurement_evidence": "synthetic", "axes_evidence": "synthetic",
                        "stimulus_rect": [100, 500, 800, 1000], "stimulus_width_px": 1600, "stimulus_height_px": 1000}).geometry
    assert screen_point([0, -10.5], g) == [500, 1000]
    assert stimulus_point([500, 1000], g) == [800, 500]
    assert stimulus_point([-100, 100], g) == [-400, -400]


def test_calibration_never_fits_validation_targets():
    cfg = config(targets=[{"phase": "validation", "start_ns": 1, "end_ns": 2, "x_px": 10, "y_px": 20}],
                 calibration={"kernel": "linear", "C": 1000, "epsilon": 0, "gamma": 1, "min_samples": 3, "min_targets": 3})
    def rows(validation_target):
        result = [{"valid": True, "phase": "calibration", "features": [float(i), 0.], "target_px": [float(i * 10), float(i * 20)],
                   "screen_px": [0., 0.], "calibrated_screen_px": None} for i in range(3)]
        result.append({"valid": True, "phase": "validation", "features": [1., 0.], "target_px": validation_target, "target_start_ns": 1,
                       "screen_px": [0., 0.], "calibrated_screen_px": None})
        return result
    a, b = rows([10., 20.]), rows([9000., -8000.])
    assert calibrate(a, cfg)["status"] == "available"
    calibrate(b, cfg)
    assert a[-1]["calibrated_screen_px"] == b[-1]["calibrated_screen_px"]
    assert evaluate(a, cfg)["calibrated"]["mean_error_px"] < .1
    assert calibrate(a[:2], cfg)["reason"] == "insufficient_calibration"


def test_grid_matlab_rounding_row_order_and_repeated_edges():
    grid = face_grid([2, 4, 4, 6], 100, 100).reshape(25, 25)
    assert grid[1:3, 1:2].sum() == 2 and grid.sum() == 2
    image = np.arange(4 * 4 * 3, dtype=np.uint8).reshape(4, 4, 3)
    padded = crop(image, [-1, -1, 3, 3])
    assert np.array_equal(padded[0, 0], image[0, 0])
    assert np.array_equal(padded[2, 2], image[1, 1])
    with pytest.raises(DetectionFailure):
        crop(image, [10, 0, 2, 2])
    with pytest.raises(ValidationError):
        config(targets=[{"phase": "validation", "start_ns": 1, "end_ns": 1, "x_px": 0, "y_px": 0}])


def test_preprocessing_keeps_bgr_scale_nchw_and_anatomical_eye_order(tmp_path):
    from types import SimpleNamespace
    from preprocess import Preprocessor
    points = [SimpleNamespace(x=.1, y=.1) for _ in range(468)]
    points[1] = SimpleNamespace(x=.9, y=.9)
    for indices, center in (([362,385,387,263,373,380], .75), ([33,160,158,133,153,144], .25)):
        for i,index in enumerate(indices):
            points[index] = SimpleNamespace(x=center + (i%2)*.1, y=.4 + (i%3)*.02)
    processor = Preprocessor.__new__(Preprocessor)
    processor.resizer = CropResizer(tmp_path, SuperResolution())
    processor.mp = SimpleNamespace(Image=lambda **kwargs: kwargs, ImageFormat=SimpleNamespace(SRGB=1))
    processor.detector = SimpleNamespace(detect=lambda _: SimpleNamespace(face_landmarks=[points]))
    processor.means = {name: np.full((224,224,3), [1,2,3], dtype=np.float32) for name in ('face','left','right')}
    image = np.full((100,100,3), [11,22,33], dtype=np.uint8)
    inputs, boxes, _ = processor.prepare(image)
    for name in ('face','left','right'):
        assert inputs[name].dtype == np.float32 and inputs[name].shape == (1,3,224,224)
        np.testing.assert_array_equal(inputs[name][0,:,0,0], [10,20,30])
    assert boxes['left'][0] > boxes['right'][0]
    assert inputs['grid'].shape == (1,625)
    processor.detector = SimpleNamespace(detect=lambda _: SimpleNamespace(face_landmarks=[points,points]))
    with pytest.raises(DetectionFailure, match='multiple_faces'):
        processor.prepare(image)


@pytest.mark.parametrize('method', ['fsrcnn', 'espcn'])
@pytest.mark.parametrize('region, selected', [('eyes', {'left', 'right'}), ('face', {'face'}), ('all', {'face', 'left', 'right'})])
def test_super_resolution_uses_native_crops_in_selected_regions(tmp_path, monkeypatch, method, region, selected):
    from types import SimpleNamespace
    import preprocess

    calls = []
    source = np.arange(9 * 7 * 3, dtype=np.uint8).reshape(9, 7, 3)
    upscaled = np.full((18, 14, 3), [19, 81, 223], dtype=np.uint8)

    def upsample(image):
        np.testing.assert_array_equal(image, source)
        calls.append('upsample')
        return upscaled

    network = SimpleNamespace(readModel=lambda path: calls.append(path), setModel=lambda *args: calls.append(args), upsample=upsample)
    monkeypatch.setattr(cv2.dnn_superres, 'DnnSuperResImpl_create', lambda: network)
    monkeypatch.setattr(preprocess, 'verify', lambda directory, names: calls.append((directory, names)))
    resizer = CropResizer(tmp_path, SuperResolution(method=method, region=region))
    weights = SUPER_RESOLUTION_MODELS[method]
    assert calls == [(tmp_path, (weights,)), str(tmp_path / weights), (method, 2)]

    for name in ('left', 'right', 'face'):
        expected = cv2.resize(upscaled if name in selected else source, (224, 224), interpolation=cv2.INTER_LINEAR)
        np.testing.assert_array_equal(resizer.resize(name, source), expected)
    large = np.zeros((224, 224, 3), dtype=np.uint8)
    np.testing.assert_array_equal(resizer.resize(next(iter(selected)), large), large)
    assert calls[3:] == ['upsample'] * len(selected)


def test_bicubic_control_and_incompatible_weights(tmp_path):
    source = np.arange(9 * 7 * 3, dtype=np.uint8).reshape(9, 7, 3)
    resizer = CropResizer(tmp_path, SuperResolution(method='bicubic'))
    np.testing.assert_array_equal(resizer.resize('right', source), cv2.resize(source, (224, 224), interpolation=cv2.INTER_CUBIC))
    np.testing.assert_array_equal(resizer.resize('face', source), cv2.resize(source, (224, 224), interpolation=cv2.INTER_LINEAR))
    (tmp_path / SUPER_RESOLUTION_MODELS['fsrcnn']).write_bytes(b'invalid weights')
    with pytest.raises(ValueError, match='download-super-resolution'):
        CropResizer(tmp_path, SuperResolution(method='fsrcnn'))


def test_demo_cursor_suppresses_spikes_and_resets_at_missing_frames():
    from analysis import smooth_demonstration
    rows = [{'phase': 'stimulus', 'calibrated_stimulus_px': point, 'event_time_ns': i * 30_000_000}
            for i, point in enumerate(([10,20],[11,21],[9000,-1000],[12,22],None,[100,200]))]
    smooth_demonstration(rows)
    assert rows[2]['demo_stimulus_px']==[11,20]
    assert rows[4]['demo_stimulus_px'] is None
    assert rows[5]['demo_stimulus_px']==[100,200]


def test_demo_cursor_keeps_only_the_last_twenty_frames():
    from analysis import smooth_demonstration

    rows = [{'phase': 'stimulus', 'calibrated_stimulus_px': [i, 2*i], 'event_time_ns': i * 30_000_000}
            for i in range(21)]
    rows.append({'phase': 'validation', 'calibrated_stimulus_px': [21, 42]})
    rows.append({'phase': 'stimulus', 'calibrated_stimulus_px': [22, 44], 'event_time_ns': 660_000_000})
    smooth_demonstration(rows)
    assert rows[19]['demo_stimulus_px'] == [9.5, 19]
    assert rows[20]['demo_stimulus_px'] == [10.5, 21]
    assert rows[21]['demo_stimulus_px'] is None
    assert rows[22]['demo_stimulus_px'] == [22, 44]


def test_validation_requires_samples_for_every_target_window():
    targets = [{"phase": "validation", "start_ns": start, "end_ns": start + 5, "x_px": x, "y_px": 0}
               for start, x in [(0, 1), (10, 2), (20, 1)]]
    cfg = config(targets=targets, criteria={"max_mean_error_px": 10, "max_invalid_fraction": 0.25})

    def sample(start, x):
        return {"phase": "validation", "target_start_ns": start, "screen_px": [x, 0],
                "calibrated_screen_px": [x, 0]}

    rows = [sample(0, 1), sample(0, 1), sample(10, 5)]
    partial = evaluate(rows, cfg)["calibrated"]
    assert partial["mean_error_px"] == 1
    assert partial["mean_target_error_px"] == 1.5
    assert partial["evaluated_targets"] == 2 and partial["validation_targets"] == 3
    assert partial["targets"][2]["evaluated_frames"] == 0
    assert partial["criteria_passed"] is False

    rows.append(sample(20, 1))
    assert evaluate(rows, cfg)["calibrated"]["criteria_passed"] is True


def test_targets_must_use_different_positions_across_phases():
    with pytest.raises(ValidationError, match="posições distintas"):
        config(targets=[{"phase": phase, "start_ns": start, "end_ns": start + 1, "x_px": 10, "y_px": 10}
                        for phase, start in [("calibration", 0), ("validation", 2)]])


def test_demo_cursor_restarts_after_a_timestamp_gap_between_valid_frames():
    from analysis import smooth_demonstration
    rows = [{"phase": "stimulus", "event_time_ns": i * 33_000_000, "calibrated_stimulus_px": [0, 0]}
            for i in range(20)]
    rows.append({"phase": "stimulus", "event_time_ns": 3_000_000_000, "calibrated_stimulus_px": [100, 100]})
    smooth_demonstration(rows)
    assert rows[-1]["demo_stimulus_px"] == [100, 100]
