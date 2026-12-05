"""iPhone-shaped floating window (PySide6).

Control off (default): the window is a plain mirror. Drag it anywhere to move it,
double-click to switch between big and normal size.

Control on (WebDriverAgent ready, see control/): mouse and keyboard input on the
phone area goes to the iPhone. Click = tap, press and hold = long press, drag =
swipe, double-click = double tap, wheel = scroll, typing = text. The window is
then moved by dragging the top bar or with Alt+drag anywhere.
"""
import logging
import math
import os
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTransform,
)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QToolTip, QWidget

from .control import ERROR, OFF, READY, STARTING

log = logging.getLogger(__name__)

SHADOW = 22  # px around the phone for the drop shadow
BAR = 40  # px above the phone for the hover bar
BBAR = 64  # bottom control bar: big REC + Screenshot + Settings + USB/Wi-Fi selector
# Dashboard palette — flat dark, gold only as accent. No gradients, no glow.
BG, PANEL, BORDER = "#0E0F13", "#17181D", "#2A2B31"
GOLD = "#F5C518"
DEFAULT_ASPECT = 1920 / 1080  # landscape 16:9 — BGMI/streaming default

# input mapping when iPhone control is on
LONG_PRESS_S = 0.5  # hold at least this long without moving = long press
TAP_SLOP = 6.0  # px the mouse may move before a press becomes a swipe
SWIPE_MIN_S, SWIPE_MAX_S = 0.06, 1.5  # swipe duration = real drag time, clamped
DOUBLE_TAP_MS = 200  # a click is held back this long in case a second click makes it a double tap
WHEEL_BATCH_MS = 120  # wheel notches are summed for this long, then sent as one scroll
TYPE_BATCH_MS = 80  # typed characters are buffered for this long, then sent together
HINT_S = 2.6  # how long a status hint stays in the top bar

# Ctrl+wheel resizing: per 120 units of wheel delta (one notch). Touchpad pinches and smooth
# scrolling send many small deltas, which are summed and applied at most every ZOOM_MS.
ZOOM_PER_NOTCH = 1.06
ZOOM_MS = 30

# Windows virtual-key codes: shortcuts must also work with non-Latin keyboard layouts
VK_H, VK_J, VK_M, VK_U = 0x48, 0x4A, 0x4D, 0x55
VK_OEM_PLUS, VK_OEM_MINUS, VK_ADD, VK_SUBTRACT = 0xBB, 0xBD, 0x6B, 0x6D

GREEN, ORANGE, RED = QColor("#30d158"), QColor("#ff9f0a"), QColor("#ff453a")


class Bridge(QObject):
    """Carries callbacks from worker threads to the GUI thread (queued signals)."""

    frame = Signal(object, int, int)
    event = Signal(str, dict)
    control = Signal(str, str)  # Controller.on_state(state, message)


