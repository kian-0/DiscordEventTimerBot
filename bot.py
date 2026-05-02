"""
bot.py — Event timer bot (consolidated)

One bot application per process, but the *primary* bot does double duty:
it hosts the control panel AND plays audio in a voice channel. Auxiliary
bots are optional extras for additional voice channels. They log in and
stay idle until you toggle them on from the panel.

Modes (set via BOT_MODE env var):
  primary : Hosts the panel, runs the timer, plays audio in its own VC,
            and broadcasts events for any aux bots to pick up.
  aux     : Logs in, joins no VC by default. Watches for panel commands
            telling it to join a VC and start playing announcements.

Coordination between primary and aux bots happens via JSON code blocks
posted in LOG_CHANNEL_ID, which is separate from the human-facing
PANEL_CHANNEL_ID where the button panel lives. This keeps the chatter
out of users' faces while still requiring zero extra infrastructure.
"""

import os
import re
import json
import hashlib
import asyncio
import shutil
import tempfile
import atexit
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set, Dict, Any

import yaml
import discord
from discord.ext import commands, tasks
from discord import ui


# ==============================================================================
# Config loading
# ==============================================================================

CONFIG_PATH = Path(__file__).parent / "config.yaml"

if not CONFIG_PATH.exists():
    raise RuntimeError(
        f"config.yaml not found at {CONFIG_PATH}. "
        "Copy config.yaml.template to config.yaml and edit it."
    )

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CONFIG: Dict[str, Any] = yaml.safe_load(f)

MAX_SECONDS: int = int(CONFIG.get("max_seconds", 35 * 60))

# Voice channels the system *can* use. Each has an id, label, and tag list.
VOICE_CHANNELS: List[Dict[str, Any]] = CONFIG.get("voice_channels", [])
if not VOICE_CHANNELS:
    raise RuntimeError("config.yaml must define at least one voice_channels entry.")

# Primary's default VC — first entry unless the user names one explicitly.
PRIMARY_DEFAULT_VC: int = int(
    CONFIG.get("primary_default_voice_channel_id")
    or VOICE_CHANNELS[0]["id"]
)

# Lookup: vc_id -> tag set. Tag matching is case-insensitive (we lowercase
# everything on load) so config typos like "Team1" vs "team1" don't bite.
def _norm_tags(tags) -> Set[str]:
    if not tags:
        return {"all"}
    return {str(t).lower() for t in tags}

CHANNEL_ROUTING: Dict[int, Set[str]] = {
    int(vc["id"]): _norm_tags(vc.get("tags", ["all"])) for vc in VOICE_CHANNELS
}
CHANNEL_LABELS: Dict[int, str] = {
    int(vc["id"]): str(vc.get("label", f"VC {vc['id']}")) for vc in VOICE_CHANNELS
}

EVENTS_RAW: List[Dict[str, Any]] = CONFIG.get("events", [])
SPECIAL_TRIGGERS: List[Dict[str, Any]] = CONFIG.get("special_triggers", []) or []

AUDIO_BACKEND: str = CONFIG.get("audio", {}).get("backend", "gtts")
EDGE_TTS_VOICE: str = CONFIG.get("audio", {}).get("edge_tts_voice", "en-US-GuyNeural")
PRERECORDED_LINES: Dict[str, str] = CONFIG.get("audio", {}).get("prerecorded", {}) or {}

ALLOWED_ROLE_ID: Optional[int] = CONFIG.get("permissions", {}).get("allowed_role_id")


# ==============================================================================
# Helpers
# ==============================================================================

def parse_mmss(mmss: str) -> int:
    m = re.fullmatch(r"(\d{1,2}):([0-5]\d)", mmss.strip())
    if not m:
        raise ValueError("Time must be in MM:SS format (e.g., 33:30).")
    return int(m.group(1)) * 60 + int(m.group(2))


def fmt_mmss(total_seconds: int) -> str:
    total_seconds = max(0, total_seconds)
    m, s = divmod(total_seconds, 60)
    return f"{m:02d}:{s:02d}"


def is_allowed(interaction: discord.Interaction) -> bool:
    if ALLOWED_ROLE_ID is None:
        return True
    member = interaction.user
    if not isinstance(member, discord.Member):
        return False
    return any(r.id == ALLOWED_ROLE_ID for r in member.roles)


# ==============================================================================
# Audio — pre-recorded lookup + TTS fallback
# ==============================================================================

_tts_dir: str = tempfile.mkdtemp(prefix="event_timer_tts_")
_tts_cache: Dict[str, str] = {}


def _cleanup_tts_dir():
    shutil.rmtree(_tts_dir, ignore_errors=True)

