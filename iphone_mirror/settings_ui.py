"""Settings dialog for 4LE Mirror — everything the user can set themselves.

Opened from the system-tray menu (Settings...) or with Ctrl+comma.
No ui.py edits needed: record_ui.py wires it into the tray menu + shortcut.

Pro theme: flat dark, neutral borders, gold sirf Save / checked / focus par.

Honest limits shown in the dialog itself:
- 4K and 8K are UPSCALE from the ~1080p AirPlay stream. The iPhone screen
  is not native 4K or 8K, so these settings change the recording file size,
  not the iPhone's own pixels. 8K needs a fast PC or frames will drop.
- Wi-Fi = AirPlay mirroring (the mirror itself). USB = iPhone control only
  (mouse/keyboard via WebDriverAgent); mirroring still comes over Wi-Fi.
  USB control needs Apple Devices from the Microsoft Store first — without
  it, control cannot start (no popup anymore, only a hint in the top bar).
"""
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

PRO_STYLE = """
QDialog {
    background-color: #0e0f13;
    color: #f2f2f2;
}
QLabel {
    color: #d7d7dc;
    font-size: 13px;
}
QComboBox {
    background-color: #17181d;
    color: #f2f2f2;
    border: 1px solid #2a2b31;
    border-radius: 8px;
    padding: 6px 10px;
    min-height: 26px;
}
QComboBox:hover { border: 1px solid #4a4b53; }
QComboBox:focus { border: 1px solid #f5c518; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView {
    background-color: #17181d;
    color: #f2f2f2;
    selection-background-color: #f5c518;
    selection-color: #000000;
    border: 1px solid #2a2b31;
}
QLineEdit {
    background-color: #17181d;
    color: #f2f2f2;
    border: 1px solid #2a2b31;
    border-radius: 8px;
    padding: 6px 10px;
    min-height: 26px;
}
QLineEdit:focus { border: 1px solid #f5c518; }
QPushButton {
    background-color: #1e1f24;
    color: #f2f2f2;
    border: 1px solid #2a2b31;
    border-radius: 8px;
    padding: 6px 14px;
    min-height: 26px;
}
QPushButton:hover { background-color: #26272d; border: 1px solid #4a4b53; }
QPushButton:pressed { background-color: #2e2f36; }
QPushButton#saveBtn {
    background-color: #f5c518;
    color: #000000;
    border: none;
    font-weight: bold;
    min-width: 90px;
}
QPushButton#saveBtn:hover { background-color: #ffd758; }
QPushButton#cancelBtn {
    background-color: #1e1f24;
    color: #f2f2f2;
    border: 1px solid #2a2b31;
}
QCheckBox { color: #d7d7dc; spacing: 8px; }
QCheckBox::indicator {
    width: 18px; height: 18px;
    border: 1px solid #4a4b53; border-radius: 5px;
    background-color: #17181d;
}
QCheckBox::indicator:checked { background-color: #f5c518; border: 1px solid #f5c518; }
QSlider::groove:horizontal {
    height: 6px; background: #2a2b31; border-radius: 3px;
}
QSlider::handle:horizontal {
    width: 18px; height: 18px; margin: -6px 0;
    background: #f5c518; border-radius: 9px;
}
QGroupBox {
    background-color: #17181d;
    color: #f2f2f2;
    border: 1px solid #2a2b31;
    border-radius: 8px;
    margin-top: 10px;
    padding: 10px;
    font-size: 13px;
    font-weight: bold;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #d7d7dc;
}
"""

# label, record_width, record_height, record_fps
QUALITIES = [
    ("1080p — 1920 x 1080 @ 60 fps", 1920, 1080, 60),
    ("4K Upscale — 3840 x 2160 @ 60 fps", 3840, 2160, 60),
    ("4K Upscale — 3840 x 2160 @ 30 fps", 3840, 2160, 30),
    ("8K Upscale — 7680 x 4320 @ 30 fps", 7680, 4320, 30),
]