def app_icon(size: int = 64) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 64, size / 64)
    # Flat dashboard icon: solid gold phone slab, no gradient.
    p.setBrush(QColor(GOLD))
    p.setPen(QPen(QColor("#1c1c1e"), 3))
    p.drawRoundedRect(QRectF(16, 3, 32, 58), 9, 9)
    p.setBrush(QColor("#1c1c1e"))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(QRectF(26, 8, 12, 4), 2, 2)
    p.setBrush(QColor("#ff453a"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(QRectF(26, 26, 12, 12))
    p.end()
    return QIcon(pm)


# ---------------------------------------------------------------- input helpers
def clamp01(v: float) -> float:
    return 0.0 if v < 0 else 1.0 if v > 1 else float(v)


def to_fraction(rect: QRectF, pos) -> tuple:
    """Window position -> (x, y) as fractions 0..1 of the phone screen rect, clamped."""
    w, h = rect.width() or 1.0, rect.height() or 1.0
    return clamp01((pos.x() - rect.x()) / w), clamp01((pos.y() - rect.y()) / h)


def swipe_seconds(held: float) -> float:
    return max(SWIPE_MIN_S, min(SWIPE_MAX_S, held))


def key_text(event) -> str:
    """Text a key press types on the iPhone: printable characters, '\\b' or '\\n' ('' = none)."""
    mods = event.modifiers()
    ctrl, alt = bool(mods & Qt.ControlModifier), bool(mods & Qt.AltModifier)
    if ctrl != alt:  # Ctrl+key / Alt+key are shortcuts; Ctrl+Alt is AltGr on Windows (still typing)
        return ""
    k = event.key()
    if k == Qt.Key_Backspace:
        return "\b"
    if k in (Qt.Key_Return, Qt.Key_Enter):
        return "\n"
    t = event.text()
    return t if t and all(c.isprintable() for c in t) else ""


def is_key(event, keys, vks=()) -> bool:
    return event.key() in keys or (bool(vks) and event.nativeVirtualKey() in vks)


class PhoneWindow(QWidget):
    def __init__(self, settings, receiver_ref, controller=None):
        super().__init__()
        self.settings = settings
        self.rx = receiver_ref  # set later by main
        self.ctrl = controller  # control.Controller (optional)
        self.setWindowTitle("4LE Mirror")
        self.setWindowIcon(app_icon())
        # DouWan-style panel: normal opaque window, no translucency (OBS-safe)
        self.setMouseTracking(True)
        self._apply_flags()

        self.image = None  # QImage of the current frame (device pixels)
        self._array = None  # keeps the ndarray behind self.image alive
        self.src_size = None
        self.aspect = DEFAULT_ASPECT
        self.state = "starting"
        self.info = {}
        self.client = None
        self.hover = False
        self.drag_offset = None
        self.fps = 0.0
        self._frames = 0
        self._fps_t = time.time()
        self._hide_bar = QTimer(self, singleShot=True, interval=1200, timeout=self._bar_off)
        self._hover_btn = None
        self._hint_text = ""
        self._hint_until = 0.0
        self._zoom_acc = 0  # Ctrl+wheel delta not applied yet
        self._zoom_timer = QTimer(self, singleShot=True, interval=ZOOM_MS, timeout=self._apply_zoom)

        # iPhone control
        self.control_state = OFF  # controller state as of the last on_control (GUI thread)
        self.control_message = ""
        self._control_serial = 0  # Controller.snapshot() serial of the shown state
        self._error_serial = None  # serial of the last error shown (hint me dikhta hai)
        self._g = None  # gesture in progress: dict(pos0, pos, t0, moved, done, double)
        self._long_timer = QTimer(self, singleShot=True, interval=int(LONG_PRESS_S * 1000), timeout=self._on_long_press)
        self._pending_tap = None  # (x, y) fractions of a click that may still become a double tap
        self._tap_timer = QTimer(self, singleShot=True, interval=DOUBLE_TAP_MS, timeout=self._flush_tap)
        self._wheel_acc = 0.0
        self._wheel_pos = (0.5, 0.5)
        self._wheel_timer = QTimer(self, singleShot=True, interval=WHEEL_BATCH_MS, timeout=self._flush_wheel)
        self._type_buf = ""
        self._type_timer = QTimer(self, singleShot=True, interval=TYPE_BATCH_MS, timeout=self._flush_type)
        self._effects = []  # touch feedback: dict(kind, a, b, t, life), positions as fractions
        self._anim = QTimer(self, interval=16, timeout=self._tick)

        screen = QApplication.primaryScreen().availableGeometry()
        ph = int(settings.get("phone_height") or 0) or int(screen.height() * 0.72)
        self.phone_h = max(320, min(ph, screen.height() - BAR - 2 * SHADOW))
        self._relayout(keep_center=False)
        x, y = settings.get("x"), settings.get("y")
        if x is not None and y is not None:
            c = QPoint(int(x) + self.width() // 2, int(y) + self.height() // 2)
            if QApplication.screenAt(c) is None:  # saved position is off-screen now
                x = y = None
        if x is None or y is None:
            x = screen.right() - self.width() - 40
            y = screen.top() + (screen.height() - self.height()) // 2
        self.move(int(x), int(y))

        self._tray = None
        self._setup_tray()

    # ------------------------------------------------------------ geometry
    def _apply_flags(self):
        # DouWan-style panel: hamesha normal window (title bar), kabhi frameless nahi
        flags = Qt.Window
        if self.settings.get("always_on_top", True):
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    def phone_size(self):
        # Window ke size ke hisab se fit hota hai — maximize/fullscreen
        # par bhi phone ka aspect bana rehta hai.
        avail_w = max(50, self.width() - 2 * SHADOW)
        avail_h = max(50, self.height() - (2 * SHADOW + BAR + BBAR))
        if self.aspect <= 1:  # portrait
            h = avail_h
            w = round(h * self.aspect)
            if w > avail_w:
                w = avail_w
                h = round(w / self.aspect)
        else:  # landscape
            w = avail_w
            h = round(w / self.aspect)
            if h > avail_h:
                h = avail_h
            w = round(h * self.aspect)
        return w, h

    def phone_rect(self) -> QRectF:
        w, h = self.phone_size()
        x = SHADOW + max(0, (self.width() - 2 * SHADOW - w)) / 2
        y = SHADOW + BAR + max(0, (self.height() - (2 * SHADOW + BAR + BBAR) - h)) / 2
        return QRectF(x, y, w, h)

    def corner_radius(self) -> float:
        return 10.0  # panel corners, phone-shape round nahi

    def _relayout(self, keep_center=True):
        # Window ab fixed-size nahi hai — maximize, fullscreen aur chhota
        # karna sab kaam karta hai. Ideal size phone_h se banta hai.
        center = self.geometry().center()
        if self.aspect <= 1:
            h = self.phone_h
            w = round(h * self.aspect)
        else:
                w = self.phone_h
                h = round(w / self.aspect)
        self.setMinimumSize(400, 320)
        if not self.isMaximized() and not self.isFullScreen():
            self.resize(w + 2 * SHADOW, h + 2 * SHADOW + BAR + BBAR)
            if keep_center:
                g = self.geometry()
                g.moveCenter(center)
                self.move(g.topLeft())
        self._update_target()
        self.update()

    def _update_target(self):
        if self.rx is None:
            return
        w, h = self.phone_size()
        dpr = self.devicePixelRatioF()
        target = (round(w * dpr), round(h * dpr))
        self.rx.decoder.target = target
        # USB mode uses a separate HEVC decoder (win.usb_decoder, set by
        # __main__.py); give it the same target so USB frames get the same
        # LANCZOS upscale as AirPlay frames.
        usb_decoder = getattr(self, "usb_decoder", None)
        if usb_decoder is not None:
            usb_decoder.target = target

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._update_target()
        self.update()

    def set_phone_height(self, h):
        screen = (self.screen() or QApplication.primaryScreen()).availableGeometry()
        self.phone_h = int(max(320, min(h, screen.height() + 400)))
        self._relayout()
        self.settings["phone_height"] = self.phone_h

    def _toggle_size(self):
        screen = (self.screen() or QApplication.primaryScreen()).availableGeometry()
        target = int((screen.height() - BAR - BBAR - 2 * SHADOW) * (0.97 if self.aspect <= 1 else 0.55))
        if abs(self.phone_h - target) < 20:
            target = int(screen.height() * 0.6)
        self.set_phone_height(target)

    # ------------------------------------------------------------ data from receiver / controller
    def on_frame(self, arr, src_w, src_h):
        h, w = arr.shape[:2]
        self._array = arr
        self.image = QImage(arr.data, w, h, arr.strides[0], QImage.Format_RGB32)
        aspect = src_w / src_h
        if self.src_size != (src_w, src_h):
            self.src_size = (src_w, src_h)
            if self.ctrl is not None:
                self.ctrl.screen_aspect = aspect  # lets the controller notice a rotation at once
            if abs(aspect - self.aspect) > 0.01:
                self.aspect = aspect
                self._relayout()
        if self.state != "mirroring":
            self.state = "mirroring"
        self._frames += 1
        now = time.time()
        if now - self._fps_t >= 1:
            self.fps = self._frames / (now - self._fps_t)
            self._frames, self._fps_t = 0, now
        self.update()

    def on_event(self, event, info):
        log.debug("ui event %s %s", event, info)
        if event == "listening":
            self.info = info
            if self.state in ("starting", "error"):
                self.state = "waiting"
        elif event == "connecting":
            self.client = info.get("name")
            self.state = "connecting"
            ip = info.get("ip")
            if self.ctrl is not None and ip:
                self.ctrl.device_ip = ip  # WebDriverAgent may already listen on the phone's Wi-Fi address
        elif event == "format":
            if self.state != "mirroring":
                self.state = "connecting"
        elif event == "paused":
            self.state = "paused"
        elif event == "mirror_stopped":
            self.state = "waiting"
            self.image = None
            self._array = None
            self.src_size = None
            if self.ctrl is not None:
                self.ctrl.screen_aspect = None
            self._drop_tap()  # the screen it was aimed at is gone
            self._cancel_gesture()
            if abs(self.aspect - DEFAULT_ASPECT) > 0.01:
                self.aspect = DEFAULT_ASPECT
                self._relayout()
        elif event == "decrypt_error":
            self.state = "decrypt_error"
        elif event == "error":
            self.state = "error"
            self.info = dict(self.info, message=info.get("message", ""))
        self.update()

    def on_control(self, state, message):
        """Controller state change; connected through Bridge.control, so this runs on the GUI thread.

        Notifications from the control thread are queued, while stop() on the GUI thread
        notifies directly, so they can arrive out of order. The arguments are therefore only
        a wake-up call: the controller's current state is what gets shown."""
        if self.ctrl is not None:
            state, message, serial = self.ctrl.snapshot()
        else:
            serial = self._control_serial + 1
        message = message or ""
        changed = (state, message) != (self.control_state, self.control_message)
        new_error = state == ERROR and serial != self._error_serial  # each failure once, also a repeated one
        self.control_state, self.control_message = state, message
        self._control_serial = serial
        if state != READY:
            self._drop_tap()
            self._cancel_gesture()
            self._type_buf = ""
            self._wheel_acc = 0.0
        if new_error:
            self._error_serial = serial
            self._show_control_error(self.control_message or "iPhone control failed.")
        if changed or new_error:
            self._hint_text = ""  # the new control status replaces any older hint
            self._flash_bar()
        self._update_anim()
        self.update()

    def _show_control_error(self, message):
        # Magic UI fix: popup band — error sirf top bar status + hint me dikhta hai
        short = (message or "iPhone control failed.").splitlines()[0]
        self._hint(f"USB control nahi chala — {short}")

    # ------------------------------------------------------------ painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
                p.fillRect(self.rect(), QColor(BG))
        rect = self.phone_rect()
        r = self.corner_radius()

        # soft shadow
        p.setPen(Qt.NoPen)
        for i in range(SHADOW, 0, -2):
            a = int(34 * (1 - i / SHADOW) ** 2) + 2
            p.setBrush(QColor(0, 0, 0, a))
            p.drawRoundedRect(rect.adjusted(-i, -i + 6, i, i + 6), r + i, r + i)

        if self.image is not None and self.state in ("mirroring", "paused", "connecting"):
            brush = QBrush(self.image)
            dpr = self.devicePixelRatioF()
            t = QTransform()
            t.translate(rect.x(), rect.y())
            t.scale(rect.width() / (self.image.width() / dpr) / dpr, rect.height() / (self.image.height() / dpr) / dpr)
            brush.setTransform(t)
            p.setBrush(brush)
            p.drawRoundedRect(rect, r, r)
            if self.state == "paused":
                p.setBrush(QColor(0, 0, 0, 150))
                p.drawRoundedRect(rect, r, r)
                self._center_text(p, rect, "iPhone is locked", "Unlock your iPhone to continue")
        else:
            self._paint_placeholder(p, rect, r)

        self._paint_touches(p, rect, r)

                # bezel — flat 1px neutral border, no gold ring, no glow
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(BORDER), 1))
        p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), r, r)

                self._paint_status_strip(p)
        self._paint_bottom_bar(p)
        self._paint_magic_frame(p)
        self._paint_status_pill(p)
        p.end()

    def _paint_placeholder(self, p, rect, r):
        # Premium waiting screen: flat dark, stacked layout — glyph, title,
        # sub, phir footer. Sab kuch measure karke draw hota hai, isliye
        # text kabhi ek dusre se takrayega nahi.
                # Flat waiting panel: #17181D + 1px #2A2B31 border, no radial vignette.
        p.setPen(QPen(QColor(BORDER), 1))
        p.setBrush(QColor(PANEL))
        p.drawRoundedRect(rect, r, r)

        name = self.info.get("name") or self.settings["name"]
        if self.state == "starting":
            title, sub = "Starting...", "Preparing the AirPlay receiver"
        elif self.state == "connecting":
            title, sub = "Connecting...", f"{self.client or 'iPhone'} is starting Screen Mirroring"
        elif self.state == "decrypt_error":
            title = "Could not decrypt the video"
            sub = ("Stop Screen Mirroring and connect again. If it keeps happening, send the log (right-click > Open Log).")
        elif self.state == "error":
            title, sub = "Error", self.info.get("message", "")
        else:
            title = "Waiting for iPhone"
            sub = f'On your iPhone open Control Center > Screen Mirroring and choose "{name}"'

        zone = QRectF(rect.x(), rect.y(), rect.width(), rect.height() - 46)
        s = min(zone.width(), zone.height()) * 0.30
        tf = QFont("Segoe UI Semibold", max(13, int(zone.height() * 0.055)))
        sf = QFont("Segoe UI", max(10, int(zone.height() * 0.030)))
        tfm = QFontMetrics(tf)
        sfm = QFontMetrics(sf)
        sub_w = zone.width() * 0.78
        sub_h = sfm.boundingRect(0, 0, int(sub_w), int(zone.height()), Qt.AlignHCenter | Qt.TextWordWrap, sub).height()
        gap1 = max(10.0, zone.height() * 0.04)
        gap2 = max(6.0, zone.height() * 0.02)
        total = s + gap1 + tfm.height() + gap2 + sub_h
        y = zone.center().y() - total / 2
        cx = zone.center().x()
        cy = y + s / 2
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 200), max(1.5, s * 0.05), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawRoundedRect(QRectF(cx - s * 0.62, cy - s * 0.5, s * 1.24, s * 0.75), s * 0.08, s * 0.08)
        tri = QPainterPath()
        tri.moveTo(cx, cy + s * 0.05)
        tri.lineTo(cx + s * 0.3, cy + s * 0.45)
        tri.lineTo(cx - s * 0.3, cy + s * 0.45)
        tri.closeSubpath()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(245, 197, 24, 230))
        p.drawPath(tri)
        y += s + gap1
        p.setFont(tf)
        p.setPen(QColor(255, 255, 255, 240))
        p.drawText(QRectF(zone.x() + zone.width() * 0.08, y, zone.width() * 0.84, tfm.height() + 4), Qt.AlignHCenter | Qt.AlignTop, title)
        y += tfm.height() + gap2
        p.setFont(sf)
        p.setPen(QColor(255, 255, 255, 170))
        p.drawText(QRectF(zone.x() + (zone.width() - sub_w) / 2, y, sub_w, sub_h + 4), Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap, sub)

        addrs = self.info.get("addresses") or []
        if addrs:
            f = QFont("Segoe UI", 8)
            p.setFont(f)
                        p.setPen(QColor("#9a9aa5"))
            foot = "PC: " + ", ".join(addrs) + "  -  iPhone and PC must be on the same Wi-Fi"
            foot = QFontMetrics(f).elidedText(foot, Qt.ElideRight, int(rect.width() - 16))
            p.drawText(QRectF(rect.x(), rect.bottom() - 26, rect.width(), 20), Qt.AlignHCenter, foot)
    def _paint_airplay_glyph(self, p, rect):
        s = rect.width() * 0.2
        cx, cy = rect.center().x(), rect.y() + rect.height() * 0.36
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 220), max(2.0, s * 0.07), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        top = cy - s * 0.5
        p.drawRoundedRect(QRectF(cx - s * 0.62, top, s * 1.24, s * 0.75), s * 0.08, s * 0.08)
        tri = QPainterPath()
        tri.moveTo(cx, cy + s * 0.05)
        tri.lineTo(cx + s * 0.3, cy + s * 0.45)
        tri.lineTo(cx - s * 0.3, cy + s * 0.45)
        tri.closeSubpath()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(245, 197, 24, 230))
        p.drawPath(tri)

    def _center_text(self, p, rect, title, sub):
        w = rect.width()
        tf = QFont("Segoe UI Semibold", max(11, int(w * 0.055)))
        p.setFont(tf)
        p.setPen(QColor(255, 255, 255, 240))
        y = rect.y() + rect.height() * 0.5
        p.drawText(QRectF(rect.x() + w * 0.08, y, w * 0.84, w * 0.12), Qt.AlignHCenter | Qt.AlignTop, title)
        sf = QFont("Segoe UI", max(9, int(w * 0.034)))
        p.setFont(sf)
        p.setPen(QColor(255, 255, 255, 170))
        p.drawText(
            QRectF(rect.x() + w * 0.1, y + w * 0.12, w * 0.8, rect.height() * 0.3),
            Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap,
            sub,
        )

    def _paint_touches(self, p, rect, r):
        """Touch feedback: ripples for taps / long presses, fading lines for swipes."""
        if not self._effects and self._g is None:
            return
        now = time.monotonic()

        def pt(f):
            return QPointF(rect.x() + f[0] * rect.width(), rect.y() + f[1] * rect.height())

        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(rect, r, r)
        p.setClipPath(clip)
        for fx in self._effects:
            k = (now - fx["t"]) / fx["life"]
            if not 0 <= k < 1:
                continue
            fade = 1 - k
            if fx["kind"] == "swipe":
                a, b = pt(fx["a"]), pt(fx["b"])
                p.setPen(QPen(QColor(255, 255, 255, int(170 * fade)), 3 + 4 * fade, Qt.SolidLine, Qt.RoundCap))
                p.drawLine(a, b)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, int(210 * fade)))
                p.drawEllipse(b, 3 + 4 * fade, 3 + 4 * fade)
            else:
                big = fx["kind"] == "long"
                radius = 10 + (34 if big else 20) * k
                p.setPen(QPen(QColor(255, 255, 255, int(220 * fade)), 2.5 if big else 2))
                p.setBrush(QColor(255, 255, 255, int((80 if big else 60) * fade)))
                p.drawEllipse(pt(fx["a"]), radius, radius)
        g = self._g
        if g is not None:  # finger down
            if g["moved"] and not g["done"]:
                p.setPen(QPen(QColor(255, 255, 255, 110), 3, Qt.SolidLine, Qt.RoundCap))
                p.drawLine(g["pos0"], g["pos"])
            p.setPen(QPen(QColor(255, 255, 255, 150), 1.5))
            p.setBrush(QColor(255, 255, 255, 60))
            p.drawEllipse(g["pos"] if g["moved"] else g["pos0"], 11, 11)
        p.restore()

    # hover bar: [label .......... control  home  pin  -  x]
    def _bar_rect(self) -> QRectF:
        rect = self.phone_rect()
        return QRectF(rect.x() + 6, SHADOW + 2, rect.width() - 12, BAR - 10)

    def _buttons(self):
        b = self._bar_rect()
        names = ("control", "home", "pin", "min", "close")
        s = min(b.height(), max(18.0, (b.width() - 40) / len(names)))
        y = b.center().y() - s / 2
        right = b.right() - max(0.0, (b.height() - s) / 2)
        return {n: QRectF(right - (len(names) - i) * s, y, s, s) for i, n in enumerate(names)}

    def _button_at(self, pos):
        for name, r in self._buttons().items():
            if r.contains(pos):
                return name
        return None

    def _control_status(self) -> str:
        st = self.control_state
        if self.ctrl is None or st == OFF:
            return ""
        if st == STARTING:
            return self.control_message.splitlines()[0] if self.control_message else "Starting control..."
        if st == READY:
            return "Control on"
        first = self.control_message.splitlines()[0] if self.control_message else ""
        return f"Control error: {first}" if first else "Control error"

    def _strip_labels(self) -> list:
        """Status strip text, most detailed first; the painter uses the first one that fits."""
        if self._hint_text and time.monotonic() < self._hint_until:
            return [self._hint_text]
        name = self.client or self.info.get("name") or self.settings["name"] or "iPhone"
        conn = self._connection_label()
        res = self._resolution_text()
        sep = "  \u00b7  "
        parts = [name, conn, res]
        if self.state == "mirroring":
            parts.append(f"{self.fps:.0f} FPS" if self.fps else "LIVE")
            rec = self._rec_time_text()
            if rec:
                parts.append(rec)
        status = self._control_status()
        if status:
            parts.append(status)
        labels = [sep.join(parts)]
        if self.state == "mirroring" and self.fps:
            labels.append(sep.join(x for x in (name, conn, res, self._rec_time_text(), status) if x))
        if status:
            labels.append(sep.join(x for x in (name, conn, status) if x))
        labels.append(name)
        return labels

    def _connection_label(self) -> str:
        """USB / Wi-Fi — from settings["connection"] (Part 2: also the mirror source)."""
        return "USB" if self.settings.get("connection") == "usb" else "Wi-Fi"

    def _resolution_text(self) -> str:
        """Live source resolution when known, else the requested mirror size."""
        if self.src_size:
            return f"{self.src_size[0]}\u00d7{self.src_size[1]}"
        return f"{int(self.settings.get('width', 1920))}\u00d7{int(self.settings.get('height', 1080))}"

    def _rec_time_text(self) -> str:
        """REC timer text (record_ui sets _rec_started); '' when not recording."""
        if not getattr(self, "recording", False):
            return ""
        started = getattr(self, "_rec_started", None)
        if started:
            secs = int(time.monotonic() - started)
            return f"REC {secs // 60:02d}:{secs % 60:02d}"
        return "REC"

    def _control_color(self) -> QColor:
        # Flat HUD: static status colours, no pulsing alpha.
        st = self.control_state
        if st == READY:
            return QColor(GREEN)
        if st == STARTING:
            return QColor(ORANGE)
        if st == ERROR:
            return QColor(RED)
        return QColor(255, 255, 255, 220)

    def _paint_status_strip(self, p):
        """Top status strip — always visible (no hover wait), flat dashboard style.

        #17181D panel, 1px #2A2B31 border, 8px radius (was a floating pill).
        Left: device \u00b7 connection \u00b7 resolution \u00b7 FPS \u00b7 REC time.
        Right: audio level (5 flat segments, mirroring only) + control/home/pin/min/close.
        """
        b = self._bar_rect()
        p.setPen(QPen(QColor(BORDER), 1))
        p.setBrush(QColor(PANEL))
        p.drawRoundedRect(b, 8, 8)
        btn = self._buttons()

        font = QFont("Segoe UI Semibold", 9)
        p.setFont(font)
        fm = QFontMetrics(font)
        # audio meter ke liye jagah chhodo (mirroring par hi dikhta hai)
        meter_w = 52.0 if self.state == "mirroring" else 0.0
        text_rect = QRectF(b.x() + 14, b.y(), max(0.0, btn["control"].left() - b.x() - 18 - meter_w), b.height())
        labels = self._strip_labels()
        label = next((t for t in labels if fm.horizontalAdvance(t) <= text_rect.width()), None)
        if label is None:
            label = fm.elidedText(labels[-1], Qt.ElideRight, int(text_rect.width()))
        p.setPen(QColor(255, 255, 255, 220))
        p.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, label)

        if self.state == "mirroring":
            self._paint_audio_meter(p, QRectF(btn["control"].left() - 56, b.center().y() - 5, 44, 10))

        s = btn["close"].width()
        k = s / 30  # glyph scale
        if self._hover_btn in btn:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 34))
            p.drawEllipse(btn[self._hover_btn].center(), s * 0.42, s * 0.42)

        self._paint_hand(p, btn["control"].center() + QPointF(0.8 * k, 0.4 * k), k * 0.95, self._control_color())

        white = QColor(255, 255, 255, 220)
        d = 4.5 * k
        c = btn["home"].center()
        home_on = self.control_state == READY
        p.setPen(QPen(white if home_on else QColor(255, 255, 255, 110), 1.6))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(c, 5.6 * k, 5.6 * k)

        pen = QPen(white, 1.6, Qt.SolidLine, Qt.RoundCap)
        p.setPen(pen)
        c = btn["close"].center()
        p.drawLine(QPointF(c.x() - d, c.y() - d), QPointF(c.x() + d, c.y() + d))
        p.drawLine(QPointF(c.x() - d, c.y() + d), QPointF(c.x() + d, c.y() - d))
        c = btn["min"].center()
        p.drawLine(QPointF(c.x() - d, c.y()), QPointF(c.x() + d, c.y()))
        c = btn["pin"].center()
        on = self.settings.get("always_on_top", True)
        p.setBrush(white if on else Qt.NoBrush)
        p.drawEllipse(QPointF(c.x(), c.y() - 1.6 * k), 3.6 * k, 3.6 * k)
        p.drawLine(QPointF(c.x(), c.y() + 2.0 * k), QPointF(c.x(), c.y() + 6.4 * k))


    def _paint_audio_meter(self, p, r):
        """Audio level (record_ui win._audio_level, 0..1) — 5 flat segments, no gradient.

        Reuses the existing game+mic level; the old bottom-bar meter (U12) moves here
        so the bottom bar has room for the USB/Wi-Fi selector. Lit segments are gold,
        unlit are #2A2B31 — silence reads as five dark segments, not a missing meter.
        """
        lvl = float(getattr(self, "_audio_level", 0.0) or 0.0)
        lit = int(round(min(1.0, max(0.0, lvl)) * 5))
        seg_w, gap = 7.0, 2.0
        for i in range(5):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(GOLD) if i < lit else QColor(BORDER))
            p.drawRoundedRect(QRectF(r.x() + i * (seg_w + gap), r.y(), seg_w, r.height()), 2, 2)

    # ------------------------------------------------------------ DouWan-style bottom control bar
    def _bottom_bar_rect(self) -> QRectF:
        r = self.phone_rect()
        return QRectF(r.x(), r.bottom() + 6, r.width(), BBAR - 12)

    def _bottom_buttons(self):
        """Bottom bar layout — window jitna chauda, buttons utne fit.

        REC sabse bada (streamer ka main button), phir Screenshot / Settings,
        phir USB | Wi-Fi segmented selector. Widths label se measure hoti hain
        (min width = text + padding), bachi jagah weights se banti hai; chhoti
        window par sab proportionally sikudte hain, kabhi bar se bahar nahi
        jate — old fixed 118px buttons 400px window par bar se bahar nikal
        jate the (3 x 118 + gaps = 378 > 356 phone width).
        Returns rects for record / shot / settings / conn_usb / conn_wifi.
        """
        b = self._bottom_bar_rect()
        pad, gap = 8.0, 8.0
        avail = max(120.0, b.width() - 2 * pad - 3 * gap)
        fm = QFontMetrics(QFont("Segoe UI Semibold", 10))

        def _min_w(text):
            return fm.horizontalAdvance(text) + 22

        mins = {
            "record": _min_w("\u25cf  REC"),
            "shot": _min_w("Screenshot"),
            "settings": _min_w("Settings"),
            "conn": _min_w("USB") + _min_w("Wi-Fi"),
        }
        weights = {"record": 1.35, "shot": 1.0, "settings": 1.0, "conn": 1.45}
        total_w = sum(weights.values())
        widths = {k: max(mins[k], avail * w / total_w) for k, w in weights.items()}
        over = sum(widths.values()) - avail
        if over > 0:  # bahut chhoti window: sab proportionally sikudo, text elide hoga
            widths = {k: v * avail / sum(widths.values()) for k, v in widths.items()}
        bh = 40.0
        y = b.center().y() - bh / 2
        x = b.x() + pad
        rects = {}
        for name in ("record", "shot", "settings"):
            rects[name] = QRectF(x, y, widths[name], bh)
            x += widths[name] + gap
        rects["conn_usb"] = QRectF(x, y, widths["conn"] / 2, bh)
        rects["conn_wifi"] = QRectF(x + widths["conn"] / 2, y, widths["conn"] / 2, bh)
        return rects

    def _bottom_button_at(self, pos):
        for name, r in self._bottom_buttons().items():
            if r.contains(pos):
                return name
        return None

    def _paint_bottom_bar(self, p):
        b = self._bottom_bar_rect()
        # Flat dashboard bar: #17181D panel, 1px #2A2B31 top edge, 8px radius.
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(PANEL))
        p.drawRoundedRect(b, 8, 8)
        p.setPen(QPen(QColor(BORDER), 1))
        p.drawLine(QPointF(b.x() + 14, b.y() + 1), QPointF(b.right() - 14, b.y() + 1))
        layout = self._bottom_buttons()
        recording = bool(getattr(self, "recording", False))
        font = QFont("Segoe UI Semibold", 10)
        fm = QFontMetrics(font)
        p.setFont(font)
        labels = {"record": "\u25cf  REC", "shot": "Screenshot", "settings": "Settings"}
        for name in ("record", "shot", "settings"):
            r = layout[name]
            hover = getattr(self, "_hover_bbtn", None) == name
            p.setPen(QPen(QColor(BORDER), 1))
            if name == "record" and recording:
                p.setBrush(QColor("#7a1410"))  # flat dark red, no pulse
            elif hover:
                p.setBrush(QColor("#26272d"))
            else:
                p.setBrush(QColor("#1e1f24"))
            p.drawRoundedRect(r, 8, 8)
            if name == "record" and recording:
                p.setPen(QColor(255, 255, 255, 235))
            elif name == "record":
                p.setPen(QColor(GOLD))
            else:
                p.setPen(QColor(255, 255, 255, 220))
            p.drawText(r, Qt.AlignCenter, fm.elidedText(labels[name], Qt.ElideRight, int(r.width() - 10)))
        # USB | Wi-Fi segmented selector — active segment gold text + gold underline.
        conn_rect = QRectF(layout["conn_usb"].x(), layout["conn_usb"].y(),
                           layout["conn_usb"].width() + layout["conn_wifi"].width(),
                           layout["conn_usb"].height())
        p.setPen(QPen(QColor(BORDER), 1))
        p.setBrush(QColor("#1e1f24"))
        p.drawRoundedRect(conn_rect, 8, 8)
        mid_x = layout["conn_usb"].right()
        p.setPen(QPen(QColor(BORDER), 1))
        p.drawLine(QPointF(mid_x, conn_rect.y() + 8), QPointF(mid_x, conn_rect.bottom() - 8))
        conn = self._connection_label()
        for name, text in (("conn_usb", "USB"), ("conn_wifi", "Wi-Fi")):
            r = layout[name]
            active = conn == text
            hover = getattr(self, "_hover_bbtn", None) == name
            if active:
                p.setPen(QColor(GOLD))
            elif hover:
                p.setPen(QColor(255, 255, 255, 220))
            else:
                p.setPen(QColor("#9a9aa5"))
            p.drawText(r, Qt.AlignCenter, text)
            if active:
                uw = r.width() * 0.6
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(GOLD))
                p.drawRoundedRect(QRectF(r.center().x() - uw / 2, r.bottom() - 6, uw, 3), 1, 1)

    def _paint_magic_frame(self, p):
        """Pro theme: clean 1px border, no animated gradient — ekdum saaf look."""
        rect = QRectF(1.5, 1.5, self.width() - 3, self.height() - 3)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(42, 43, 49, 255), 1))
        p.drawRoundedRect(rect, 10, 10)

    def _paint_status_pill(self, p):
        """Status pill — flat dashboard style: #17181D panel, 1px #2A2B31 border, 8px radius.

        States bilkul pehle jaise: mirroring + REC par timer, connecting,
        iPhone locked, baaki par Waiting; plain live mirror par koi pill nahi.
        Sirf look badla hai — dot ab static hai (4Hz pulse hata diya), gold
        sirf Waiting/Connecting dot par accent ke taur par hai.
        """
        rect = self.phone_rect()
        if self.state == "mirroring" and getattr(self, "recording", False):
            started = getattr(self, "_rec_started", None)
            if started:
                secs = int(time.monotonic() - started)
                text = f"\u25cf  REC {secs // 60:02d}:{secs % 60:02d}"
            else:
                text = "\u25cf  REC"
            dot = QColor("#ff453a")
        elif self.state == "mirroring":  # plain live mirror — koi pill nahi, screen saaf rakho
            return
        elif self.state == "connecting":
            dot, text = QColor(GOLD), "Connecting..."
        elif self.state == "paused":
            dot, text = QColor(255, 255, 255, 200), "iPhone locked"
        else:
            dot, text = QColor(GOLD), "Waiting for iPhone"
        font = QFont("Segoe UI Semibold", 10)
        fm = QFontMetrics(font)
        max_w = max(60.0, rect.width() - 24)
        tw = min(float(fm.horizontalAdvance(text)), max_w - 46)
        text = fm.elidedText(text, Qt.ElideRight, int(tw))
        pill = QRectF(rect.x() + 12, rect.y() + 12, 30 + fm.horizontalAdvance(text) + 16, 28)
        p.setPen(QPen(QColor(BORDER), 1))
        p.setBrush(QColor(23, 24, 29, 235))
        p.drawRoundedRect(pill, 8, 8)
        p.setBrush(dot)
        p.setPen(Qt.NoPen)
        p.drawEllipse(QPointF(pill.x() + 18, pill.center().y()), 5, 5)
        p.setPen(QColor(255, 255, 255, 235))
        p.setFont(font)
        p.drawText(QRectF(pill.x() + 30, pill.y(), pill.width() - 36, pill.height()), Qt.AlignVCenter | Qt.AlignLeft, text)

    def _bottom_button(self, name):
        if name == "record":
            fn = getattr(self, "toggle_record", None)
            if fn is not None:
                fn()
            else:
                self._hint("Recording is not ready")
        elif name == "shot":
            self.screenshot()
        elif name == "settings":
            from .settings_ui import open_settings
            open_settings(self)
        elif name == "conn_usb":
            self._set_connection(True)
        elif name == "conn_wifi":
            self._set_connection(False)

    def _set_connection(self, want_usb):
        """Bottom-bar USB/Wi-Fi selector: settings value + WDA control ek saath.

        Mirror source (USB wire vs Wi-Fi AirPlay) __main__ me startup par
        settings["connection"] se chunta hai (Part 2 wiring) — yahan dobara
        start nahi hota. Ye selector sirf settings value likhta hai aur WDA
        control ko on/off karta hai, bilkul Settings dialog ke save() jaisa.
        """
                want = "usb" if want_usb else "wifi"
        if self.settings.get("connection") != want:
            self.settings["connection"] = want
            self.settings.save()
            # Mirror source (USB wire vs Wi-Fi AirPlay) startup par chunta
            # hai — ye selector sirf settings likhta hai, source tabhi
            # badlega jab app restart hogi.
            self._hint("Connection badal gaya — mirror ke liye app restart karo")
        if self.ctrl is None:
            self._hint("iPhone control is not available")
            return
        if want_usb and not self.ctrl.active:
            self._toggle_control()
        elif not want_usb and self.ctrl.active:
            self._toggle_control()
        self.update()

    @staticmethod
    def _paint_hand(p, c, k, color):
        """Hand with a raised index finger (the 'control the iPhone' glyph)."""

        def rr(x, y, w, h, r):
            q = QPainterPath()
            q.addRoundedRect(QRectF(c.x() + x * k, c.y() + y * k, w * k, h * k), r * k, r * k)
            return q

        path = rr(-2.0, -9.0, 3.6, 10.0, 1.8)  # index finger
        path = path.united(rr(-4.4, -2.6, 10.4, 10.6, 3.2))  # palm with folded fingers
        path = path.united(rr(-7.6, 0.4, 5.0, 3.6, 1.8))  # thumb
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPath(path)
        p.setPen(QPen(QColor(30, 30, 34, 200), 1.0 * max(1.0, k)))
        for x in (1.8, 4.0):  # gaps between the folded fingers
            p.drawLine(QPointF(c.x() + x * k, c.y() - 2.2 * k), QPointF(c.x() + x * k, c.y() + 1.4 * k))

    def _bar_off(self):
        self.hover = False
        self._hover_btn = None
        self._update_anim()
        self.update()

    def _flash_bar(self, seconds=HINT_S):
        """Show the top bar for a moment (status changes, hints) even if the mouse is elsewhere."""
        self.hover = True
        if not self.underMouse():
            self._hide_bar.start(int(seconds * 1000))
        self._update_anim()
        self.update()

    def _hint(self, text):
        self._hint_text = text
        self._hint_until = time.monotonic() + HINT_S
        self._flash_bar()
        QTimer.singleShot(int(HINT_S * 1000) + 50, self.update)

    # ------------------------------------------------------------ animation
    def _needs_anim(self):
        # Flat HUD: koi pulsing dot / shimmer nahi, isliye 16ms timer sirf
        # tab chalta hai jab kuch badal raha ho — touch effects, REC timer,
        # ya non-mirroring state (wahan frame repaint nahi aata). Plain live
        # mirror par har frame waise bhi on_frame -> update() karta hai.
        if self._effects or getattr(self, "recording", False):
            return True
        return self.state != "mirroring"

    def _update_anim(self):
        if self._needs_anim() and not self._anim.isActive():
            self._anim.start()

    def _tick(self):
        now = time.monotonic()
        self._effects = [fx for fx in self._effects if now - fx["t"] < fx["life"]]
        if not self._needs_anim():
            self._anim.stop()
        self.update()

    def _add_effect(self, kind, a, b=None):
        life = {"tap": 0.45, "long": 0.7, "swipe": 0.5}[kind]
        self._effects.append({"kind": kind, "a": a, "b": b, "t": time.monotonic(), "life": life})
        self._update_anim()
        self.update()

    # ------------------------------------------------------------ iPhone control
    def _control_ready(self):
        return self.ctrl is not None and self.control_state == READY

    def _gestures_on(self):
        """Mouse input goes to the iPhone only while control is ready and its screen is shown."""
        return self._control_ready() and self.image is not None

    def _toggle_control(self):
        if self.ctrl is None:
            self._hint("iPhone control is not available")
        elif self.ctrl.active:  # the controller's own state: the shown one may lag behind
            self.ctrl.stop()
        else:
            self.ctrl.start()

    def _phone(self, method, *args):
        """Send a command (home, app_switcher, button) to the iPhone, or explain why not."""
        if not self._control_ready():
            if self.ctrl is None:
                self._hint("iPhone control is not available")
            elif self.control_state == STARTING:
                self._hint("iPhone control is still starting...")
            else:
                self._hint("Turn on iPhone control first (Ctrl+U)")
            return
        self._flush_tap()
        getattr(self.ctrl, method)(*args)

    def _gesture_begin(self, pos, double=False):
        self._g = {
            "pos0": QPointF(pos),
            "pos": QPointF(pos),
            "t0": time.monotonic(),
            "moved": False,
            "done": False,
            "double": double,  # second press of a double-click whose first click is still held back
        }
        self._long_timer.start()
        self.update()

    def _cancel_gesture(self):
        self._g = None
        self._long_timer.stop()
        if self._pending_tap is not None and not self._tap_timer.isActive():
            self._flush_tap()  # its double-click will not complete now

    def _flush_tap(self):
        """Send the held-back click as a single tap (no second click came in time)."""
        self._tap_timer.stop()
        a, self._pending_tap = self._pending_tap, None
        if a is not None and self._control_ready():
            self.ctrl.tap(*a)

    def _drop_tap(self):
        self._tap_timer.stop()
        self._pending_tap = None

    def _on_long_press(self):
        g = self._g
        if g is None or g["moved"] or g["done"] or not self._control_ready():
            return
        g["done"] = True
        self._flush_tap()  # a click before this press stays a tap of its own
        a = to_fraction(self.phone_rect(), g["pos0"])
        self.ctrl.long_press(*a)
        self._add_effect("long", a)

    def _gesture_end(self, pos):
        g, self._g = self._g, None
        self._long_timer.stop()
        if not self._control_ready():
            self._drop_tap()
            self.update()
            return
        if g["done"]:
            self.update()
            return
        rect = self.phone_rect()
        a = to_fraction(rect, g["pos0"])
        held = time.monotonic() - g["t0"]
        if g["moved"]:
            self._flush_tap()
            b = to_fraction(rect, pos)
            self.ctrl.swipe(a[0], a[1], b[0], b[1], swipe_seconds(held))
            self._add_effect("swipe", a, b)
        elif held >= LONG_PRESS_S:  # the timer did not get to run (busy event loop)
            self._flush_tap()
            self.ctrl.long_press(*a)
            self._add_effect("long", a)
        elif g["double"] and self._pending_tap is not None:
            first = self._pending_tap
            self._drop_tap()
            self.ctrl.double_tap(*first)  # both taps in one go, at the first click's position
            self._add_effect("tap", first)
        else:
            # hold the tap back briefly: a second click turns it into a double tap
            self._flush_tap()
            self._pending_tap = a
            self._tap_timer.start()
            self._add_effect("tap", a)

    def _flush_wheel(self):
        n, self._wheel_acc = self._wheel_acc, 0.0
        if abs(n) >= 0.05 and self._control_ready():
            self._flush_tap()  # keep the order: a click made before the scroll goes first
            self.ctrl.scroll(self._wheel_pos[0], self._wheel_pos[1], n)

    def _type(self, text):
        self._type_buf += text
        if not self._type_timer.isActive():
            self._type_timer.start()

    def _flush_type(self):
        text, self._type_buf = self._type_buf, ""
        if text and self._control_ready():
            self._flush_tap()  # the click that focused a text field must arrive before the text
            self.ctrl.type_text(text)

    def _update_cursor(self, pos):
        touch = (
            self._gestures_on()
            and self.phone_rect().contains(pos)
            and not (QApplication.keyboardModifiers() & Qt.AltModifier)
        )
        want = Qt.PointingHandCursor if touch else Qt.ArrowCursor
        if self.cursor().shape() != want:
            self.setCursor(want)

    # ------------------------------------------------------------ input
    def enterEvent(self, e):
        self._hide_bar.stop()
        self.hover = True
        self._update_anim()
        self.update()

    def leaveEvent(self, e):
        self._hide_bar.start(1200)
        if self._hover_btn:
            self._hover_btn = None
            self.update()

    def event(self, e):
        if e.type() == QEvent.ToolTip:
                        name = self._button_at(QPointF(e.pos()))
            if name:
                QToolTip.showText(e.globalPos(), self._button_tip(name), self)
            else:
                QToolTip.hideText()
                e.ignore()
            return True
        return super().event(e)

    def _button_tip(self, name):
        if name == "control":
            return {
                READY: "iPhone control is on - click to turn it off (Ctrl+U)",
                STARTING: "iPhone control is starting - click to cancel (Ctrl+U)",
                ERROR: "iPhone control failed - click to try again (Ctrl+U)",
            }.get(self.control_state, "Control iPhone over USB (Ctrl+U)")
        return {"home": "Home (Ctrl+H)", "pin": "Always on top", "min": "Minimize", "close": "Close"}[name]

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        pos = e.position()
                name = self._button_at(pos)
        if name:
            self._button(name)
            return
        bname = self._bottom_button_at(pos)
        if bname:
            self._bottom_button(bname)
            return
        alt = bool(e.modifiers() & Qt.AltModifier)
        if self._gestures_on() and not alt and self.phone_rect().contains(pos):
            self._gesture_begin(pos)
            return
        self.drag_offset = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        pos = e.position()
        g = self._g
        if g is not None:
            g["pos"] = QPointF(pos)
            if not g["moved"] and not g["done"]:
                d = pos - g["pos0"]
                if math.hypot(d.x(), d.y()) > TAP_SLOP:
                    g["moved"] = True
                    self._long_timer.stop()
            self.update()
            return
        if self.drag_offset is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self.drag_offset)
            return
                name = self._button_at(pos)
        if name != self._hover_btn:
            self._hover_btn = name
            self.update()
        bname = self._bottom_button_at(pos)
        if bname != getattr(self, "_hover_bbtn", None):
            self._hover_bbtn = bname
            self.update()
        self._update_cursor(pos)

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        if self._g is not None:
            self._gesture_end(e.position())
            return
        if self.drag_offset is not None:
            self.drag_offset = None
            self._save_pos()

    def mouseDoubleClickEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        pos = e.position()
        if self.hover and self._button_at(pos):
            return  # the first click already pressed the button
        alt = bool(e.modifiers() & Qt.AltModifier)
        if self._gestures_on() and not alt and self.phone_rect().contains(pos):
            # second press of a double-click. If the first click is still held back, both are
            # sent together as a double tap on release; if it already went out, this is a tap.
            double = self._tap_timer.isActive()
            self._tap_timer.stop()  # keep the first click until this press ends
            self._gesture_begin(pos, double=double)
            return
        self._toggle_size()

    def _apply_zoom(self):
        """Resize by the Ctrl+wheel delta collected so far, then wait ZOOM_MS before the next step."""
        dy, self._zoom_acc = self._zoom_acc, 0
        if dy:
            self.set_phone_height(round(self.phone_h * ZOOM_PER_NOTCH ** (dy / 120)))
            self._zoom_timer.start()

    def wheelEvent(self, e):
        dy = e.angleDelta().y()
        if e.modifiers() & Qt.ControlModifier:
            if dy:
                self._zoom_acc += dy  # proportional: a touchpad pinch sends many small deltas
                if not self._zoom_timer.isActive():
                    self._apply_zoom()
            return
        if dy and self._gestures_on() and self.phone_rect().contains(e.position()):
            if not self._wheel_timer.isActive():
                self._wheel_pos = to_fraction(self.phone_rect(), e.position())
                self._wheel_timer.start()
            self._wheel_acc += dy / 120  # > 0: wheel rotated away from the user

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_F11:
            if self.isFullScreen():
                self.showNormal()
            else:
                self.showFullScreen()
        return
        if e.key() == Qt.Key_Escape and self.isFullScreen():
            self.showNormal()
        return
        mods = e.modifiers()
        if (mods & Qt.ControlModifier) and not (mods & Qt.AltModifier):
            rep = e.isAutoRepeat()
            if is_key(e, (Qt.Key_Plus, Qt.Key_Equal), (VK_OEM_PLUS, VK_ADD)):
                self.set_phone_height(self.phone_h * 1.1)
            elif is_key(e, (Qt.Key_Minus,), (VK_OEM_MINUS, VK_SUBTRACT)):
                self.set_phone_height(self.phone_h / 1.1)
            elif is_key(e, (Qt.Key_Up,)):
                self._phone("button", "volumeUp")
            elif is_key(e, (Qt.Key_Down,)):
                self._phone("button", "volumeDown")
            elif rep:
                pass  # Home / App Switcher / toggles: once per key press
            elif is_key(e, (Qt.Key_H,), (VK_H,)):
                self._phone("home")
            elif is_key(e, (Qt.Key_J,), (VK_J,)):
                self._phone("app_switcher")
            elif is_key(e, (Qt.Key_M,), (VK_M,)):
                self._toggle_mute()
            elif is_key(e, (Qt.Key_U,), (VK_U,)):
                self._toggle_control()
            else:
                super().keyPressEvent(e)
            return
        if self._control_ready():
            text = key_text(e)
            if text:
                self._type(text)
                return
        super().keyPressEvent(e)

    def contextMenuEvent(self, e):
        self._cancel_gesture()
        m = QMenu(self)
        ready = self._control_ready()
        ctl = QAction(
            "Control iPhone (USB)\tCtrl+U", m, checkable=True, checked=self.control_state in (STARTING, READY)
        )
        ctl.setEnabled(self.ctrl is not None)
        ctl.triggered.connect(self._toggle_control)
        m.addAction(ctl)
        for label, method, args in (
            ("Home\tCtrl+H", "home", ()),
            ("App Switcher\tCtrl+J", "app_switcher", ()),
            ("Volume Up\tCtrl+Up", "button", ("volumeUp",)),
            ("Volume Down\tCtrl+Down", "button", ("volumeDown",)),
        ):
            a = m.addAction(label, lambda method=method, args=args: self._phone(method, *args))
            a.setEnabled(ready)
        m.addSeparator()
        top = QAction("Always on Top", m, checkable=True, checked=self.settings.get("always_on_top", True))
        top.triggered.connect(lambda: self._button("pin"))
        m.addAction(top)
        snd = QAction("Sound\tCtrl+M", m, checkable=True, checked=not (self.rx and self.rx.muted))
        snd.triggered.connect(self._toggle_mute)
        m.addAction(snd)
        size = m.addMenu("Size")
        screen = (self.screen() or QApplication.primaryScreen()).availableGeometry()
        for label, k in (("Small", 0.5), ("Medium", 0.72), ("Large", 0.92)):
            size.addAction(label, lambda k=k: self.set_phone_height(screen.height() * k))
        m.addSeparator()
        m.addAction("Save Screenshot", self.screenshot)
        m.addAction("Rename PC...", self._rename)
        m.addAction("Open Log", self._open_log)
        m.addSeparator()
        m.addAction("Quit", QApplication.quit)
        m.exec(e.globalPos())

    def _button(self, name):
        if name == "close":
            QApplication.quit()
        elif name == "min":
            self.showMinimized()
        elif name == "control":
            self._toggle_control()
        elif name == "home":
            self._phone("home")
        elif name == "pin":
            on = not self.settings.get("always_on_top", True)
            self.settings["always_on_top"] = on
            self.settings.save()
            pos = self.pos()
            self._apply_flags()
            self.move(pos)
            self.show()
        self.update()

    def _rename(self):
        from PySide6.QtWidgets import QInputDialog

        name, ok = QInputDialog.getText(
            self, "PC Name", "Name of this PC in Screen Mirroring on the iPhone:", text=self.settings["name"]
        )
        name = name.strip()
        if ok and name and self.rx:
            self.rx.rename(name)
            self.info = dict(self.info, name=name)
            self.update()

    def _toggle_mute(self):
        if self.rx:
            self.rx.set_muted(not self.rx.muted)
            self._hint("Sound off" if self.rx.muted else "Sound on")

    def _open_log(self):
        from .config import LOG_FILE

        if LOG_FILE.exists():
            os.startfile(str(LOG_FILE))

    def screenshot(self):
        # USB mode uses a separate HEVC decoder; screenshot from whichever
        # decoder is actually receiving frames (rx.decoder is idle in USB
        # mode, so its last_frame is always None there).
        dec = getattr(self, "usb_decoder", None) or (self.rx.decoder if self.rx else None)
        frame = getattr(dec, "last_frame", None) if dec is not None else None
        if frame is None:
            self._hint("Nothing to save yet")
            return
        try:
            arr = frame.to_ndarray(format="bgra")
            img = QImage(arr.data, arr.shape[1], arr.shape[0], arr.strides[0], QImage.Format_RGB32).copy()
            custom = (self.settings.get("screenshot_folder") or "").strip()
            folder = Path(custom) if custom else Path.home() / "Pictures" / "4LE Mirror"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / time.strftime("4LE Mirror %Y-%m-%d %H-%M-%S.png")
            img.save(str(path))
            if self._tray:
                self._tray.showMessage("Screenshot saved", str(path), app_icon(), 3000)
            else:
                self._hint("Screenshot saved")
        except Exception:
            log.exception("screenshot failed")

    def _save_pos(self):
        self.settings["x"], self.settings["y"] = self.x(), self.y()
        self.settings.save()

    def moveEvent(self, e):
        self._update_target()

    def closeEvent(self, e):
        self._save_pos()
        if not getattr(self, "_quitting", False) and self.settings.get("minimize_to_tray", True) and QSystemTrayIcon.isSystemTrayAvailable():
            e.ignore()
            self.hide()
            if getattr(self, "_tray", None) is not None:
                self._tray.showMessage("4LE Mirror", "App tray me chal raha hai — band karne ke liye tray icon par right-click > Quit.", QSystemTrayIcon.Information, 4000)
        else:
            super().closeEvent(e)

    # ------------------------------------------------------------ tray
    def _setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(app_icon(), self)
        tray.setToolTip("4LE Mirror")
        menu = QMenu()
        menu.addAction("Show Window", self._show_front)
        menu.addAction("Fullscreen (F11)", self._toggle_fullscreen)
        menu.addAction("Quit", self._quit_app)
        tray.setContextMenu(menu)
        tray.activated.connect(lambda reason: self._show_front() if reason == QSystemTrayIcon.Trigger else None)
        tray.show()
        self._tray = tray
        self._tray_menu = menu  # the tray does not take ownership of the menu

    def _show_front(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def _quit_app(self):
        self._quitting = True
        self.close()
