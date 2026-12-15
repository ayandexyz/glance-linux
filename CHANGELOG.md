# Changelog

## Unreleased

### Added
- Camera capture through libcamera, for machines whose `/dev/video*` nodes are
  raw Bayer and need the ISP libcamera carries: the Intel IPU6/IPU7 laptop
  cameras, and other MIPI sensors behind a software ISP. `src/glanced/capture.py`
  picks libcamera on IPU machines (and leaves a working V4L2/UVC camera on
  the direct path); `/dev/videoN` still forces the V4L2 path, while
  `libcamera` or `libcamera:<index-or-id>` forces libcamera.
  `src/glanced/libcamera_capture.py` gives the reader thread the same
  grab/retrieve surface as `cv2.VideoCapture`, asks for a size above half
  the sensor width (below it, libcamera 0.7's SoftwareIsp aborts on a
  histogram assertion), scales the result back to the size the caller
  asked for, and rotates frames by `$GLANCE_ROTATE` or
  `~/.local/share/glance/camera-rotation` for sensors mounted upside down
  without a declared rotation. It drives libcamera through the Python
  bindings when they are installed, and through GStreamer's `libcamerasrc`
  element when they are not (Arch builds libcamera without bindings), with
  the same full-mode capture and scale-down in the pipeline.
- `glancectl enroll` now says "the camera delivered no frames" instead of
  crashing in `np.stack([])` when a node opens but never streams.

### Fixed
- Enrolling from a launcher that detaches the process (the shell panel's
  `setsid --fork` wrapper) captured nothing: the launcher exits and closes
  its stderr pipe, and the GStreamer capture child inheriting that fd died
  by SIGPIPE on libcamera's first log line. The capture child now writes
  stderr to DEVNULL, and the enrollment window reports failure instead of
  a Done checkmark when the camera stops delivering frames mid-sweep.

## 0.4.0 — 2026-10-22

### Added
- `glanced` now runs on Linux aarch64, including Apple Silicon Macs under
  Asahi Linux. MediaPipe ships no aarch64 wheel, so the landmarker gained a
  second backend, `onnxruntime`, that runs the same two networks
  (`src/glanced/landmarker_onnx.py`): BlazeFace and Face Mesh V2, converted
  unchanged from TFLite to ONNX, with MediaPipe's graph logic ported to numpy
  rule for rule. MediaPipe stays the default wherever it's installed (every
  existing x86_64 install); `$GLANCE_LANDMARKER=mediapipe|onnx` forces one.
  The onnx backend's two model files are published as this repository's
  `models-v1` release and pinned by SHA-256 like everything else.
- The camera now drains frames on a reader thread instead of blocking on
  `grab()`, so a V4L2 driver that stops delivering when the consumer falls
  behind (the Apple ISP driver behind the FaceTime HD camera on Apple
  Silicon) no longer stalls a HEAVY liveness scan.
- The default capture device is found by asking each `/dev/videoN` what it
  is (`VIDIOC_QUERYCAP`) instead of assuming `/dev/video0`, which on Asahi is
  the `avd` hardware decoder, not the camera. `$GLANCE_DEVICE`/`--device`
  still override.
- Every model (`face_landmarker.task`, both ArcFace variants, and the two
  onnx networks) is now pinned to a SHA-256, verified on every load; a file
  that doesn't match is refused with a clear error instead of loaded.
  `fetch-model --from DIR` (or `$GLANCE_MODEL_SOURCE`) installs from a local
  copy for offline machines and packagers.
- `glancectl setup`/`install-service` link `glancectl` into `~/.local/bin`
  (or `$XDG_BIN_HOME`) for a locked install, so `glancectl enroll` works at a
  prompt without the venv on PATH.
- `setup-lock` now patches the Omarchy lock plugin the running shell actually
  loads (`$OMARCHY_PATH`, else the running quickshell process's own, else
  `/usr/share/omarchy`), not just the package-owned copy, fixing installs
  where the shell runs from a checkout.
- `tools/mklock.py` generates a lock with hashes for both x86_64 and
  aarch64 wheels, merging per-architecture resolutions from
  `uv pip compile --python-platform` with a `platform_machine` marker where
  they differ (e.g. `mediapipe`, x86_64 only). `verify` checks a lock against
  PyPI.

