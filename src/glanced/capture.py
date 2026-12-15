"""Which capture backend Glanced uses.

`v4l2` is the direct path: a UVC camera whose /dev/video node hands OpenCV
decoded frames. `libcamera` is for the MIPI cameras whose kernel nodes only
expose raw Bayer (Intel IPU6/IPU7 laptops, Apple Silicon under Asahi), where
libcamera's software ISP is what actually produces a picture.

An explicit device always wins; a /dev/video* path selects the V4L2 backend,
`libcamera` or `libcamera:<index-or-id>` selects libcamera. With no device
chosen, libcamera is preferred only when the default V4L2 node is an Intel
IPU capture node — those raw-Bayer nodes open but never deliver a frame to
OpenCV, while a UVC camera behind a plain node is better served by the
direct V4L2 path it already works through. Everywhere else the first V4L2
capture node remains the default, and `$GLANCE_DEVICE=libcamera` still
forces libcamera.
"""

from __future__ import annotations

import os
from functools import lru_cache

from . import v4l2

LIBCAMERA = "libcamera"


@lru_cache(maxsize=1)
def libcamera_devices() -> tuple[str, ...]:
    """Camera ids libcamera can operate, cached for the lifetime of the process."""
    try:
        from .libcamera_capture import cameras
    except Exception:
        return ()
    try:
        return tuple(cameras())
    except Exception:
        return ()


def is_libcamera(device: str) -> bool:
    return device == LIBCAMERA or device.startswith(LIBCAMERA + ":")


def resolve(device: str | None = None) -> str:
    """An explicit device, else `$GLANCE_DEVICE`, else the best default."""
    if device:
        return device
    configured = os.environ.get("GLANCE_DEVICE", "").strip()
    if configured:
        return configured
    default = v4l2.default_device()
    if libcamera_devices() and v4l2.is_ipu_capture(default):
        return LIBCAMERA
    return default