atexit.register(_cleanup_tts_dir)


def _cache_filename(prefix: str, message: str) -> str:
    digest = hashlib.md5(message.encode("utf-8")).hexdigest()[:16]
    return os.path.join(_tts_dir, f"{prefix}_{digest}.mp3")


async def _generate_edge_tts(message: str) -> str:
    try:
        import edge_tts
    except ImportError:
        raise RuntimeError("edge-tts is not installed. Run: uv sync --extra edge")
    path = _cache_filename("edge", message)
    communicate = edge_tts.Communicate(message, voice=EDGE_TTS_VOICE)
    await communicate.save(path)
    return path


def _generate_gtts(message: str) -> str:
    try:
        from gtts import gTTS
    except ImportError:
        raise RuntimeError("gtts is not installed. Run: uv sync")
    path = _cache_filename("gtts", message)
    gTTS(text=message, lang="en").save(path)
    return path


async def get_audio_path(message: str) -> Optional[str]:
    if message in PRERECORDED_LINES:
        path = PRERECORDED_LINES[message]
        if os.path.exists(path):
            return path
        print(f"[Audio] Pre-recorded file missing for '{message}': {path}")

    if message in _tts_cache and os.path.exists(_tts_cache[message]):
        return _tts_cache[message]

    if AUDIO_BACKEND == "prerecorded_only":
        print(f"[Audio] No pre-recorded file for '{message}' and backend is prerecorded_only — skipping.")
        return None

    try:
        if AUDIO_BACKEND == "edge_tts":
            path = await _generate_edge_tts(message)
        elif AUDIO_BACKEND == "gtts":
            path = await asyncio.to_thread(_generate_gtts, message)
        else:
            raise RuntimeError(f"Unknown audio backend: '{AUDIO_BACKEND}'")
        _tts_cache[message] = path
        return path
    except Exception as e:
        print(f"[Audio] Failed to generate TTS for '{message}': {e}")
        return None


async def prewarm_audio_cache(messages: List[str]):
    print("[Audio] Pre-warming audio cache...")
    results = await asyncio.gather(*[get_audio_path(m) for m in messages], return_exceptions=True)
    ok = sum(1 for r in results if isinstance(r, str))
    print(f"[Audio] Pre-warm complete: {ok}/{len(messages)} files ready.")


# ==============================================================================
# Voice helpers
# ==============================================================================

async def connect_to_channel(
    bot: commands.Bot, voice_channel_id: int
) -> Optional[discord.VoiceClient]:
    """Connect/move the bot to the given VC. Returns the VoiceClient or None."""
    channel = bot.get_channel(voice_channel_id)
    if channel is None:
        try:
            fetched = await bot.fetch_channel(voice_channel_id)
            if isinstance(fetched, discord.VoiceChannel):
                channel = fetched
        except Exception:
            channel = None

    if channel is None or not isinstance(channel, discord.VoiceChannel):
        print(f"[Voice] Channel not found / not a voice channel: {voice_channel_id}")
        return None

    vc: Optional[discord.VoiceClient] = discord.utils.get(bot.voice_clients, guild=channel.guild)
    try:
        if vc and vc.is_connected():
            if vc.channel.id != channel.id:
                await vc.move_to(channel)
            return vc
        return await channel.connect(reconnect=True, timeout=15)
    except Exception as e:
        print(f"[Voice] Failed to connect/move to {voice_channel_id}: {e}")
        return None


async def disconnect_voice(bot: commands.Bot) -> None:
    for vc in list(bot.voice_clients):
        try:
            if vc.is_playing():
                vc.stop()
            await vc.disconnect(force=True)
        except Exception as e:
            print(f"[Voice] Disconnect error: {e}")


async def play_audio_in_channel(bot: commands.Bot, voice_channel_id: int, message: str):
    vc = await connect_to_channel(bot, voice_channel_id)
    if vc is None:
        return

    audio_path = await get_audio_path(message)
    if audio_path is None:
        return

    if vc.is_playing():
        vc.stop()

    source = discord.FFmpegPCMAudio(audio_path)
    done = asyncio.Event()

    def _after(err: Optional[Exception]):
        if err:
            print(f"[Voice] Playback error: {err}")
        bot.loop.call_soon_threadsafe(done.set)

    vc.play(source, after=_after)
    await done.wait()


# ==============================================================================
# Countdown timer (primary only)
# ==============================================================================

@dataclass(frozen=True)
class TimerEvent:
    at_remaining_seconds: int
    message: str
    tag: str = "all"


@dataclass
class TimerState:
    running: bool = False
    paused: bool = False
    remaining: int = 0
    start_seconds: int = 0


