# Running as a service

`vcam service` installs the stack as a long-running background service — no root required.

| Platform | Backend | Unit file |
|---|---|---|
| Linux | systemd (user session) | `~/.config/systemd/user/vcam.service` |
| macOS | launchd (LaunchAgent) | `~/Library/LaunchAgents/vcam.plist` |

```bash
# 1. Create a config if you don't have one yet
vcam init -s videos/cam1.mp4

# 2. Install and start immediately
vcam service install                  # uses ./cameras.yaml by default
vcam service install -c /abs/path/cameras.yaml   # explicit config

# 3. Day-to-day operations
vcam service status
vcam service stop
vcam service start
vcam service logs                     # streams the log (Ctrl-C to exit)
vcam service uninstall
```

The service runs `vcam run -c <absolute config>` and keeps it alive automatically
(restarts after crashes).  Put all camera options — ports, modes, codecs — in the
YAML file.

### Controlling streams without stopping the service

Install the optional server dependencies (for example, `uv tool install '.[control]'`
from this repository). Set `control: {enabled: true}` in the YAML **before**
starting the service. A controlled service may start with `cameras: []`: the client can add the first
stream without reinstalling the service. Without this opt-in, the service
does not open a control port.

`vcam service status` asks the OS about the service process. `vcam status`
asks the authenticated engine about its streams. An `engine stop` action stops
the streams but keeps the control endpoint available; `vcam service stop`
stops the process and the endpoint. Closing a client does neither.

Run local clients as the service user, with the same config and private control
state directory. The token is not embedded in the unit or plist. The service
needs read access to its media, and write access to the **directory** containing
the YAML for durable camera edits. See the [control API guide](control-api.md)
for remote clients and TLS.

## Linux notes

The service runs under your **user systemd** session (`systemctl --user`), so it
starts when you log in and stops when you log out.

On headless servers (a Jetson, CI boxes) you usually want it to survive
logout.  Enable lingering once:

```bash
sudo loginctl enable-linger $USER
```

Logs are written to the systemd journal:

```bash
journalctl --user -u vcam.service -f
```

## macOS notes

The LaunchAgent starts at login and is restarted automatically on crash.
Logs land in `~/Library/Logs/vcam-vcam.log` (or `vcam-<name>.log` for a custom
`--name`).

launchd does not use your shell's `PATH`, so an ffmpeg installed with Homebrew
(in `/opt/homebrew/bin`) is not found by the service. Add it to the plist,
then restart the service:

```xml
<key>EnvironmentVariables</key>
<dict>
  <key>PATH</key>
  <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
</dict>
```

```bash
vcam service stop && vcam service start
```

`vcam service install` rewrites the plist, so add the entry again after a
reinstall.

A service is its own responsible process for macOS privacy: the first listing
of a media root under Documents, Desktop or Downloads asks for access in the
name of its interpreter (`python3.14`), and that listing waits for the answer.
See [Media roots in protected folders on macOS](camera-model.md#media-roots-in-protected-folders-on-macos).

## Distribution notes

The recommended install method is via [uv](https://docs.astral.sh/uv/) or
[pipx](https://pipx.pypa.io/), both of which produce a standalone vcam executable
that the service unit can reference by absolute path:

```bash
uv tool install .            # installs vcam into its own isolated env
# or
pipx install .

vcam service install
```

No `.deb` package or Homebrew formula is provided.
