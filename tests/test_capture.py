"""Backend selection: an explicit device, `$GLANCE_DEVICE`, libcamera, then
the first V4L2 node that captures video."""

from __future__ import annotations

import sys
import types

import pytest

from glanced import capture, v4l2


@pytest.fixture(autouse=True)
def _fresh_probe(monkeypatch):
    monkeypatch.delenv("GLANCE_DEVICE", raising=False)
    probe = capture.libcamera_devices
    probe.cache_clear()
    yield
    probe.cache_clear()


def test_an_explicit_device_is_never_second_guessed(monkeypatch):
    monkeypatch.setenv("GLANCE_DEVICE", "/dev/video7")
    monkeypatch.setattr(capture, "libcamera_devices", lambda: ("cam",))
    assert capture.resolve("/dev/video3") == "/dev/video3"
    assert capture.resolve("libcamera:0") == "libcamera:0"


def test_glance_device_beats_the_libcamera_probe(monkeypatch):
    monkeypatch.setenv("GLANCE_DEVICE", "/dev/video2")
    monkeypatch.setattr(capture, "libcamera_devices", lambda: ("cam",))
    assert capture.resolve() == "/dev/video2"


def test_libcamera_is_preferred_when_it_sees_a_camera(monkeypatch):
    monkeypatch.setattr(capture, "libcamera_devices", lambda: ("\\_SB_.LNK1",))
    monkeypatch.setattr(v4l2, "default_device", lambda: "/dev/video0")
    monkeypatch.setattr(v4l2, "is_ipu_capture", lambda device: True)
    assert capture.resolve() == "libcamera"


def test_libcamera_is_not_preferred_over_a_working_v4l2_camera(monkeypatch):
    # A UVC webcam works perfectly well through V4L2 today; libcamera
    # merely being able to see it (or another camera) must not move the
    # default off the node that already works.
    monkeypatch.setattr(capture, "libcamera_devices", lambda: ("cam",))
    monkeypatch.setattr(v4l2, "default_device", lambda: "/dev/video0")
    monkeypatch.setattr(v4l2, "is_ipu_capture", lambda device: False)
    assert capture.resolve() == "/dev/video0"


def test_v4l2_is_the_fallback_when_libcamera_sees_nothing(monkeypatch):
    monkeypatch.setattr(capture, "libcamera_devices", lambda: ())
    monkeypatch.setattr(v4l2, "default_device", lambda: "/dev/video0")
    assert capture.resolve() == "/dev/video0"


@pytest.mark.parametrize("device", ["libcamera", "libcamera:1", "libcamera:\\_SB_.LNK1"])
def test_libcamera_devices_are_recognised(device):
    assert capture.is_libcamera(device)


@pytest.mark.parametrize("device", ["/dev/video0", "libcamera2", "", "Libcamera"])
def test_other_devices_are_not_libcamera(device):
    assert not capture.is_libcamera(device)


def test_a_missing_python_binding_is_not_an_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "glanced.libcamera_capture", None)
    assert capture.libcamera_devices() == ()


def test_a_probe_that_raises_is_not_an_error(monkeypatch):
    broken = types.ModuleType("glanced.libcamera_capture")

    def cameras():
        raise RuntimeError("the camera manager died")

    broken.cameras = cameras
    monkeypatch.setitem(sys.modules, "glanced.libcamera_capture", broken)
    assert capture.libcamera_devices() == ()
