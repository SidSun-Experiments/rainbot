
import logging
import os
import platform
import asyncio
import json
import subprocess
import re
import time
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, ContextTypes, CommandHandler, MessageHandler, CallbackQueryHandler, filters
from telegram.error import NetworkError, TimedOut, BadRequest

# Configuration
TOKEN = os.environ.get("TELEGRAM_TOKEN")
ALLOWED_USER_IDS = os.environ.get("ALLOWED_USER_IDS", "")
RAINBOT_DIR = os.path.expanduser(
    os.environ.get("RAINBOT_DIR", "").strip() or os.path.dirname(os.path.abspath(__file__))
)
# Snap mpv can't write to /tmp easily, default to home dir
MPV_SOCKET = os.path.expanduser(
    os.environ.get("MPV_SOCKET", "").strip() or os.path.join(os.path.expanduser("~"), "rainbot_mpv_socket")
)
YTDLP_PATH = os.path.expanduser(
    os.environ.get("YTDLP_PATH", "").strip() or os.path.join(RAINBOT_DIR, "yt-dlp")
)
DOWNLOAD_DIR = os.path.expanduser(
    os.environ.get("DOWNLOAD_DIR", "").strip() or "downloads"
)

# Media extensions we recognize in the library (yt-dlp may produce any of these depending on mode)
MEDIA_EXTS = (".mp3", ".m4a", ".opus", ".webm", ".ogg", ".oga", ".aac", ".flac", ".wav", ".mp4", ".mkv")

# Download mode:
#   audio - native bestaudio stream, no ffmpeg transcode (fastest)
#   remux - stream-copy audio into a single .m4a container (no re-encode)
#   video - download full video (mpv plays it; bandwidth-heavy)
VALID_MODES = ("audio", "remux", "video")
DEFAULT_DOWNLOAD_MODE = os.environ.get("DOWNLOAD_MODE", "audio")
MODE_FILE = os.path.join(DOWNLOAD_DIR, ".mode")
PLAYBACK_FILE = os.path.join(DOWNLOAD_DIR, ".playback")

# Bluetooth device + SSH keepalive configuration
BT_DEVICE_MAC = os.environ.get("BT_DEVICE_MAC", "").strip()
BT_ENABLED = bool(BT_DEVICE_MAC)
SSH_KEEPALIVE_TARGET = os.environ.get("SSH_KEEPALIVE_TARGET", "localhost")
SSH_KEEPALIVE_ENABLED = os.environ.get("SSH_KEEPALIVE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "")
# Optional explicit user/key so the session doesn't silently depend on which user
# the bot runs as or on ssh's default key discovery. Empty => use ssh defaults.
SSH_KEEPALIVE_USER = os.environ.get("SSH_KEEPALIVE_USER", "")
SSH_KEEPALIVE_KEY = os.environ.get("SSH_KEEPALIVE_KEY", "")

# AirPlay 2 receiver (shairport-sync, run via rootless Podman). Runs only while
# the bot's own playback is paused/stopped, so the two sources never fight over
# the speaker.
AIRPLAY_ENABLED = os.environ.get("AIRPLAY_ENABLED", "1").strip().lower() not in ("0", "false", "no", "")
AIRPLAY_NAME = os.environ.get("AIRPLAY_NAME", "Rainbot")
# shairport-sync audio backend inside the container: pipewire | pulseaudio | alsa
AIRPLAY_OUTPUT = os.environ.get("AIRPLAY_OUTPUT", "pipewire")
AIRPLAY_IMAGE = os.environ.get("AIRPLAY_IMAGE", "").strip() or "docker.io/mikebrady/shairport-sync:latest"
# Initial AirPlay 2 volume advertised on connect, as a 0-100 percentage
# (translated to shairport-sync's -30.0..0.0 dB AirPlay volume scale).
AIRPLAY_DEFAULT_VOLUME_RAW = os.environ.get("AIRPLAY_DEFAULT_VOLUME", "").strip() or "80"
AIRPLAY_CONTAINER = "rainbot-airplay"
AIRPLAY_POLL_INTERVAL = 2
# After the bot takes the speaker, don't re-enable the receiver for this long
# (covers the gap before mpv actually reports "playing").
AIRPLAY_HOLD_SECONDS = 5

# Setup logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.WARNING
)

# Ensure download directory exists
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

def is_media(filename):
    return filename.lower().endswith(MEDIA_EXTS)

def resolved_ssh_target():
    """Return the ssh destination, applying SSH_KEEPALIVE_USER if no user@ is set.
    Empty user => rely on ssh's default (the user the bot process runs as)."""
    target = SSH_KEEPALIVE_TARGET
    if SSH_KEEPALIVE_USER and "@" not in target:
        target = f"{SSH_KEEPALIVE_USER}@{target}"
    return target

def load_mode():
    """Load the persisted download mode, falling back to the env default then 'audio'."""
    try:
        with open(MODE_FILE) as f:
            mode = f.read().strip()
            if mode in VALID_MODES:
                return mode
    except (OSError, ValueError):
        pass
    return DEFAULT_DOWNLOAD_MODE if DEFAULT_DOWNLOAD_MODE in VALID_MODES else "audio"

