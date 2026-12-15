"""Where things live on disk.

Everything is under the XDG data directory by default, with one concession to
a source checkout: a `models/` directory next to `src/` is searched first, so
`glancectl live` works straight out of a clone without copying files around.

Every path can be overridden through the environment, which is also how the
tests and the plugin's harness point a daemon at a scratch directory.
"""

from __future__ import annotations

import os
from pathlib import Path

_REPO_MODELS = Path(__file__).resolve().parents[2] / "models"

#: Where a distribution package drops the models. Read-only and owned by the
#: package manager, so it is searched last: a user who runs `fetch-model`
#: anyway gets their own copy honoured over the system one.
SYSTEM_MODEL_DIR = Path(os.environ.get("GLANCE_SYSTEM_MODEL_DIR") or "/usr/share/glanced/models")

DATA_DIR = Path(os.environ.get("GLANCE_DATA_DIR") or Path(
    os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
) / "glance")

#: Where `glancectl fetch-model` writes, and the first place models are looked for.
MODEL_DIR = Path(os.environ.get("GLANCE_MODEL_DIR") or DATA_DIR / "models")

STORE_PATH = Path(os.environ.get("GLANCE_STORE") or DATA_DIR / "enrollment.bin")

#: Optional. Degrees to turn a libcamera frame clockwise (0/90/180/270). Some
#: MIPI sensors are mounted upside down without the kernel declaring it, so
#: libcamera reports Rotation = 0 and the correction has to be configured.
ROTATION_FILE = Path(os.environ.get("GLANCE_ROTATION_FILE") or DATA_DIR / "camera-rotation")

#: Optional. If present (0600), the daemon arms itself at startup with the
#: passphrase inside — the price of not having to run `glancectl arm` after
#: every login. Written only by `glancectl arm --remember`.
PASSPHRASE_FILE = Path(os.environ.get("GLANCE_PASSPHRASE_FILE") or DATA_DIR / "passphrase")

LANDMARKER_NAME = "face_landmarker.task"
ARCFACE_NAME = "arcface.onnx"
#: The onnxruntime backend's two networks (see `landmarker_onnx`).
FACE_DETECTOR_NAME = "face_detector.onnx"
FACE_MESH_NAME = "face_landmarks.onnx"


def find_model(name: str) -> Path:
    """First existing copy of `name`, else where it would be fetched to.

    The order is the order of intent: a model the user fetched themselves, then
    a source checkout's own, then whatever the system package installed.
    """
    for candidate in (MODEL_DIR / name, _REPO_MODELS / name, SYSTEM_MODEL_DIR / name):
        if candidate.exists():
            return candidate
    return MODEL_DIR / name


def landmarker_task() -> Path:
    return Path(os.environ.get("GLANCE_LANDMARKER_TASK") or find_model(LANDMARKER_NAME))


def face_detector_model() -> Path:
    return Path(os.environ.get("GLANCE_FACE_DETECTOR") or find_model(FACE_DETECTOR_NAME))


def face_mesh_model() -> Path:
    return Path(os.environ.get("GLANCE_FACE_MESH") or find_model(FACE_MESH_NAME))


def arcface_model() -> Path:
    return Path(os.environ.get("GLANCE_ARCFACE_MODEL") or find_model(ARCFACE_NAME))
