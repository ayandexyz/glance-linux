"""Face landmarker: MediaPipe's FaceLandmarker, or the same networks on onnxruntime.

The single place the face networks are touched. Everything downstream consumes
a plain (N, 2) pixel-space mesh plus a yaw, so swapping in SCRFD — or a model
with a real anti-spoof head — does not reach into the liveness code at all.

Two backends produce that:

* ``mediapipe`` — `MediaPipeLandmarker` below, MediaPipe's own
  FaceLandmarker. The default wherever MediaPipe is installed, which is
  x86_64: nothing changes there.
* ``onnx`` — `landmarker_onnx.OnnxLandmarker`, the same BlazeFace and Face
  Mesh V2 networks converted to ONNX, with MediaPipe's graph logic ported to
  numpy. The default where MediaPipe is not installed, which includes every
  Linux aarch64 machine: MediaPipe ships no wheel there.

``$GLANCE_LANDMARKER=mediapipe|onnx`` forces one. `create_landmarker()` is
what the scan pipeline and attention mode call.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

# `import mediapipe` drags in its audio tasks, which import sounddevice, which
# runs Pa_Initialize at import time. On a PipeWire system that opens a JACK
# client, whose realtime-priority request can get the whole process SIGKILLed
# before a single face is seen. Nothing here records audio, and MediaPipe
# treats sounddevice as optional, so make its import fail cleanly.
sys.modules.setdefault("sounddevice", None)

from . import models, paths
from .liveness.features import pitch_from_transformation_matrix, yaw_from_transformation_matrix

#: The five points ArcFace alignment expects, as FaceMesh indices:
#: left eye centre, right eye centre, nose tip, left mouth corner, right mouth
#: corner. Eye centres use the iris landmarks when the mesh carries them.
FIVE_POINT_INDICES = (468, 473, 1, 61, 291)
FIVE_POINT_FALLBACK = (33, 263, 1, 61, 291)


@dataclass
class DetectedFace:
    #: (N, 2) landmark mesh in top-left-origin pixel space.
    mesh: np.ndarray
    #: (x, y, w, h) in the same pixel space.
    bounding_box: tuple[float, float, float, float]
    yaw: Optional[float]
    #: Head pitch in radians. Only guided enrollment reads it; the liveness
    #: cues are yaw-driven and ignore it entirely.
    pitch: Optional[float] = None

    def five_points(self) -> Optional[np.ndarray]:
        indices = (
            FIVE_POINT_INDICES if len(self.mesh) > max(FIVE_POINT_INDICES) else FIVE_POINT_FALLBACK
        )
        if len(self.mesh) <= max(indices):
            return None
        return self.mesh[list(indices)]


BACKENDS = ("mediapipe", "onnx")


def mediapipe_available() -> bool:
    return importlib.util.find_spec("mediapipe") is not None


def backend() -> str:
    """Which landmarker runs: $GLANCE_LANDMARKER, else MediaPipe when it is
    installed, else onnxruntime."""
    forced = os.environ.get("GLANCE_LANDMARKER", "").strip().lower()
    if forced:
        if forced not in BACKENDS:
            raise ValueError(f"GLANCE_LANDMARKER={forced!r}: expected one of {', '.join(BACKENDS)}")
        return forced
    return "mediapipe" if mediapipe_available() else "onnx"


def create_landmarker(task_path: Optional[Path] = None, num_faces: int = 1, **kwargs):
    """The landmarker for `backend()`. `task_path` is MediaPipe's model
    bundle; the onnx backend finds its own networks (see `paths`)."""
    if backend() == "mediapipe":
        return MediaPipeLandmarker(task_path, num_faces)
    from .landmarker_onnx import OnnxLandmarker

    return OnnxLandmarker(None, num_faces, **kwargs)


class MediaPipeLandmarker:
    def __init__(self, task_path: Optional[Path] = None, num_faces: int = 1) -> None:
        # Where mediapipe pulls in TensorFlow's bundled protobuf (the Arch
        # packages do), loading it before onnxruntime aborts onnxruntime's
        # module init. Whichever loads first wins, so make it onnxruntime (#5).
        try:
            import onnxruntime  # noqa: F401
        except ImportError:
            pass
        from mediapipe.tasks.python import BaseOptions, vision

        self.task_path = Path(task_path or paths.landmarker_task())
        models.verify(self.task_path, models.LANDMARKER.sha256, "face_landmarker.task")
        base_kwargs = {"model_asset_path": str(self.task_path)}
        delegate = getattr(BaseOptions, "Delegate", None)
        if delegate is not None and hasattr(delegate, "CPU"):
            base_kwargs["delegate"] = delegate.CPU
        self._landmarker = vision.FaceLandmarker.create_from_options(
            vision.FaceLandmarkerOptions(
                base_options=BaseOptions(**base_kwargs),
                running_mode=vision.RunningMode.VIDEO,
                num_faces=num_faces,
                # The yaw the depth/pose and flat-vs-3D gates both depend on.
                output_facial_transformation_matrixes=True,
            )
        )

    def detect(self, frame_rgb: np.ndarray, timestamp_ms: int) -> Optional[DetectedFace]:
        import mediapipe as mp

        height, width = frame_rgb.shape[:2]
        image = mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(frame_rgb))
        result = self._landmarker.detect_for_video(image, timestamp_ms)
        if not result.face_landmarks:
            return None

        landmarks = result.face_landmarks[0]
        mesh = np.fromiter(
            (coord for lm in landmarks for coord in (lm.x * width, lm.y * height)),
            dtype=np.float64,
            count=len(landmarks) * 2,
        ).reshape(-1, 2)

        yaw = pitch = None
        matrices = getattr(result, "facial_transformation_matrixes", None)
        if matrices:
            matrix = np.asarray(matrices[0])
            yaw = yaw_from_transformation_matrix(matrix)
            pitch = pitch_from_transformation_matrix(matrix)

        x0, y0 = mesh.min(axis=0)
        x1, y1 = mesh.max(axis=0)
        return DetectedFace(
            mesh=mesh,
            bounding_box=(float(x0), float(y0), float(x1 - x0), float(y1 - y0)),
            yaw=yaw,
            pitch=pitch,
        )

    def close(self) -> None:
        self._landmarker.close()


#: The name scan.py and attention.py used before there were two backends.
Landmarker = create_landmarker
