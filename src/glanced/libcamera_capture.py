"""libcamera capture, for cameras the kernel's V4L2 nodes cannot feed.

The MIPI cameras behind Intel's IPU6/IPU7 (and the Apple ISP on Asahi) only
expose raw Bayer nodes under /dev/video*. The ISP that turns those into
pictures lives in libcamera's software path (Simple pipeline + SoftwareIsp),
not in the kernel driver. OpenCV's V4L2 backend opens such a node and then
never gets a frame, which is why enrollment used to stop with no captures.

This module gives `camera.Camera` the same grab/retrieve/release interface it
uses for `cv2.VideoCapture`, backed by libcamera's Python bindings.
`open_capture` is the entry point: it prefers those bindings, but several
distributions (Arch's `libcamera` package ships no Python bindings at all)
only offer libcamera to applications, so when the bindings are missing it
falls back to `GstLibcameraCapture`, which runs GStreamer's `libcamerasrc`
element in a subprocess and reads packed BGR frames off its stdout. The
two transports ask libcamera for their frames differently but make the
same promises to the caller about size and orientation.

One sharp edge: the SoftwareIsp in libcamera 0.7.x has a statistics bug on
these sensors. Asking for a size below half the sensor width makes it pick
the binned sensor mode and then abort the whole process on an out-of-range
histogram bin. `_capture_size` therefore keeps the request above that
threshold, and `retrieve` scales the result back down to the size the caller
asked for — attention still gets its 640-wide frames without resizing them
itself.
"""

from __future__ import annotations

import logging
import mmap
import os
import select
import shutil
import subprocess
import time
from typing import Optional, Sequence

import numpy as np

from . import paths, v4l2

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore[assignment]

log = logging.getLogger("glanced.libcamera_capture")

#: How long `grab()` waits for the next completed request before deciding
#: the camera has stopped delivering. Matches camera.STALL_TIMEOUT.
STALL_TIMEOUT = 5.0


def _rotation_setting() -> str:
    """The configured rotation as written, from `$GLANCE_ROTATE` or the file."""
    raw = os.environ.get("GLANCE_ROTATE", "").strip()
    if not raw:
        try:
            raw = paths.ROTATION_FILE.read_text().strip()
        except OSError:
            raw = ""
    return raw


def _parse_rotation(raw: str) -> Optional[int]:
    try:
        rotation = int(raw) % 360
    except ValueError:
        return None
    return rotation if rotation in (0, 90, 180, 270) else None


def _configured_rotation(lib, camera) -> int:
    """Degrees to turn a libcamera frame clockwise (0/90/180/270).

    `$GLANCE_ROTATE` wins, then `paths.ROTATION_FILE`, then the camera's own
    Rotation property. Some MIPI sensors are mounted upside down without the
    kernel driver declaring it (libcamera then reports Rotation = 0), so the
    last word has to be a setting the user can write.
    """
    raw = _rotation_setting()
    if raw:
        rotation = _parse_rotation(raw)
        if rotation is not None:
            return rotation
        log.warning("ignoring rotation %r (expected 0, 90, 180 or 270)", raw)
    try:
        return int(camera.properties.get(lib.properties.Rotation) or 0) % 360
    except Exception:
        return 0


def _gst_rotation(rotation_override: Optional[int]) -> int:
    """Rotation for the GStreamer transport, which has no camera object to
    ask. Same setting precedence as `_configured_rotation`, except the
    fallback: IPU sensors (the ov08x40 behind IPU6/IPU7 is the known case)
    are mounted upside down without declaring it, so they default to a
    half-turn instead of the camera property's 0. Only 0 and 180 are
    honoured here — a quarter turn would swap the frame's dimensions,
    which a fixed-size raw pipe cannot express.
    """
    if rotation_override is not None:
        if rotation_override in (0, 180):
            return rotation_override
        log.warning("GStreamer transport ignores rotation %r (expected 0 or 180)", rotation_override)
        return 0
    raw = _rotation_setting()
    if raw:
        rotation = _parse_rotation(raw)
        if rotation is not None:
            if rotation in (90, 270):
                log.warning("GStreamer transport ignores rotation %r (expected 0 or 180)", raw)
                return 0
            return rotation
        log.warning("ignoring rotation %r (expected 0, 90, 180 or 270)", raw)
    return 180 if v4l2.is_ipu_capture(v4l2.default_device()) else 0