class CountdownTimer:
    def __init__(self, bot: commands.Bot, events: List[TimerEvent], control_channel_id: int):
        self.bot = bot
        self.events = sorted(events, key=lambda e: e.at_remaining_seconds, reverse=True)
        self.control_channel_id = control_channel_id

        self._task: Optional[asyncio.Task] = None
        self._start_seconds: int = 0
        self._start_monotonic: float = 0.0
        self._paused: bool = False
        self._pause_started: float = 0.0
        self._paused_elapsed: float = 0.0
        self._fired: Set[int] = set()
        self._lock = asyncio.Lock()

        self.on_state_change: Optional[Any] = None
        self.on_local_announce: Optional[Any] = None  # for primary's own playback

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def paused(self) -> bool:
        return self._paused

    def remaining(self) -> int:
        if not self.running:
            return 0
        loop = asyncio.get_running_loop()
        if self._paused:
            elapsed = self._pause_started - self._start_monotonic - self._paused_elapsed
        else:
            elapsed = loop.time() - self._start_monotonic - self._paused_elapsed
        return max(0, round(self._start_seconds - elapsed))

    def snapshot(self) -> TimerState:
        return TimerState(
            running=self.running,
            paused=self._paused,
            remaining=self.remaining(),
            start_seconds=self._start_seconds,
        )

    async def _notify(self):
        if self.on_state_change:
            try:
                await self.on_state_change()
            except Exception as e:
                print("[Timer] state change handler error:", repr(e))

    async def _cancel_task_no_lock(self):
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def start(self, start_seconds: int):
        async with self._lock:
            await self._cancel_task_no_lock()
            self._start_seconds = start_seconds
            self._paused = False
            self._paused_elapsed = 0.0
            self._fired.clear()
            self._task = asyncio.create_task(self._run())
        await self._notify()

    async def stop(self, reset: bool = True):
        async with self._lock:
            await self._cancel_task_no_lock()
            if reset:
                self._start_seconds = 0
                self._start_monotonic = 0.0
                self._paused = False
                self._paused_elapsed = 0.0
                self._fired.clear()
        await self._notify()

    async def pause(self):
        async with self._lock:
            if not self.running or self._paused:
                return
            self._paused = True
            self._pause_started = asyncio.get_running_loop().time()
        await self._notify()

    async def resume(self):
        async with self._lock:
            if not self.running or not self._paused:
                return
            now = asyncio.get_running_loop().time()
            self._paused_elapsed += now - self._pause_started
            self._paused = False
        await self._notify()

    async def adjust(self, delta_seconds: int):
        async with self._lock:
            if not self.running:
                return
            self._start_seconds = max(0, self._start_seconds + delta_seconds)
        await self._notify()

    async def _run(self):
        loop = asyncio.get_running_loop()
        self._start_monotonic = loop.time()

        prev_remaining = self._start_seconds
        await self._check_events(prev_remaining, prev_remaining)

        try:
            while True:
                await asyncio.sleep(0.3)
                if self._paused:
                    continue
                curr_remaining = self.remaining()
                await self._check_events(prev_remaining, curr_remaining)
                if curr_remaining <= 0:
                    break
                prev_remaining = curr_remaining
        except asyncio.CancelledError:
            raise
        finally:
            if not self._paused:
                await self._notify()

    async def _broadcast(self, payload: dict):
        try:
            ch = self.bot.get_channel(self.control_channel_id)
            if ch is None:
                ch = await self.bot.fetch_channel(self.control_channel_id)
            if not hasattr(ch, "send"):
                print("[Primary] Control channel is not sendable:", type(ch))
                return
            await ch.send("```json\n" + json.dumps(payload) + "\n```")
        except Exception as e:
            print("[Primary] Failed to broadcast:", repr(e))

    async def announce(self, message: str, tag: str = "all"):
        """Fire an announcement: trigger primary's local playback AND broadcast to aux."""
        tag = (tag or "all").lower()
        # Local primary playback
        if self.on_local_announce:
            try:
                asyncio.create_task(self.on_local_announce(message, tag))
            except Exception as e:
                print("[Primary] local announce failed:", e)
        # Broadcast for aux bots
        await self._broadcast({"type": "announce", "message": message, "tag": tag})

    async def broadcast_stop(self):
        await self._broadcast({"type": "stop"})

    async def broadcast_aux_command(self, aux_id: str, command: str, **extra):
        payload = {"type": "aux_cmd", "aux_id": aux_id, "command": command, **extra}
        await self._broadcast(payload)

    async def _check_events(self, prev_remaining: int, curr_remaining: int):
        for ev in self.events:
            t = ev.at_remaining_seconds
            if t in self._fired:
                continue
            if (prev_remaining > t >= curr_remaining) or (prev_remaining == t == curr_remaining):
                self._fired.add(t)
                await self.announce(ev.message, ev.tag)