def save_mode(mode):
    try:
        with open(MODE_FILE, "w") as f:
            f.write(mode)
    except OSError as e:
        logging.warning(f"Could not persist mode: {e}")

def save_playback_state(filename, pos=0, paused=False):
    """Persist the now-playing track so we can resume after a reboot."""
    try:
        with open(PLAYBACK_FILE, "w") as f:
            json.dump({"file": filename, "pos": pos, "paused": paused}, f)
    except OSError as e:
        logging.warning(f"Could not persist playback state: {e}")

def load_playback_state():
    try:
        with open(PLAYBACK_FILE) as f:
            data = json.load(f)
            if data.get("file"):
                return data
    except (OSError, ValueError):
        pass
    return None

# Runtime-switchable active download mode (changed via /mode, persisted to MODE_FILE)
current_mode = load_mode()

# Handle to the supervised SSH keepalive child process
ssh_keepalive_proc = None
ssh_keepalive_task = None

# Handle to the supervised `podman run` client for the shairport-sync container
airplay_proc = None
airplay_task = None
airplay_lock = None
airplay_started_at = 0
airplay_hold_until = 0
airplay_error = None

async def check_allowed(update: Update):
    if not ALLOWED_USER_IDS:
        return True # Allow all if not configured

    allowed_ids = [int(x.strip()) for x in ALLOWED_USER_IDS.split(",") if x.strip()]
    user_id = update.effective_user.id
    if user_id not in allowed_ids:
        # Check if callback_query exists (for button clicks)
        if update.callback_query:
            await update.callback_query.answer("🚫 Unauthorized", show_alert=True)
        else:
            await update.message.reply_text("🚫 You are not authorized to use this bot.")
        return False
    return True

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    await context.bot.send_message(
        chat_id=update.effective_chat.id, 
        text="🌧️ Rainbot Online!\n\nSend me a YouTube link to play audio.\nUse /help to see controls.\nUse /list to see your library."
    )

# Published to Telegram's command menu on startup. Keep in sync with the /help text below.
def get_bot_commands():
    commands = [
        ("play", "Resume playback (restores last track after a reboot)"),
        ("pause", "Pause playback"),
        ("volup", "Increase volume (default 10)"),
        ("voldown", "Decrease volume (default 10)"),
        ("list", "List downloaded files to play"),
        ("mode", "Show/set download mode (audio|remux|video)"),
        ("update", "Update yt-dlp to latest version"),
    ]
    if BT_ENABLED:
        commands += [
            ("btconnect", "Connect the BT device"),
            ("btdisconnect", "Disconnect the BT device"),
            ("btreconnect", "Kick a stuck BT connection"),
            ("btstatus", "Show BT connection status"),
        ]
    commands += [
        ("sshstatus", "Show SSH keepalive session status"),
        ("sshrestart", "Restart the SSH keepalive session"),
        ("airplaystatus", "Show AirPlay receiver status"),
        ("airplayupdate", "Pull the latest AirPlay receiver image"),
        ("help", "Show the help message"),
    ]
    return commands

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    sections = [
        """🎧 **Rainbot Controls**

/play - Resume playback (restores last track after a reboot)
/pause - Pause playback
/volup [amount] - Increase volume (default 10)
/voldown [amount] - Decrease volume (default 10)
/list - List downloaded files to play
/mode [audio|remux|video] - Show/set download mode
/update - Update yt-dlp to latest version""",
    ]
    if BT_ENABLED:
        sections.append(
            """🔵 **Bluetooth**
/btconnect - Connect the BT device
/btdisconnect - Disconnect the BT device
/btreconnect - Kick a stuck connection (disconnect ➜ connect)
/btstatus - Show BT connection status"""
        )
    sections.append(
        """🔗 **Keepalive**
/sshstatus - Show SSH keepalive session status
/sshrestart - Restart the SSH keepalive session"""
    )
    sections.append(
        """📡 **AirPlay**
/airplaystatus - Show AirPlay receiver status (on only while the bot is paused)
/airplayupdate - Pull the latest AirPlay receiver image"""
    )
    sections.append(
        """/help - Show this help message

Send a **YouTube URL** to download and play."""
    )
    await update.message.reply_markdown("\n\n".join(sections))

async def send_mpv_command(command_list):
    """Sends a JSON command to the mpv IPC socket."""
    if not os.path.exists(MPV_SOCKET):
        return False, "MPV is not running."

    try:
        reader, writer = await asyncio.open_unix_connection(path=MPV_SOCKET)
        payload = json.dumps({"command": command_list}) + "\n"
        writer.write(payload.encode())
        await writer.drain()

        # Read response (optional, but good to check)
        data = await reader.readline()
        writer.close()
        await writer.wait_closed()

        return True, data.decode().strip()
    except Exception as e:
        return False, str(e)

def get_player_keyboard():
    keyboard = [
        [InlineKeyboardButton("⏯ Play/Pause", callback_data="toggle_play")],
        [InlineKeyboardButton("🔉 Vol -", callback_data="voldown"), InlineKeyboardButton("🔊 Vol +", callback_data="volup")]
    ]
    return InlineKeyboardMarkup(keyboard)

