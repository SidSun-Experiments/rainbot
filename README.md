# Rainbot

Rainbot is a personalized Telegram Bot designed to download and stream audio from YouTube directly to a host machine. It utilizes `yt-dlp` for downloading and `mpv` for media playback, providing a seamless way to play music or podcasts from YouTube links via Telegram commands.

## Features

- **Direct YouTube Downloads**: Send a YouTube link to the bot, and it will automatically download the audio and start playing it.
- **Media Controls**: Play, pause, and adjust the volume of the audio directly from Telegram.
- **Library Management**: List your recently downloaded files and play them directly by clicking inline buttons.
- **Access Control**: Restrict bot usage to specific Telegram user IDs to keep it private.
- **Auto-Update**: Built-in command to keep `yt-dlp` updated to the latest version.
- **AirPlay Receiver**: Shows up as an AirPlay speaker for Apple devices whenever the bot's own music is paused.
- **Systemd Integration**: Comes with a systemd service file for running as a background daemon.

## Prerequisites

- Python 3.8+
- `mpv` installed on the host machine.
- `yt-dlp` installed or placed in the expected directory.
- `curl` (for updating yt-dlp).
- `ffmpeg` (only for the `remux` download mode).
- PipeWire + WirePlumber for audio output; `bluetoothctl` (BlueZ) for the optional `/bt*` commands.
- OpenSSH client and server (for the SSH keepalive).
- Rootless Podman and `avahi-daemon` (optional, for the AirPlay receiver).

## Installation

1. **Clone the repository or copy the project files:**
   Ensure all files (`rainbot.py`, `start.sh`, `requirements.txt`, etc.) are in your project directory.

2. **Create a virtual environment and install dependencies:**
   ```bash
   python -m venv pyenv
   source pyenv/bin/activate
   pip install -r requirements.txt
   ```

3. **Configure the environment:**
   Copy the example environment file and edit it to include your Telegram bot token and your Telegram User ID(s).
   ```bash
   cp .env.example .env
   nano .env
   ```

4. **Adjust paths (if necessary):**
   Paths default automatically to the project directory (`RAINBOT_DIR`) and your `$HOME` directory (`MPV_SOCKET`, `YTDLP_PATH`, `DOWNLOAD_DIR`, `PYTHON_BIN`). Override them in `.env` if needed. `rainbot.service` defaults to `%h/rainbot` (`~/rainbot`); update `WorkingDirectory` and `ExecStart` if you cloned elsewhere.

## Usage

### Running manually
You can start the bot by running the `start.sh` script:
```bash
./start.sh
```

### Bluetooth Audio Streaming
I use the bot to stream audio over bluetooth. On Linux, BT audio (pipewire A2DP) is tied to a
**login session** — once no user session remains, the connection is lost and/or the pipewire audio
server is terminated. Note that `loginctl enable-linger` is **not** enough here: lingering keeps the
user manager running but does not provide a real login session, which is what BT needs.

**Keepalive (built into the bot).** Instead of a manual `tmux` SSH session, the bot now supervises a
persistent `ssh -N` login session that keeps a real session alive. Configure it via
`SSH_KEEPALIVE_TARGET` (default `localhost`, i.e. a self-loop) and `SSH_KEEPALIVE_ENABLED` in `.env`.

**Which user / which key?** By default the bot doesn't hardcode either — it relies on `ssh`'s
defaults, which resolve to **the user the bot process runs as** (your systemd user service) and that
user's `~/.ssh/` keys (`BatchMode=yes`, so key-only, no password prompt). That's exactly what you
want for the self-loop: the session must belong to the user whose pipewire/BT you're keeping alive.
To be explicit instead of relying on the runtime context, set `SSH_KEEPALIVE_USER` (prepended as
`user@`) and/or `SSH_KEEPALIVE_KEY` (passed as `-i <path>` with `IdentitiesOnly=yes`). You can also
put a `Host` block in `~/.ssh/config`.

Prerequisite: the target must accept **passwordless key auth**. One-time setup for the default
self-loop:
```bash
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519   # if you don't already have a key
cat ~/.ssh/id_ed25519.pub >> ~/.ssh/authorized_keys
ssh -o BatchMode=yes localhost true                # should succeed without a prompt
```
Control it from Telegram with `/sshstatus` and `/sshrestart`. If you prefer to fully decouple it from
the bot, a standalone `autossh` systemd **user** unit running the same `ssh -N <target>` works too.