# ==============================================================================
# Control panel
# ==============================================================================

class StartAtModal(ui.Modal, title="Start timer at..."):
    mmss = ui.TextInput(
        label="Time (MM:SS)",
        placeholder="e.g. 33:30",
        min_length=4,
        max_length=5,
        required=True,
    )

    def __init__(self, panel: "ControlPanel"):
        super().__init__()
        self.panel = panel

    async def on_submit(self, interaction: discord.Interaction):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return
        try:
            secs = parse_mmss(self.mmss.value)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        if secs <= 0 or secs > MAX_SECONDS:
            await interaction.response.send_message(
                f"Time must be between 00:01 and {fmt_mmss(MAX_SECONDS)}.",
                ephemeral=True,
            )
            return
        if self.panel.timer.running:
            await interaction.response.send_message(
                "Timer is already running. Stop it first.", ephemeral=True
            )
            return
        await self.panel.timer.start(secs)
        await self.panel.timer.announce(f"Timer started. {fmt_mmss(secs)} remaining.")
        await interaction.response.send_message(f"Timer started at {fmt_mmss(secs)}.", ephemeral=True)


_BUTTON_STYLE_MAP = {
    "primary": discord.ButtonStyle.primary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
    "secondary": discord.ButtonStyle.secondary,
}


class SpecialTriggerButton(ui.Button):
    def __init__(self, panel: "ControlPanel", trig: Dict[str, Any]):
        style = _BUTTON_STYLE_MAP.get(trig.get("style", "secondary"), discord.ButtonStyle.secondary)
        row = int(trig.get("row", 4))
        super().__init__(
            label=str(trig.get("label", trig.get("id", "trigger"))),
            style=style,
            row=row,
            custom_id=f"wwm_special_{trig['id']}",
        )
        self.panel = panel
        self.trig = trig

    async def callback(self, interaction: discord.Interaction):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return

        ttype = self.trig.get("type", "single")
        tag = self.trig.get("tag", "all")
        label = self.trig.get("label", self.trig["id"])

        if ttype == "single":
            message = self.trig.get("message", "")
            if not message:
                await interaction.response.send_message(f"'{label}' is misconfigured: no message.", ephemeral=True)
                return
            await interaction.response.send_message(f"Triggered: {label}", ephemeral=True)
            await self.panel.timer.announce(message, tag)

        elif ttype == "sequence":
            messages = self.trig.get("messages", []) or []
            interval = float(self.trig.get("interval", 1.0))
            if not messages:
                await interaction.response.send_message(f"'{label}' is misconfigured: no messages.", ephemeral=True)
                return
            await interaction.response.send_message(
                f"Triggered: {label} ({len(messages)} calls)", ephemeral=True
            )

            async def _run_sequence():
                for i, msg in enumerate(messages):
                    await self.panel.timer.announce(msg, tag)
                    if i < len(messages) - 1:
                        await asyncio.sleep(interval)

            asyncio.create_task(_run_sequence())

        else:
            await interaction.response.send_message(
                f"'{label}' has unknown type '{ttype}'.", ephemeral=True
            )