async def play_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    await release_speaker()
    success, msg = await send_mpv_command(["set_property", "pause", False])
    if success:
        await update.message.reply_text("▶️ Resumed.", reply_markup=get_player_keyboard())
        return

    # mpv isn't running (e.g. after a reboot) — fall back to restoring the last track.
    state = load_playback_state()
    if state and os.path.exists(state["file"]):
        await play_file(state["file"], update.message.reply_text, start_pos=state.get("pos", 0), paused=False)
    else:
        await update.message.reply_text(f"❌ Error: {msg}")

async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    success, msg = await send_mpv_command(["set_property", "pause", True])
    if success:
        await update.message.reply_text("⏸️ Paused.", reply_markup=get_player_keyboard())
    else:
        await update.message.reply_text(f"❌ Error: {msg}")

async def change_volume(update: Update, context: ContextTypes.DEFAULT_TYPE, amount: int):
    if not await check_allowed(update): return

    # Check if user provided a specific amount
    if context.args:
        try:
            amount = int(context.args[0])
            # If command is voldown, invert user input if they gave a positive number
            if "voldown" in update.message.text and amount > 0:
                amount = -amount
            # If command is volup, ensure positive
            if "volup" in update.message.text:
                amount = abs(amount)
        except ValueError:
            await update.message.reply_text("Usage: /volup [amount] or /voldown [amount]")
            return

    success, msg = await send_mpv_command(["add", "volume", amount])
    if success:
         # Get new volume to show user
        _, vol_resp = await send_mpv_command(["get_property", "volume"])
        try:
            vol_data = json.loads(vol_resp)
            new_vol = vol_data.get("data", "unknown")
        except:
            new_vol = "?"

        direction = "Cw" if amount > 0 else "Qw"
        await update.message.reply_text(f"{direction} Volume: {new_vol}%")
    else:
        await update.message.reply_text(f"❌ Error: {msg}")

async def volup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await change_volume(update, context, 10)

async def voldown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await change_volume(update, context, -10)

async def _load_into_mpv(filename, start_pos=0, paused=False):
    """Load a file into mpv (reusing a running instance or spawning one) and persist state."""
    if not paused:
        await release_speaker()
    # Try to reuse a running mpv instance via IPC first
    ipc_success, _ = await send_mpv_command(["loadfile", filename, "replace"])

    if ipc_success:
        # Ensure it loops if reusing the instance
        await send_mpv_command(["set_property", "loop-file", "inf"])
        if start_pos and start_pos > 0:
            await send_mpv_command(["seek", start_pos, "absolute"])
        await send_mpv_command(["set_property", "pause", paused])
    else:
        # Start new MPV instance
        mpv_cmd = [
            "mpv",
            f"--input-ipc-server={MPV_SOCKET}",
            "--no-terminal",
            "--loop=inf",
        ]
        if start_pos and start_pos > 0:
            mpv_cmd.append(f"--start={start_pos}")
        if paused:
            mpv_cmd.append("--pause")
        mpv_cmd.append(filename)

        # We start it as a subprocess but don't wait for it
        await asyncio.create_subprocess_exec(
            *mpv_cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )

    # Remember what's playing so we can resume across restarts/reboots
    save_playback_state(filename, start_pos, paused)

async def play_file(filename, reply_func, start_pos=0, paused=False):
    """Refactored logic to play a file using mpv."""
    if not os.path.exists(filename):
         await reply_func("❌ Error: File not found.")
         return

    await _load_into_mpv(filename, start_pos=start_pos, paused=paused)

    try:
        await reply_func(f"🎶 Playing: {os.path.basename(filename)}", reply_markup=get_player_keyboard())
    except TypeError:
        await reply_func(f"🎶 Playing: {os.path.basename(filename)}")

async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return

    url = update.message.text.strip()
    if "youtube.com" not in url and "youtu.be" not in url:
        await update.message.reply_text("That doesn't look like a YouTube link.")
        return

    await update.message.reply_text(f"⏳ Downloading ({current_mode})... please wait.")

    cmd = [
        YTDLP_PATH,
        "-o", f"{DOWNLOAD_DIR}/%(title)s [%(id)s].%(ext)s",
        "--no-playlist",
        "--print", "after_move:filepath",
        "--no-simulate",
    ]
    if current_mode == "audio":
        # Native audio-only stream, no ffmpeg transcode (fastest)
        cmd += ["-f", "bestaudio"]
    elif current_mode == "remux":
        # Stream-copy audio into a single .m4a container (no re-encode)
        cmd += ["-f", "bestaudio", "--remux-video", "m4a"]
    else:  # video
        cmd += ["-f", "best"]
    cmd.append(url)

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    stdout, stderr = await process.communicate()

    if process.returncode != 0:
        error_msg = stderr.decode().strip()
        short_err = error_msg.split('\n')[-1] if error_msg else "Unknown error"
        await update.message.reply_text(f"❌ Download failed:\n{short_err}")
        return

    lines = stdout.decode().strip().split('\n')
    filename = lines[-1].strip() if lines else ""

    if not os.path.exists(filename):
        # Fallback
        files = [os.path.join(DOWNLOAD_DIR, f) for f in os.listdir(DOWNLOAD_DIR) if is_media(f)]
        if not files:
             await update.message.reply_text("❌ Error: Could not locate downloaded file.")
             return
        filename = max(files, key=os.path.getctime)

    await update.message.reply_text(f"✅ Downloaded: {os.path.basename(filename)}")
    await play_file(filename, update.message.reply_text)

