"""Parity & behavior tests for the optional Rust accelerator, region cache, and daemon prewarm."""

from __future__ import annotations

from dataclasses import replace
import threading
import time

import numpy as np
import pytest

from glanced import _fast, align
from glanced.daemon import Daemon
from glanced.liveness import bezel, frame, geometry, glare, planar
from glanced.store import EnrollmentStore
import synthetic
from synthetic import SyntheticConfig


def _require_native():
    if _fast.native() is None:
        pytest.skip("optional native extension _fast_native.so not built")


def test_disable_env_disables_native_extension(monkeypatch):
    monkeypatch.setenv("GLANCE_DISABLE_NATIVE", "1")
    assert _fast.native() is None


def test_homography_and_similarity_parity(monkeypatch):
    _require_native()
    rng = np.random.default_rng(1234)
    src = rng.uniform(10.0, 300.0, size=(20, 2))
    truth = np.array([[1.12, -0.08, 15.0], [0.07, 0.96, -9.0], [0.0003, -0.0002, 1.0]])
    homo = np.hstack([src, np.ones((len(src), 1))]) @ truth.T
    dst = homo[:, :2] / homo[:, 2:3]
    dst_noisy = dst.copy()
    dst_noisy[2] += np.array([80.0, -60.0])
    weights = rng.uniform(0.0, 2.0, size=20)
    weights[0] = 0.0

    h_fast = geometry.solve_homography(src, dst, weights)
    rh_fast = geometry.solve_robust_homography(src, dst_noisy)
    sim_fast = geometry.solve_similarity_transform(src[:5], align.ARCFACE_TEMPLATE)
    applied_fast = h_fast.apply(src)

    monkeypatch.setenv("GLANCE_DISABLE_NATIVE", "1")
    h_py = geometry.solve_homography(src, dst, weights)
    rh_py = geometry.solve_robust_homography(src, dst_noisy)
    sim_py = geometry.solve_similarity_transform(src[:5], align.ARCFACE_TEMPLATE)
    applied_py = h_py.apply(src)

    np.testing.assert_allclose(h_fast.m, h_py.m, rtol=1e-9, atol=1e-9)
    np.testing.assert_allclose(rh_fast.m, rh_py.m, rtol=1e-7, atol=1e-7)
    np.testing.assert_allclose(sim_fast, sim_py, rtol=1e-11, atol=1e-11)
    np.testing.assert_allclose(applied_fast, applied_py, rtol=1e-9, atol=1e-9)

    monkeypatch.delenv("GLANCE_DISABLE_NATIVE")
    collapsed = np.zeros((6, 2))
    assert geometry.solve_homography(collapsed, dst[:6]) is None
    assert geometry.solve_robust_homography(collapsed, dst[:6]) is None
    assert geometry.solve_homography(src[:3], dst[:3]) is None


@pytest.mark.parametrize("kind", ["live", "flat", "still"])
def test_planar_evaluate_parity_with_python(monkeypatch, kind):
    _require_native()
    if kind == "live":
        window = synthetic.live_face_window(frame_count=20, config=SyntheticConfig(noise_px=0.5))
    elif kind == "flat":
        window = synthetic.flat_photo_window(frame_count=20, config=SyntheticConfig(noise_px=0.5))
    else:
        window = synthetic.still_face_window(frame_count=15, config=SyntheticConfig(noise_px=0.5))

    fast_res = planar.evaluate(window)
    monkeypatch.setenv("GLANCE_DISABLE_NATIVE", "1")
    py_res = planar.evaluate(window)

    assert fast_res.valid_landmark_count == py_res.valid_landmark_count
    assert fast_res.pairs_analyzed == py_res.pairs_analyzed
    assert fast_res.rejected_pair_count == py_res.rejected_pair_count
    assert fast_res.planar_residual_score == pytest.approx(py_res.planar_residual_score, abs=1e-8)
    assert fast_res.planar_confidence == pytest.approx(py_res.planar_confidence, abs=1e-8)
    assert set(fast_res.diagnostic_ratios) == set(py_res.diagnostic_ratios)
    for key in fast_res.diagnostic_ratios:
        assert fast_res.diagnostic_ratios[key] == pytest.approx(py_res.diagnostic_ratios[key], abs=1e-8)


def test_glare_extract_parity_on_strided_crop(monkeypatch):
    _require_native()
    rng = np.random.default_rng(42)
    full = rng.integers(0, 256, size=(480, 640, 3), dtype=np.uint8)
    full[120:170, 200:260] = 250
    crop = full[80:300, 150:410]
    assert not crop.flags["C_CONTIGUOUS"]

    fast_g = glare.extract(crop)
    monkeypatch.setenv("GLANCE_DISABLE_NATIVE", "1")
    py_g = glare.extract(crop)

    assert fast_g is not None and py_g is not None
    assert fast_g.crop_pixel_width == py_g.crop_pixel_width
    assert fast_g.specular_fraction == pytest.approx(py_g.specular_fraction, abs=1e-12)
    assert fast_g.specular_cluster_ratio == pytest.approx(py_g.specular_cluster_ratio, abs=1e-12)


def test_bezel_quad_helpers_parity(monkeypatch):
    _require_native()
    quad = np.array([[50.0, 40.0], [250.0, 42.0], [248.0, 190.0], [49.0, 188.0]])
    edges = np.zeros((240, 320), dtype=np.uint8)
    edges[40:44, 50:250] = 255
    edges[188:192, 49:249] = 255

    ok_fast = bezel._corner_angles_ok(quad, 30.0)
    sup_fast = bezel._edge_support(quad, edges)
    monkeypatch.setenv("GLANCE_DISABLE_NATIVE", "1")
    ok_py = bezel._corner_angles_ok(quad, 30.0)
    sup_py = bezel._edge_support(quad, edges)

    assert ok_fast is ok_py is True
    assert sup_fast == pytest.approx(sup_py, abs=1e-12)


def test_liveness_frame_region_cache_invalidates_on_replace():
    p1 = frame.LandmarkPoint(10.0, 20.0, frame.LandmarkRegion.LEFT_EYE, 0)
    p2 = frame.LandmarkPoint(30.0, 40.0, frame.LandmarkRegion.LEFT_EYE, 0)
    lf1 = frame.LivenessFrame(timestamp=1.0, landmarks=(p1,))
    np.testing.assert_allclose(lf1.points_of(frame.LandmarkRegion.LEFT_EYE), [[10.0, 20.0]])
    lf2 = replace(lf1, landmarks=(p2,))
    np.testing.assert_allclose(lf2.points_of(frame.LandmarkRegion.LEFT_EYE), [[30.0, 40.0]])


def test_daemon_prewarm_initializes_processor_when_armed(tmp_path):
    built = threading.Event()
    calls = []

    class FakeProcessor:
        def close(self):
            pass

    def factory():
        calls.append(time.monotonic())
        built.set()
        return FakeProcessor()

    daemon = Daemon(
        device="/dev/null",
        store_path=tmp_path / "enrollment.bin",
        processor_factory=factory,
        attention=False,
        prewarm=True,
    )
    daemon.store = EnrollmentStore()
    daemon.session.unlock()
    daemon._prewarm_processor()
    assert built.is_set()
    assert len(calls) == 1
    # Subsequent _get_processor returns the prewarmed instance without rebuilding.
    proc = daemon._get_processor()
    assert isinstance(proc, FakeProcessor)
    assert len(calls) == 1