# mirror (live screen share) qualities — the size/fps the iPhone is asked to send.
# Takes effect on the NEXT iPhone connection (disconnect + reconnect).
MIRROR_QUALITIES = [
    ("720p — 1280 x 720 @ 30 fps", 1280, 720, 30),
    ("720p — 1280 x 720 @ 60 fps", 1280, 720, 60),
    ("1080p — 1920 x 1080 @ 30 fps", 1920, 1080, 30),
    ("1080p — 1920 x 1080 @ 60 fps", 1920, 1080, 60),
    ("1440p — 2560 x 1440 @ 60 fps", 2560, 1440, 60),
    ("8K — 7680 x 4320 @ 30 fps", 7680, 4320, 30),
]


def _mirror_index(settings):
    w = int(settings.get("width", 1920))
    h = int(settings.get("height", 1080))
    f = int(settings.get("fps", 60))
    for i, (_, qw, qh, qf) in enumerate(MIRROR_QUALITIES):
        if (qw, qh, qf) == (w, h, f):
            return i
    return 3


def _quality_index(settings):
    w = int(settings.get("record_width", 3840))
    h = int(settings.get("record_height", 2160))
    f = int(settings.get("record_fps", 60))
    for i, (_, qw, qh, qf) in enumerate(QUALITIES):
        if (qw, qh, qf) == (w, h, f):
            return i
    return 1


def _preflight_text(result):
    """preflight() ka return (bool / dict / str / list / None) -> ek status line.

    Part 1 ka exact return shape is waqt is file ko nahi pata, isliye har
    shape handle hota hai: bool seedha ready/not-ready, dict se device/ios/
    developer_mode/ddi/trust/error lines, list join, baaki str().
    """
    if result is None:
        return "USB check: koi result nahi mila."
    if isinstance(result, bool):
        return ("USB ready — iPhone wire se connect hai." if result
                else "USB not ready — iPhone wire se connect karo, Developer Mode + Trust on karo.")
    if isinstance(result, dict):
        ok = result.get("ok", result.get("available", result.get("ready")))
        lines = []
        for key in ("device", "name", "ios", "developer_mode", "ddi", "trust", "error", "message", "detail"):
            if result.get(key) not in (None, ""):
                lines.append(f"{key}: {result[key]}")
        head = "USB ready." if ok else ("USB not ready." if ok is False else "USB check:")
        return head + (" " + "  \u00b7  ".join(lines) if lines else "")
    if isinstance(result, (list, tuple)):
        return "  \u00b7  ".join(str(x) for x in result) or "USB check: khaali result."
    return str(result)


def _set_autostart(enabled):
    """Windows start hote hi 4LE Mirror chalao — registry Run key (frozen exe only)."""
    if sys.platform != "win32":
        return
    try:
        import winreg
        if not getattr(sys, "frozen", False):
            return
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
        if enabled:
            winreg.SetValueEx(key, "4LE Mirror", 0, winreg.REG_SZ, sys.executable)
        else:
            try:
                winreg.DeleteValue(key, "4LE Mirror")
            except FileNotFoundError:
                pass
        winreg.CloseKey(key)
    except Exception:
        pass