class MoveChannelButton(ui.Button):
    """One button per available voice channel. Active channel is highlighted green and disabled."""

    def __init__(self, panel: "ControlPanel", vc_id: int, label: str, row: int):
        is_active = vc_id == panel.primary_vc_id
        super().__init__(
            label=label,
            style=discord.ButtonStyle.success if is_active else discord.ButtonStyle.secondary,
            row=row,
            custom_id=f"wwm_move_primary_{vc_id}",
            disabled=is_active,
        )
        self.panel = panel
        self.vc_id = vc_id

    async def callback(self, interaction: discord.Interaction):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return
        if self.vc_id == self.panel.primary_vc_id:
            await interaction.response.send_message(
                f"Primary is already in **{CHANNEL_LABELS.get(self.vc_id, self.vc_id)}**.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok = await self.panel.move_primary(self.vc_id)
        if ok:
            await interaction.followup.send(
                f"Primary moved to **{CHANNEL_LABELS.get(self.vc_id, self.vc_id)}**.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                "Could not move primary — see console for details.", ephemeral=True
            )


class AuxToggleButton(ui.Button):
    """One button per registered aux bot. Cycles: Off → join target VC → Off."""

    def __init__(self, panel: "ControlPanel", aux_id: str, row: int):
        super().__init__(
            label=f"Aux {aux_id}: …",
            style=discord.ButtonStyle.secondary,
            row=row,
            custom_id=f"wwm_aux_toggle_{aux_id}",
        )
        self.panel = panel
        self.aux_id = aux_id

    async def callback(self, interaction: discord.Interaction):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return

        aux = self.panel.aux_status.get(self.aux_id)
        if aux is None:
            await interaction.response.send_message(
                f"Aux {self.aux_id} is not online.", ephemeral=True
            )
            return

        # Pick a sensible target: any VC that is NOT currently occupied by primary or another aux.
        occupied = {self.panel.primary_vc_id} | {
            a.current_vc_id for aid, a in self.panel.aux_status.items()
            if aid != self.aux_id and a.current_vc_id is not None
        }
        candidates = [vc_id for vc_id in CHANNEL_ROUTING.keys() if vc_id not in occupied]

        if aux.current_vc_id is None:
            # Currently off — turn on by sending it to the first free VC
            if not candidates:
                await interaction.response.send_message(
                    "No free voice channel available for this aux.", ephemeral=True
                )
                return
            target = candidates[0]
            await interaction.response.send_message(
                f"Aux {self.aux_id} → joining **{CHANNEL_LABELS[target]}**…", ephemeral=True
            )
            await self.panel.timer.broadcast_aux_command(self.aux_id, "join", voice_channel_id=target)
        else:
            # Currently on — turn off
            await interaction.response.send_message(
                f"Aux {self.aux_id} → disconnecting…", ephemeral=True
            )
            await self.panel.timer.broadcast_aux_command(self.aux_id, "leave")


class ControlPanelView(ui.View):
    def __init__(self, panel: "ControlPanel"):
        super().__init__(timeout=None)
        self.panel = panel

        # Row 2: one button per voice channel (replaces the old dropdown)
        for vc_id, label in CHANNEL_LABELS.items():
            self.add_item(MoveChannelButton(panel, vc_id, label, row=2))

        # Row 3: one toggle button per registered aux
        for i, aux_id in enumerate(panel.expected_aux_ids):
            row = 3
            self.add_item(AuxToggleButton(panel, aux_id, row=row))

        # Row 4+: special triggers from config
        for trig in SPECIAL_TRIGGERS:
            try:
                self.add_item(SpecialTriggerButton(panel, trig))
            except Exception as e:
                print(f"[Panel] failed to add special trigger {trig.get('id')!r}: {e}")

    @ui.button(label="Start", style=discord.ButtonStyle.success, row=0, custom_id="wwm_start")
    async def start_button(self, interaction: discord.Interaction, button: ui.Button):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return
        if self.panel.timer.running:
            await interaction.response.send_message("Timer is already running. Stop it first.", ephemeral=True)
            return
        await self.panel.timer.start(MAX_SECONDS)
        await self.panel.timer.announce(f"Timer started. {fmt_mmss(MAX_SECONDS)} remaining.")
        await interaction.response.send_message("Timer started.", ephemeral=True)

    @ui.button(label="Start at…", style=discord.ButtonStyle.primary, row=0, custom_id="wwm_startat")
    async def startat_button(self, interaction: discord.Interaction, button: ui.Button):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return
        await interaction.response.send_modal(StartAtModal(self.panel))

    @ui.button(label="Stop", style=discord.ButtonStyle.danger, row=0, custom_id="wwm_stop")
    async def stop_button(self, interaction: discord.Interaction, button: ui.Button):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return
        if not self.panel.timer.running:
            await interaction.response.send_message("Timer is not running.", ephemeral=True)
            return
        await self.panel.timer.stop(reset=True)
        await self.panel.timer.announce("Timer stopped.")
        await self.panel.timer.broadcast_stop()
        await interaction.response.send_message("Timer stopped.", ephemeral=True)

    @ui.button(label="Pause / Resume", style=discord.ButtonStyle.secondary, row=1, custom_id="wwm_pause")
    async def pause_button(self, interaction: discord.Interaction, button: ui.Button):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return
        if not self.panel.timer.running:
            await interaction.response.send_message("Timer is not running.", ephemeral=True)
            return
        if self.panel.timer.paused:
            await self.panel.timer.resume()
            await interaction.response.send_message("Resumed.", ephemeral=True)
        else:
            await self.panel.timer.pause()
            await interaction.response.send_message("Paused.", ephemeral=True)

    @ui.button(label="+30s", style=discord.ButtonStyle.secondary, row=1, custom_id="wwm_add30")
    async def add30_button(self, interaction: discord.Interaction, button: ui.Button):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return
        if not self.panel.timer.running:
            await interaction.response.send_message("Timer is not running.", ephemeral=True)
            return
        await self.panel.timer.adjust(30)
        await interaction.response.send_message("Added 30 seconds.", ephemeral=True)

    @ui.button(label="-30s", style=discord.ButtonStyle.secondary, row=1, custom_id="wwm_sub30")
    async def sub30_button(self, interaction: discord.Interaction, button: ui.Button):
        if not is_allowed(interaction):
            await interaction.response.send_message("You don't have permission.", ephemeral=True)
            return
        if not self.panel.timer.running:
            await interaction.response.send_message("Timer is not running.", ephemeral=True)
            return
        await self.panel.timer.adjust(-30)
        await interaction.response.send_message("Subtracted 30 seconds.", ephemeral=True)


@dataclass
class AuxStatus:
    aux_id: str
    online: bool = False
    current_vc_id: Optional[int] = None


class ControlPanel:
    """Manages the persistent button panel on the primary bot."""

    def __init__(
        self,
        bot: commands.Bot,
        timer: CountdownTimer,
        control_channel_id: int,
        primary_vc_id: int,
        expected_aux_ids: List[str],
    ):
        self.bot = bot
        self.timer = timer
        self.control_channel_id = control_channel_id
        self.primary_vc_id = primary_vc_id
        self.expected_aux_ids = expected_aux_ids
        self.message: Optional[discord.Message] = None
        self.view: Optional[ControlPanelView] = None
        self.aux_status: Dict[str, AuxStatus] = {
            aid: AuxStatus(aux_id=aid) for aid in expected_aux_ids
        }
        timer.on_state_change = self.refresh

    def _build_embed(self) -> discord.Embed:
        state = self.timer.snapshot()
        if not state.running:
            status = "⏸ Idle"
            color = discord.Color.greyple()
        elif state.paused:
            status = f"⏸ Paused at `{fmt_mmss(state.remaining)}`"
            color = discord.Color.orange()
        else:
            status = f"▶ Running — `{fmt_mmss(state.remaining)}` remaining"
            color = discord.Color.green()

        embed = discord.Embed(
            title="Event Timer Panel",
            description=status,
            color=color,
        )

        primary_label = CHANNEL_LABELS.get(self.primary_vc_id, str(self.primary_vc_id))
        bot_lines = [f"**Primary:** ✅ in `{primary_label}`"]
        for aid in self.expected_aux_ids:
            aux = self.aux_status[aid]
            if not aux.online:
                bot_lines.append(f"**Aux {aid}:** ⏳ offline")
            elif aux.current_vc_id is None:
                bot_lines.append(f"**Aux {aid}:** 💤 idle")
            else:
                lbl = CHANNEL_LABELS.get(aux.current_vc_id, str(aux.current_vc_id))
                bot_lines.append(f"**Aux {aid}:** 🔊 in `{lbl}`")
        embed.add_field(name="Bots", value="\n".join(bot_lines), inline=False)
        embed.set_footer(text=f"Max: {fmt_mmss(MAX_SECONDS)}  •  Press a button to control the timer")
        return embed

    async def _get_channel(self) -> Optional[discord.TextChannel]:
        ch = self.bot.get_channel(self.control_channel_id)
        if ch is None:
            try:
                ch = await self.bot.fetch_channel(self.control_channel_id)
            except Exception as e:
                print("[Panel] could not fetch control channel:", e)
                return None
        if not isinstance(ch, discord.TextChannel):
            print("[Panel] control channel is not a text channel")
            return None
        return ch

    async def _delete_old_panels(self, channel: discord.TextChannel):
        try:
            async for msg in channel.history(limit=50):
                if msg.author.id != self.bot.user.id:
                    continue
                if msg.embeds and msg.embeds[0].title and "Event Timer" in msg.embeds[0].title:
                    try:
                        await msg.delete()
                    except Exception:
                        pass
        except Exception as e:
            print("[Panel] failed while cleaning old panels:", e)

    async def post(self):
        channel = await self._get_channel()
        if channel is None:
            return
        await self._delete_old_panels(channel)
        self.message = await channel.send(embed=self._build_embed(), view=self.view)
        print("[Panel] posted control panel")

    async def refresh(self):
        if self.message is None:
            return
        try:
            await self.message.edit(embed=self._build_embed(), view=self.view)
        except discord.NotFound:
            print("[Panel] panel message was deleted, reposting")
            await self.post()
        except Exception as e:
            print("[Panel] refresh failed:", e)

    async def move_primary(self, new_vc_id: int) -> bool:
        if new_vc_id not in CHANNEL_ROUTING:
            print(f"[Panel] move_primary: unknown VC id {new_vc_id}")
            return False
        vc = await connect_to_channel(self.bot, new_vc_id)
        if vc is None:
            return False
        self.primary_vc_id = new_vc_id
        # Rebuild view so the active-channel button highlight updates
        self.view = ControlPanelView(self)
        self.bot.add_view(self.view)
        await self.refresh()
        return True

    def update_aux(self, aux_id: str, *, online: Optional[bool] = None, current_vc_id: Optional[int] = -1):
        """current_vc_id sentinel: -1 means 'don't update'. None means 'set to None'."""
        if aux_id not in self.aux_status:
            self.aux_status[aux_id] = AuxStatus(aux_id=aux_id)
        a = self.aux_status[aux_id]
        if online is not None:
            a.online = online
        if current_vc_id != -1:
            a.current_vc_id = current_vc_id


# ==============================================================================
# Bot setup
# ==============================================================================

def make_bot() -> commands.Bot:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.guilds = True
    intents.voice_states = True
    return commands.Bot(command_prefix="!", intents=intents)


BOT_MODE = os.getenv("BOT_MODE", "").lower()
TOKEN = os.getenv("DISCORD_BOT_TOKEN")
PANEL_CHANNEL_ID = int(os.getenv("PANEL_CHANNEL_ID", "0"))
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))
AUX_ID = os.getenv("AUX_ID", "").strip()  # e.g. "1", "2"
EXPECTED_AUX_IDS_STR = os.getenv("EXPECTED_AUX_IDS", "").strip()
EXPECTED_AUX_IDS: List[str] = [
    x.strip() for x in EXPECTED_AUX_IDS_STR.split(",") if x.strip()
] if EXPECTED_AUX_IDS_STR else []