def ytdlp_release_asset():
    """Return the yt-dlp GitHub release binary name for the current OS/arch."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system == "linux":
        if machine in ("x86_64", "amd64"):
            return "yt-dlp_linux"
        if machine in ("aarch64", "arm64"):
            return "yt-dlp_linux_aarch64"
        # Other Linux architectures (e.g. armv7l): arch-independent zipimport binary
        return "yt-dlp"
    if system == "darwin":
        return "yt-dlp_macos"
    return "yt-dlp"

async def update_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return

    current_version = "Unknown"
    if os.path.exists(YTDLP_PATH):
        try:
            curr_ver_cmd = [YTDLP_PATH, "--version"]
            curr_ver_proc = await asyncio.create_subprocess_exec(
                *curr_ver_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            stdout, _ = await curr_ver_proc.communicate()
            if curr_ver_proc.returncode == 0:
                current_version = stdout.decode().strip()
        except Exception:
            pass

    asset = ytdlp_release_asset()
    await update.message.reply_text(f"⏳ Downloading latest yt-dlp ({asset})...")

    cmd = [
        "curl", "-fL",
        f"https://github.com/yt-dlp/yt-dlp/releases/latest/download/{asset}",
        "-o", f"{YTDLP_PATH}.tmp"
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE
    )
    _, stderr = await process.communicate()

    if process.returncode != 0:
        error_msg = stderr.decode().strip()
        short_err = error_msg.split('\n')[-1] if error_msg else "Unknown error"
        await update.message.reply_text(f"❌ Update failed:\n{short_err}")
        return

    try:
        os.chmod(f"{YTDLP_PATH}.tmp", 0o755)

        # Try getting version of new file
        new_ver_cmd = [f"{YTDLP_PATH}.tmp", "--version"]
        new_ver_proc = await asyncio.create_subprocess_exec(
            *new_ver_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        stdout, _ = await new_ver_proc.communicate()
        new_version = stdout.decode().strip() if new_ver_proc.returncode == 0 else "Unknown"

        if new_version == current_version and current_version != "Unknown":
            os.remove(f"{YTDLP_PATH}.tmp")
            await update.message.reply_text(f"✅ yt-dlp is already up-to-date (version: {current_version})")
        else:
            os.replace(f"{YTDLP_PATH}.tmp", YTDLP_PATH)
            if current_version == "Unknown":
                await update.message.reply_text(f"✅ yt-dlp installed: {new_version}")
            else:
                await update.message.reply_text(f"✅ yt-dlp updated: {current_version} ➡️ {new_version}")

    except Exception as e:
        if os.path.exists(f"{YTDLP_PATH}.tmp"):
            os.remove(f"{YTDLP_PATH}.tmp")
        await update.message.reply_text(f"❌ Error setting up yt-dlp: {e}")

async def list_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return

    files = [f for f in os.listdir(DOWNLOAD_DIR) if is_media(f)]
    if not files:
        await update.message.reply_text("📂 No files found.")
        return

    # Sort by modification time (newest first)
    files.sort(key=lambda x: os.path.getmtime(os.path.join(DOWNLOAD_DIR, x)), reverse=True)

    # Limit to top 20 to avoid large messages
    files = files[:20]

    keyboard = []
    for idx, f_name in enumerate(files):
        # Use index in callback to avoid length limits
        keyboard.append([InlineKeyboardButton(f_name, callback_data=f"play:{idx}")])

    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text("📂 **Your Library**:", reply_markup=reply_markup)

def get_mode_keyboard():
    row = [
        InlineKeyboardButton(("✅ " if m == current_mode else "") + m.capitalize(), callback_data=f"set_mode:{m}")
        for m in VALID_MODES
    ]
    return InlineKeyboardMarkup([row])

async def mode_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    global current_mode

    if context.args:
        requested = context.args[0].strip().lower()
        if requested in VALID_MODES:
            current_mode = requested
            save_mode(current_mode)
            await update.message.reply_text(f"✅ Download mode set to: *{current_mode}*", parse_mode="Markdown")
        else:
            await update.message.reply_text(f"Usage: /mode {'|'.join(VALID_MODES)}")
        return

    await update.message.reply_text(
        f"⚙️ Current download mode: *{current_mode}*\n\n"
        "• *audio* – native audio stream, no conversion (fastest)\n"
        "• *remux* – single .m4a container (no re-encode)\n"
        "• *video* – full video\n\n"
        "Tap to change (applies to the next download):",
        parse_mode="Markdown",
        reply_markup=get_mode_keyboard(),
    )

async def change_volume_query(query, amount: int):
    success, msg = await send_mpv_command(["add", "volume", amount])
    if success:
        _, vol_resp = await send_mpv_command(["get_property", "volume"])
        try:
            vol_data = json.loads(vol_resp)
            new_vol = vol_data.get("data", "unknown")
            try:
                new_vol = int(float(new_vol))
            except:
                pass
        except:
            new_vol = "?"
        
        direction = "🔊" if amount > 0 else "🔉"
        await query.answer(f"{direction} Volume: {new_vol}%")
    else:
        await query.answer(f"❌ Error: {msg}")

async def button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    global current_mode

    query = update.callback_query
    data = query.data

    if data.startswith("play:"):
        await query.answer()
        try:
            idx = int(data.split(":")[1])
            files = [f for f in os.listdir(DOWNLOAD_DIR) if is_media(f)]
            files.sort(key=lambda x: os.path.getmtime(os.path.join(DOWNLOAD_DIR, x)), reverse=True)

            if 0 <= idx < len(files):
                filename = os.path.join(DOWNLOAD_DIR, files[idx])
                await play_file(filename, query.edit_message_text)
            else:
                await query.edit_message_text("❌ File not found (list might be outdated).")
        except Exception as e:
            await query.edit_message_text(f"❌ Error: {str(e)}")
    elif data == "toggle_play":
        success, pause_resp = await send_mpv_command(["get_property", "pause"])
        if success:
            try:
                pause_data = json.loads(pause_resp)
                is_paused = pause_data.get("data", False)
                if is_paused:
                    await release_speaker()
                await send_mpv_command(["set_property", "pause", not is_paused])
                state = "▶️ Resumed" if is_paused else "⏸️ Paused"
                await query.answer(state)
            except:
                await query.answer("❌ Error reading state")
        else:
            # mpv isn't running (e.g. after a reboot) — restore the last track.
            state = load_playback_state()
            if state and os.path.exists(state["file"]):
                await play_file(state["file"], query.edit_message_text, start_pos=state.get("pos", 0), paused=False)
                await query.answer("▶️ Resumed")
            else:
                await query.answer(f"❌ Error: {pause_resp}")
    elif data == "volup":
        await change_volume_query(query, 10)
    elif data == "voldown":
        await change_volume_query(query, -10)
    elif data.startswith("set_mode:"):
        requested = data.split(":")[1]
        if requested in VALID_MODES:
            current_mode = requested
            save_mode(current_mode)
            await query.answer(f"Mode: {current_mode}")
            try:
                await query.edit_message_text(
                    f"⚙️ Download mode set to: *{current_mode}* (applies to the next download).",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
        else:
            await query.answer("Unknown mode")

# ---------------------------------------------------------------------------
# Bluetooth control
# ---------------------------------------------------------------------------

async def run_cmd(args):
    """Run a subprocess, returning (returncode, stdout, stderr) as stripped strings."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return proc.returncode, stdout.decode().strip(), stderr.decode().strip()