def _libcamera():
    import libcamera

    return libcamera


def _bindings_available() -> bool:
    try:
        _libcamera()
    except Exception:
        return False
    return True


def _tool(name: str) -> Optional[str]:
    """A GStreamer tool by PATH, or in /usr/bin — the daemon and PAM paths
    run with minimal PATHs, and that is where every distro puts them."""
    found = shutil.which(name)
    if found:
        return found
    candidate = f"/usr/bin/{name}"
    return candidate if os.path.exists(candidate) else None


def _gstreamer_available() -> bool:
    """True when GStreamer's libcamera element can be driven."""
    inspect = _tool("gst-inspect-1.0")
    if inspect is None or _tool("gst-launch-1.0") is None:
        return False
    try:
        probe = subprocess.run(
            [inspect, "libcamerasrc"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def _gstreamer_cameras() -> list[str]:
    # The element enumerates libcamera's cameras itself; there is no id
    # to report back, only that a libcamera capture is possible at all.
    return ["gstreamer-libcamerasrc"] if _gstreamer_available() else []


def cameras() -> list[str]:
    """Ids of the cameras libcamera can operate, [] if it is unavailable.

    Without the Python bindings the GStreamer element may still be able
    to operate a camera (Arch's `libcamera` package is built without
    bindings but ships the element via `gst-plugin-libcamera`), so that
    counts too — one placeholder id, since the pipeline picks libcamera's
    first camera itself.
    """
    try:
        lib = _libcamera()
    except ImportError:
        return _gstreamer_cameras()
    try:
        found = [camera.id for camera in lib.CameraManager.singleton().cameras]
    except Exception:
        return []
    return found or _gstreamer_cameras()


def available() -> bool:
    return bool(cameras())


def open_capture(
    device: str = "libcamera",
    width: int = 1280,
    height: int = 720,
    fps: int = 30,
    rotation: Optional[int] = None,
):
    """Open a libcamera capture through whichever transport is installed:
    the Python bindings when they import, else GStreamer's libcamerasrc."""
    if _bindings_available():
        return LibcameraCapture(
            device=device, width=width, height=height, fps=fps, rotation=rotation
        ).open()
    return GstLibcameraCapture(
        device=device, width=width, height=height, fps=fps, rotation=rotation
    ).open()


def _pick_camera(lib, manager, device: str):
    found = list(manager.cameras)
    if not found:
        raise RuntimeError("libcamera reports no cameras")
    selector = device.split(":", 1)[1] if ":" in device else ""
    if not selector:
        return found[0]
    if selector.isdigit():
        index = int(selector)
        if index >= len(found):
            raise RuntimeError(f"libcamera has no camera {index} (found {len(found)})")
        return found[index]
    for camera in found:
        if camera.id == selector:
            return camera
    raise RuntimeError(f"libcamera has no camera {selector!r}")


def _capture_size(native: Sequence[int], width: int, height: int) -> tuple[int, int]:
    """A size libcamera can stream without tripping the SoftwareIsp abort.

    Requests at or above half the sensor width force the full (unbinned)
    sensor mode. `+ 16` keeps us clear of the exact boundary, which the
    pipeline rounds back down to the binned size.
    """
    native_w, native_h = int(native[0]), int(native[1])
    w, h = int(width or 0), int(height or 0)
    if w <= 0 or h <= 0:
        w, h = native_w, native_h
    floor = native_w // 2 + 16
    if w < floor:
        h = max(1, round(h * floor / w))
        w = floor
    if w >= native_w:
        return (native_w & ~1, native_h & ~1)
    return (max(2, w & ~1), max(2, h & ~1))


class LibcameraCapture:
    """The slice of `cv2.VideoCapture` that `camera.Camera` uses."""

    def __init__(
        self,
        device: str = "libcamera",
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        rotation: Optional[int] = None,
    ) -> None:
        self.device = device
        self._width = width
        self._height = height
        self._fps = fps
        self._rotation_override = rotation
        self._rotation = 0
        self._libcamera = None
        self._manager = None
        self._camera = None
        self._stream = None
        self._allocator = None
        self._buffers = []
        self._requests = []
        self._pending = None
        self._size = (0, 0)
        self._stride = 0
        self._format = ""
        self._opened = False
        self._acquired = False
        self._closing = False

    # -- cv2.VideoCapture surface -------------------------------------

    def isOpened(self) -> bool:  # noqa: N802 - OpenCV spelling
        return self._opened

    def set(self, prop, value) -> bool:  # noqa: N802 - OpenCV spelling
        # The size is chosen in open() from the sensor's native mode; the
        # other properties are hints a V4L2 driver would take and libcamera
        # negotiates itself.
        return True

    def grab(self) -> bool:
        if not self._opened or self._closing:
            return False
        self._requeue_pending()
        deadline = time.monotonic() + STALL_TIMEOUT
        while not self._closing:
            ready = self._manager.get_ready_requests()
            if ready:
                picked = None
                for request in ready:
                    if (
                        picked is None
                        and not self._closing
                        and request.status == self._libcamera.Request.Status.Complete
                    ):
                        picked = request
                    else:
                        self._requeue(request)
                if picked is not None:
                    self._pending = picked
                    return True
                deadline = time.monotonic() + STALL_TIMEOUT
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                select.select([self._manager.event_fd], [], [], min(0.02, remaining))
            except (OSError, ValueError):
                time.sleep(min(0.02, remaining))
        return False

    def retrieve(self) -> tuple[bool, Optional[np.ndarray]]:
        if self._pending is None:
            return False, None
        request, self._pending = self._pending, None
        try:
            frame = request.buffers[self._stream]
            plane = frame.planes[0]
            view, mapping = self._map_plane(plane)
            try:
                image = self._to_bgr(view)
                image = self._scale(image)
                if self._rotation:
                    image = self._rotate(image)
            finally:
                del view
                mapping.close()
        finally:
            self._requeue(request)
        return True, image

    def release(self) -> None:
        self._closing = True
        self._pending = None
        camera = self._camera
        if camera is not None:
            try:
                camera.stop()
            except Exception:
                pass
            if self._acquired:
                try:
                    camera.release()
                except Exception:
                    pass
        self._acquired = False
        self._opened = False
        self._camera = None
        self._stream = None
        self._requests = []
        self._buffers = []
        self._allocator = None

    # -- libcamera plumbing -------------------------------------------

    def open(self) -> "LibcameraCapture":
        if self._opened:
            return self
        lib = _libcamera()
        self._libcamera = lib
        manager = lib.CameraManager.singleton()
        self._manager = manager
        camera = _pick_camera(lib, manager, self.device)
        self._camera = camera
        camera.acquire()
        self._acquired = True
        self._rotation = (
            self._rotation_override
            if self._rotation_override is not None
            else _configured_rotation(lib, camera)
        )
        try:
            config = camera.generate_configuration([lib.StreamRole.Viewfinder])
            stream_config = config.at(0)
            native = (stream_config.size.width, stream_config.size.height)
            width, height = _capture_size(native, self._width, self._height)
            stream_config.size = lib.Size(width, height)
            stream_config.pixel_format = lib.formats.RGB888
            status = config.validate()
            if status == lib.CameraConfiguration.Status.Invalid:
                raise RuntimeError("libcamera rejected the capture configuration")
            stream_config = config.at(0)
            camera.configure(config)

            self._stream = stream_config.stream
            self._size = (stream_config.size.width, stream_config.size.height)
            self._stride = stream_config.stride
            self._format = str(stream_config.pixel_format)

            self._allocator = lib.FrameBufferAllocator(camera)
            self._allocator.allocate(self._stream)
            self._buffers = self._allocator.buffers(self._stream)
            self._requests = []
            for buffer in self._buffers:
                request = camera.create_request()
                request.add_buffer(self._stream, buffer)
                self._requests.append(request)

            camera.start()
            for request in self._requests:
                camera.queue_request(request)
            self._opened = True
            return self
        except Exception:
            if self._acquired:
                camera.release()
                self._acquired = False
            raise

    def _requeue(self, request) -> None:
        try:
            request.reuse()
            self._camera.queue_request(request)
        except Exception:
            # The camera is stopping, or the request was cancelled. Nothing
            # left to give back; the next start rebuilds its own requests.
            pass

    def _requeue_pending(self) -> None:
        if self._pending is not None:
            request, self._pending = self._pending, None
            self._requeue(request)

    def _map_plane(self, plane):
        """Map a FrameBuffer plane, returning (view, mmap object)."""
        if plane.offset % mmap.ALLOCATIONGRANULARITY == 0:
            mapping = mmap.mmap(plane.fd, plane.length, offset=plane.offset)
            view = np.frombuffer(mapping, dtype=np.uint8)
        else:  # offsets are page-aligned in practice; keep a safe path
            mapping = mmap.mmap(plane.fd, plane.offset + plane.length)
            whole = np.frombuffer(mapping, dtype=np.uint8)
            view = whole[plane.offset : plane.offset + plane.length]
        return view, mapping

    def _scale(self, image: np.ndarray) -> np.ndarray:
        """Deliver the size the caller asked for, within reason.

        The stream has to stay above half the sensor width (see the module
        docstring), but nothing downstream wants 1940x1090: attention asks
        for 640 so it can skip a resize, and enrollment's glare crop was
        designed around a 1280-wide frame. Never upscale.
        """
        if cv2 is None:
            return image
        width, height = self._width, self._height
        if width <= 0 or height <= 0:
            return image
        if self._rotation in (90, 270):
            # Scaling happens in sensor orientation, before the turn.
            width, height = height, width
        native_width, native_height = image.shape[1], image.shape[0]
        if width >= native_width or height >= native_height:
            return image
        return cv2.resize(image, (int(width), int(height)), interpolation=cv2.INTER_AREA)

    def _rotate(self, image: np.ndarray) -> np.ndarray:
        if cv2 is None:
            return image
        if self._rotation == 90:
            return cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
        if self._rotation == 180:
            return cv2.rotate(image, cv2.ROTATE_180)
        if self._rotation == 270:
            return cv2.rotate(image, cv2.ROTATE_90_COUNTERCLOCKWISE)
        return image

    def _to_bgr(self, raw: np.ndarray) -> np.ndarray:
        if cv2 is None:
            raise RuntimeError("opencv-python is required for capture")
        width, height = self._size
        stride = self._stride or width
        fmt = self._format.upper()
        available = len(raw)

        def rows(row_bytes: int) -> np.ndarray:
            need = stride * height
            if available < need:
                raise RuntimeError(
                    f"short {fmt} buffer: {available} < {need} bytes"
                )
            packed = raw[:need].reshape(height, stride)
            return packed[:, : row_bytes * width].reshape(height, width, row_bytes)

        if fmt in ("XRGB8888", "ARGB8888", "BGRX", "BGRA"):
            # libcamera names are word order; little-endian memory is BGRX.
            return np.ascontiguousarray(rows(4)[:, :, :3])
        if fmt in ("XBGR8888", "ABGR8888", "RGBX", "RGBA"):
            return np.ascontiguousarray(rows(4)[:, :, 2::-1])
        if fmt in ("RGB888", "RGB24"):
            return np.ascontiguousarray(rows(3)[:, :, ::-1])
        if fmt in ("BGR888", "BGR24"):
            return np.ascontiguousarray(rows(3))
        if fmt in ("YUYV", "YUY2"):
            return cv2.cvtColor(rows(2), cv2.COLOR_YUV2BGR_YUYV)
        if fmt == "UYVY":
            return cv2.cvtColor(rows(2), cv2.COLOR_YUV2BGR_UYVY)
        if fmt == "MJPEG":
            image = cv2.imdecode(raw, cv2.IMREAD_COLOR)
            if image is None:
                raise RuntimeError("could not decode a libcamera MJPEG frame")
            return image
        if fmt == "NV12":
            y_row = stride
            uv_row = stride
            need = y_row * height + uv_row * (height // 2)
            if available < need:
                raise RuntimeError(f"short NV12 buffer: {available} < {need} bytes")
            y = raw[: y_row * height].reshape(height, y_row)[:, :width]
            uv = raw[y_row * height : need].reshape(height // 2, uv_row)[:, :width]
            packed = np.empty((height + height // 2, width), dtype=np.uint8)
            packed[:height] = y
            packed[height:] = uv
            return cv2.cvtColor(packed, cv2.COLOR_YUV2BGR_NV12)
        raise RuntimeError(f"libcamera delivered unsupported format {self._format}")


# --- GStreamer transport (no Python bindings) -----------------------------


def _gst_capture_size(width: int, height: int) -> "tuple[tuple[int, int], bool]":
    """Where the GStreamer pipeline asks libcamera to capture, and whether
    to pin the output format to BGRx.

    Unlike the bindings path there is no negotiated stream configuration
    to read the sensor's native size back from, so the full-mode rule
    from `_capture_size` cannot be computed — expertise has to stand in
    for it. On IPU the ov08x40's full stream is 3848x2176, and any smaller
    request risks the binned mode that aborts SoftwareIsp (see the module
    docstring); `$GLANCE_LIBCAMERA_CAPTURE=WxH` overrides for other
    sensors. The software ISP only offers RGBA-family output on IPU, so
    BGRx is pinned there to keep negotiation off formats the sensor path
    only pretends to support.
    """
    override = os.environ.get("GLANCE_LIBCAMERA_CAPTURE", "").strip().lower()
    if override:
        try:
            capture_w, capture_h = (int(part) for part in override.split("x", 1))
            return (capture_w, capture_h), False
        except ValueError:
            log.warning("ignoring malformed GLANCE_LIBCAMERA_CAPTURE=%r", override)
    if v4l2.is_ipu_capture(v4l2.default_device()):
        return (3848, 2176), True
    return (int(width), int(height)), False


def _gst_pipeline(width: int, height: int, fps: int) -> "list[str]":
    """A gst-launch pipeline producing packed BGR frames on stdout: one
    frame is exactly `width*height*3` bytes, terminated by `fdsink`."""
    (capture_w, capture_h), force_bgrx = _gst_capture_size(width, height)
    capture_caps = f"video/x-raw,width={capture_w},height={capture_h},framerate={fps}/1"
    if force_bgrx:
        capture_caps += ",format=BGRx"
    return [
        _tool("gst-launch-1.0") or "gst-launch-1.0", "-q",
        "libcamerasrc", "!",
        capture_caps, "!",
        "videorate", "!", f"video/x-raw,framerate={fps}/1", "!",
        "videoscale", "!", f"video/x-raw,width={width},height={height},format=BGRx", "!",
        "videoconvert", "!", f"video/x-raw,width={width},height={height},format=BGR", "!",
        "fdsink", "fd=1", "sync=false",
    ]


class GstLibcameraCapture:
    """The slice of `cv2.VideoCapture` that `camera.Camera` uses, over a
    gst-launch subprocess. `grab` reads one packed frame off the child's
    stdout — that read is also what drains the pipe, so a consumer that
    falls behind drops frames in the pipeline instead of deadlocking on
    a full pipe buffer.
    """

    def __init__(
        self,
        device: str = "libcamera",
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        rotation: Optional[int] = None,
    ) -> None:
        # `device` (libcamera:<index-or-id>) is not honoured here: the
        # element has a camera-name property, but mapping an index onto
        # it would mean enumerating libcamera's cameras from a second
        # process. With one MIPI camera — the only machines that need
        # this transport — its first camera is the camera.
        self.device = device
        self._width = width
        self._height = height
        self._fps = fps
        self._rotation_override = rotation
        self._rotation = 0
        self._process: Optional[subprocess.Popen] = None
        self._pending: Optional[bytes] = None
        self._opened = False

    def isOpened(self) -> bool:  # noqa: N802 - OpenCV spelling
        return self._opened

    def set(self, prop, value) -> bool:  # noqa: N802 - OpenCV spelling
        # Size and rate are pipeline properties fixed at construction,
        # like `LibcameraCapture`.
        return True

    def open(self) -> "GstLibcameraCapture":
        if self._opened:
            return self
        if not _gstreamer_available():
            raise RuntimeError(
                "libcamera Python bindings are unavailable and GStreamer's "
                "libcamerasrc element was not found either (install e.g. "
                "gst-plugin-libcamera on Arch, gstreamer1.0-libcamera on Debian)"
            )
        self._rotation = _gst_rotation(self._rotation_override)
        self._opened = True
        return self

    def grab(self) -> bool:
        if not self._opened:
            return False
        if self._process is None and not self._start():
            return False
        assert self._process is not None and self._process.stdout is not None
        frame = self._process.stdout.read(self._width * self._height * 3)
        if frame is None or len(frame) < self._width * self._height * 3:
            return False
        self._pending = frame
        return True

    def retrieve(self) -> "tuple[bool, Optional[np.ndarray]]":
        if self._pending is None:
            return False, None
        image = np.frombuffer(self._pending, dtype=np.uint8).reshape(
            self._height, self._width, 3
        )
        if self._rotation == 180:
            image = image[::-1, ::-1]
        self._pending = None
        return True, np.ascontiguousarray(image)

    def release(self) -> None:
        process, self._process = self._process, None
        self._pending = None
        self._opened = False
        if process is None:
            return
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        if process.stdout is not None:
            process.stdout.close()

    def _start(self) -> bool:
        pipeline = _gst_pipeline(self._width, self._height, self._fps)
        env = dict(os.environ)
        # The pipeline's INFO chatter (per-30-frame debayer benchmarks)
        # would drown out enrollment prompts and the daemon's journal;
        # warnings stay. Numeric, because "*:Warning" is silently
        # ignored by libcamera versions that accept a plain number here.
        env.setdefault("LIBCAMERA_LOG_LEVELS", "2")
        log.info("opening camera via GStreamer/libcamera: %s", " ".join(pipeline))
        try:
            # stderr is deliberately not inherited. A launcher that
            # detaches the enrollment process — the shell panel's
            # `setsid --fork` wrapper is the case that bites — exits and
            # closes its stderr pipe seconds later; a gst-launch
            # inheriting that fd then dies by SIGPIPE on libcamera's
            # first log line, before a single frame is delivered, and
            # enrollment from the panel can never capture anything.
            # DEVNULL loses libcamera's diagnostics (run the same
            # gst-launch pipeline by hand to see them); a dead pipe must
            # not be able to kill capture.
            self._process = subprocess.Popen(
                pipeline, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
            )
        except OSError as error:
            log.warning("could not start libcamera capture: %s", error)
            return False
        return True