if not TOKEN:
    raise RuntimeError("Set DISCORD_BOT_TOKEN.")
if not PANEL_CHANNEL_ID:
    raise RuntimeError("Set PANEL_CHANNEL_ID.")
if not LOG_CHANNEL_ID:
    raise RuntimeError("Set LOG_CHANNEL_ID.")
if BOT_MODE not in {"primary", "aux"}:
    raise RuntimeError("Set BOT_MODE=primary or BOT_MODE=aux.")
if BOT_MODE == "aux" and not AUX_ID:
    raise RuntimeError("Aux bot must have AUX_ID set (e.g. AUX_ID=1).")

bot = make_bot()

timer_events = [
    TimerEvent(
        at_remaining_seconds=parse_mmss(ev["at"]),
        message=ev["message"],
        tag=str(ev.get("tag", "all")).lower(),
    )
    for ev in EVENTS_RAW
]


def _collect_all_messages() -> List[str]:
    seen: Set[str] = set()
    result: List[str] = []
    def add(msg: str):
        if msg and msg not in seen:
            seen.add(msg)
            result.append(msg)
    for ev in EVENTS_RAW:
        add(ev["message"])
    for trig in SPECIAL_TRIGGERS:
        if trig.get("type") == "sequence":
            for m in trig.get("messages", []):
                add(m)
        else:
            add(trig.get("message", ""))
    return result


