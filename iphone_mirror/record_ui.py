"""Recording (4K60 MP4, game + mic audio) and OBS Mode for iPhone Mirror.

All wiring lives here so ui.py needs no edits: __main__.py calls
setup_recording(win) once after creating the window.

- Ctrl+R toggles recording (also from the system-tray menu).
- Recording saves one MP4 to ~/Videos/4LE Mirror/ : quality comes from
  Settings (1080p60 / 4K60 / 4K30 / 8K30 — 4K and 8K are upscale from the
  ~1080p AirPlay stream, iPhone screen is not native 4K/8K).
  Game/device audio + mic mixed in, volumes from Settings.
  If no mic is found, game audio still records.
- Settings... (tray menu or Ctrl+,) opens the Settings dialog: recording
  quality, Wi-Fi/USB connection, mic + game volume, Always on Top, OBS Mode.
  Settings also has: Vertical mode (1080x1920 Shorts live), Auto-record on
  iPhone connect, and screenshot + recording folder pickers.
- Screenshot: Ctrl+S or tray menu "Screenshot" (folder from Settings).
- Auto-record: if on in Settings, recording starts by itself when the
  iPhone connects, and stops + saves when the iPhone disconnects.
- OBS Mode (tray menu) switches the frameless phone-shaped window to a normal
  window with a title bar, so OBS Window Capture can grab it easily.
  OBS me: Window Capture source -> window "iPhone Mirror" select karo.
  Game Capture use mat karo — Qt window usme black dikhta hai.
"""
import array
import logging
import math
import time
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut

from .recorder import MicCapture, Recorder
from .settings_ui import open_settings

log = logging.getLogger(__name__)


def _pcm_level(pcm):
    """RMS level 0..1 from int16 PCM bytes — audio aa raha hai ya nahi, ek nazar me."""
    if not pcm:
        return 0.0
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if not a:
        return 0.0
    rms = math.sqrt(sum(x * x for x in a) / len(a)) / 32768.0
    return min(1.0, rms * 3.0)


