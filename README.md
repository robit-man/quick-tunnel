# Quick Tunnel

## Install

Choose **Install** in [TTY](https://robit-man.github.io/tty/) or download a package from the [latest release](https://github.com/robit-man/quick-tunnel/releases/latest).

- **macOS (Apple silicon or Intel)** — Run the matching `.pkg` installer, also available inside the `.dmg`. The tray starts for the signed-in desktop user. Enable **Remote Login** in System Settings → General → Sharing for Browser Terminal and select which accounts may log in.
- **Windows (x64)** — Run the `.exe` installer. It starts the tray and registers it to run on sign-in by default. Browser Terminal uses a non-root user and OpenSSH in the default WSL 2 distribution. On Debian or Ubuntu in WSL, run `sudo apt install openssh-server python3-cryptography python3-websockets`, then `sudo service ssh start`. Use your WSL SSH username in TTY. The native SSH tunnel action targets the Windows OpenSSH server.
- **Debian / Ubuntu (x64 or ARM64)** — Run `sudo apt install ./quick-tunnel-<arch>.deb` to start the broker. The tray opens in an active desktop session, or on your next graphical sign-in. Enable your local SSH server for Browser Terminal. The package also upgrades older Debian and `setup.sh` installations. Existing Relay keys, qtty sessions, and account settings use the same storage. The installer archives files from a source installation under `/var/lib/cloudflared-quick-tunnel/source-install-backup`.

macOS apps are ad hoc signed, and macOS and Windows installers are unsigned. The release publishes SHA-256 checksums for each download.

### Install with npm

This command requires Node.js 22 or later.

```sh
npx --yes @robit/quick-tunnel install
```

The command selects the installer for your platform, verifies its SHA-256 checksum, and opens the normal system installer. A documentation-only npm wrapper release can pin an existing verified installer release; the download message identifies the actual installer version. On Debian and Ubuntu, it uses apt to upgrade an existing Quick Tunnel package in place.

### Headless install on Debian or Ubuntu

Run this one-liner on a systemd host as the non-root account that will own the Relay. It downloads and verifies the matching x64 or ARM64 package, installs OpenSSH, enables the system services, and writes only the Relay key to standard output.

```sh
( set -e; { sudo apt-get update; sudo apt-get install -y ca-certificates curl; tmp=$(mktemp -d); trap 'rm -rf -- "$tmp"' EXIT; chmod 755 "$tmp"; cd "$tmp"; release=https://github.com/robit-man/quick-tunnel/releases/latest/download; package=quick-tunnel-$(dpkg --print-architecture).deb; curl -fsSLO "$release/$package" -O "$release/SHA256SUMS"; sha256sum --check --ignore-missing SHA256SUMS; sudo apt-get install -y openssh-server "./$package"; sudo systemctl enable --now ssh.service cloudflared-quick-tunnel.service cloudflared-quick-tunnel-auto-update.timer; } >&2; cloudflared-quick-tunnelctl start --relay --json | python3 -c 'import json, sys; key = json.load(sys.stdin)["relay_key"]; print(key) if key else sys.exit("Relay is not ready")' )
```

The headless installer enables the release update timer. It verifies Debian updates against the published SHA-256 digest and installs them while sessions are connected. Saved qtty sessions can be reattached after the broker restarts. Existing headless installs older than v2.8.1 need one package upgrade to add the timer. For older Debian installations with the update timer enabled, the v2.12.2 bridge updates the updater first, then replaces the old package on the next check. The [compatibility feed](https://github.com/robit-man/cloudflared-quick-tunnel-tray) serves installations that still use the old repository URL.

The Debian package also works with an SSH-only login. Run `qtty` to manage a headless host.

Paste the key into TTY and sign in with your SSH account. With the same Unix account and Relay state, the key survives reboots and network moves. The host reconnects over outbound HTTPS WebSocket on TCP port 443. Keep the key private. [Open TTY](https://tty.pointblankllc.com/)

## Linux setup from source

```sh
curl -fsSL https://raw.githubusercontent.com/robit-man/quick-tunnel/main/setup.sh | sh
```

Run this from your desktop session. Setup installs dependencies on Debian,
Ubuntu, Fedora, and Arch Linux, downloads `cloudflared` if needed, and starts
the broker and your tray indicator. It uses `sudo` for system installation.

[![CI](https://github.com/robit-man/quick-tunnel/actions/workflows/ci.yml/badge.svg)](https://github.com/robit-man/quick-tunnel/actions/workflows/ci.yml)

A tray app for creating disposable
[Cloudflare Quick Tunnels](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/).

The default tray action publishes the host's SSH service on port 22. You can
also select any listening local TCP port, cycle to a new random
`trycloudflare.com` endpoint, stop the tunnel, or copy the endpoint hostname.
Browser Terminal mode runs a WebSocket gateway for the same local SSH service.
The browser uses a standalone static page and needs no `cloudflared` installation.

## What Linux installs

- A hardened system service that brokers Quick Tunnels.
- One isolated tunnel slot per Unix UID, authenticated with `SO_PEERCRED`.
- A systemd user service for the tray that starts in graphical sessions
  and stops that user's tunnel when the tray session ends.
- A CLI for scripting and troubleshooting.
- `qtty`, which keeps terminal sessions running between browser visits.

The broker drops to the requesting Unix account before starting tunnel
processes. Browser Terminal mode requires a non-root requester and starts its
gateway on a private IPv4 loopback port. SSH authentication uses the host's
existing SSH daemon on `127.0.0.1:22`.

## Linux requirements

- Linux with systemd and a desktop panel that supports AppIndicator
- Python 3.10 or newer
- `cloudflared`
- `setpriv` from util-linux
- GTK 3, PyGObject, Ayatana AppIndicator, and libnotify bindings
- OpenSSH client and the system Python `websockets` and `cryptography` packages
- A running SSH daemon on `127.0.0.1:22` for Browser Terminal mode

On other distributions, install the system dependencies before running setup.

## qtty workspace on Linux

Run `qtty` from a terminal on a machine with the Debian package installed. Use the mouse or **↑**, **↓**, and **Enter**. Switch sections with **Tab** or **F1–F3**.

- **Sessions** lists running qtty, tmux, and GNU Screen sessions and lets you open a shell or start a persistent qtty session.
- **Relay** shows the key and a scannable terminal QR, starts or stops tunnels, and edits the same startup and update settings as the tray. Start the Relay here if you just installed on a headless host.
- **Remote** connects with a Relay key or saves it with your SSH username, an optional SSH password, and an optional remote sudo password.

Choose **Unlock saved endpoints with sudo** and authenticate as your local Unix account according to its sudo policy. The vault stores endpoint details in an encrypted file under your XDG state directory. Each local account has its own root-protected vault key on this machine. The first saved connection asks you to confirm the remote SSH fingerprint. At a matching remote sudo prompt, press **Ctrl+G** to use the saved remote sudo password. Lock the vault manually or quit qtty to clear its unlocked key.

On Wayland, the copy actions use `wl-copy` from the `wl-clipboard` package
when available and falls back to the desktop's XWayland clipboard bridge.

For the read-only Linux preview, see [Agent inventory](docs/agent-inventory.md) and `qtty agents list --json`.

## Install from a checkout

```bash
git clone https://github.com/robit-man/quick-tunnel.git
cd quick-tunnel
./setup.sh
```

The installer starts the system broker immediately and enables the tray for
all users' future graphical sessions. Run setup from your desktop session to
start your tray immediately. The installer stops existing tray instances and
the broker before replacing their files, then starts the updated services.
Upgrading ends active tunnels and browser sessions.

## Browser serial devices

TTY can forward a browser-selected serial device to a private raw pseudo-terminal on the SSH host. Starting with v2.12.21, it can also enumerate and open serial devices attached to the host in a browser serial terminal. Both directions use the authenticated SSH account and encrypted TTY connection. The default remote-device mode preserves the port's current baud rate and framing, with an advanced override in the browser dialog. [TTY serial setup](https://github.com/robit-man/tty#serial-device-passthrough)

## Update a Linux setup.sh installation

The tray checks this repository’s GitHub `main` branch at startup and every 30
minutes. When the automatic updater is active, the tray shows when an
update is pending. When
automatic updates are off, **Install update** starts a manual installation and
may ask for administrator authorization. The system update service downloads
the exact GitHub commit, installs any missing QR dependencies, and restarts
the broker and tray.

Select **Check for updates** for an immediate check. Installations from before
this feature need one upgrade using the setup command above. If your desktop
has no Polkit authentication agent, you can run
`sudo systemctl start cloudflared-quick-tunnel-update.service` after that
upgrade. See update errors with
`sudo journalctl -u cloudflared-quick-tunnel-update.service`.

### Automatic updates

A system timer checks GitHub 3 minutes after activation and every 5 minutes
after that. It installs new updates while terminals are connected. The broker
restarts briefly and qtty sessions keep running. Open TTY and wssh clients
reauthenticate to the same SSH host key and rejoin their qtty sessions using
the credentials held in memory for the connection. The broker resumes a running Relay terminal
with its existing key if **Restart Relay terminal after updates** is on. The
source updater also restores running Quick Tunnels in their previous mode and port.
Existing tmux and GNU Screen sessions remain available in the picker. An
interrupted file transfer can be started again after reconnecting.

The timer is enabled on first install for both setup.sh and Debian packages.
Debian packages check the latest stable release for the installed architecture.
Later installs keep your choice.
Turn it off or back on with:

```bash
sudo systemctl disable --now cloudflared-quick-tunnel-auto-update.timer
sudo systemctl enable --now cloudflared-quick-tunnel-auto-update.timer
```

See its decisions with
`journalctl -u cloudflared-quick-tunnel-auto-update.service`.

## Tray actions

- **Copy endpoint** — copies only the generated hostname.
- **Start / cycle SSH tunnel (port 22)** — replaces the current endpoint with
  a fresh SSH tunnel.
- **Start / cycle browser terminal** — publishes a new Browser Terminal endpoint.
- **Copy browser terminal link** — copies the browser link with its per-tunnel token.
- **Browser sessions** — shows attached browser terminals for your tunnel.
  Open an entry and choose **End session** to close only that connection.
- **Forward custom TCP port…** — validates that the local port is listening,
  then creates a TCP Quick Tunnel.
- **Stop tunnel** — stops only the current Unix user's tunnel.
- **Quit indicator** — ends the tray service and stops that user's tunnel.

The tray status and controls are per Unix UID. Two logged-in users can have
independent endpoints, and neither can inspect or control the other's tunnel
through the service API.

## Linux CLI — Relay terminal

Use the CLI as the Unix user who owns the Relay. The normal TTY connection uses a persistent Relay key and your SSH account on the machine. Enable the local SSH service first.

```sh
cloudflared-quick-tunnelctl start --relay
cloudflared-quick-tunnelctl status
```

Get the **current 64-character Relay key** (the address to paste into TTY at `https://tty.pointblankllc.com/`):

```sh
cloudflared-quick-tunnelctl status --json | python3 -c 'import json,sys; key=json.load(sys.stdin).get("relay_key"); print(key) if key else sys.exit("Relay is not ready")'
```

Get the current pasteable browser link:

```sh
cloudflared-quick-tunnelctl status --json | python3 -c 'import json,sys; link=json.load(sys.stdin).get("browser_url"); print(link) if link else sys.exit("Browser link is not ready")'
```

Both values are connection credentials. The `endpoint` field in Relay mode is a derived routing identifier, distinct from the Relay key accepted by TTY.

| Command | What it does |
| --- | --- |
| `cloudflared-quick-tunnelctl start --relay` | Starts or resumes the persistent Relay and prints its browser link once ready. |
| `cloudflared-quick-tunnelctl status` | Displays the current state, endpoint, and connection mode. |
| `cloudflared-quick-tunnelctl status --json` | Returns the Relay key, browser link, owner, state, settings, and attached `browser_sessions`. |
| `cloudflared-quick-tunnelctl ping` | Checks the local broker and reports its version. |
| `cloudflared-quick-tunnelctl end-session SESSION_ID` | Ends the specified browser session. Obtain its ID from `browser_sessions` in JSON status. |
| `cloudflared-quick-tunnelctl stop` | Stops your current tunnel and preserves its Relay identity for the next start. |
| `cloudflared-quick-tunnelctl tray-exit` | Notifies the broker that the current user's tray is exiting. |

Use `--json` before or after a subcommand for structured output. Routine restarts use `stop` followed by `start --relay`. Network changes are handled by Relay reconnection.

The CLI also supports explicit Cloudflare Quick Tunnel modes for compatibility. `start --browser` opens a temporary browser-terminal tunnel, while `start --port PORT` publishes a local TCP service. These modes have temporary tunnel endpoints. A bare `start` defaults to the native SSH TCP mode (port 22); specify `--relay` for the persistent TTY address.

`cycle` deliberately replaces the current endpoint. In Relay mode it retires the existing key and ends active connections; use it only when you intend to revoke the old machine capability.

To connect to an SSH Quick Tunnel from a machine with `cloudflared` installed:

```bash
ssh -o 'ProxyCommand=cloudflared access ssh --hostname %h' USER@ENDPOINT
```

For a general TCP service, create a local client-side listener first:

```bash
cloudflared access tcp --hostname ENDPOINT --url localhost:9000
```

Then point the application at `localhost:9000`.

## TTY Relay

### Passkey quick reconnect

TTY can remember a password-authenticated login per host on tray v2.8.0 or newer. Enable **Remember this SSH login with a passkey** in TTY’s Connect dialog. The tray pins one locally configured SSH host key and lets OpenSSH request a password through a private, one-use helper. TTY saves the login only after OpenSSH has authenticated. If the SSH host key changes, TTY asks for a new verified enrollment. Hosts using public-key authentication or keyboard-interactive MFA continue through the ordinary SSH login flow.

### Remote desktop

With tray v2.7.2, sign in to TTY with the Unix account that owns the unlocked Linux desktop and select **Desktop**. The installer adds the capture dependencies and the updated helper discovers the local desktop when the viewer opens.

| Host desktop | Desktop access |
| --- | --- |
| Linux X11 | The active local session appears automatically, with individual windows available. For a custom Xvfb session outside the login manager, use `tty-desktop enable` from that display. |
| GNOME Wayland | The primary display opens automatically through Mutter and PipeWire. Select an active display from the source menu. |
| Other Wayland compositors | Use an enrolled compositor-supported server such as KDE KRdp or a local VNC server with guacd. |
| Windows | Enable Windows Remote Desktop on a supported edition. Start guacd inside the tray's WSL distribution. In that distribution run the bundled `wsl/cloudflared_quick_tunnel_screen.py` with Python 3 and `enable-rdp --username YOUR_RDP_USER --host WINDOWS_IP`. Use the Windows host IP as seen from WSL or use `127.0.0.1` with mirrored networking. |
| macOS | Enable Screen Sharing and set its VNC viewer password. Start native guacd. In Terminal run `"/Applications/Cloudflare Quick Tunnel Tray.app/Contents/MacOS/QuickTunnelTray" --tty-desktop enable-vnc`. |

Automatic capture uses one active, unlocked local login for the authenticated account. Headless hosts retain SSH and file access. Existing explicit enrollments take precedence. Run `tty-desktop status` to inspect provider discovery, `tty-desktop disable` to stop sharing across updates, or `tty-desktop auto` to restore automatic discovery.

TTY transfers plain text in both directions using keyboard shortcuts while desktop control is active. Native Linux sessions use `xclip` on X11 and `wl-clipboard` on compatible Wayland compositors. For RDP and VNC, clipboard access also depends on the desktop server’s clipboard policy.

RDP and VNC use Apache Guacamole 1.6.0 through guacd listening on loopback. The default guacd port is 4822. Use `--guacd-port` for a different listener and `--port` for a different desktop server port. Docker hosts can use the same [pinned guacd image as YesMachine](https://github.com/robit-man/yesmachine/blob/main/vendor/browser-backend.json). At enrollment, TTY prompts privately for the desktop server password and saves it in the owner's mode-600 enrollment file. For a self-signed RDP server, add `--certificate /path/to/server.crt` with the host's trusted certificate. RDP defaults to Network Level Authentication.

RDP and VNC show the desktop session provided by the host server. For an RDP server with published RemoteApps, add `--remote-app '||APP_ALIAS'` during enrollment to open one published app. [GNOME setup](https://help.gnome.org/gnome-help/sharing-desktop.html) · [WSL networking](https://learn.microsoft.com/en-us/windows/wsl/networking) · [macOS Screen Sharing](https://support.apple.com/guide/mac-help/turn-mac-screen-sharing-on-or-off-mh11848/mac)

On Linux with Docker, start the pinned guacd 1.6.0 service on loopback:

```sh
docker run -d --restart unless-stopped --name tty-guacd --network host --cap-drop ALL \
  --security-opt no-new-privileges --entrypoint /opt/guacamole/sbin/guacd \
  guacamole/guacd@sha256:8974eaa9ba32f713daf311e7cc8cd7e4cdfba1edea39eed75524e78ef4b08f4f \
  -b 127.0.0.1 -l 4822 -f
```

Sign in to SSH in TTY and choose the monitor icon in the pane header. On X11, choose **Full desktop**, a display, or an application window. **Control** enables mouse, touch, and keyboard input. Pinch to zoom. **Direct** sends touch at the finger. **Relative** drags the existing cursor and taps at its current position. The on-screen **Keyboard** button opens mobile text entry. Run `tty-desktop disable` on the host to end access.

TTY remembers the last selected source when you reopen Desktop. Saved workspace panes remember their own selections. If a display or window is unavailable, the desktop opens with the provider’s default source.

Use the speaker button to hear remote audio and the microphone button to share your browser microphone. On Linux, select **TTY Microphone** as the input in the remote app. Desktop playback captures the host’s default audio output, including sound from other windows. Linux requires a local PulseAudio or PipeWire Pulse server and the PulseAudio client tools. RDP audio requires a server that supports audio redirection. VNC desktop connections have no audio controls.

Relay sessions start with encrypted desktop traffic over TTY Relay. The host can start a temporary Cloudflare Quick Tunnel and the signed-in SSH connection delivers one-use Noise credentials for desktop and file connections. TTY returns to other relay carriers if the tunnel fails. Starting with v2.12.23, X11 and GNOME Wayland retain capture resolution up to 2560 pixels across relay carriers. A small preview is progressively restored to exact pixels, prioritizing text and UI detail. Tight changed rectangles use whichever lossless encoding is smallest (WebP, deflate, or horizontal RGB prediction with deflate), and exact scroll copies reuse pixels at the viewer. Static frames transmit no pixel data after refinement. From v2.12.24, abrupt page changes and sustained motion immediately use small, low-fidelity previews with adaptive byte budgets. Exact refinement resumes after the scene settles, with delivery capacity reserved for fresh motion. Older viewers retain WebP or JPEG streaming compatibility. The RDP and VNC backends reuse Apache Guacamole, as does YesMachine. [YesMachine](https://github.com/robit-man/yesmachine)

### Files

Quick Tunnel v2.12.22 supports resumable parallel file uploads in acknowledged 256 KiB chunks over independent encrypted relay connections and an available Cloudflare Quick Tunnel. The authenticated SFTP account writes chunks into a private staging file, resumes missing chunks after interruption, and atomically publishes the completed file without replacing an existing destination.

With tray v2.5.0 or later, sign in to a terminal in [TTY](https://tty.pointblankllc.com/), then select the folder icon in its pane. The explorer reuses that SSH login and requires the OpenSSH SFTP subsystem. It opens in the current qtty directory or the directory reported by the shell, and falls back to the SSH home directory when neither supplies a usable path.

Expand folders in place or open one as the base of the view. Use **Up** to go to its parent. Right-click or long-press for **Open**, **Upload**, **Download**, **Preview**, or **Info**, depending on the item. Folder downloads use ZIP. The Info dialog also offers **Download** and **Upload**. Text previews show up to the first 2 MiB and supported raster images open inside TTY. Uploads create new files without replacing existing ones.

Start **Relay terminal** in the tray or run `cloudflared-quick-tunnelctl start --relay` on Linux. In v2.2.0 or later, choose **Copy Relay key** and paste the 64-character key by itself into the first field on [TTY](https://tty.pointblankllc.com/). Sign in with an SSH account allowed by the machine. You can also use **Copy browser terminal link**, which works with tray v2.1.0 and later. macOS and Windows use the same tray actions. Windows hosts the SSH terminal inside its configured WSL distribution.

In v2.3.0 or later, choose **Show QR** while Relay terminal is running. On the second device, open TTY, select **Scan QR** next to the connection field, and point the camera at the tray. The QR contains the raw Relay key. The tray generates it locally.

Starting with v2.4.0, the tray’s **Settings** menu has two independently saved options, both enabled by default.

- **Start Relay terminal at system startup** starts Relay during Linux boot for accounts that have opened the tray or used Relay. Windows and macOS start it after sign-in. Open the installed Mac app once to register it for sign-in. The local SSH server must be available. On Windows the SSH server runs in the default WSL distribution.
- **Restart Relay terminal after updates** resumes a running Relay using the same key. Linux resumes it when the broker restarts, and the Windows installer reopens the updated tray. On macOS, open the updated app after replacing it from the disk image.

**Stop tunnel** keeps Relay stopped for the current boot and through updates. Turn off **Start Relay terminal at system startup** to keep it off at the next boot or sign-in, too. A Linux Relay can stay running after closing the tray.

Use the [Linux CLI commands](#linux-cli--relay-terminal) to start, inspect, and stop Relay mode.

The key and link stay the same across stop and start, network changes, and reinstalls that keep the private state. **Cycle Relay address** generates a new address and key, closes active connections, and retires the old key and link. Stop takes the machine offline and keeps its identity for the next start. Share keys and links through a trusted channel. They grant access to the machine’s SSH login prompt.

A random 256-bit identity is stored per local user. Linux's broker keeps it in a private state directory keyed by Unix UID. The desktop gateway stores it under the user's `~/.local/state/pointblank-tty` directory. Distinct derived keys handle host registration and end-to-end Noise authentication. The public room address is a hash of the registration key. The link contains a separate secret and should be shared like a password.

For independent providers, place the shared TTY registry at
`~/.config/pointblank-tty/signaling.json` for the account that owns the Relay.
Set `legacyRelay` to `false` after confirming that the browser and host
have another mutually reachable route. Pass the same public provider
registry to TTY's build-time configuration command. Run
`cloudflared-quick-tunnelctl start --relay` after stopping the old registration.
The existing Relay key and identity file are preserved. Relay mode itself
uses outbound connections and needs no inbound port or Cloudflare tunnel.

Quick Tunnel installers include the WebRTC signaling companion and its pinned
Node.js runtime. Nostr and WebTorrent provide independent WebRTC signaling.
NATS, Waku, Zenoh, Matrix and libp2p gateways use the existing public TTY
ingress. TTY Relay remains available alongside those routes. The session runs
over an encrypted WebRTC data channel when a peer route wins. A local
`signaling.json` overrides the defaults, including the choice of providers.
Debian-based source installs can stage the companion from the verified release
package. The Windows installer includes the Linux runtime used by its WSL gateway.

Native routes include NATS, MQTT, Nostr, STOMP, Centrifugo, a compatible
WebSocket relay, and HTTPS mailbox polling. An SSE route uses HTTP polling
on the host and streaming reception in the browser. WebRTC can use the
existing signaling companion. Optional Pkarr publication advertises the
configured native routes through the supplied HTTPS directories.
`wssh` uses configured native routes and authenticates their Noise handshake
before opening the SSH session. Debian and Ubuntu install libsecp256k1 for
native Nostr signing. The macOS bundle includes coincurve. For a Windows
gateway running inside WSL, install the distribution's libsecp256k1 package
inside the same WSL distribution as OpenSSH.

The `nkn` provider uses the TTY Node companion on the host. The browser and
`wssh` connect through one of the configured TLS WebSocket gateways, and
Noise authenticates the terminal connection end to end. See
[NKN gateway setup](https://github.com/robit-man/tty/blob/main/docs/decentralized-transport.md#nkn-gateway).

The TTY companion also supports Waku Relay for WebRTC signaling. Set
`{"type":"waku","urls":["wss://gateway.example/v1/waku"]}` in `providers`
to use gateways on Waku nodes in the same shard. See
[Waku gateway setup](https://github.com/robit-man/tty/blob/main/docs/decentralized-transport.md#waku-signaling).
Zenoh works with the same companion. Use `type: "zenoh"` with
`wss://gateway.example/v1/zenoh` and the
[Zenoh gateway setup](https://github.com/robit-man/tty/blob/main/docs/decentralized-transport.md#zenoh-signaling).
For Matrix, use `type: "matrix"` with `wss://gateway.example/v1/matrix` and
[Matrix gateway setup](https://github.com/robit-man/tty/blob/main/docs/decentralized-transport.md#matrix-signaling).
For libp2p GossipSub, use `type: "libp2p"` with `wss://gateway.example/v1/libp2p`
and the [libp2p gateway setup](https://github.com/robit-man/tty/blob/main/docs/decentralized-transport.md#libp2p-signaling).

`wssh` and the `qtty` Remote tab use WebRTC providers from
`~/.config/pointblank-tty/signaling.json`. The helper carries Noise records over
the selected WebRTC connection. SSH authentication and host fingerprint checks
stay in `wssh`. Source installs and custom environments can set absolute
`node` and `companion` paths, with `tty-peer-client.mjs` alongside
`tty-peer-host.mjs`.

See the [shared protocol, registry schema, and migration guide](https://github.com/robit-man/tty/blob/main/docs/decentralized-transport.md)
for browser configuration, ESP-TTY v22 wire compatibility, and operator prerequisites.
The [browser fixture](tests/native-broker-host.py) starts a private OpenSSH
server and a Quick Tunnel gateway. It accepts only the fixture's temporary
SSH key and leaves the machine's normal sshd and Relay settings alone.


Both sides connect outbound over WebSocket on HTTPS port 443. The relay routes encrypted terminal frames to the tray gateway. The gateway uses the existing verified OpenSSH connection to port 22. Relay mode can run alongside an installed copy of cloudflared for the other tray modes and starts its own transport process directly. It forwards browser terminal sessions only.

## Browser Terminal

1. Open [TTY](https://robit-man.github.io/tty/) in a current browser with Web Crypto X25519 support, such as Safari 18.4 or later. You can also host the standalone [index.html](index.html) on an HTTPS origin you trust.
2. Choose **Start / cycle browser terminal** in the updated tray. On Linux, you can also run `cloudflared-quick-tunnelctl start --browser`.
3. Choose **Copy browser terminal link**. Paste the full `https://…trycloudflare.com/#tty=v2.…` link into TTY, enter your SSH username, and select **Connect**. Cycle the tunnel to replace links from earlier versions.
4. Complete the OpenSSH authentication prompt in the terminal. Use **Disconnect** to end the session, or **Stop tunnel** from the tray to close every attached session. Cycling ends all sessions and issues a fresh link.

On Linux, the tray lists browsers after the encrypted login request. The
displayed SSH username comes from the browser's encrypted login request. The browser
and its PTY both close when you end that entry.

Sessions survive network changes. Moving a phone from Wi-Fi to cellular, or
waking a laptop, drops the browser's WebSocket without a clean close. The
gateway keeps the SSH PTY running for up to 15 minutes and buffers its latest
1 MiB of output. The page sends heartbeats and also checks the connection when
the browser reports a network or visibility change. When a check fails, it
opens a new WebSocket and resumes the same PTY. Missed output is replayed from
the last byte the page received. Keys typed while offline are sent once the
session resumes, and the gateway's input count stops any byte from being typed
twice. The Linux tray shows a detached session as waiting to reconnect.
**Disconnect** and **End session** close the PTY. If the browser closes before
it can deliver the encrypted disconnect, the gateway uses the same timeout.

On touch screens, drag with two fingers to scroll. The page delivers the
gesture as mouse-wheel input, the same as a desktop wheel or trackpad, so
full-screen programs that track the mouse (Claude Code, Codex, `vim`, `less`)
scroll their own views. Other full-screen programs get arrow keys, and a plain
shell scrolls the local scrollback.

### Saved sessions with qtty

Linux browser logins open in `qtty`, so a terminal keeps running after you close
the tab, lose the network for longer than 15 minutes, or cycle the tunnel.
Each pane remembers its session. Press Enter in a disconnected pane, sign in,
and the pane returns to the same session with its screen restored. After a
reload, the page lists the panes you had open, ready to sign in again. A new
pane starts a session if you have none and otherwise opens an arrow-key
picker of running sessions, which also offers a new session and a plain
shell. Ctrl-] returns from a qtty session to the picker.

Starting with v2.9.5, the picker also finds tmux and GNU Screen sessions
started directly on the host under the signed-in SSH account. A tmux or
Screen attachment keeps the original client connected and uses the
multiplexer's own detach key to return to the picker. Press R to refresh.
Tmux discovery includes the default and named servers in the user's
standard tmux socket directory.

Agent rows can also open the selected tab in an existing GNOME Terminal
window on Linux X11. TTY mirrors the live terminal text and sends keyboard
input to the same running agent. Chat uses that terminal connection too.
Quick Tunnel uses GNOME accessibility for text and may focus the host window
when sending keystrokes. Keep the agent's tab selected inside its window.

The same sessions work over normal SSH:

```bash
qtty            # picker
qtty ls         # list (also: qtty --sessions)
qtty new agent  # start "agent" and attach
qtty attach agent
qtty kill agent
```

Sessions run under your account in a holder process that starts on demand. It
keeps the latest 1 MiB of each session's output to redraw the screen when you
attach. Sessions end when their shell exits, or with `qtty kill` or a reboot.

The fork button in a pane header opens a new session beside it, in the same
working directory. The new pane uses the original pane's SSH login, so it
needs no password while that login is still open. Otherwise, SSH asks again.

### Connect from a Linux terminal

Run `wssh RELAY_KEY` or pass the full TTY Relay link. Enter the remote SSH
username and then its password. Run `wssh USER` to enter the key at a
hidden prompt, or use `wssh -l USER RELAY_KEY` to supply both. This uses
the same encrypted Relay and SSH authentication as the browser.

The Debian packages include an OpenTUI workspace. F2 opens a tab, F3 or F4
splits the focused pane, F6 or F7 switches panes or tabs, F8 closes the pane,
and F10 exits. F5 outlines the pane that will receive a file. Drop or paste
the local file path into the prompt and press Enter. Each new pane can connect
to a different Relay host. Use
`wssh --raw USER` for a plain connection in your current terminal. Source
installs include the plain client.

Select text on a touch screen by pressing and holding, then dragging. Lift
your finger for Copy, Paste and Select all. On a desktop, right-click opens
the same menu, and Shift-drag (Option-drag on macOS) selects text in programs
that capture the mouse.

Password and keyboard-interactive prompts follow the local SSH daemon's
configuration. To use public-key authentication, generate a dedicated OpenSSH
key with a nonempty passphrase as the Unix user who starts the tunnel.

```bash
ssh-keygen -t ed25519 -f ~/.ssh/cloudflared-quick-tunnel
```

Authorize its `.pub` file for the destination SSH account using your normal SSH
administration process. Start or cycle Browser Terminal mode after configuring
the key, then enter the key's passphrase at the prompt. The gateway uses only
this passphrase-protected identity, with SSH agent and default keys disabled.
The local SSH host key is verified using `/etc/ssh/ssh_host_*_key.pub` and the
usual OpenSSH known-hosts files. If sshd uses a custom key path, pin its public
host key for `127.0.0.1` in your `~/.ssh/known_hosts` before connecting.

## Security notes

Quick Tunnels create public Cloudflare endpoints and have no uptime guarantee.
SSH still requires SSH authentication, but a custom TCP service may not have
authentication of its own. Do not publish an unauthenticated administrative,
database, or development port.

Treat the version 2 Browser Terminal link as a secret. Share it through a
trusted channel and paste it into a TTY page you trust. The fragment contains
a random, 32-byte pre-shared key. The browser and gateway use
[Noise NNpsk0](https://noiseprotocol.org/noise.html#handshake-patterns)
with ephemeral X25519, AES-256-GCM, and SHA-256 on every WebSocket, including
resume and fork. The key stays at the endpoints. The handshake must succeed
before the gateway accepts a login, and v2 rejects the old plaintext route.
Cloudflare relays encrypted frames and can see metadata such as the hostname,
timing, and sizes. The gateway decrypts terminal traffic on the host and runs
OpenSSH with local host-key verification. TTY's Recents saves links in that
site's browser storage.

After login, the gateway gives the browser a separate per-session resume
secret over the encrypted connection. The browser keeps it in memory until
the session ends. The gateway still requires SSH authentication. A fork
uses the parent session's secret and reuses its authenticated OpenSSH control
socket while it is available. The control connection closes 60 seconds
after its last terminal.

qtty keeps its socket in `/tmp/qtty-UID`, and refuses to start unless the
directory is mode 700 and owned by you. The holder also checks each client's
peer UID.

The control socket is intentionally reachable by local users. The daemon uses
the kernel-provided peer UID, not a client-supplied username, to choose the
tunnel slot and child identity. Runtime state is volatile and disappears when
the system service restarts.

For a stable production hostname and Cloudflare Access policy, use a named
Cloudflare Tunnel instead of a Quick Tunnel.

## Releases

From a checkout of the release tag, run the same packaging scripts used by CI.
Each installer includes checksum-pinned `cloudflared` and Node.js binaries.
Use Node.js 24 and npm on the build machine. Sign in to the GitHub CLI
(`gh auth login`) before building so the scripts can fetch `cloudflared`.
To rebuild v2.12.3, use the packaging scripts from `main` with the tagged app
source. The standalone build commands were added after that tag.

**Debian packages** (Linux with Node.js/npm, Python 3, `dpkg-deb`, and
`readelf`). Either architecture can be built from x86-64 or AArch64 Linux. The
build runs the compiled `wssh` and `qtty` tests when the target matches the host.

```bash
version=$(git describe --tags --exact-match)
bash packaging/build-linux.sh "$version" amd64
bash packaging/build-linux.sh "$version" arm64
```

**macOS `.pkg` and `.dmg`** (Intel or Apple silicon macOS with Python 3.12
and Apple's `codesign`, `pkgbuild`, `pkgutil`, and `hdiutil`). Run once per
architecture with that architecture's Python.

```bash
PYTHON=python3.12 bash packaging/build-macos.sh "$(git describe --tags --exact-match)"
```

**Windows `.exe`** (Windows x64 with PowerShell 7, Python 3.12, Git for
Windows, and Inno Setup 6). Add `-SmokeTest` to install and verify the tray on
a disposable Windows test host.

```powershell
pwsh -File packaging/build-windows.ps1 -Version (git describe --tags --exact-match)
```

The `.exe` can also be built on Linux in a 64-bit Wine prefix with 32-bit
support. Install 64-bit Windows Python 3.12 to `C:\Python312` and Inno Setup 6
to `C:\Inno` in that prefix, or pass the paths to `python.exe` and `ISCC.exe`
as the third and fourth arguments. On a headless builder, use an Xvfb display.

```bash
bash packaging/build-windows.sh "$(git describe --tags --exact-match)" release
```

Collect all the outputs in `release/` on the publishing machine. With Python
3.11 or later, add the legacy download aliases and produce the checksum file.

```bash
python3 packaging/prepare-release.py release
(cd release && sha256sum -c SHA256SUMS)
```

Pushing a version tag triggers the hosted release. If you publish the assets
yourself, cancel any active hosted release run for the same tag first.

```bash
gh release create "$version" --verify-tag --title "Quick Tunnel $version" \
    --generate-notes release/quick-tunnel-* release/SHA256SUMS
```

## Service operations

```bash
systemctl status cloudflared-quick-tunnel.service
journalctl -u cloudflared-quick-tunnel.service
systemctl --user status cloudflared-quick-tunnel-indicator.service
```

From a repository checkout, uninstall with:

```bash
sudo ./uninstall.sh
```

## License

MIT
