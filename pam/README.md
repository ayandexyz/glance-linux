# pam_glance

The PAM half of the unlock path. It connects to your running `glanced` over
the auth socket in `$XDG_RUNTIME_DIR/glance/` and turns the daemon's verdict
into a PAM result. All of the vision, liveness and recognition is in the
daemon; this module does none of it.

## The short version

```bash
glancectl setup-pam            # builds + installs the module if needed, edits the lock stacks (sudo)
glancectl setup-pam --sudo     # ... and lets a face authorize sudo as well
glancectl setup-pam --remove   # undo
```

**Keep a root shell open in another terminal while you test.** A broken PAM
stack can lock you out. Every file `setup-pam` touches gets a
`.glance-backup` beside it.

## Where it goes

The module refuses to run for any account other than the one the calling
process runs as, and refuses entirely in a setuid context. So by default it
cannot be made to authorize `sudo`, `su`, or a login manager; it exists for
the lock screen, where the process is already you and the only question is
whether to let you back in.

Omarchy has two lock screens, and `setup-pam` handles both:

| Lock screen | PAM file | How a scan is triggered |
|---|---|---|
| Omarchy shell lock (Quickshell, `omarchy system lock`) | `/etc/pam.d/omarchy-lock-password` | type any character, press Enter (the shell drops an empty password before PAM sees it) |
| Omarchy shell lock, `--hands-free` | `/etc/pam.d/omarchy-lock-fingerprint` | automatically, the moment the screen locks, and again after every fingerprint timeout |
| hyprlock | `/etc/pam.d/hyprlock` | press Enter; set `ignore_empty_input = false` in `~/.config/hypr/hyprlock.conf` so an empty Enter counts |

`sufficient` means a face success ends the stack; any failure drops through to
the password (or fingerprint) exactly as before.

### On demand vs hands-free

The default is on demand: the camera only runs when you press Enter. That is
Howdy's model and the one that is kind to your camera LED and battery.

`--hands-free` puts the module ahead of `pam_fprintd.so` in the shell's
fingerprint stack, because that is the stack the shell starts *by itself* when
it locks and retries until it succeeds. You get a face scan with no keypress —
and the camera cycling for as long as the screen stays locked, alternating
with the 30-second fingerprint wait. It needs an enrolled fingerprint, since
that is what makes the shell run the stack at all.

The right long-term answer is a dedicated face PAM context in Omarchy's lock,
the way it has one for fingerprint. That is an upstream change to
`shell/plugins/lock/Service.qml`, not something a plugin can do.

### A fresh Omarchy

If `/etc/pam.d/omarchy-lock-password` does not exist yet, the shell lock
cannot lock at all (`omarchy-shell lock status` shows `"passwordPam":false`).
`setup-pam` runs Omarchy's own `omarchy-apply-lock` first, which creates it.

## `sudo`, if you want it

`--sudo` adds the module to `/etc/pam.d/sudo`, where a face can stand in for
the password:

```
$ sudo -k && sudo true
Glance: look at the camera
Glance: face verified
```

**It is off by default, and it is a different trade from the lock screen.**
The lock screen only asks whether to let you back into a session you already
own. `sudo` hands over root, and the daemon that decides is running as you:
it will say yes to a face it recognises. So any program that can run `sudo`
can, in principle, wait for you to walk past the camera. That is the bargain
Howdy makes, and it is why this is opt-in, and why it is spelled out in
[SECURITY.md](../SECURITY.md).

The module only allows it in a conversation that is really a `sudo`
conversation. Every one of these has to hold, or the module declines and the
stack carries on to the password:

| check | why |
|---|---|
| the PAM service is `sudo` | another service cannot borrow the sudo path |
| `/proc/self/comm` is `sudo` | the conversation is inside the sudo process, not something else wearing its name |
| there is a controlling terminal | a person is at a keyboard, not a cron job or a systemd service |
| `-n` / `--non-interactive` was not given | that flag means "never prompt me", and a scan is a question |

`sudoedit` is not covered: it asks for the `sudo` service under a different
program name, and the check refuses it. `su` is not covered either, and
neither is a login manager.

A failed scan — nobody in view, a face that does not match, a daemon that is
not running, a daemon that is disarmed, a lockout after five failed attempts
— falls through to the password exactly as before. `sudo -n` and script-driven
`sudo` are untouched: no terminal, no scan.

Without `prompt`, the scan starts the moment `sudo` asks. Add `prompt` to
the stack line to wait for an answer first:

```
auth       sufficient                  pam_glance.so allow_setuid prompt
```

`sudo` then shows `Glance: password or Enter to scan your face:`. Enter on
an empty line starts the scan; typing a password skips the camera and hands
it to `pam_unix`. A typed password no longer waits for the scan ahead of it.

That is the walk-past case in [SECURITY.md](../SECURITY.md) closed for
scripts: without `prompt` a script that runs `sudo` opens the camera and
collects a face that happens to be in view; with it, someone has to answer
the prompt first.

## Timing

Without `prompt`, a typed password waits for the face scan ahead of it. The daemon caps that:
no face in view for 3 seconds ends the scan (`--no-face-timeout`), and a scan
never runs longer than 8 seconds (`--scan-timeout`). In practice a recognised
face unlocks in about two seconds, before you would have finished typing.

## Options

| arg | meaning |
|---|---|
| `debug` | log why the module declined, to the auth log |
| `timeout=N` | seconds to wait for the daemon (default 20) |
| `allow_setuid` | allow a setuid context at all; see the sudo section above |
| `service=NAME` | the PAM service `allow_setuid` applies to (default: `sudo`) |
| `prompt` | ask before the scan: an empty Enter scans, a typed password goes to `pam_unix` |

## Build by hand

```bash
sudo pacman -S --needed pam base-devel
make -C pam && sudo make -C pam install   # -> /usr/lib/security/pam_glance.so
make -C pam test                          # the module's decision rules
```

## Check it without locking

```bash
glancectl authenticate            # the exact request the module sends
glancectl status                  # includes a "lock screen:" line
journalctl --user -u glanced -f   # what the daemon saw
journalctl -t omarchy-shell -f    # or hyprlock: what PAM said
```