def setup_recording(win):
    win.recording = False
    win.recorder = None
    win._rec_started = None  # monotonic start time, for the REC timer in the pill
    win._mic = None
    win._auto_started = False
    win._audio_level = 0.0  # 0..1, bottom bar meter ke liye (game + mic)
    win.obs_mode = bool(win.settings.get("obs_mode", False))

    def on_device_audio(pcm):
        """Device (game) audio hook from Player.write — runs on the audio thread."""
        win._audio_level = max(_pcm_level(pcm), win._audio_level * 0.92)
        if win.recording and win.recorder is not None:
            win.recorder.write_audio(pcm)

    def on_mic_chunk(pcm):
        win._audio_level = max(_pcm_level(pcm), win._audio_level * 0.92)
        if win.recording and win.recorder is not None:
            win.recorder.write_audio(None, pcm)

    def toggle_record():
        if win.recording:
            win.recording = False
            win._rec_started = None
            mic, rec = win._mic, win.recorder
            win._mic, win.recorder = None, None
            try:
                if mic is not None:
                    mic.stop()
            except Exception:
                pass
            try:
                if rec is not None:
                    rec.stop()
            except Exception:
                pass
            win._hint("Recording saved")
            win.update()
            return
        if win.state != "mirroring":
            win._hint("Mirror pehle start karo, phir record karo")
            return
        try:
            custom = (win.settings.get("record_folder") or "").strip()
            folder = Path(custom) if custom else Path.home() / "Videos" / "4LE Mirror"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / time.strftime("4LE Mirror %Y-%m-%d %H-%M-%S.mp4")
            rec = Recorder(
                str(path),
                game_volume=float(win.settings.get("game_volume", 1.0)),
                mic_volume=float(win.settings.get("mic_volume", 1.2)),
                out_w=int(win.settings.get("record_width", 3840)),
                out_h=int(win.settings.get("record_height", 2160)),
                out_fps=int(win.settings.get("record_fps", 60)),
            )
            rec.start()
        except Exception:
            log.exception("recording start failed")
            win._hint("Recording start nahi hui")
            return
        win.recorder = rec
        win.recording = True
        win._rec_started = time.monotonic()
        if win.settings.get("mic_record", True):
            try:
                win._mic = MicCapture(on_mic_chunk)
                win._mic.start()
            except Exception:
                win._mic = None
        rw = int(win.settings.get("record_width", 3840))
        rf = int(win.settings.get("record_fps", 60))
        win._hint(f"REC — {rw}p{rf} MP4, game + mic")
        win.update()

    def toggle_obs_mode():
        """Panel is always a normal opaque window now (DouWan-style), so OBS
        Window Capture always works — no separate OBS Mode switch needed."""
        win.obs_mode = not win.obs_mode
        win.settings["obs_mode"] = win.obs_mode
        win.settings.save()
        win._hint("Panel hamesha OBS-ready hai" if win.obs_mode else "OBS Mode off")

    win.toggle_record = toggle_record
    win.toggle_obs_mode = toggle_obs_mode
    win.on_device_audio = on_device_audio

    # auto-record: stop + save when the iPhone disconnects, allow a fresh
    # auto-start on the next connection
    orig_on_event = win.on_event

    def on_event(e, info):
        orig_on_event(e, info)
        if e == "mirror_stopped":
            win._auto_started = False
            if win.recording:
                toggle_record()

    win.on_event = on_event

    # feed every frame to the recorder + hook device audio once (audio flows while mirroring)
    orig_on_frame = win.on_frame

    def on_frame(arr, src_w, src_h):
        orig_on_frame(arr, src_w, src_h)
        if (
            win.state == "mirroring"
            and win.settings.get("auto_record", False)
            and not win.recording
            and not win._auto_started
        ):
            win._auto_started = True
            toggle_record()
        if win.recording and win.recorder is not None:
            win.recorder.write_video_frame(arr, arr.shape[1], arr.shape[0])
        player = getattr(getattr(win, "rx", None), "player", None)
        if player is not None and getattr(player, "on_pcm", None) is None:
            player.on_pcm = on_device_audio

    win.on_frame = on_frame

    # stop recording cleanly when the window closes
    orig_close = win.closeEvent

    def close_event(e):
        orig_close(e)
        # tray minimize ne event ignore kiya ho to recording chalti rahe —
        # sirf asli quit par recording band karo aur file save karo
        if e.isAccepted() and win.recording:
            toggle_record()

    win.closeEvent = close_event

    # Ctrl+R record + Ctrl+, settings shortcuts, tray menu actions (no ui.py edits needed)
    win._rec_shortcut = QShortcut(QKeySequence("Ctrl+R"), win)
    win._rec_shortcut.activated.connect(toggle_record)
    win._settings_shortcut = QShortcut(QKeySequence("Ctrl+,"), win)
    win._settings_shortcut.activated.connect(lambda: open_settings(win))
    win._shot_shortcut = QShortcut(QKeySequence("Ctrl+S"), win)
    win._shot_shortcut.activated.connect(lambda: win.screenshot())
    tray_menu = getattr(win, "_tray_menu", None)
    if tray_menu is not None:
        tray_menu.addSeparator()
        settings_action = QAction("Settings...  Ctrl+,", tray_menu)
        settings_action.triggered.connect(lambda: open_settings(win))
        tray_menu.addAction(settings_action)
        rec_action = QAction("Record Screen  Ctrl+R", tray_menu)
        rec_action.triggered.connect(toggle_record)
        tray_menu.addAction(rec_action)
        shot_action = QAction("Screenshot  Ctrl+S", tray_menu)
        shot_action.triggered.connect(lambda: win.screenshot())
        tray_menu.addAction(shot_action)
        obs_action = QAction("OBS Mode (normal window)", tray_menu, checkable=True, checked=win.obs_mode)
        obs_action.triggered.connect(toggle_obs_mode)
        tray_menu.addAction(obs_action)
