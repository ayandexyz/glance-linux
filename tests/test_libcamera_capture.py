"""The libcamera backend's size and format arithmetic, without a camera."""

from __future__ import annotations

import numpy as np
import pytest

pytest.importorskip("cv2")

from glanced import paths, v4l2  # noqa: E402
from glanced import libcamera_capture as lc  # noqa: E402
from glanced.libcamera_capture import (  # noqa: E402
    GstLibcameraCapture,
    LibcameraCapture,
    _capture_size,
    _configured_rotation,
    _gst_capture_size,
    _gst_pipeline,
    _gst_rotation,
)


class _FakeLib:
    class properties:
        Rotation = "Rotation"


class _FakeCamera:
    def __init__(self, rotation):
        self.properties = {"Rotation": rotation}


def test_the_size_floor_clears_the_software_isp_abort():
    # Below half the sensor width libcamera picks the binned mode and the
    # SoftwareIsp asserts on an out-of-range histogram bin; 1280x720 is such
    # a request.
    assert _capture_size((3856, 2176), 1280, 720) == (1944, 1094)


def test_a_size_above_the_floor_is_kept():
    # 1944x1094 is what a 1280x720 request is widened to (and what libcamera
    # then negotiates down to 1940x1090).
    assert _capture_size((3856, 2176), 1944, 1094) == (1944, 1094)


def test_no_size_means_the_native_mode():
    assert _capture_size((3856, 2176), 0, 0) == (3856, 2176)


def test_an_oversized_request_is_clamped_to_the_sensor():
    assert _capture_size((3856, 2176), 4000, 3000) == (3856, 2176)


def test_odd_sizes_are_rounded_down():
    assert _capture_size((3856, 2176), 1951, 1091) == (1950, 1090)


def _capture(fmt, width, height, stride):
    capture = LibcameraCapture()
    capture._size = (width, height)
    capture._stride = stride
    capture._format = fmt
    return capture


def test_xrgb8888_is_bgrx_in_memory_with_a_padded_stride():
    # Two pixels over a 12-byte row: 8 used, 4 of stride padding.
    raw = np.array(
        [
            10, 20, 30, 0, 11, 21, 31, 0, 99, 99, 99, 99,
            40, 50, 60, 0, 41, 51, 61, 0, 99, 99, 99, 99,
        ],
        dtype=np.uint8,
    )
    image = _capture("XRGB8888", 2, 2, 12)._to_bgr(raw)
    assert image.shape == (2, 2, 3)
    assert image.tolist() == [
        [[10, 20, 30], [11, 21, 31]],
        [[40, 50, 60], [41, 51, 61]],
    ]


def test_rgb888_is_reversed_into_bgr():
    raw = np.array(
        [
            1, 2, 3, 4, 5, 6, 0, 0,
            7, 8, 9, 10, 11, 12, 0, 0,
        ],
        dtype=np.uint8,
    )
    image = _capture("RGB888", 2, 2, 8)._to_bgr(raw)
    assert image.tolist() == [
        [[3, 2, 1], [6, 5, 4]],
        [[9, 8, 7], [12, 11, 10]],
    ]


def test_a_short_buffer_is_an_error():
    raw = np.zeros(6, dtype=np.uint8)
    with pytest.raises(RuntimeError, match="short"):
        _capture("RGB888", 2, 2, 8)._to_bgr(raw)


def test_rotation_180_turns_the_picture_round():
    image = np.arange(4 * 2 * 3, dtype=np.uint8).reshape(2, 4, 3)
    capture = _capture("BGR888", 4, 2, 12)
    capture._rotation = 180
    assert np.array_equal(capture._rotate(image), image[::-1, ::-1])


def test_rotation_90_swaps_the_sides():
    image = np.zeros((2, 4, 3), dtype=np.uint8)
    capture = _capture("BGR888", 4, 2, 12)
    capture._rotation = 90
    assert capture._rotate(image).shape == (4, 2, 3)


def test_the_frame_is_scaled_to_the_requested_size():
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    assert LibcameraCapture(width=100, height=50)._scale(image).shape == (50, 100, 3)


def test_the_request_is_never_upscaled():
    image = np.zeros((50, 100, 3), dtype=np.uint8)
    assert LibcameraCapture(width=200, height=100)._scale(image) is image


def test_a_sideways_sensor_scales_before_turning():
    image = np.zeros((200, 400, 3), dtype=np.uint8)
    capture = LibcameraCapture(width=100, height=50)
    capture._rotation = 90
    # The delivered frame comes out 100x50, so the pre-turn scale is 50x100.
    assert capture._scale(image).shape == (100, 50, 3)


def test_glance_rotate_is_read_first(tmp_path, monkeypatch):
    monkeypatch.setenv("GLANCE_ROTATE", "90")
    monkeypatch.setattr(paths, "ROTATION_FILE", tmp_path / "missing")
    assert _configured_rotation(_FakeLib, _FakeCamera(180)) == 90


def test_the_rotation_file_is_the_second_choice(tmp_path, monkeypatch):
    monkeypatch.delenv("GLANCE_ROTATE", raising=False)
    target = tmp_path / "camera-rotation"
    target.write_text("180\n")
    monkeypatch.setattr(paths, "ROTATION_FILE", target)
    assert _configured_rotation(_FakeLib, _FakeCamera(0)) == 180