class SettingsDialog(QDialog):
    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.settings = win.settings
        self.setWindowTitle("4LE Mirror — Settings")
        self.setMinimumWidth(540)
        self.setStyleSheet(PRO_STYLE)

        title = QLabel("4LE MIRROR")
        title.setStyleSheet("color: #f2f2f2; font-size: 18px; font-weight: bold;")
        subtitle = QLabel("Settings — sab kuch yahin set karo")
        subtitle.setStyleSheet("color: #9a9aa5; font-size: 12px;")

        presets_label = QLabel("Streamer presets — ek tap me set karo, phir Save dabao:")
        presets_label.setStyleSheet("color: #9a9ca6; font-size: 12px; font-weight: bold;")
        preset_row = QHBoxLayout()
        self.preset_bgmi = QPushButton("BGMI Live 1080p60")
        self.preset_shorts = QPushButton("Shorts Vertical")
        self.preset_best = QPushButton("Best 4K60")
        self.preset_bgmi.clicked.connect(lambda: self._preset(3, 1, False, True))
        self.preset_shorts.clicked.connect(lambda: self._preset(3, 0, True, False))
        self.preset_best.clicked.connect(lambda: self._preset(4, 1, False, False))
        preset_row.addWidget(self.preset_bgmi)
        preset_row.addWidget(self.preset_shorts)
        preset_row.addWidget(self.preset_best)

        form = QFormLayout()

        self.mirror = QComboBox()
        for label, _, _, _ in MIRROR_QUALITIES:
            self.mirror.addItem(label)
        self.mirror.setCurrentIndex(_mirror_index(self.settings))
        form.addRow("Mirror quality:", self.mirror)
        note0 = QLabel("iPhone ko dobara connect karne par lagegi. 60fps sabse smooth hai — AirPlay 60fps se upar nahi bhejta.")
        note0.setWordWrap(True)
        form.addRow("", note0)

        self.vertical = QCheckBox("Vertical mode — 1080x1920 (Shorts live)")
        self.vertical.setChecked(
            int(self.settings.get("width", 1920)) == 1080
            and int(self.settings.get("height", 1080)) == 1920
            and int(self.settings.get("record_width", 3840)) == 1080
            and int(self.settings.get("record_height", 2160)) == 1920
        )
        form.addRow("", self.vertical)
        notev = QLabel("On ho to Mirror + Recording dono 1080x1920 @60 ho jate hain.")
        notev.setWordWrap(True)
        form.addRow("", notev)

        self.auto_record = QCheckBox("Auto-record — iPhone connect hote hi recording shuru")
        self.auto_record.setChecked(bool(self.settings.get("auto_record", False)))
        form.addRow("", self.auto_record)

        self.quality = QComboBox()
        for label, _, _, _ in QUALITIES:
            self.quality.addItem(label)
        self.quality.setCurrentIndex(_quality_index(self.settings))
        form.addRow("Recording quality:", self.quality)
        note = QLabel("4K / 8K sirf upscale hai — iPhone screen native 4K/8K nahi hai.\n"
                      "8K ke liye fast PC chahiye, warna frame drop hoga.")
        note.setWordWrap(True)
        form.addRow("", note)

        self.connection = QComboBox()
        self.connection.addItem("Wi-Fi — AirPlay mirror", "wifi")
                self.connection.addItem("USB — wire mirror + control", "usb")
        cur = self.settings.get("connection", "wifi")
        self.connection.setCurrentIndex(1 if cur == "usb" else 0)
        form.addRow("Connection:", self.connection)
                note2 = QLabel("USB: wire se mirror aata hai — Developer Mode + Trust chahiye (neeche USB check dekho).\n"
                       "Wi-Fi: AirPlay mirror — iPhone aur PC same Wi-Fi par hone chahiye.\n"
                       "USB control (mouse/keyboard) ke liye Apple Devices install hona chahiye.\n"
                       "Connection badalne ke baad app restart karo — mirror source startup par chunta hai.")
        note2.setWordWrap(True)
        form.addRow("", note2)
                self.driver_btn = QPushButton("Apple Devices install / update karo (Microsoft Store)")
        self.driver_btn.clicked.connect(self._open_driver_store)
        form.addRow("", self.driver_btn)

        # USB pre-flight (Part 1 usb_video.UsbMirror.preflight, guarded):
        # module missing/broken ho to 'USB check unavailable' dikhta hai,
        # dialog kabhi crash nahi karta.
        self.usb_box = QGroupBox("USB check — wire mirror se pehle")
        usb_layout = QVBoxLayout()
        self.usb_status = QLabel("Abhi check nahi hua — 'USB check karo' dabao.")
        self.usb_status.setWordWrap(True)
        self.usb_check_btn = QPushButton("USB check karo")
        self.usb_check_btn.clicked.connect(self._run_usb_preflight)
        usb_layout.addWidget(self.usb_status)
        usb_layout.addWidget(self.usb_check_btn)
        self.usb_box.setLayout(usb_layout)
        form.addRow("", self.usb_box)

        self.shot_folder = QLineEdit(str(self.settings.get("screenshot_folder", "") or ""))
        self.shot_folder.setPlaceholderText("Default: Pictures / 4LE Mirror")
        shot_browse = QPushButton("Browse...")
        shot_browse.clicked.connect(lambda: self._pick_folder(self.shot_folder))
        shot_row = QHBoxLayout()
        shot_row.addWidget(self.shot_folder)
        shot_row.addWidget(shot_browse)
        form.addRow("Screenshot folder:", shot_row)

        self.rec_folder = QLineEdit(str(self.settings.get("record_folder", "") or ""))
        self.rec_folder.setPlaceholderText("Default: Videos / 4LE Mirror")
        rec_browse = QPushButton("Browse...")
        rec_browse.clicked.connect(lambda: self._pick_folder(self.rec_folder))
        rec_row = QHBoxLayout()
        rec_row.addWidget(self.rec_folder)
        rec_row.addWidget(rec_browse)
        form.addRow("Recording folder:", rec_row)

        self.mic_slider = QSlider(Qt.Horizontal)
        self.mic_slider.setRange(0, 200)
        self.mic_slider.setValue(int(float(self.settings.get("mic_volume", 1.2)) * 100))
        form.addRow("Mic volume %:", self.mic_slider)

        self.game_slider = QSlider(Qt.Horizontal)
        self.game_slider.setRange(0, 200)
        self.game_slider.setValue(int(float(self.settings.get("game_volume", 1.0)) * 100))
        form.addRow("Game volume %:", self.game_slider)

        self.mic_on = QCheckBox("Mic recording on")
        self.mic_on.setChecked(bool(self.settings.get("mic_record", True)))
        form.addRow("", self.mic_on)

        self.top = QCheckBox("Always on Top (dusre app ke upar rahe)")
        self.top.setChecked(bool(self.settings.get("always_on_top", False)))
        form.addRow("", self.top)

        self.obs = QCheckBox("OBS Mode (normal window, Window Capture ke liye)")
        self.obs.setChecked(bool(getattr(win, "obs_mode", False)))
        form.addRow("", self.obs)

        self.tray_min = QCheckBox("Close (X) karne par tray me chhupao — app band nahi hoga")
        self.tray_min.setChecked(bool(self.settings.get("minimize_to_tray", True)))
        form.addRow("", self.tray_min)

        self.autostart = QCheckBox("Windows start hote hi 4LE Mirror chalao")
        self.autostart.setChecked(bool(self.settings.get("start_with_windows", False)))
        form.addRow("", self.autostart)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        save_btn = buttons.button(QDialogButtonBox.Save)
        if save_btn is not None:
            save_btn.setObjectName("saveBtn")
        cancel_btn = buttons.button(QDialogButtonBox.Cancel)
        if cancel_btn is not None:
            cancel_btn.setObjectName("cancelBtn")

        # Compact size: saara content ek scroll area me — dialog kabhi
        # screen se bada nahi hoga, Save/Cancel hamesha neeche dikhenge.
        content = QWidget()
        content_layout = QVBoxLayout()
        content_layout.setContentsMargins(4, 4, 4, 4)
        content_layout.setSpacing(6)
        content_layout.addWidget(title)
        content_layout.addWidget(subtitle)
        content_layout.addWidget(presets_label)
        content_layout.addLayout(preset_row)
        content_layout.addLayout(form)
        content.setLayout(content_layout)
        scroll = QScrollArea()
        scroll.setWidget(content)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMaximumHeight(560)
        scroll.setStyleSheet("QScrollArea { border: none; }")

        layout = QVBoxLayout()
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addWidget(scroll)
        layout.addWidget(buttons)
        self.setLayout(layout)
        self.resize(540, 620)

    def _preset(self, mirror_idx, quality_idx, vertical, auto_record):
        """Streamer preset: mirror + recording combos ek tap me set karo."""
        self.mirror.setCurrentIndex(mirror_idx)
        self.quality.setCurrentIndex(quality_idx)
        self.vertical.setChecked(vertical)
        self.auto_record.setChecked(auto_record)

    def _run_usb_preflight(self):
        """USB pre-flight: UsbMirror.preflight() (Part 1) ko guarded call karo.

        Import try/except me hai — usb_video module missing/broken ho to status
        line "USB check unavailable" dikhti hai. preflight() ka exception bhi
        status line banta hai, crash nahi. Dialog ka baaki kaam kabhi nahi rukta.
        """
        self.usb_status.setText("USB check ho raha hai...")
        try:
            from .usb_video import UsbMirror
        except Exception:
            self.usb_status.setText("USB check unavailable — usb_video module nahi mila.")
            return
        try:
            result = UsbMirror.preflight()
        except Exception as exc:  # noqa: BLE001 - preflight failure is a status line, not a crash
            self.usb_status.setText(f"USB check failed: {exc}")
            return
        self.usb_status.setText(_preflight_text(result))

    def _open_driver_store(self):
        """USB driver (Apple Devices) — official Microsoft Store listing kholo.
        Store se install/update hota hai, aur Store hi use latest rakhta hai."""
        QDesktopServices.openUrl(QUrl("ms-windows-store://pdp/?ProductId=9NP83LWLPZ9K"))

    def _pick_folder(self, field):
        folder = QFileDialog.getExistingDirectory(self, "Folder chuno", field.text() or str(Path.home()))
        if folder:
            field.setText(folder)

    def save(self):
        if self.vertical.isChecked():
            # Vertical Shorts mode wins over the quality combos
            self.settings["width"] = 1080
            self.settings["height"] = 1920
            self.settings["fps"] = 60
            self.settings["record_width"] = 1080
            self.settings["record_height"] = 1920
            self.settings["record_fps"] = 60
        else:
            _, mw, mh, mf = MIRROR_QUALITIES[self.mirror.currentIndex()]
            self.settings["width"] = mw
            self.settings["height"] = mh
            self.settings["fps"] = mf
            _, w, h, f = QUALITIES[self.quality.currentIndex()]
            self.settings["record_width"] = w
            self.settings["record_height"] = h
            self.settings["record_fps"] = f
        self.settings["vertical_mode"] = self.vertical.isChecked()
        self.settings["auto_record"] = self.auto_record.isChecked()
        self.settings["screenshot_folder"] = self.shot_folder.text().strip()
        self.settings["record_folder"] = self.rec_folder.text().strip()
        self.settings["connection"] = self.connection.currentData()
        self.settings["mic_volume"] = self.mic_slider.value() / 100.0
        self.settings["game_volume"] = self.game_slider.value() / 100.0
        self.settings["mic_record"] = self.mic_on.isChecked()
        self.settings["always_on_top"] = self.top.isChecked()
        self.settings["obs_mode"] = self.obs.isChecked()
        self.settings["minimize_to_tray"] = self.tray_min.isChecked()
        self.settings["start_with_windows"] = self.autostart.isChecked()
        self.settings.save()
        _set_autostart(self.autostart.isChecked())

        win = self.win
        # apply always-on-top immediately
        pos = win.pos()
        win._apply_flags()
        win.move(pos)
        win.show()
        # apply OBS Mode if it changed
        if bool(getattr(win, "obs_mode", False)) != self.obs.isChecked():
            win.toggle_obs_mode()
        # apply connection: USB = start iPhone control, Wi-Fi = stop it
        if win.ctrl is not None:
            want_usb = self.connection.currentData() == "usb"
            if want_usb and not win.ctrl.active:
                win._toggle_control()
            elif not want_usb and win.ctrl.active:
                win._toggle_control()


def open_settings(win):
    dlg = SettingsDialog(win)
    if dlg.exec():
        dlg.save()
        win._hint("Settings saved")
