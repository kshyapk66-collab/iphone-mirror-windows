# SPDX-License-Identifier: GPL-3.0-only
"""USB (wired) iPhone screen mirroring over the CoreDevice display service.

Pipeline (USB cable only -- no Wi-Fi, no AirPlay)::

    iPhone --USB/RSD--> PreferredRsdTunnel
        --> DisplayService (com.apple.coredevice.displayservice)
        --> start_video_stream() / start_audio_stream()
        --> UDP RTP packets (HEVC video PT=123, AAC-ELD audio PT=101)
        --> RFC 7798 depacketization into Annex-B NAL units
        --> existing video.VideoDecoder.submit()  (HEVC -- see hevc-edit.md)
        --> existing audio.Player.write()         (48 kHz AAC-ELD -> 44.1 kHz PCM)

Pattern: teyboxv1/pane-iphone-mirror-windows ``handset/screen.py`` (GPL-3.0)
-- RSD tunnel, ``DISPLAY_SERVICE in rsd.peer_info["Services"]`` check,
``auto_mount()`` retry, shared ``client_session_id`` for audio + video.
Only the *pattern* is adapted; the RTP handling, depacketizer and audio path
below are written for this project from RFC 3550 / RFC 7798 and from the
public pymobiledevice3 API. The other reference repo (williamcachamwri/1pm)
was read for understanding only -- none of its code is copied here.

HONEST LIMITS (do not promise more than this):
- CoreDevice display service exists from iOS 17.4, but pymobiledevice3's
  ``DisplayService.start_video_stream()`` itself refuses anything below
  iOS 27.0 (``VIDEO_STREAM_MIN_VERSION``). On many models the service is
  absent entirely below iOS 27 (e.g. iPhone 14 Pro Max on iOS 26.5 has no
  display service at all). Effective minimum for this module: iOS 27.
- Developer Mode must be ON (Settings -> Privacy & Security -> Developer
  Mode) and the phone must be unlocked + Trusted, or the tunnel never
  offers the display service.
- The first start mounts the Developer Disk Image (DDI) on the phone via
  ``auto_mount()``; the first mount downloads the image from Apple, so it
  needs internet and can take a while. Later starts are fast.
- No true 4K: the phone sends its native panel resolution at most
  (e.g. ~1170x2532 / ~1290x2796 depending on model). Anything larger in the
  app is upscaling, same as the AirPlay path.
- USB video is H.265/HEVC only. The existing ``VideoDecoder`` is hardcoded
  to H.264 -- apply ``hevc-edit.md`` before wiring this module in.
- DRM-protected apps (Netflix, Prime Video, ...) show a black frame while
  mirroring. That is the phone enforcing content protection, not a bug.
- Audio is AAC-ELD 48 kHz stereo from the phone; the fork's ``Player`` runs
  at 44.1 kHz, so audio is resampled (same ``av.AudioResampler`` pattern as
  ``audio.AudioStream``). If this FFmpeg build cannot decode AAC-ELD, audio
  is skipped and video keeps running.
- RTCP Receiver Reports (RFC 3550) + PLI (RFC 4585) are the only feedback
  sent. Xcode's proprietary per-frame RCTL feedback is NOT implemented; if
  the encoder caps framerate below 60 fps, that is the first thing to add
  (see pymobiledevice3 ``ScreenStreamServer._rctl_feedback_loop``).
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
import uuid

try:
    import av
except Exception:  # PyAV missing: module still imports; audio/video decode
    av = None  # paths fail gracefully at runtime (preflight reports it)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DISPLAY_SERVICE = "com.apple.coredevice.displayservice"

#: pymobiledevice3 refuses video streams below this iOS (see module docstring).
MIN_IOS_MAJOR = 27

#: iOS version below which the CoreDevice display service does not exist at all.
COREDEVICE_MIN_IOS_MAJOR = 17

START = b"\x00\x00\x00\x01"  # Annex-B start code (same as video.py)

# HEVC NAL unit types (RFC 7798 / ISO/IEC 23008-2).
NAL_IDR_W_RADL = 19
NAL_IDR_N_LP = 20
NAL_CRA = 21
NAL_VPS = 32
NAL_SPS = 33
NAL_PPS = 34
NAL_AP = 48   # Aggregation Packet
NAL_FU = 49   # Fragmentation Unit
NAL_PACI = 50  # PACI -- not sent by Apple, ignored if seen

_KEY_NALS = (NAL_IDR_W_RADL, NAL_IDR_N_LP, NAL_CRA)

#: AAC-ELD 48 kHz stereo, 480 samples/frame, AudioSpecificConfig.
#: Imported from pymobiledevice3 so there is one source of truth; the literal
#: fallback is the same value (F8 E6 40 00).
try:
    from pymobiledevice3.remote.core_device.aac_eld import AAC_ELD_ASC_48K_STEREO_480
except Exception:  # pragma: no cover - old pymobiledevice3
    AAC_ELD_ASC_48K_STEREO_480 = bytes.fromhex("f8e64000")

try:
    import pymobiledevice3
    from pymobiledevice3.remote.core_device.rtp import (
        extend_sequence,
        rtcp_pli,
        rtcp_receiver_report,
        rtcp_sdes,
        rtp_payload,
    )
    _PMD3_ERROR: Exception | None = None
except Exception as exc:  # pymobiledevice3 missing/broken: preflight reports it
    pymobiledevice3 = None  # type: ignore[assignment]
    _PMD3_ERROR = exc

    def extend_sequence(highest, seq):  # type: ignore[misc]
        raise RuntimeError("pymobiledevice3 unavailable") from _PMD3_ERROR

    def rtcp_pli(*args):  # type: ignore[misc]
        raise RuntimeError("pymobiledevice3 unavailable") from _PMD3_ERROR

    def rtcp_receiver_report(*args):  # type: ignore[misc]
        raise RuntimeError("pymobiledevice3 unavailable") from _PMD3_ERROR

    def rtcp_sdes(*args):  # type: ignore[misc]
        raise RuntimeError("pymobiledevice3 unavailable") from _PMD3_ERROR

    def rtp_payload(packet):  # type: ignore[misc]
        raise RuntimeError("pymobiledevice3 unavailable") from _PMD3_ERROR


#: Apple appends this fixed 14-byte proprietary footer after the final
#: fragment of each coded-slice NAL. It is not part of the HEVC bitstream
#: (Apple's own receiver strips it); matched as an exact suffix only, so it
#: is a no-op on streams that do not carry it.
_DISPLAYSERVICE_NAL_TRAILER = bytes.fromhex("04f00ac0000003000004ec0ab003")


def _strip_displayservice_trailer(nal: bytes) -> bytes:
    if nal.endswith(_DISPLAYSERVICE_NAL_TRAILER):
        return nal[: -len(_DISPLAYSERVICE_NAL_TRAILER)]
    return nal


# ---------------------------------------------------------------------------
# RFC 7798 HEVC depacketization (written from the RFC, not copied)
# ---------------------------------------------------------------------------

class HevcDepacketizer:
    """Turn RTP/HEVC payloads (RFC 7798) into complete NAL units.

    Handles the three packetization modes the phone uses:
    single NAL unit packets, Aggregation Packets (type 48) and
    Fragmentation Units (type 49). Emitted NALs are raw (no start codes);
    the caller adds Annex-B start codes per access unit.
    """

    def __init__(self):
        self._fu_buffer = bytearray()

    def reset(self):
        self._fu_buffer.clear()

    def feed(self, payload: bytes) -> list[bytes]:
        """Process one RTP payload; return the complete NAL units it yields."""
        out: list[bytes] = []
        if len(payload) < 2:
            return out
        nal_type = (payload[0] >> 1) & 0x3F
        if nal_type == NAL_AP:
            # Aggregation Packet: 2-byte header, then (u16 length + NAL) pairs.
            pos = 2
            while pos + 2 <= len(payload):
                size = int.from_bytes(payload[pos:pos + 2], "big")
                pos += 2
                if size <= 0 or pos + size > len(payload):
                    break  # malformed AP: stop, do not trust the rest
                out.append(_strip_displayservice_trailer(payload[pos:pos + size]))
                pos += size
        elif nal_type == NAL_FU:
            # Fragmentation Unit: byte 2 is the FU header S|E|FuType(6).
            if len(payload) < 3:
                return out
            fu_header = payload[2]
            start = fu_header & 0x80
            end = fu_header & 0x40
            fu_type = fu_header & 0x3F
            if start:
                # Rebuild the original 2-byte NAL header:
                # forbidden_zero + fu_type + layer_id/temporal_id from byte 0/1.
                byte0 = (payload[0] & 0x81) | (fu_type << 1)
                self._fu_buffer[:] = bytes([byte0, payload[1]]) + payload[3:]
            else:
                if not self._fu_buffer:
                    return out  # middle fragment with no start: drop
                self._fu_buffer.extend(payload[3:])
            if end and self._fu_buffer:
                out.append(_strip_displayservice_trailer(bytes(self._fu_buffer)))
                self._fu_buffer.clear()
        elif nal_type == NAL_PACI:
            return out  # PACI carries no slice data; Apple does not send it
        else:
            out.append(_strip_displayservice_trailer(payload))
        return out


def _nal_type(nal: bytes) -> int:
    return (nal[0] >> 1) & 0x3F if nal else -1


# ---------------------------------------------------------------------------
# Small async helpers
# ---------------------------------------------------------------------------

def _run_async(coro_fn, timeout: float):
    """Run an async function in a fresh thread+loop (safe from any caller).

    Returns the coroutine's result. Raises TimeoutError / the coroutine's
    exception on failure. Used by the sync preflight / is_available APIs so
    they never depend on -- or clash with -- the caller's event loop.
    """
    box: dict = {}

    def _target():
        try:
            box["result"] = asyncio.run(coro_fn())
        except BaseException as exc:  # noqa: BLE001 - re-raised to caller
            box["error"] = exc

    thread = threading.Thread(target=_target, name="usb-preflight", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(f"USB check timed out after {timeout:.0f}s")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _parse_ios_major(version) -> int | None:
    if not version:
        return None
    try:
        return int(str(version).strip().split(".", 1)[0])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# USB device discovery (pymobiledevice3 usbmux)
# ---------------------------------------------------------------------------

async def _list_usb_udids() -> list[str]:
    """Serials (UDIDs) of iPhones currently attached by USB cable."""
    from pymobiledevice3.usbmux import list_devices

    devices = await list_devices()
    return [d.serial for d in devices if d.is_usb and d.serial]


def _sync_list_usb_udids(timeout: float = 10.0) -> list[str]:
    try:
        return _run_async(_list_usb_udids, timeout)
    except Exception as exc:
        log.debug("USB device list failed: %s", exc)
        return []


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

DEVELOPER_MODE_GUIDANCE = (
    "Developer Mode is OFF. On the iPhone open Settings -> Privacy & Security "
    "-> Developer Mode, turn it on, let the phone restart, unlock it, tap "
    "Turn On, then try again."
)

TRUST_GUIDANCE = (
    "The iPhone is not trusted/paired with this PC. Unlock the iPhone, plug "
    "in the cable and tap Trust on the phone, then try again."
)


async def _lockdown_info(udid: str) -> dict:
    """One lockdown session: product version, trust state, Developer Mode.

    Returns {"product_version": str|None, "developer_mode": bool|None}.
    Raises on trust/pairing failures so the caller can map them to guidance.
    """
    from pymobiledevice3.lockdown import create_using_usbmux

    lockdown = await create_using_usbmux(serial=udid, autopair=False)
    try:
        version = None
        try:
            version = lockdown.product_version
        except Exception:
            pass
        if not version:
            try:
                version = await lockdown.get_value(key="ProductVersion")
            except Exception:
                pass
        dev_mode = None
        # Newer pymobiledevice3 exposes this helper (Pane uses it); older
        # versions do not -- fall back to the raw lockdown key.
        helper = getattr(lockdown, "get_developer_mode_status", None)
        if callable(helper):
            try:
                dev_mode = bool(await helper())
            except Exception:
                dev_mode = None
        if dev_mode is None:
            try:
                dev_mode = await lockdown.get_value(key="DeveloperModeStatus")
                dev_mode = None if dev_mode is None else bool(dev_mode)
            except Exception:
                dev_mode = None
        return {"product_version": version, "developer_mode": dev_mode}
    finally:
        try:
            await lockdown.close()
        except Exception:
            pass


def _trust_error_message(exc: BaseException) -> str:
    text = str(exc)
    if "PairingDialogResponsePending" in text or "PairingDialog" in text:
        return "The iPhone is showing the Trust dialog. Tap Trust on the phone, then try again."
    if "UserDeniedPairing" in text:
        return "Trust was declined on the iPhone. Unplug, plug back in and tap Trust."
    if "InvalidHostID" in text:
        return TRUST_GUIDANCE
    if "PasswordProtected" in text or "locked" in text.lower():
        return "Unlock the iPhone and keep it unlocked, then try again."
    return TRUST_GUIDANCE + f" ({exc})"


async def _display_service_offered(udid: str) -> bool:
    """True if an RSD tunnel to this phone lists the display service.

    Cheap check only -- no DDI mount here (that can download ~1 GB on first
    use); start() performs the mount when the service is missing.
    """
    from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel

    async with PreferredRsdTunnel(serial=udid, autopair=True) as rsd:
        services = (rsd.peer_info or {}).get("Services", {})
        return DISPLAY_SERVICE in services


class UsbMirror:
    """USB (wired) iPhone mirroring via CoreDevice display service.

    Constructed with the fork's existing ``video.VideoDecoder`` (must have
    been created with ``codec="hevc"`` -- see hevc-edit.md) and the existing
    ``audio.Player`` (or None for video-only). Frames arrive through the
    decoder's normal ``on_frame`` callback; audio through the player's
    normal output stream. ``emit_event`` is called with one of
    ``'connecting' | 'listening' | 'mirror_stopped' | 'error'``.

    Connection order (wiring-note.md): try this first; ``start()`` returning
    False means USB is unavailable and the caller falls back to AirPlay.
    """

    def __init__(self, decoder, player, emit_event):
        self.decoder = decoder
        self.player = player
        self.emit_event = emit_event
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._main_task: asyncio.Task | None = None
        self._stop_event = threading.Event()
        self._started_event = threading.Event()
        self._start_error: str | None = None
        self._running = False
        self._udid: str | None = None

    # ------------------------------------------------------------------ API

    def start(self) -> bool:
        """Start USB mirroring. True on success, False if USB is unavailable.

        False is NOT an error to show and forget -- the caller should fall
        back to the existing Wi-Fi AirPlay receiver.
        """
        if self._running:
            return True
        self._stop_event.clear()
        self._started_event.clear()
        self._start_error = None
        self._emit("connecting")
        self._thread = threading.Thread(
            target=self._thread_main, name="usb-mirror", daemon=True
        )
        self._thread.start()
        # The async setup (tunnel + DDI mount + stream start) can take a
        # while on first use; 30 s covers it without hanging the UI forever.
        ok = self._started_event.wait(timeout=30.0)
        if not ok or self._start_error is not None:
            log.warning("USB mirror did not start: %s", self._start_error or "timeout")
            self._emit("error")
            return False
        self._running = True
        return True

    def stop(self) -> None:
        """Stop USB mirroring and release the device-side session."""
        if not self._running and self._thread is None:
            return
        self._stop_event.set()
        loop, task = self._loop, self._main_task
        if loop is not None and task is not None and not task.done():
            loop.call_soon_threadsafe(task.cancel)
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        self._loop = None
        self._main_task = None
        self._running = False
        # Best effort: tell the phone to end the session so it stops showing
        # the "observed remotely" indicator. The device reaps the session on
        # RTCP timeout anyway if this fails; never block shutdown on it.
        if self._udid:
            try:
                _run_async(lambda: self._stop_device_session(self._udid), timeout=8.0)
            except Exception as exc:
                log.debug("device-side USB stop failed (session will time out): %s", exc)
        self._emit("mirror_stopped")

    @staticmethod
    def preflight() -> list:
        """Ordered (ok, message) checks for USB mirroring, with guidance.

        Covers: pymobiledevice3 present, Apple USB service running, USB
        iPhone present, device trusted/paired, iOS version, Developer Mode,
        display service / DDI mounted. A failed check's message tells the
        user exactly what to turn on, install or tap.
        """
        checks: list[tuple[bool, str]] = []

        if pymobiledevice3 is None:
            checks.append((False, f"pymobiledevice3 is not installed/usable ({_PMD3_ERROR}). "
                                  "Reinstall the app dependencies."))
            # Without the library nothing else can be checked.
            for msg in (
                "Apple USB service: not checked (pymobiledevice3 missing).",
                "USB iPhone: not checked (pymobiledevice3 missing).",
                "Trust / pairing: not checked (pymobiledevice3 missing).",
                "iOS version: not checked (pymobiledevice3 missing).",
                "Developer Mode: not checked (pymobiledevice3 missing).",
                "Display service / DDI: not checked (pymobiledevice3 missing).",
            ):
                checks.append((False, msg))
            return checks
        version = getattr(pymobiledevice3, "__version__", "unknown")
        checks.append((True, f"pymobiledevice3 available (version {version})."))

        # 1. Apple Mobile Device Service (usbmuxd) listening on 127.0.0.1:27015.
        try:
            probe = socket.create_connection(("127.0.0.1", 27015), timeout=2.0)
            probe.close()
            checks.append((True, "Apple Mobile Device Service is running."))
            mux_ok = True
        except OSError:
            checks.append((False, "Apple Mobile Device Service is not running. Install "
                                  "Apple Devices from the Microsoft Store, then reconnect "
                                  "the iPhone and tap Trust."))
            mux_ok = False

        # 2. USB iPhone present.
        udids: list[str] = _sync_list_usb_udids() if mux_ok else []
        if not udids:
            checks.append((False, "No iPhone found on a USB cable. Plug the iPhone in "
                                  "with a data cable, unlock it, and try again."))
            for msg in (
                "Trust / pairing: not checked (no USB iPhone).",
                "iOS version: not checked (no USB iPhone).",
                "Developer Mode: not checked (no USB iPhone).",
                "Display service / DDI: not checked (no USB iPhone).",
            ):
                checks.append((False, msg))
            return checks
        udid = udids[0]
        checks.append((True, f"USB iPhone found ({len(udids)} attached)."))

        # 3. Trust / pairing + iOS version + Developer Mode (one lockdown session).
        try:
            info = _run_async(lambda: _lockdown_info(udid), timeout=15.0)
            checks.append((True, "iPhone is trusted/paired with this PC."))
            major = _parse_ios_major(info.get("product_version"))
            if major is None:
                checks.append((False, "Could not read the iOS version. Unlock the iPhone "
                                      "and try again."))
            elif major < COREDEVICE_MIN_IOS_MAJOR:
                checks.append((False, f"iOS {info['product_version']} is too old: the "
                                      "CoreDevice display service needs iOS 17.4 or later. "
                                      "Update the iPhone."))
            elif major < MIN_IOS_MAJOR:
                checks.append((False, f"iOS {info['product_version']}: the display service "
                                      f"exists from iOS 17.4, but this app's USB path needs "
                                      f"iOS {MIN_IOS_MAJOR} or later (pymobiledevice3 refuses "
                                      "older versions, and on many models the service is "
                                      "absent below iOS 27). Update the iPhone to iOS 27+ "
                                      "for wired mirroring, or use Wi-Fi AirPlay."))
            else:
                checks.append((True, f"iOS {info['product_version']} supports USB mirroring."))
            dev_mode = info.get("developer_mode")
            if dev_mode is True:
                checks.append((True, "Developer Mode is ON."))
            elif dev_mode is False:
                checks.append((False, DEVELOPER_MODE_GUIDANCE))
            else:
                checks.append((False, "Could not read Developer Mode status. Unlock the "
                                      "iPhone and try again; if it stays unknown, check "
                                      "Settings -> Privacy & Security -> Developer Mode."))
        except Exception as exc:
            checks.append((False, _trust_error_message(exc)))
            checks.append((False, "iOS version: not checked (trust/pairing failed)."))
            checks.append((False, "Developer Mode: not checked (trust/pairing failed)."))
            # Display-service check below still runs; it needs trust too and
            # will report its own failure if the tunnel cannot open.

        # 4. Display service offered (DDI mounted). No auto-mount here: the
        # first mount downloads the developer image and is slow; start()
        # does it when the service is missing.
        try:
            offered = _run_async(lambda: _display_service_offered(udid), timeout=20.0)
        except Exception as exc:
            checks.append((False, f"Could not open the CoreDevice tunnel to the iPhone "
                                  f"({exc}). Unlock the phone, tap Trust, and try again."))
            return checks
        if offered:
            checks.append((True, "Display service available (developer image mounted)."))
        else:
            checks.append((False, "Developer image (DDI) is not mounted yet, so the iPhone "
                                  "does not offer its display service. It mounts "
                                  "automatically when USB mirroring starts -- the first "
                                  "mount downloads the developer image from Apple "
                                  "(needs internet, one-time, can take a few minutes). "
                                  "If it still fails after starting, turn Developer Mode "
                                  "on and reconnect the cable."))
        return checks

    @staticmethod
    def is_available() -> bool:
        """True if a USB iPhone exposing the CoreDevice display service is reachable.

        Cheap check: USB device list + RSD tunnel + Services listing. No DDI
        mount, no lockdown session -- so it can return False on a phone whose
        DDI simply is not mounted yet; ``start()`` still mounts it and retries.
        """
        if pymobiledevice3 is None:
            return False
        try:
            udids = _sync_list_usb_udids(timeout=10.0)
            if not udids:
                return False
            return bool(_run_async(lambda: _display_service_offered(udids[0]), timeout=15.0))
        except Exception as exc:
            log.debug("USB availability check failed: %s", exc)
            return False

    # ------------------------------------------------------- internal: thread

    def _emit(self, event: str):
        try:
            self.emit_event(event)
        except Exception:
            log.exception("emit_event(%r) failed", event)

    def _thread_main(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._main_task = self._loop.create_task(self._async_main())
            self._loop.run_until_complete(self._main_task)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._start_error = str(exc) or type(exc).__name__
            log.exception("USB mirror failed")
        finally:
            self._started_event.set()
            try:
                self._loop.close()
            except Exception:
                pass

    async def _stop_device_session(self, udid: str):
        """End every CoreDevice media session on the phone (best effort)."""
        from pymobiledevice3.remote.core_device.display_service import DisplayService
        from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel

        async with PreferredRsdTunnel(serial=udid, autopair=True) as rsd:
            await DisplayService.stop_all_streams(rsd)

    # -------------------------------------------------------- internal: async

    async def _async_main(self):
        """Open the tunnel, start the streams, pump RTP until stopped."""
        from pymobiledevice3.remote.core_device.display_service import (
            DisplayService,
            is_media_in_use_error,
        )
        from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel
        from pymobiledevice3.services.mobile_image_mounter import auto_mount

        udids = await _list_usb_udids()
        if not udids:
            raise RuntimeError("No iPhone found on a USB cable.")
        self._udid = udids[0]
        log.info("USB mirror: using iPhone %s", self._udid)

        async with PreferredRsdTunnel(serial=self._udid, autopair=True) as rsd:
            # Pane pattern: the display service only appears once the
            # Developer Disk Image is mounted; mount, then re-check.
            offered = DISPLAY_SERVICE in (rsd.peer_info or {}).get("Services", {})
            if not offered:
                log.info("display service not offered; mounting developer image...")
                await auto_mount(rsd)
                offered = DISPLAY_SERVICE in (rsd.peer_info or {}).get("Services", {})
            if not offered:
                raise RuntimeError(
                    "The iPhone still offers no display service after mounting the "
                    "developer image. Turn on Developer Mode, unplug and plug the "
                    "cable back in, and try again."
                )
            sender_ip = rsd.service.address[0]  # device IPv6 over the tunnel
            session_id = uuid.uuid4()  # shared by video+audio, like Xcode

            self.decoder.reset()  # drop any H.264 codec state from AirPlay
            video = _VideoStream(self.decoder, self)
            audio = _AudioStream(self.player, self) if self.player is not None else None
            try:
                await video.start(rsd, sender_ip, session_id)
            except Exception as exc:
                if is_media_in_use_error(exc):
                    from pymobiledevice3.remote.core_device.display_service import (
                        MEDIA_IN_USE_MESSAGE,
                    )

                    raise RuntimeError(MEDIA_IN_USE_MESSAGE) from exc
                raise
            if audio is not None:
                try:
                    await audio.start(rsd, sender_ip, session_id)
                except Exception as exc:
                    # Video is the point of this module; a dead audio stream
                    # must not kill the picture.
                    log.warning("USB audio stream failed, continuing video-only: %s", exc)
                    audio = None

            self._started_event.set()
            self._emit("listening")
            log.info("USB mirror streaming (video%s)",
                     " + audio" if audio is not None else " only")

            stop_wait = asyncio.create_task(self._wait_for_stop())
            watchdog = asyncio.create_task(self._watchdog(video, audio))
            try:
                await asyncio.wait(
                    [stop_wait, watchdog],
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                stop_wait.cancel()
                watchdog.cancel()
            if watchdog.done() and not watchdog.cancelled():
                raise RuntimeError("USB stream went silent (no RTP for 20 s).")

            await video.stop()
            if audio is not None:
                await audio.stop()

    async def _wait_for_stop(self):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._stop_event.wait)

    async def _watchdog(self, video, audio):
        """The device sends RTCP sender reports ~1/s even on a static screen,
        so 20 s of total RTP silence means the session or link is dead."""
        while True:
            await asyncio.sleep(2.0)
            last = video.last_packet_t
            if audio is not None:
                last = max(last, audio.last_packet_t)
            if last and time.monotonic() - last > 20.0:
                log.error("USB mirror: no RTP for 20 s, stopping")
                return
            if not last and time.monotonic() - video.started_t > 20.0:
                log.error("USB mirror: no RTP at all 20 s after start, stopping")
                return


# ---------------------------------------------------------------------------
# RTP media streams (video + audio)
# ---------------------------------------------------------------------------

class _UdpReceiver:
    """One bound IPv6 UDP socket the phone pushes RTP/RTCP to.

    The socket must be bound BEFORE ``start_video_stream`` /
    ``start_audio_stream`` is called -- the device starts pushing as soon as
    the start call returns. Kernel socket only: over a USB RSD tunnel the
    device reaches the host stack directly (no userspace tunnel involved).
    """

    def __init__(self, service, rcvbuf_sizes=(8 * 1024 * 1024, 4 * 1024 * 1024)):
        self._service = service
        self.sock: socket.socket | None = None
        self.port = 0
        self.receiver_ip = ""
        for size in rcvbuf_sizes:
            try:
                sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                sock.bind(("::", 0))
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, size)
                sock.setblocking(False)
                self.sock = sock
                break
            except OSError:
                try:
                    sock.close()
                except Exception:
                    pass
                continue
        if self.sock is None:
            raise OSError("could not bind a UDP receiver socket")
        self.port = self.sock.getsockname()[1]
        # Address to advertise to the phone: our end of the RSD connection.
        self.receiver_ip = self._service.service.local_address[0]

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


class _RtcpFeedback:
    """RTCP keepalive for one media stream (RFC 3550).

    The device reaps a session that gets no Receiver Report for ~20-25 s
    (``RTCPTimeoutEnabled`` in its streamConfig), so a 1 Hz RR+SDES is
    mandatory, not optional. PLI (RFC 4585) asks the encoder for a fresh
    keyframe after a lost access unit. SSRC names are from the device's
    perspective: streamConfig ``LocalSSRC`` is the device's, ``RemoteSSRC``
    is ours; an RR we send carries OUR ssrc as sender and reports on THEIRS.
    """

    def __init__(self, sock: socket.socket, dest, local_ssrc: int, remote_ssrc: int):
        self._sock = sock
        self._dest = dest  # (sender_ipv6, source_port) from streamConfig
        self._local_ssrc = local_ssrc
        self._remote_ssrc = remote_ssrc
        self.highest_seq = 0
        self.enabled = bool(dest and local_ssrc and remote_ssrc)

    def send_rr(self):
        if not self.enabled:
            return
        try:
            pkt = rtcp_receiver_report(self._local_ssrc, self._remote_ssrc, self.highest_seq)
            pkt += rtcp_sdes(self._local_ssrc)
            self._sock.sendto(pkt, self._dest)
        except OSError as exc:
            log.debug("RTCP RR send failed: %s", exc)

    def send_pli(self):
        if not self.enabled:
            return
        try:
            self._sock.sendto(rtcp_pli(self._local_ssrc, self._remote_ssrc), self._dest)
        except OSError as exc:
            log.debug("RTCP PLI send failed: %s", exc)


def _stream_config(answer: dict):
    """Pull (source_port, local_ssrc=ours, remote_ssrc=device's) from a
    start_video/audio_stream answer, exactly as pymobiledevice3's
    ScreenStreamServer does."""
    cfg = (answer.get("connection") or {}).get("streamConfig", {})
    source_port = int(cfg.get("SourcePort", 0) or 0)
    local_ssrc = int(cfg.get("RemoteSSRC", 0) or 0)   # ours
    remote_ssrc = int(cfg.get("LocalSSRC", 0) or 0)   # device's
    return source_port, local_ssrc, remote_ssrc


class _VideoStream:
    """HEVC RTP video -> Annex-B access units -> decoder.submit()."""

    def __init__(self, decoder, mirror: UsbMirror):
        self.decoder = decoder
        self.mirror = mirror
        self.last_packet_t = 0.0
        self.started_t = time.monotonic()
        self._svc = None
        self._rx: _UdpReceiver | None = None
        self._rtcp: _RtcpFeedback | None = None
        self._recv_task: asyncio.Task | None = None
        self._rtcp_task: asyncio.Task | None = None

    async def start(self, rsd, sender_ip: str, session_id: uuid.UUID):
        from pymobiledevice3.remote.core_device.display_service import DisplayService

        self._svc = DisplayService(rsd)
        await self._svc.connect()
        self._rx = _UdpReceiver(self._svc)
        answer = await self._svc.start_video_stream(
            receiver_ip=self._rx.receiver_ip,
            receiver_port=self._rx.port,
            sender_ip=sender_ip,
            client_session_id=session_id,
        )
        source_port, local_ssrc, remote_ssrc = _stream_config(answer)
        log.info("USB video stream: sender_port=%s ssrc ours=%s device=%s",
                 source_port, local_ssrc, remote_ssrc)
        self._rtcp = _RtcpFeedback(
            self._rx.sock, (sender_ip, source_port) if source_port else None,
            local_ssrc, remote_ssrc,
        )
        if not self._rtcp.enabled:
            log.warning("RTCP feedback disabled (streamConfig missing SourcePort/SSRCs); "
                        "the device may reap this session after ~25 s")
        self._recv_task = asyncio.create_task(self._recv_loop())
        self._rtcp_task = asyncio.create_task(self._rtcp_loop())

    async def stop(self):
        for task in (self._recv_task, self._rtcp_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._recv_task = self._rtcp_task = None
        if self._svc is not None:
            try:
                await asyncio.wait_for(self._svc.stop_media_stream(stop_all=False), timeout=3.0)
            except Exception:
                pass
            try:
                await self._svc.close()
            except Exception:
                pass
            self._svc = None
        if self._rx is not None:
            self._rx.close()
            self._rx = None

    async def _rtcp_loop(self):
        while True:
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                return
            if self._rtcp is not None:
                self._rtcp.send_rr()

    async def _recv_loop(self):
        loop = asyncio.get_running_loop()
        sock = self._rx.sock
        depacketizer = HevcDepacketizer()
        current_au: list[bytes] = []
        au_is_key = False
        au_corrupt = False
        needs_key = True  # drop deltas until the first keyframe lands
        last_seq: int | None = None
        vps = sps = pps = None
        first_packet = True

        while True:
            try:
                data = await loop.sock_recv(sock, 65535)
            except (OSError, asyncio.CancelledError):
                return
            self.last_packet_t = time.monotonic()
            payload = rtp_payload(data)
            if payload is None:
                continue
            marker = (data[1] >> 7) & 1
            seq = int.from_bytes(data[2:4], "big")
            if self._rtcp is not None:
                self._rtcp.highest_seq = extend_sequence(self._rtcp.highest_seq, seq)
            if last_seq is not None and seq != ((last_seq + 1) & 0xFFFF):
                # Gap/reorder: never stitch non-contiguous fragments into a
                # NAL, and drop the whole access unit at the next marker --
                # a partial frame renders as a mosaic tear that then
                # propagates through every following delta.
                depacketizer.reset()
                au_corrupt = True
            if last_seq is None or ((seq - last_seq) & 0xFFFF) < 0x8000:
                last_seq = seq

            for nal in depacketizer.feed(payload):
                if not nal:
                    continue
                nt = _nal_type(nal)
                if nt == NAL_VPS:
                    vps = nal
                elif nt == NAL_SPS:
                    sps = nal
                elif nt == NAL_PPS:
                    pps = nal
                if nt in _KEY_NALS:
                    au_is_key = True
                current_au.append(nal)

            if not marker:
                continue
            # End of access unit.
            if au_corrupt:
                au_corrupt = False
                current_au = []
                au_is_key = False
                needs_key = True
                if self._rtcp is not None:
                    self._rtcp.send_pli()  # ask for a fresh IDR
                continue
            if not current_au:
                continue
            if needs_key and not au_is_key:
                current_au = []  # delta before any keyframe: useless
                continue
            if au_is_key:
                needs_key = False
                # Prepend cached parameter sets if this key AU does not
                # already carry them (the decoder needs VPS/SPS/PPS before
                # the IDR). Same idea as video.py's _sps_pps for H.264.
                types = {_nal_type(n) for n in current_au}
                prefix = []
                for ps, nt in ((vps, NAL_VPS), (sps, NAL_SPS), (pps, NAL_PPS)):
                    if ps is not None and nt not in types:
                        prefix.append(ps)
                current_au = prefix + current_au
                if first_packet:
                    log.info("USB video: first keyframe (%d NALs)", len(current_au))
                    first_packet = False
            annexb = b"".join(START + nal for nal in current_au)
            current_au = []
            au_is_key = False
            # Feed method is VideoDecoder.submit() -- the exact method the
            # AirPlay MirrorStream uses (video.py). The decoder thread owns
            # all PyAV calls; we only enqueue bytes.
            self.decoder.submit(annexb)


class _AudioStream:
    """AAC-ELD RTP audio -> PyAV decode -> 44.1 kHz PCM -> player.write()."""

    # AAC-ELD frames are 480 samples @ 48 kHz; the fork's Player runs at 44.1 kHz.
    _IN_RATE = 48000
    _OUT_RATE = 44100

    def __init__(self, player, mirror: UsbMirror):
        self.player = player
        self.mirror = mirror
        self.last_packet_t = 0.0
        self._svc = None
        self._rx: _UdpReceiver | None = None
        self._rtcp: _RtcpFeedback | None = None
        self._recv_task: asyncio.Task | None = None
        self._rtcp_task: asyncio.Task | None = None
        self._codec = None
        self._resampler = None
        self._decode_errors = 0

    async def start(self, rsd, sender_ip: str, session_id: uuid.UUID):
        from pymobiledevice3.remote.core_device.display_service import DisplayService

        self._svc = DisplayService(rsd)
        await self._svc.connect()
        self._rx = _UdpReceiver(self._svc, rcvbuf_sizes=(4 * 1024 * 1024, 1 * 1024 * 1024))
        answer = await self._svc.start_audio_stream(
            receiver_ip=self._rx.receiver_ip,
            receiver_port=self._rx.port,
            sender_ip=sender_ip,
            client_session_id=session_id,
        )
        source_port, local_ssrc, remote_ssrc = _stream_config(answer)
        log.info("USB audio stream: sender_port=%s ssrc ours=%s device=%s",
                 source_port, local_ssrc, remote_ssrc)
        self._rtcp = _RtcpFeedback(
            self._rx.sock, (sender_ip, source_port) if source_port else None,
            local_ssrc, remote_ssrc,
        )
        self._open_codec()
        self._recv_task = asyncio.create_task(self._recv_loop())
        self._rtcp_task = asyncio.create_task(self._rtcp_loop())

    def _open_codec(self):
        if av is None:
            raise RuntimeError("PyAV (av) is not installed; USB audio unavailable")
        # Same construction as audio.AudioStream (fork audio.py): PyAV AAC
        # decoder with an AudioSpecificConfig, resampled to the Player rate.
        # FFmpeg's native AAC decoder handles AAC-ELD; if this build cannot,
        # _recv_loop logs once and drops audio instead of killing video.
        self._codec = av.CodecContext.create("aac", "r")
        self._codec.extradata = AAC_ELD_ASC_48K_STEREO_480
        self._codec.sample_rate = self._IN_RATE
        try:
            self._codec.layout = "stereo"
        except Exception:
            pass
        self._resampler = av.AudioResampler(format="s16", layout="stereo", rate=self._OUT_RATE)
        self._decode_errors = 0

    async def stop(self):
        for task in (self._recv_task, self._rtcp_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._recv_task = self._rtcp_task = None
        if self._svc is not None:
            try:
                await self._svc.close()
            except Exception:
                pass
            self._svc = None
        if self._rx is not None:
            self._rx.close()
            self._rx = None
        self.player.flush()

    async def _rtcp_loop(self):
        while True:
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                return
            # Send the RR even while the phone is silent: the device reaps
            # the audio session after ~20 s of no RR, and a quiet screen
            # sends no audio RTP at all.
            if self._rtcp is not None:
                self._rtcp.send_rr()

    async def _recv_loop(self):
        loop = asyncio.get_running_loop()
        sock = self._rx.sock
        warned = False
        while True:
            try:
                data = await loop.sock_recv(sock, 65535)
            except (OSError, asyncio.CancelledError):
                return
            self.last_packet_t = time.monotonic()
            payload = rtp_payload(data)
            if not payload:
                continue
            seq = int.from_bytes(data[2:4], "big")
            if self._rtcp is not None:
                self._rtcp.highest_seq = extend_sequence(self._rtcp.highest_seq, seq)
            # RTP payload IS the raw AAC-ELD access unit (no AU header).
            try:
                frames = self._codec.decode(av.Packet(payload))
                self._decode_errors = 0
            except av.error.FFmpegError as exc:
                self._decode_errors += 1
                if not warned:
                    warned = True
                    log.warning("USB audio decode failed (%s); audio muted, video continues", exc)
                if self._decode_errors >= 5:
                    # A stuck decoder never recovers on its own; recreate it.
                    log.warning("USB audio decoder stuck, recreating")
                    try:
                        self._open_codec()
                    except Exception:
                        log.exception("USB audio decoder recreation failed")
                continue
            for frame in frames:
                try:
                    resampled = self._resampler.resample(frame)
                except Exception:
                    continue
                for chunk in resampled:
                    pcm = chunk.to_ndarray().reshape(-1, 2)
                    # Feed method is Player.write() -- the exact method the
                    # AirPlay AudioStream uses (audio.py). int16 (n, 2) @ 44.1 kHz.
                    self.player.write(pcm)


# ---------------------------------------------------------------------------
# Phase 2 hook: QuickTime USB (NOT built -- see module docstring of Part 2)
# ---------------------------------------------------------------------------

def start_quicktime_usb(*args, **kwargs):
    """Phase 2 hook: USB video via the QuickTime / Valeria route.

    NOT IMPLEMENTED in Part 1. QuickTime USB works on all iOS versions with
    Trust only (no Developer Mode / DDI), but needs a libusb0 filter driver
    (admin install) plus a native helper (Go quicktime_video_hack or C++
    equivalent) -- a separate build with its own driver story. When Phase 2
    lands, it plugs in here and ``UsbMirror`` falls back to it when the
    CoreDevice path is unavailable (e.g. iOS < 27).
    """
    raise NotImplementedError(
        "QuickTime USB is Phase 2 and is not built yet. "
        "Use CoreDevice USB (iOS 27+, Developer Mode) or Wi-Fi AirPlay."
    )


__all__ = [
    "DISPLAY_SERVICE",
    "HevcDepacketizer",
    "UsbMirror",
    "start_quicktime_usb",
]