Thanks to Ike Kavas for the Apple Silicon / Asahi Linux port (#15).

## 0.3.9 — 2026-10-22

### Added
- The lock-screen scan starts by itself, and Enter on an empty password field
  also asks for it, on the 4.0.x diff set too — not just 4.5's. This was
  PR #14's auto-start feature, originally bundled only with the Omarchy 4.5
  rebase; it is now ported onto `diffs/4.0/` as well, so both baselines
  behave the same way instead of 4.0.x users still needing to type something
  before the camera opens. `omarchy-shell lock faceAutoStart off` turns it
  off on either version.

## 0.3.8 — 2026-10-22

### Fixed
- The lock-screen indicator no longer breaks the lock screen on an Omarchy
  version it wasn't rebased against. 0.3.7's `diffs/4.5/` patch depends on a
  `ShellIpc` QML type that doesn't exist before 4.5, so installing it on
  anything in the 4.0.x line failed the whole `omarchy.lock` service plugin to
  load — not just face unlock, the lock screen's own backend. `apply.sh` now
  ships one diff set per Omarchy baseline under `diffs/<version>/` and tries
  each against a scratch copy of the live files, keeping the first one where
  both diffs apply with zero rejected hunks, instead of assuming a version.
  4.0.3's pre-4.5-rebase diff set is back as `diffs/4.0/` alongside `diffs/4.5/`.
  An Omarchy too far from every shipped baseline is left on its own stock lock
  screen rather than getting wiring the running shell can't load; face unlock
  through PAM is unaffected either way.

## 0.3.7 — 2026-10-22

### Added
- `glancectl setup-pam --sudo` lets a face authorize `sudo`, so a privileged
  command can run without a password. The setuid path is opt-in and narrow: a
  stack has to ask for it by name (`allow_setuid`), the PAM service has to be
  `sudo`, the program talking to the module has to be `sudo` itself, there has
  to be a controlling terminal, and `-n` is refused. Anything the module
  declines falls through to the password. It is a different trade from the
  lock screen — it hands over root — and `SECURITY.md` says what it costs.

### Fixed
- The lock screen indicator is rebased onto Omarchy 4.5's lock plugin. The
  files it installs were written against 4.0.3, and installing them over a
  newer Omarchy replaced that version's lock plugin with the old one — the
  newer upstream's fingerprint handling, video wallpaper and DPMS work went
  with it. The diffs are regenerated against 4.5 as well, so "the wiring
  alone" is current.
- The face scan starts by itself, about a second after the screen locks,
  instead of waiting for a keypress. The shell lock only hands anything to
  PAM once its password field holds something, which made a face unlock read
  as "type your password, and then the camera checks" — the face was the
  second step instead of the first. It is one scan per lock, not a loop, and
  `omarchy-shell lock faceAutoStart off` turns it off.
- Enter on an empty password field asks for the scan. The field does not have
  to hold a password for the camera to open.

## 0.3.6 — 2026-10-20

### Security
- Recognition and liveness must now be satisfied by the same face. Both gates
  accumulated across a scan independently, so a photo of the owner could earn
  the match and a different, live person the liveness — in either order — and
  unlock. The scan now follows one subject: losing the face, a jump in its
  position, or an embedding that stops resembling the face it started as
  resets both gates, and only a frame that itself matches can unlock. The
  daemon computes an embedding every frame instead of stopping at the first
  match.

### Release
- Published only by `.github/workflows/release.yml`: built from the version
  tag with a hash-pinned toolchain (`packaging/build-requirements.lock`),
  uploaded through PyPI Trusted Publishing with attestations, and reproducible
  byte for byte from the tag. Workflow actions are pinned to commit SHAs.
- `build/` is no longer tracked: a stale copy of the package sat there, five
  modules behind `src/`.

## 0.3.5 — 2026-10-20

### Fixed
- Enrollment no longer dies silently: mediapipe is capped below 1.0, whose
  FaceLandmarker is SIGKILLed on construction (#1).
- Guided enrollment judges face size in native pixels. On a 1280-wide camera
  it asked for a face twice as large as intended and never advanced (#9, #7).
- The gloss/glare cue no longer denies every real face: scattered glare can now
  veto it, as the docstring always said (#10).
- `enroll --gui` no longer aborts in protobuf when mediapipe is built on
  TensorFlow: onnxruntime is loaded first (#5).
- mediapipe no longer initialises PortAudio on import, which on PipeWire could
  get the process killed before the camera opened (#6).

## 0.3.4 — 2026-09-23

### Fixed
- The post-update hook ships in the package too. `setup-lock` from a pip
  install applied the indicator and then had nothing to repair it, so the next
  `omarchy update` quietly took it away again — worse than never applying it,
  because the lock screen looks right until the day it does not.

## 0.3.3 — 2026-09-23

### Added
- **`glancectl setup`.** The service, the PAM wiring and the lock indicator in
  one command, behind a single password prompt. Enrolling stays separate: it
  needs a face in front of the camera and a passphrase you choose.
- The PAM module's source and the lock-screen patch ship inside the package,
  so `setup-pam` and `setup-lock` work from a `pip install` instead of only
  from a checkout or the AUR package. They were the two steps a PyPI install
  could not complete, and both failed by opening a terminal that closed again
  before anyone could read why. A test holds the packaged copies byte-identical
  to the canonical ones at the repository root.

### Fixed
- `setup-pam` says what to install when there is no compiler, rather than
  failing with a make traceback.

## 0.3.2 — 2026-09-22

### Added
- `glancectl status` reports `gui`: whether this install can open the
  enrollment window. The Omarchy plugin reads it to choose between the window
  and a terminal, so an install without the `gui` extra gets an **Enroll**
  button that works instead of one that raises ImportError. Checked with
  `find_spec`, so nothing imports Qt to answer it.

## 0.3.1 — 2026-09-22

### Added
- **`glancectl install-service`.** Writes and enables the `glanced` user
  unit without a source checkout, so a `pipx install glanced` is a working
  service and not just a binary. It generates the same unit
  `packaging/install.sh` installs — a test holds the two together — pointed
  at the absolute path of the `glancectl` running it, resolved through
  symlinks so a pipx upgrade cannot leave `ExecStart` dangling.
  `--remove` takes it back out, `--no-enable` writes the unit only.
  It also fetches the models first if they are missing, so installing
  the daemon is `pipx install` and this, rather than a third step
  whose absence only shows up later in the journal. `--no-fetch`
  skips that.

## 0.3.0 — 2026-09-22

### Added
- **Attention mode.** A third socket, `attention.sock`, streams head pose
  (`present`, `yaw`, `pitch`, `conf` — derived values, never frames or
  landmarks) to any connected client at `--attention-fps` (default 8). It
  uses the landmarker only — no ArcFace, no arming, no enrollment — so it
  works for anyone with a webcam. The camera is held only while someone is
  subscribed and is handed over to an unlock scan on request, so an auth
  request always has priority. `glancectl attention` prints the stream;
  `glancectl daemon --no-attention` turns the socket off. This is what
  `omarchy-attention` (a blur shield without screen capture) subscribes to.
- `Camera.frames(min_interval)` drops frames without decoding them, which is
  how attention runs the landmarker at 8 fps on a 30 fps camera.

## 0.2.0 — 2026-09-18

First release under `ayandexyz`. Everything below is relative to 0.1.1.

### Added
- **Lockout.** Five consecutive failed scans with a face in view put the
  daemon into a five-minute refusal (`Outcome.LOCKED_OUT`), so a hands-free
  lock screen cannot be used for unlimited attempts. Empty-room, camera-error
  and not-armed scans do not count. `glancectl daemon --max-failures`,
  `--lockout`; `failures` and `lockedOut` on the status socket.
- **`glancectl setup-lock`.** Applies the Face ID-style lock screen indicator
  and installs an Omarchy `post-update` hook that re-applies it after
  `omarchy update`, from the package's root-owned copy only. `--remove`
  restores the stock files and drops the hook.
- The status socket and `glancectl status` report whether the indicator is
  applied and whether the hook is installed; the bar panel shows it and offers
  `setup-lock` as the last setup step.
- `SECURITY.md` with the threat model, including the user-session trust
  boundary the daemon has today.
- CI: pytest, the PAM module build, the plugin's JS tests and a manifest
  check on every push.

### Changed
- Plugin id is `io.github.ayandexyz.glance`; repositories live under
  `github.com/ayandexyz`.
- `apply.sh` refreshes its `.orig` backup whenever the file it is replacing is
  not already patched, so a revert after an Omarchy update restores that
  update's stock file rather than an older one.
- The AUR package ships `patches/omarchy-lock-faceid/` and the hook under
  `/usr/share/glanced/`.

### Removed
- `public/fonts/` and `.vscode/` — artifacts of a malware injection into the
  0.1.x history (see commit history of `b335940`), which never belonged to
  this project. The history pushed to `ayandexyz` has them purged.

## 0.1.1

Liveness model, daemon, `glancectl`, `pam_glance`, guided enrollment, the
Omarchy bar widget and the lock screen indicator patch.