def _last_line(text):
    lines = [l for l in text.splitlines() if l.strip()]
    return lines[-1] if lines else ""

async def btconnect_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    if not BT_DEVICE_MAC:
        await update.message.reply_text("⚠️ BT_DEVICE_MAC is not set in .env.")
        return
    await update.message.reply_text("🔵 Connecting Bluetooth...")
    rc, out, err = await run_cmd(["bluetoothctl", "connect", BT_DEVICE_MAC])
    msg = _last_line(out) or _last_line(err) or "(no output)"
    await update.message.reply_text(("✅ " if rc == 0 else "❌ ") + msg)

async def btdisconnect_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    if not BT_DEVICE_MAC:
        await update.message.reply_text("⚠️ BT_DEVICE_MAC is not set in .env.")
        return
    await update.message.reply_text("🔵 Disconnecting Bluetooth...")
    rc, out, err = await run_cmd(["bluetoothctl", "disconnect", BT_DEVICE_MAC])
    msg = _last_line(out) or _last_line(err) or "(no output)"
    await update.message.reply_text(("✅ " if rc == 0 else "❌ ") + msg)

async def btreconnect_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    if not BT_DEVICE_MAC:
        await update.message.reply_text("⚠️ BT_DEVICE_MAC is not set in .env.")
        return
    # The "kick": disconnect, pause, then reconnect — for the stuck "active but silent" state.
    await update.message.reply_text("🔄 Reconnecting Bluetooth (disconnect ➜ connect)...")
    _, out_d, err_d = await run_cmd(["bluetoothctl", "disconnect", BT_DEVICE_MAC])
    await asyncio.sleep(2)
    _, out_c, err_c = await run_cmd(["bluetoothctl", "connect", BT_DEVICE_MAC])
    down = _last_line(out_d) or _last_line(err_d) or "(no output)"
    up = _last_line(out_c) or _last_line(err_c) or "(no output)"
    await update.message.reply_text(f"⬇️ {down}\n⬆️ {up}")

async def btstatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    if not BT_DEVICE_MAC:
        await update.message.reply_text("⚠️ BT_DEVICE_MAC is not set in .env.")
        return
    rc, out, err = await run_cmd(["bluetoothctl", "info", BT_DEVICE_MAC])
    if not out:
        await update.message.reply_text(f"❌ {err or 'Could not get device info.'}")
        return
    connected = "unknown"
    for line in out.splitlines():
        if line.strip().startswith("Connected:"):
            connected = line.strip().split(":", 1)[1].strip()
            break
    icon = "🟢" if connected == "yes" else "🔴"
    await update.message.reply_text(f"{icon} Connected: {connected}\n\n```\n{out}\n```", parse_mode="Markdown")

# ---------------------------------------------------------------------------
# SSH keepalive supervisor — holds a real login session open so BT/pipewire
# stays alive (lingering isn't enough; a session is required).
# ---------------------------------------------------------------------------