**Reconnecting.** BT sometimes ends up "active but silent" — use `/btreconnect` (disconnect ➜ connect
kick), or `/btconnect` / `/btdisconnect` / `/btstatus`, after setting `BT_DEVICE_MAC` in `.env`.
When `BT_DEVICE_MAC` is unset or empty, Bluetooth commands are hidden from Telegram's command menu and `/help`.

### Download Modes
Sending a link no longer force-transcodes to MP3 (slow). Choose a mode at runtime with `/mode`:
- **audio** (default) — grabs YouTube's native audio-only stream, no ffmpeg, fastest.
- **remux** — stream-copies audio into a single `.m4a` container (no re-encode).
- **video** — downloads the full video (mpv plays it; bandwidth-heavy).

The selection is persisted, so it survives restarts. `mpv` plays all resulting formats.

### Resume After Reboot
The now-playing track and position are persisted, so after a reboot the bot re-cues the last track
(paused) on startup, and `/play` resumes it.

### AirPlay Receiver
The bot supervises [`shairport-sync`](https://github.com/mikebrady/shairport-sync) (AirPlay 2, run
via **rootless Podman**) so Apple devices can play to the same speaker. The receiver is
**only on while the bot's own music is paused or stopped**: starting playback (`/play`, a new link,
a `/list` pick) removes the container and drops any AirPlay session; `/pause` brings it back within
a couple of seconds. Check it with `/airplaystatus`; update the image with `/airplayupdate`.

Host setup:
```bash
sudo apt install podman avahi-daemon
podman pull docker.io/mikebrady/shairport-sync:latest
# AirPlay 2's nqptp binds UDP ports 319 and 320 on --net host; rootless Podman
# needs unprivileged users allowed to bind ports >= 319:
echo "net.ipv4.ip_unprivileged_port_start=319" | sudo tee /etc/sysctl.d/99-rainbot-airplay.conf
sudo sysctl --system
```
The host's `shairport-sync` package is not needed; if it is installed, remove it
(`sudo apt remove shairport-sync`) so its service doesn't compete. `avahi-daemon` must stay: the
container advertises itself through the host's avahi.

The container (`rainbot-airplay`) runs rootless as the bot's user (`--userns=keep-id --user <uid>:<gid>`
so it can access the user's PipeWire socket), uses host networking and the host's avahi over
D-Bus, and passes `apparmor=unconfined` on AppArmor hosts (or `label=disable` on SELinux hosts) so
the container can reach host D-Bus and runtime sockets.

`.env` settings:
- `AIRPLAY_ENABLED` — `1` (default) or `0` to turn the feature off.
- `AIRPLAY_NAME` — name shown in the AirPlay picker (default `Rainbot`).
- `AIRPLAY_OUTPUT` — audio backend in the container: `pipewire` (default), `pulseaudio` or `alsa`.
- `AIRPLAY_IMAGE` — container image with explicit registry (default `docker.io/mikebrady/shairport-sync:latest`).
- `AIRPLAY_DEFAULT_VOLUME` — initial AirPlay 2 volume advertised on connect, `0`–`100` (default `80`, translated to shairport-sync's `-30.0`–`0.0` dB scale).

### Running as a Systemd Service
To ensure Rainbot runs in the background and starts on boot:
1. If you didn't clone into `~/rainbot`, update `WorkingDirectory` and `ExecStart` in `rainbot.service`.
2. Copy the service file to systemd's user directory:
   ```bash
   cp rainbot.service ~/.config/systemd/user/
   ```
3. Enable and start the service:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable rainbot.service
   systemctl --user start rainbot.service
   ```

## Bot Commands

Once the bot is running, interact with it on Telegram using the following commands:

- **Send a YouTube URL**: The bot will download the audio and play it automatically.
- `/play` - Resume playback (restores the last track after a reboot).
- `/pause` - Pause playback
- `/volup [amount]` - Increase volume (default: 10)
- `/voldown [amount]` - Decrease volume (default: 10)
- `/list` - List up to 20 recently downloaded files with inline buttons to play them.
- `/mode [audio|remux|video]` - Show or set the download mode (persisted).
- `/update` - Update `yt-dlp` to the latest release seamlessly.
- `/btconnect` / `/btdisconnect` / `/btreconnect` / `/btstatus` - Bluetooth control (`/btreconnect` kicks a stuck connection; only advertised when `BT_DEVICE_MAC` is set).
- `/sshstatus` / `/sshrestart` - Inspect/restart the SSH keepalive session.
- `/airplaystatus` - Show whether the AirPlay receiver is running.
- `/airplayupdate` - Pull the latest AirPlay receiver image (restarts the receiver if it changed).
- `/help` - Show the help message.