_all_event_messages = _collect_all_messages()


def _extract_json_block(content: str) -> Optional[dict]:
    m = re.search(r"```json\s*(\{.*?\})\s*```", content, flags=re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


# ==============================================================================
# PRIMARY MODE
# ==============================================================================

if BOT_MODE == "primary":
    timer = CountdownTimer(bot, timer_events, LOG_CHANNEL_ID)
    panel = ControlPanel(
        bot,
        timer,
        PANEL_CHANNEL_ID,
        primary_vc_id=PRIMARY_DEFAULT_VC,
        expected_aux_ids=EXPECTED_AUX_IDS,
    )

    primary_play_lock = asyncio.Lock()
    _primary_playing = False

    async def _primary_play_local(message: str, tag: str):
        """Play a callout in the primary's own VC if the tag routes there."""
        my_tags = CHANNEL_ROUTING.get(panel.primary_vc_id, {"all"})
        if tag != "all" and tag not in my_tags and "all" not in my_tags:
            return
        global _primary_playing
        async with primary_play_lock:
            _primary_playing = True
            try:
                await play_audio_in_channel(bot, panel.primary_vc_id, message)
            finally:
                _primary_playing = False

    timer.on_local_announce = _primary_play_local

    @bot.event
    async def on_ready():
        print(f"[Primary] Logged in as {bot.user} (ID {bot.user.id})")
        print(f"[Primary] PANEL_CHANNEL_ID={PANEL_CHANNEL_ID}")
        print(f"[Primary] LOG_CHANNEL_ID={LOG_CHANNEL_ID}")
        print(f"[Primary] Default VC={PRIMARY_DEFAULT_VC}")

        if panel.view is None:
            panel.view = ControlPanelView(panel)
            bot.add_view(panel.view)

        await asyncio.sleep(2)
        await connect_to_channel(bot, panel.primary_vc_id)
        await prewarm_audio_cache(_all_event_messages)
        await panel.post()
        primary_voice_watchdog.start()

    @tasks.loop(seconds=15)
    async def primary_voice_watchdog():
        if _primary_playing:
            return
        vc = discord.utils.get(bot.voice_clients)
        if vc is None or not vc.is_connected():
            await connect_to_channel(bot, panel.primary_vc_id)

    @bot.event
    async def on_message(message: discord.Message):
        # Watch the LOG channel for aux status updates
        if message.channel.id == LOG_CHANNEL_ID and message.author.bot and message.author.id != bot.user.id:
            payload = _extract_json_block(message.content)
            if payload:
                ptype = payload.get("type")
                if ptype == "aux_status":
                    aid = str(payload.get("aux_id", ""))
                    if aid:
                        panel.update_aux(
                            aid,
                            online=bool(payload.get("online", True)),
                            current_vc_id=payload.get("current_vc_id", None),
                        )
                        await panel.refresh()
        await bot.process_commands(message)

    @bot.command(name="ping")
    async def cmd_ping(ctx: commands.Context):
        await ctx.send("pong")


# ==============================================================================
# AUX MODE
# ==============================================================================

else:
    aux_play_lock = asyncio.Lock()
    _aux_playing = False
    _aux_current_vc: Optional[int] = None

    async def _publish_status():
        try:
            ch = bot.get_channel(LOG_CHANNEL_ID) or await bot.fetch_channel(LOG_CHANNEL_ID)
            await ch.send(
                "```json\n"
                + json.dumps({
                    "type": "aux_status",
                    "aux_id": AUX_ID,
                    "online": True,
                    "current_vc_id": _aux_current_vc,
                })
                + "\n```"
            )
        except Exception as e:
            print(f"[Aux {AUX_ID}] failed to publish status:", e)

    @bot.event
    async def on_ready():
        print(f"[Aux {AUX_ID}] Logged in as {bot.user} (ID {bot.user.id})")
        print(f"[Aux {AUX_ID}] LOG_CHANNEL_ID={LOG_CHANNEL_ID}")
        print(f"[Aux {AUX_ID}] AUDIO_BACKEND={AUDIO_BACKEND}")
        await prewarm_audio_cache(_all_event_messages)
        await _publish_status()
        aux_voice_watchdog.start()

    @tasks.loop(seconds=15)
    async def aux_voice_watchdog():
        """If we're supposed to be in a VC and got disconnected, reconnect."""
        if _aux_playing or _aux_current_vc is None:
            return
        vc = discord.utils.get(bot.voice_clients)
        if vc is None or not vc.is_connected():
            await connect_to_channel(bot, _aux_current_vc)

    @bot.event
    async def on_message(message: discord.Message):
        if message.channel.id != LOG_CHANNEL_ID:
            return
        if not message.author.bot:
            return

        payload = _extract_json_block(message.content)
        if not payload:
            return

        ptype = payload.get("type")
        global _aux_playing, _aux_current_vc

        if ptype == "aux_cmd":
            if str(payload.get("aux_id", "")) != AUX_ID:
                return
            cmd = payload.get("command")
            if cmd == "join":
                target = int(payload.get("voice_channel_id", 0))
                if target:
                    print(f"[Aux {AUX_ID}] join {target}")
                    vc = await connect_to_channel(bot, target)
                    _aux_current_vc = target if vc else None
                    await _publish_status()
            elif cmd == "leave":
                print(f"[Aux {AUX_ID}] leave")
                await disconnect_voice(bot)
                _aux_current_vc = None
                await _publish_status()

        elif ptype == "announce":
            if _aux_current_vc is None:
                return
            msg = payload.get("message", "")
            tag = str(payload.get("tag", "all")).lower()
            if not msg:
                return
            my_tags = CHANNEL_ROUTING.get(_aux_current_vc, {"all"})
            if tag != "all" and tag not in my_tags and "all" not in my_tags:
                return
            print(f"[Aux {AUX_ID}] announce in {_aux_current_vc} (tag={tag}): {msg}")
            async with aux_play_lock:
                _aux_playing = True
                try:
                    await play_audio_in_channel(bot, _aux_current_vc, msg)
                finally:
                    _aux_playing = False

        elif ptype == "stop":
            vc = discord.utils.get(bot.voice_clients)
            if vc and vc.is_playing():
                vc.stop()


# ==============================================================================
# Run
# ==============================================================================

bot.run(TOKEN)