async def ssh_keepalive_supervisor():
    global ssh_keepalive_proc
    backoff = 5
    while True:
        try:
            target = resolved_ssh_target()
            ssh_cmd = [
                "ssh", "-N",
                "-o", "BatchMode=yes",
                "-o", "ExitOnForwardFailure=yes",
                "-o", "ServerAliveInterval=30",
                "-o", "ServerAliveCountMax=3",
                "-o", "StrictHostKeyChecking=accept-new",
            ]
            # Explicit key: pin it and disable default key discovery so only this
            # identity is offered.
            if SSH_KEEPALIVE_KEY:
                ssh_cmd += ["-o", "IdentitiesOnly=yes", "-i", os.path.expanduser(SSH_KEEPALIVE_KEY)]
            ssh_cmd.append(target)
            ssh_keepalive_proc = await asyncio.create_subprocess_exec(
                *ssh_cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            logging.warning(f"SSH keepalive started (pid {ssh_keepalive_proc.pid}) -> {SSH_KEEPALIVE_TARGET}")
            await ssh_keepalive_proc.wait()
            logging.warning("SSH keepalive session ended; will reconnect shortly...")
        except asyncio.CancelledError:
            if ssh_keepalive_proc and ssh_keepalive_proc.returncode is None:
                ssh_keepalive_proc.terminate()
            raise
        except Exception as e:
            logging.warning(f"SSH keepalive error: {e}")
        ssh_keepalive_proc = None
        await asyncio.sleep(backoff)

async def sshstatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    if not SSH_KEEPALIVE_ENABLED:
        await update.message.reply_text("🔌 SSH keepalive is disabled (SSH_KEEPALIVE_ENABLED=0).")
        return
    if ssh_keepalive_proc and ssh_keepalive_proc.returncode is None:
        await update.message.reply_text(
            f"🟢 SSH keepalive running (pid {ssh_keepalive_proc.pid}) → {resolved_ssh_target()}"
        )
    else:
        await update.message.reply_text(
            f"🔴 SSH keepalive not connected → {resolved_ssh_target()} (supervisor will retry)."
        )

async def sshrestart_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    if not SSH_KEEPALIVE_ENABLED:
        await update.message.reply_text("🔌 SSH keepalive is disabled (SSH_KEEPALIVE_ENABLED=0).")
        return
    if ssh_keepalive_proc and ssh_keepalive_proc.returncode is None:
        ssh_keepalive_proc.terminate()
        await update.message.reply_text("🔄 Restarting SSH keepalive session...")
    else:
        await update.message.reply_text("♻️ No active session; supervisor will (re)connect shortly.")

# ---------------------------------------------------------------------------
# AirPlay receiver — supervises a shairport-sync container, which is running
# only while the bot's own music is paused or stopped. Removing the container
# is the "off" switch: it drops any active session and withdraws the mDNS
# advertisement.
# ---------------------------------------------------------------------------

def airplay_running():
    return airplay_proc is not None and airplay_proc.returncode is None

async def is_bot_playing():
    """True only if mpv is up and unpaused."""
    ok, resp = await send_mpv_command(["get_property", "pause"])
    if not ok:
        return False
    try:
        return json.loads(resp).get("data") is False
    except ValueError:
        return False

def airplay_volume_pct_to_db(raw_value, default_pct=80.0):
    """Translate a 0-100 percentage to shairport-sync's AirPlay volume scale
    (-30.0 dB = 0%, 0.0 dB = 100%)."""
    try:
        pct = float(raw_value)
    except (TypeError, ValueError):
        logging.warning(f"Invalid AIRPLAY_DEFAULT_VOLUME={raw_value!r}; defaulting to {default_pct:g}%")
        pct = default_pct
    pct = max(0.0, min(100.0, pct))
    db = -30.0 + (pct / 100.0) * 30.0
    # Avoid -0.00 formatting
    return round(db, 2) + 0.0

def write_airplay_config(runtime_dir):
    """Write a minimal shairport-sync.conf setting default_airplay_volume and
    return its absolute host path for bind-mounting into the container."""
    vol_db = airplay_volume_pct_to_db(AIRPLAY_DEFAULT_VOLUME_RAW)
    if os.path.isdir(runtime_dir):
        conf_path = os.path.join(runtime_dir, "rainbot-shairport-sync.conf")
    else:
        conf_path = os.path.join(DOWNLOAD_DIR, ".shairport-sync.conf")
    conf_path = os.path.abspath(conf_path)
    # libconfig requires a float literal (with decimal point) for default_airplay_volume.
    content = f"general = {{\n    default_airplay_volume = {vol_db:.2f};\n}};\n"
    with open(conf_path, "w") as f:
        f.write(content)
    return conf_path

def airplay_podman_cmd():
    # Rootless Podman with --userns=keep-id and --user <uid>:<gid> maps the
    # invoking host user directly into the container so shairport-sync can
    # access this user's PipeWire socket as well as host avahi (via system D-Bus).
    uid, gid = os.getuid(), os.getgid()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    conf_path = write_airplay_config(runtime_dir)
    cmd = [
        "podman", "run", "--rm", "--name", AIRPLAY_CONTAINER,
        "--net", "host",
        "--userns=keep-id",
        "--user", f"{uid}:{gid}",
        "--cap-add", "SYS_NICE",
    ]
    # AppArmor's container profile blocks host D-Bus (needed for avahi); on SELinux
    # hosts disable label separation so host runtime sockets are accessible.
    if os.path.exists("/sys/kernel/security/apparmor"):
        cmd += ["--security-opt", "apparmor=unconfined"]
    if os.path.exists("/sys/fs/selinux"):
        cmd += ["--security-opt", "label=disable"]
    cmd += [
        "-e", "ENABLE_AVAHI=0",
        "-e", "XDG_RUNTIME_DIR=/tmp",
        "-v", f"{conf_path}:/etc/shairport-sync.conf:ro",
        "-v", f"{runtime_dir}/pipewire-0:/tmp/pipewire-0",
        "-v", "/var/run/dbus:/var/run/dbus",
        "-v", "/var/run/avahi-daemon:/var/run/avahi-daemon",
        AIRPLAY_IMAGE,
        "-a", AIRPLAY_NAME, "-o", AIRPLAY_OUTPUT,
    ]
    return cmd

async def remove_airplay_container():
    # -t 0 skips Podman's default 10s SIGTERM grace period for an immediate kill.
    await run_cmd(["podman", "rm", "-f", "-t", "0", AIRPLAY_CONTAINER])

async def start_airplay():
    global airplay_proc, airplay_started_at
    async with airplay_lock:
        if airplay_running():
            return
        # Clear a leftover container (e.g. the bot was killed without cleanup).
        await remove_airplay_container()
        airplay_proc = await asyncio.create_subprocess_exec(
            *airplay_podman_cmd(),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        airplay_started_at = time.monotonic()
        logging.warning(f"AirPlay receiver started (container {AIRPLAY_CONTAINER}) as '{AIRPLAY_NAME}'")

async def stop_airplay():
    global airplay_proc
    if airplay_lock is None or airplay_proc is None:
        return
    async with airplay_lock:
        proc, airplay_proc = airplay_proc, None
        if proc is None or proc.returncode is not None:
            return
        # Force-remove with -t 0 rather than `podman stop`: it is immediate, so the
        # bot's own playback isn't delayed waiting for a graceful shutdown.
        await remove_airplay_container()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        logging.warning("AirPlay receiver stopped")

async def release_speaker():
    """Called right before the bot starts making sound: stop the receiver now
    rather than waiting for the supervisor's next poll."""
    global airplay_hold_until
    airplay_hold_until = time.monotonic() + AIRPLAY_HOLD_SECONDS
    await stop_airplay()

async def airplay_supervisor():
    global airplay_proc, airplay_error
    backoff = 0
    while True:
        try:
            if await is_bot_playing():
                await stop_airplay()
            elif airplay_running():
                if time.monotonic() - airplay_started_at > 10:
                    backoff = 0
            elif time.monotonic() >= airplay_hold_until:
                if airplay_proc is not None:
                    # It exited on its own; back off if it keeps dying right after launch.
                    rc, airplay_proc = airplay_proc.returncode, None
                    if time.monotonic() - airplay_started_at < 10:
                        backoff = min(backoff * 2 or 5, 60)
                        airplay_error = f"container exited with code {rc} (see `podman logs`/run it by hand)"
                        logging.warning(f"AirPlay receiver: {airplay_error}; retrying in {backoff}s")
                        await asyncio.sleep(backoff)
                        continue
                await start_airplay()
                airplay_error = None
        except FileNotFoundError:
            airplay_error = "'podman' not found — install Podman"
            logging.warning(f"AirPlay receiver disabled: {airplay_error}")
            return
        except Exception as e:
            logging.warning(f"AirPlay supervisor error: {e}")
        await asyncio.sleep(AIRPLAY_POLL_INTERVAL)

async def airplaystatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    if not AIRPLAY_ENABLED:
        await update.message.reply_text("🔌 AirPlay receiver is disabled (AIRPLAY_ENABLED=0).")
    elif airplay_running():
        await update.message.reply_text(f"🟢 AirPlay receiver '{AIRPLAY_NAME}' running (container {AIRPLAY_CONTAINER}).")
    elif await is_bot_playing():
        await update.message.reply_text("⏸️ AirPlay receiver off while the bot is playing. /pause to enable it.")
    elif airplay_error:
        await update.message.reply_text(f"🔴 AirPlay receiver not running: {airplay_error}")
    else:
        await update.message.reply_text("🔴 AirPlay receiver not running (supervisor will start it shortly).")

async def get_airplay_image_id():
    """Return the local image ID for AIRPLAY_IMAGE, or empty string if absent."""
    rc, out, _ = await run_cmd(["podman", "image", "inspect", "--format", "{{.Id}}", AIRPLAY_IMAGE])
    return out.strip() if rc == 0 else ""

async def airplayupdate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_allowed(update): return
    await update.message.reply_text(f"⏳ Pulling {AIRPLAY_IMAGE}...")
    try:
        old_id = await get_airplay_image_id()
        rc, out, err = await run_cmd(["podman", "pull", AIRPLAY_IMAGE])
    except FileNotFoundError:
        await update.message.reply_text("❌ 'podman' not found — install Podman.")
        return
    if rc != 0:
        await update.message.reply_text(f"❌ Pull failed:\n{_last_line(err) or _last_line(out) or 'Unknown error'}")
        return
    new_id = await get_airplay_image_id()
    if old_id and new_id == old_id:
        await update.message.reply_text("✅ AirPlay image is already up-to-date.")
        return
    # Recreate the container on the new image; the supervisor starts it again
    # on its next poll (unless the bot is playing).
    if airplay_running():
        await stop_airplay()
        await update.message.reply_text("✅ AirPlay image updated; receiver restarting.")
    else:
        await update.message.reply_text("✅ AirPlay image updated; it will be used the next time the receiver starts.")

# ---------------------------------------------------------------------------
# Playback state persistence + startup restore
# ---------------------------------------------------------------------------

async def playback_state_poller():
    """Periodically snapshot mpv's current file/position/pause for reboot-resume.
    Only writes when the snapshot actually changes, so a paused/idle player
    doesn't keep rewriting the file."""
    last_snapshot = None
    while True:
        try:
            await asyncio.sleep(15)
            if not os.path.exists(MPV_SOCKET):
                continue
            ok_path, path_resp = await send_mpv_command(["get_property", "path"])
            ok_pos, pos_resp = await send_mpv_command(["get_property", "time-pos"])
            ok_pause, pause_resp = await send_mpv_command(["get_property", "pause"])
            if not (ok_path and ok_pos):
                continue
            path = json.loads(path_resp).get("data")
            pos = json.loads(pos_resp).get("data")
            paused = json.loads(pause_resp).get("data", False) if ok_pause else False
            if path and pos is not None:
                snapshot = (path, int(pos), bool(paused))
                if snapshot != last_snapshot:
                    save_playback_state(path, pos, paused)
                    last_snapshot = snapshot
        except asyncio.CancelledError:
            raise
        except Exception:
            continue

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Global error handler. Transient network hiccups talking to the Telegram API are
    expected during long-running polling, so log them concisely; surface anything else
    with a full traceback. (Without this, PTB logs 'No error handlers are registered'
    plus a full traceback for every blip.)"""
    err = context.error
    # NetworkError/TimedOut are transient; BadRequest subclasses NetworkError but is a
    # real malformed-request error, so don't silence it.
    if isinstance(err, (TimedOut, NetworkError)) and not isinstance(err, BadRequest):
        logging.warning(f"Transient network error: {err.__class__.__name__}: {err}")
        return
    logging.error("Unhandled exception while processing update", exc_info=err)

async def on_startup(application):
    # Publish the command list so Telegram's "/" menu matches /help.
    try:
        await application.bot.set_my_commands(get_bot_commands())
    except Exception as e:
        logging.warning(f"Could not publish bot commands: {e}")

    # Restore the last track (paused, cued at last position) after a reboot.
    state = load_playback_state()
    if state and os.path.exists(state["file"]) and not os.path.exists(MPV_SOCKET):
        try:
            await _load_into_mpv(state["file"], start_pos=state.get("pos", 0), paused=True)
            logging.warning(f"Restored playback (paused): {state['file']} @ {state.get('pos', 0)}s")
        except Exception as e:
            logging.warning(f"Could not restore playback: {e}")

    # Start background supervisors on the bot's event loop.
    application.create_task(playback_state_poller())
    if SSH_KEEPALIVE_ENABLED:
        global ssh_keepalive_task
        ssh_keepalive_task = application.create_task(ssh_keepalive_supervisor())
    if AIRPLAY_ENABLED:
        global airplay_task, airplay_lock
        airplay_lock = asyncio.Lock()
        airplay_task = application.create_task(airplay_supervisor())

async def on_shutdown(application):
    # Don't leave the receiver advertising after the bot is gone.
    if airplay_task:
        airplay_task.cancel()
    await stop_airplay()

if __name__ == '__main__':
    if not TOKEN:
        print("Error: TELEGRAM_TOKEN env var not set.")
        exit(1)

    application = ApplicationBuilder().token(TOKEN).post_init(on_startup).post_shutdown(on_shutdown).build()

    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('help', help_command))
    application.add_handler(CommandHandler('play', play_command))
    application.add_handler(CommandHandler('pause', pause_command))
    application.add_handler(CommandHandler('volup', volup_command))
    application.add_handler(CommandHandler('voldown', voldown_command))
    application.add_handler(CommandHandler('list', list_command))
    application.add_handler(CommandHandler('mode', mode_command))
    application.add_handler(CommandHandler('update', update_command))
    application.add_handler(CommandHandler('btconnect', btconnect_command))
    application.add_handler(CommandHandler('btdisconnect', btdisconnect_command))
    application.add_handler(CommandHandler('btreconnect', btreconnect_command))
    application.add_handler(CommandHandler('btstatus', btstatus_command))
    application.add_handler(CommandHandler('sshstatus', sshstatus_command))
    application.add_handler(CommandHandler('sshrestart', sshrestart_command))
    application.add_handler(CommandHandler('airplaystatus', airplaystatus_command))
    application.add_handler(CommandHandler('airplayupdate', airplayupdate_command))
    application.add_handler(CallbackQueryHandler(button_click))
    application.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), handle_url))
    application.add_error_handler(error_handler)

    print("Bot started...")
    application.run_polling()