def test_an_invalid_rotation_falls_back_to_the_camera_property(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.delenv("GLANCE_ROTATE", raising=False)
    target = tmp_path / "camera-rotation"
    target.write_text("45\n")
    monkeypatch.setattr(paths, "ROTATION_FILE", target)
    assert _configured_rotation(_FakeLib, _FakeCamera(270)) == 270
    assert "ignoring rotation" in caplog.text


# --- GStreamer transport (distros without Python bindings, e.g. Arch) ----


def _fake_ipu(monkeypatch, is_ipu):
    monkeypatch.delenv("GLANCE_LIBCAMERA_CAPTURE", raising=False)
    monkeypatch.setattr(v4l2, "default_device", lambda: "/dev/video0")
    monkeypatch.setattr(v4l2, "is_ipu_capture", lambda device: is_ipu)


def test_gst_capture_size_on_ipu_forces_the_full_sensor_mode(monkeypatch):
    # Asking libcamerasrc for 1280x720 would select the ov08x40's broken
    # binned mode; the transport captures at the full stream size and
    # the pipeline scales down, pinning BGRx on the way.
    _fake_ipu(monkeypatch, True)
    assert _gst_capture_size(1280, 720) == ((3848, 2176), True)


def test_gst_capture_size_off_ipu_is_the_requested_size(monkeypatch):
    _fake_ipu(monkeypatch, False)
    assert _gst_capture_size(1280, 720) == ((1280, 720), False)


def test_gst_capture_size_env_override_wins(monkeypatch):
    _fake_ipu(monkeypatch, True)
    monkeypatch.setenv("GLANCE_LIBCAMERA_CAPTURE", "1920x1080")
    assert _gst_capture_size(1280, 720) == ((1920, 1080), False)


def test_gst_pipeline_scales_and_converts_to_packed_bgr(monkeypatch):
    _fake_ipu(monkeypatch, True)
    joined = " ".join(_gst_pipeline(1280, 720, 30))
    assert "width=3848,height=2176" in joined
    assert "format=BGRx" in joined
    assert "video/x-raw,width=1280,height=720,format=BGR" in joined
    assert joined.endswith("fdsink fd=1 sync=false")


def test_gst_rotation_defaults_to_a_half_turn_on_ipu(monkeypatch, tmp_path):
    monkeypatch.delenv("GLANCE_ROTATE", raising=False)
    monkeypatch.setattr(paths, "ROTATION_FILE", tmp_path / "missing")
    _fake_ipu(monkeypatch, True)
    assert _gst_rotation(None) == 180
    _fake_ipu(monkeypatch, False)
    assert _gst_rotation(None) == 0


def test_gst_rotation_setting_and_override_win(monkeypatch, tmp_path):
    _fake_ipu(monkeypatch, False)
    monkeypatch.setattr(paths, "ROTATION_FILE", tmp_path / "missing")
    monkeypatch.setenv("GLANCE_ROTATE", "180")
    assert _gst_rotation(None) == 180
    # A quarter turn would swap the frame size; the raw pipe cannot say
    # so, and the transport declines rather than lie about dimensions.
    monkeypatch.setenv("GLANCE_ROTATE", "90")
    assert _gst_rotation(None) == 0
    assert _gst_rotation(180) == 180
    assert _gst_rotation(270) == 0


def test_gst_retrieve_turns_a_half_turn(monkeypatch):
    capture = GstLibcameraCapture(width=2, height=1)
    capture._rotation = 180
    capture._pending = bytes([1, 2, 3, 4, 5, 6])
    ok, image = capture.retrieve()
    assert ok
    assert image.tolist() == [[[4, 5, 6], [1, 2, 3]]]


def test_cameras_falls_back_to_gstreamer_without_bindings(monkeypatch):
    def no_bindings():
        raise ImportError("No module named 'libcamera'")

    monkeypatch.setattr(lc, "_libcamera", no_bindings)
    monkeypatch.setattr(lc, "_gstreamer_available", lambda: True)
    assert lc.cameras() == ["gstreamer-libcamerasrc"]
    monkeypatch.setattr(lc, "_gstreamer_available", lambda: False)
    assert lc.cameras() == []


def test_open_capture_uses_gstreamer_when_bindings_are_missing(monkeypatch):
    monkeypatch.setattr(lc, "_bindings_available", lambda: False)
    monkeypatch.setattr(lc, "_gstreamer_available", lambda: True)
    capture = lc.open_capture("libcamera", width=640, height=480, fps=30)
    assert isinstance(capture, GstLibcameraCapture)
    capture.release()


def test_open_capture_without_either_transport_says_so(monkeypatch):
    monkeypatch.setattr(lc, "_bindings_available", lambda: False)
    monkeypatch.setattr(lc, "_gstreamer_available", lambda: False)
    with pytest.raises(RuntimeError, match="libcamerasrc"):
        lc.open_capture("libcamera", width=640, height=480, fps=30)


def test_gst_start_sends_stderr_to_devnull_not_the_parent(monkeypatch):
    # A launcher that detaches enrollment (the panel's setsid wrapper)
    # exits and closes its stderr pipe; a gst-launch inheriting that fd
    # dies by SIGPIPE on libcamera's first log line and delivers no
    # frames. The child's stderr must not be the parent's.
    seen = {}

    class FakeProcess:
        stdout = None

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        seen.update(kwargs)
        return FakeProcess()

    monkeypatch.setattr(lc.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(lc, "_gst_pipeline", lambda width, height, fps: ["gst-launch-1.0"])
    capture = GstLibcameraCapture(width=640, height=480)
    assert capture._start()
    assert seen["stdout"] == lc.subprocess.PIPE
    assert seen["stderr"] == lc.subprocess.DEVNULL
