<p align="center">
  <img src="logo.png" alt="Glance logo" width="96">
</p>

<h1 align="center">glance-linux</h1>

Face unlock for Linux, with the liveness detection that face-unlock on Linux
usually doesn't have.

![The lock screen's face unlock indicator and the Glance bar panel](<image (online-video-cutter.com).gif>)

A reimplementation of the liveness model from
[Glance](https://github.com/jonnyoo/glance) (macOS, MIT) around a PAM-based
unlock path. Not a port of the app — none of the Swift is portable — but the
part of Glance with real substance is: the five-cue liveness model that tells a
face from a photograph.

## Install

```bash
curl -fsSL https://www.glancelinux.website/install.sh | bash
```

That adds the plugin, installs the daemon with every package pinned by
SHA-256, then sets up the service, PAM and lock screen -- one password prompt.
Run it again to update.

Then click the Glance icon in the top bar and choose **Glance panel → Enroll**:
your face, and a passphrase you choose.

To take it all back out:

```bash
curl -fsSL https://www.glancelinux.website/uninstall.sh | bash
```

It removes `pam_glance` from the lock-screen PAM stacks before deleting the
module (so no stack is left naming a missing one), restores the stock lock
screen, stops and deletes the service, removes the plugin, and deletes
`~/.local/share/glance` -- daemon, models, and your encrypted enrollment. It
asks once before touching anything.

## Why

[Howdy](https://github.com/boltgolt/howdy) already does face unlock on Arch. Its
well-known weakness is that it has essentially no liveness detection, so a
printed photo can unlock it. That is exactly the gap this fills.

The other half is that **Linux is a better platform for this than macOS**.
Glance's own README carries the caveat that *"macOS has no API that lets a
third-party app authorize a login, so Glance unlocks by typing your stored
password on the lock screen."* Linux has PAM. So this project:

- stores **no password** anywhere,
- injects **no keystrokes**,
- needs **no accessibility/input-injection permission**,
- and authorizes the session directly, through the same interface `sudo` and
  `hyprlock` already use.

That removes the single most sensitive secret in the macOS design.

### It is still not FaceID

A webcam sees a flat 2D image; an iPhone builds a 3D depth map. The liveness
cues here defeat a printed photo and a photo on a phone screen with reasonable
confidence. They do **not** reliably defeat a video of you. This is a
convenience feature, not a security upgrade.

Two guard rails come with that. Five failed scans in a row with a face in
view lock face unlock out for five minutes, so a looping hands-free lock
screen is not a free brute-force surface (`--max-failures`, `--lockout`). And
`SECURITY.md` spells out the trust boundary: the daemon runs as your user, so
code already running as you could subvert it — the same boundary Howdy and
the shell's own lock have, but one you should read before relying on it.

## Status

| Piece | State |
|---|---|
| Liveness model (`src/glanced/liveness/`) | **Complete, ported, tested** |
| Geometry / homography | Complete |
| Enrollment store (AES-256-GCM) | Complete |
| Alignment + ArcFace embedding | Complete |
| Camera capture, landmarking, scan loop | Complete |
| Daemon: sockets, arming, status | Complete, tested |
| `glancectl` (enroll, arm, authenticate, status, live, selftest) | Complete |
| Guided enrollment (`glanced/poses.py`, `--gui` tick ring) | Complete — five directions, after the macOS onboarding sweep |
| `pam_glance` + `glancectl setup-pam` | Complete — see `pam/README.md` |
| Attention mode (`attention.sock`, `glancectl attention`) | Complete, tested — head pose for the desktop, see below |
| Omarchy plugin (`plugin/`) | Bar widget + panel — see `plugin/README.md` |
| Lock screen indicator (`patches/omarchy-lock-faceid/`) | Face ID-style capsule with a live camera view — a patch to Omarchy's lock plugin, applied by `glancectl setup-lock` and re-applied after `omarchy update` by a post-update hook |

## Install by hand

What the installer does, step by step: from PyPI, into a venv built from
`packaging/glanced-0.4.0.lock`. That file pins every package in the dependency set -- all 30, `glanced` itself included
-- to one exact version and one exact SHA-256, and pip runs in hash-checking
mode over the whole of it, so a substituted artifact fails the install instead
of silently replacing the code the daemon runs. Wiring the lock screen
compiles a small PAM module, so `base-devel` and `pam` need to be there --
`setup` says so if they are not.

```bash
python -m venv ~/.local/share/glance
~/.local/share/glance/bin/pip install --require-hashes -r packaging/glanced-0.4.0.lock
~/.local/share/glance/bin/glancectl setup   # models, service, PAM, lock indicator
omarchy plugin add https://github.com/ayandexyz/omarchy-glance.git --enable
```

The lock is generated for CPython 3.14, which is what Omarchy ships. Locks
written with `tools/mklock.py` cover x86_64 and aarch64 in one file: each
package is pinned to one version and to the hash of every Linux wheel of it
that 3.14 can install on either architecture, and a package only one of them
needs (MediaPipe) carries a `platform_machine` marker. It resolves each
architecture with uv, so markers are evaluated for the target rather than for
the machine running it:

```bash
tools/mklock.py make -r 'glanced[runtime,gui]==X.Y.Z' -c packaging/glanced-<previous>.lock \
    -o packaging/glanced-X.Y.Z.lock        # -c keeps the previous versions where it can
tools/mklock.py verify packaging/glanced-X.Y.Z.lock   # every hash PyPI's, no wheel missing
```

On Linux aarch64 (Apple Silicon Macs under Asahi Linux, ARM laptops)
MediaPipe has no wheel, so it is not installed there and the landmarker runs
the same BlazeFace and Face Mesh networks on onnxruntime instead
(`glanced/landmarker_onnx.py`, measured against MediaPipe's own output in
`tests/test_landmarker_onnx.py`). `fetch-model` picks the matching files by
itself; `GLANCE_LANDMARKER=onnx` tries that backend on x86_64 too.

`pipx install 'glanced[runtime,gui]'` is still a perfectly ordinary way to
install this, and puts `glancectl` on your PATH. It resolves the dependency
floors below to whatever is newest that day, though, so two people running the
same command do not necessarily get the same code. The lock exists because the
Omarchy plugin executes `glancectl` for privileged setup steps, and a
reviewable install should be one that reproduces. For the same reason the
plugin no longer discovers a pipx venv on its own: install that way and you
point its **glancectl path** setting at the binary yourself, which is a choice
you can see rather than one made for you.

Then click the bar icon and **Enroll**, and `omarchy-restart-shell` to load the
indicator. `setup` asks for your password once and does what `install-service`,
`setup-pam` and `setup-lock` do separately; run those instead if you want to
watch each one. Enrolling is not part of it: it needs your face in front of the
camera and a passphrase you choose.

The `gui` extra is PySide6, for the enrollment window: a camera preview that
guides the sweep. Leave it out and nothing breaks -- `glancectl status`
reports the window as unavailable and the plugin's **Enroll** button runs the
enrollment in a terminal instead -- but the window is the better version of
that step.

`install-service` fetches the models if they are missing and writes the same
unit `packaging/install.sh` does, pointed at the `glancectl` that is running
it, so it works from pipx, a venv or a checkout. It also links that `glancectl` into
`~/.local/bin` (or `$XDG_BIN_HOME`), so the venv's binary answers at a prompt;
an existing `glancectl` there that is not a link to it is left alone. `--no-fetch` skips the
download; `--remove` takes the whole thing back out.

An AUR package is written and waiting in `packaging/aur/` — the PKGBUILD and
the release runbook — for when there is an account to publish it from. It
carries the daemon, the PAM module and both models, so it will be one command
and no download.

The package deliberately does not touch `/etc/pam.d` itself. Changing how the
machine authenticates you belongs to a command you run and watch, not to an
unattended pacman transaction editing files that belong to hyprland and
omarchy.

## Setup from source

For hacking on it, or to run the tests:

```bash
python -m venv .venv && .venv/bin/pip install -e '.[runtime,gui,dev]'
.venv/bin/python -m pytest                   # no camera needed
.venv/bin/glancectl fetch-model              # ~3MB landmarker + ~13MB ArcFace, sha256-pinned
.venv/bin/glancectl live --mode heavy        # liveness against your webcam, no unlock
```

On a machine whose default camera node is an Intel IPU6/IPU7 capture node,
the camera is libcamera: those MIPI cameras expose only raw Bayer nodes
under `/dev/video*`, and libcamera's software ISP is what turns those into
a picture. Everywhere else the camera is the first V4L2 node that captures
video, skipping hardware codecs and metadata nodes — a UVC webcam keeps
working exactly as it did before; on an Apple Silicon Mac under Asahi that
node is `/dev/video1`, because `/dev/video0` is the video decoder. Set
`GLANCE_DEVICE` (in the environment, or in the service with
`systemctl --user edit glanced`) or pass `--device` to pick another one:
`/dev/videoN` forces the V4L2 path, `libcamera` or `libcamera:<index-or-id>`
forces libcamera.

libcamera reaches glanced two ways, automatically: through its Python
bindings when the distro ships them, or through GStreamer's `libcamerasrc`
element (`gst-plugin-libcamera` on Arch, `gstreamer1.0-libcamera` on
Debian) when it does not — Arch's `libcamera` package, for instance, is
built without Python bindings, so on Arch the GStreamer element is the one
that drives an IPU camera.

A sensor mounted upside down on a machine whose kernel does not declare it
gets rotated frames. Write the clockwise correction — 0, 90, 180 or 270 — to
`~/.local/share/glance/camera-rotation` (`$GLANCE_ROTATE` overrides it) and
re-enroll. (The GStreamer transport defaults an IPU sensor to a half-turn
when nothing is configured, and only honours 0/180.)

Then the real thing:

```bash
packaging/install.sh                             # user service + plugin symlink
glancectl enroll --gui --name "$USER" --remember # guided sweep, sets the passphrase
glancectl authenticate                       # one full scan: recognition + liveness
glancectl setup-pam                          # wire the lock screen (sudo; keep a root shell open)
glancectl setup-lock                         # optional: the lock screen indicator + its post-update hook
omarchy plugin enable io.github.ayandexyz.glance          # the bar widget
```

Lock the screen, press Enter (shell lock: any character then Enter), look at
the camera. `pam/README.md` explains the two lock screens Omarchy has had, the
on-demand vs `--hands-free` choice, and how to undo it.

`glancectl setup-pam --sudo` goes one step further and lets a face authorize
`sudo` itself:

```
$ sudo -k && sudo true
Glance: look at the camera
Glance: face verified
```

That is a different trade from the lock screen, which only asks whether to let
you back into a session you already own. It is opt-in, it only ever answers a
real `sudo` conversation at a terminal, and anything it declines falls through
to your password — but it does put your face between a program that can run
`sudo` and root. Read [SECURITY.md](SECURITY.md) before you turn it on.

`enroll` walks you through five head directions — centre, then left, up,
right and down — and takes two samples at each, gated on the yaw and pitch the
landmarker reports rather than on you being asked nicely to move. That is what
makes ten rows cover five poses instead of ten near-copies of a frontal
capture. The macOS app sweeps nine, adding the diagonals; those ask for a
compound turn that is harder to explain and to hold, and a template already
covering both profiles and both chin extremes has the corners bracketed. `--gui` shows the sweep as a Face ID-style tick ring around a
mirrored camera disc, each direction lighting its sector as it lands; without
it the same sweep runs against a one-line terminal readout. `--no-guide` falls
back to the old five prompted captures, for a camera whose landmarker reports
no head pose at all. No frame is written in any of the three: the preview is
pixels on the way to the screen and nothing else.

`enroll` asks for a passphrase the first time; it encrypts the embeddings at
rest. The daemon starts *disarmed* and cannot scan until it has that
passphrase: either `glancectl arm` after each login, or `--remember`, which
stores it 0600 under `~/.local/share/glance/` so the daemon arms itself. That
is a convenience/at-rest trade-off you make explicitly.

`glancectl authenticate` sends exactly the request `pam_glance` sends, so the
whole unlock path can be exercised without touching PAM.

### What a plugin can and cannot do

The Omarchy plugin is QML and runs inside the shell; it can draw status and
run commands as you. It cannot install a PAM module, edit `/etc/pam.d`, or
ship a Python daemon. So "install the plugin and face unlock works" is not a
thing any marketplace plugin can deliver on its own. The intended shape is:

1. a package (AUR `glanced`) that installs `glancectl`, the daemon service,
   and `pam_glance.so`;
2. one `glancectl enroll` and one `glancectl setup-pam` (the sudo step);
3. the plugin, which shows the state, tells you which of those is missing,
   and offers arm, disarm and test-scan.

`glancectl selftest` is the counterpart of Glance's hidden Face Lab: it drives
the real decision logic against synthetic faces and prints every cue's reading
and fire count, with no camera involved. `glancectl live` does the same against
real frames.

## Attention mode

The daemon can also tell the desktop where you are looking. Connect to
`attention.sock` and it streams one JSON line per frame:

```json
{"schemaVersion": 1, "t": 1234.5, "state": "tracking", "present": true, "yaw": -12.4, "pitch": 3.1, "conf": 1.0}
```

`yaw` and `pitch` are degrees (yaw positive when your head turns to your
left, pitch positive when your chin comes down); `conf` is how far the face
is above the size the landmarker is trusted at. `state` is `starting`,
`tracking`, `paused` (an unlock scan has the camera) or `error` (it could not
be opened; the daemon retries). `glancectl attention` prints the stream.

This is what a blur shield — [omarchy-shy](https://github.com/ayandexyz/omarchy-shy),
the ShyGlass idea done without screen capture — or an idle inhibitor
subscribes to. Things that matter about it:

- **It is not auth mode.** Attention needs the landmarker and the pose it
  already computes, nothing else: no ArcFace, no template, no arming, no
  passphrase. It works on a daemon that has never been armed for a user who
  has never enrolled or touched `/etc/pam.d`.
- **It is a third socket, publish-only.** Nothing a client sends is read, so
  nothing on it can start or influence a scan. It emits *derived* values —
  angles and a bool — never frames, never landmarks. `src/glanced/attention.py`
  is short enough to check that claim in a minute.
- **The camera has one owner.** The tracker holds it only while a subscriber
  is connected — nothing listening, camera closed, LED off — and hands it
  over the moment a scan asks, taking it back when the scan ends. An auth
  request never waits on it for more than three seconds.
- **It is cheap.** Eight landmarker passes a second at 640×360, about 8% of
  one core on a laptop with the camera included. `--attention-fps` tunes it;
  `--no-attention` removes the socket entirely.
- **Clients fail open.** Only `tracking` says anything about where you are
  looking. A client covering the screen treats every other state, and
  silence, as "come down".

## The liveness model

Five cues, two roles, and deliberately **no overall liveness percentage**.

Upstream arrived at this after real-device testing killed an earlier design that
averaged ~11 signals into a weighted score: most were noise-limited at webcam
resolution, several actively *rewarded* the smooth motion of a hand holding up a
phone, and the resulting number wandered 30–80% on a live face while a phone
photo scored about the same. Only five cues separated a real face from a phone,
and each is individually decisive — which makes averaging exactly the wrong
combination rule.

**Deny cues** — evidence of a spoof. Either one firing fails the scan outright
and overrides any confirmation that already happened. A spoof tell does not get
outvoted.

| Cue | Fires when |
|---|---|
| Gloss/glare | One big flat specular blob (glass) rather than skin's small scattered shine |
| Device detected | A device-shaped rectangle overlaps the face |

**Confirm cues** — evidence of a real face. Any one is enough, and their
*absence is never a failure*: a live person can sit still and not blink for a
whole scan.

| Cue | Fires when |
|---|---|
| Flat vs 3D | Held-out nose points miss the best-fit homography — the face has depth |
| Depth/pose | Nose offset tracks head yaw at a magnitude only a real nose produces |
| Blink | Eye aspect ratio dipped and recovered |

`Light` runs the deny cues only — "confirmed unless proven wrong", which never
blocks a user who happens to sit still. `Heavy` also requires a confirm cue, and
can genuinely fail to unlock a motionless, unblinking live user. That cost is
pinned in a test so it is never mistaken for a regression.

## A bug found while porting

The depth/pose cue upstream gates on the Pearson correlation between nose offset
and `tan(yaw)`, documented as *"a genuinely positive relationship of the kind
only a nose sitting off the eye plane produces."*

That is not true of a plane viewed in perspective. Perspective projection does
not preserve midpoints, so a tilted photo's apparent eye midpoint does shift
relative to its nose. The shift is tiny — but correlation is scale-free and
cannot tell a tiny systematic drift from a large one. Measured against
`tests/synthetic.py`, a flat photo scores **1.00** at zero landmark noise and
**0.95** at 0.25px, both well over the 0.8 fire threshold. It only drops below
the threshold around 1px of jitter: the cue was relying on landmark noise to
hide the artifact.

The fix is a magnitude gate on the regression slope, which is the physical
quantity the cue is actually reasoning about — the nose's depth as a fraction of
the interocular distance. It is ~0.24 for a real nose and ~0.026 for a plane,
stable across 0–1px of noise, so the gate sits at 0.08. See
`MIN_NOSE_DEPTH_RATIO` in `liveness/scoring.py` and the regression tests.

This affects the macOS app too. Its Heavy mode can confirm a printed photo that
shows no glare and no device edge, whenever landmark jitter is low.

## Deviations from upstream

Each is documented at its own site; the significant ones:

- **Device bezel detection** is rebuilt on OpenCV contours. Upstream uses
  `VNDetectRectanglesRequest`, which has no Linux equivalent. Parameters carry
  over unchanged, but `minimum_edge_support` is an invented analogue of Vision's
  confidence and is the knob most likely to need retuning against real footage.
- **Landmark regions** come from MediaPipe FaceMesh index groups rather than
  Vision's named regions. Cross-frame correspondence is *guaranteed* here, which
  is strictly better than what upstream must defend against.
- **`MEDIAN_LINE` is narrowed** to the two midline points between the brow and
  lip lines. The probe set requires points geometrically inside the fit hull, so
  that leftover error reads as depth rather than extrapolation; Vision's
  forehead-to-chin median line violates that.
- **Eye aspect ratio** stays the bounding-box ratio even though MediaPipe would
  support the classic 6-point formula, because the 0.65 dip and 0.7 recovery
  thresholds were tuned against this definition.
- **No password, no keystroke injection** — see above.

## Architecture

```
src/glanced/   glanced        camera -> landmarks -> {ArcFace embed, liveness} -> verdict
                              camera -> landmarks -> head pose            (attention.sock)
pam/           pam_glance.so  talks to the daemon over a 0600 unix socket
plugin/        Omarchy QML    bar widget + panel: status, arm/disarm, test scan
```

Unlock lives in PAM, in `hyprlock`'s stack, and works whether or not the shell
is running. The plugin is a thin client over a **separate, lower-privilege
status socket** and is presentation only — it can never cause or influence an
unlock. Separate sockets rather than one with a role field, so a compromised
shell plugin cannot reach the auth verb at all. The attention socket is the
same idea one step further: it has no verbs at all.

> When wiring `pam_glance`, keep a root TTY open. A broken PAM stack locks you
> out of your own machine.

## Credit

- [Glance](https://github.com/jonnyoo/glance) — the liveness model and its
  tuning, MIT © Jonathan Zhou. See `NOTICE`.
- [InsightFace](https://github.com/deepinsight/insightface) — the ArcFace model.

## License

MIT
