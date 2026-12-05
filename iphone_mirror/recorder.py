"""Mic + device audio recording and stable 4K60 MP4 recording for iPhone Mirror.
New file — add to iphone_mirror/ as recorder.py, do not replace existing files.

Honest limits:
- iPhone screen is NOT native 4K. 4K here is upscale: the AirPlay stream
  (usually 1920x1080) is upscaled to 3840x2160 on output.
- Stable 60fps means the OUTPUT file is paced at 60fps. If Wi-Fi delivers
  fewer frames (AirPlay over Wi-Fi is often 40-50fps), the recorder repeats
  the last frame to keep 60fps timing — it cannot invent new iPhone frames.
- Mic recording needs a mic in Windows Sound > Input, and the app needs
  microphone permission. If no mic is found, device audio still records.
"""
import logging
import queue
import threading
import time

import av
import numpy as np

log = logging.getLogger(__name__)

OUT_W = 3840
OUT_H = 2160
OUT_FPS = 60
AUDIO_RATE = 48000


class Recorder:
    """Records video frames (BGRA ndarray) + mixed audio to one MP4.

    Audio mix: device AirPlay PCM (44.1kHz stereo int16) at game_volume,
    plus mic PCM (44.1kHz stereo int16) at mic_volume. Both are resampled
    to 48kHz AAC stereo in the file.
    """

    def __init__(self, path, game_volume=1.0, mic_volume=1.2,
                 out_w=OUT_W, out_h=OUT_H, out_fps=OUT_FPS):
        self.path = str(path)
        self.game_volume = float(game_volume)
        self.mic_volume = float(mic_volume)
        # output size/fps come from Settings (1080p / 4K / 8K). 8K and 4K are
        # upscale from the ~1080p AirPlay stream — iPhone screen is not native 4K/8K.
        self.out_w = int(out_w)
        self.out_h = int(out_h)
        self.out_fps = int(out_fps)
        self._container = None
        self._vstream = None
        self._astream = None
        self._last_pts = None
        self._start_time = None
        self._frames_written = 0
        self._audio_q = queue.Queue(maxsize=200)
        self._running = False
        self._lock = threading.Lock()

    def start(self):
        self._container = av.open(self.path, mode="w")
        self._vstream = self._container.add_stream("libx264", rate=self.out_fps)
        self._vstream.width = self.out_w
        self._vstream.height = self.out_h
        self._vstream.pix_fmt = "yuv420p"
        self._vstream.options = {"crf": "18", "preset": "fast", "tune": "zerolatency"}
        self._astream = self._container.add_stream("aac", rate=AUDIO_RATE)
        self._astream.codec_context.sample_rate = AUDIO_RATE
        self._astream.codec_context.layout = "stereo"
        self._astream.codec_context.format = "fltp"
        self._start_time = time.monotonic()
        self._running = True
        log.info("recording started: %s (%dx%d @%dfps, mic+device audio)", self.path, self.out_w, self.out_h, self.out_fps)
        return True

    def _video_pts(self):
        # Stable 60fps pacing: PTS from wall-clock since start, 60fps timebase.
        elapsed = time.monotonic() - self._start_time
        return int(elapsed * self.out_fps)

    def write_video_frame(self, bgra, w, h):
        """bgra: BGRA ndarray from the decoder. Upscales to 3840x2160."""
        if not self._running or bgra is None:
            return
        with self._lock:
            try:
                frame = av.VideoFrame.from_ndarray(bgra, format="bgra")
                # Upscale to 4K with high-quality scaling, keep aspect (letterbox handled by UI target)
                # Lanczos for upscale (sharpest libswscale filter); None = PyAV
                # default scaler when the output is not bigger than the source.
                interp = "lanczos" if (self.out_w > w or self.out_h > h) else None
                frame = frame.reformat(width=self.out_w, height=self.out_h, format="yuv420p", interpolation=interp)
                pts = self._video_pts()
                # Stable 60fps: never go backwards, repeat last frame if input is slow
                if self._last_pts is not None and pts <= self._last_pts:
                    pts = self._last_pts + 1
                # If Wi-Fi delivered fewer frames, duplicate to fill the gap
                if self._last_pts is not None and pts - self._last_pts > 1:
                    for _ in range(min(pts - self._last_pts - 1, 3)):
                        dup = frame
                        dup.pts = self._last_pts + 1
                        self._last_pts += 1
                        for packet in self._vstream.encode(dup):
                            self._container.mux(packet)
                frame.pts = pts
                self._last_pts = pts
                for packet in self._vstream.encode(frame):
                    self._container.mux(packet)
                self._frames_written += 1
            except Exception:
                log.exception("record video frame failed")

    def write_audio(self, device_pcm, mic_pcm=None):
        """device_pcm / mic_pcm: int16 ndarray shaped (n, 2), 44.1kHz stereo.
        Mixes both, resamples to 48kHz, writes AAC.
        If mic_pcm is None, only device audio is written. Recording never fails for missing mic.
        Thread-safe: video (GUI thread) and audio (audio thread) mux the same file,
        so the whole mix is under the same lock.
        """
        if not self._running:
            return
        with self._lock:
            try:
                mixed = None
                if device_pcm is not None:
                    mixed = device_pcm.astype(np.float32) * self.game_volume
                if mic_pcm is not None:
                    mic = mic_pcm.astype(np.float32) * self.mic_volume
                    if mixed is None:
                        mixed = mic
                    else:
                        n = min(len(mixed), len(mic))
                        mixed[:n] += mic[:n]
                if mixed is None:
                    return
                mixed = np.clip(mixed, -32768, 32767).astype(np.int16)
                # 44.1k -> 48k: simple resample via PyAV AudioResampler on a frame
                frame_in = av.AudioFrame(format="s16", layout="stereo", samples=len(mixed))
                frame_in.sample_rate = 44100
                frame_in.planes[0].update(mixed.tobytes())
                resampler = av.AudioResampler(format="fltp", layout="stereo", rate=AUDIO_RATE)
                for out_frame in resampler.resample(frame_in):
                    out_frame.pts = None
                    for packet in self._astream.encode(out_frame):
                        self._container.mux(packet)
            except Exception:
                log.exception("record audio failed")

    def stop(self):
        if not self._running:
            return
        self._running = False
        try:
            for packet in self._vstream.encode(None):
                self._container.mux(packet)
            for packet in self._astream.encode(None):
                self._container.mux(packet)
            self._container.close()
        except Exception:
            log.exception("record stop failed")
        log.info("recording stopped: %s, %d video frames", self.path, self._frames_written)


class MicCapture(threading.Thread):
    """Captures the Windows default mic (or a named device) in a thread.
    Pushes int16 stereo 44.1kHz chunks to a callback. Never crashes the app.
    """

    def __init__(self, on_chunk, device=None):
        super().__init__(name="mic-capture", daemon=True)
        self.on_chunk = on_chunk
        self.device = device
        self._stop = False
        self.available = False

    def run(self):
        try:
            import sounddevice as sd

            def callback(indata, frames, time_info, status):
                if self._stop:
                    return
                # indata is float32 mono/stereo — convert to int16 stereo 44.1k
                arr = np.asarray(indata, dtype=np.float32)
                if arr.ndim == 1:
                    arr = np.stack([arr, arr], axis=1)
                elif arr.shape[1] == 1:
                    arr = np.concatenate([arr, arr], axis=1)
                pcm = np.clip(arr * 32767, -32768, 32767).astype(np.int16)
                try:
                    self.on_chunk(pcm)
                except Exception:
                    pass

            with sd.InputStream(samplerate=44100, channels=2, dtype="float32",
                                device=self.device, latency="low", callback=callback):
                self.available = True
                log.info("mic capture started (device=%s)", self.device or "default")
                while not self._stop:
                    time.sleep(0.1)
        except Exception as e:
            log.warning("mic not available, recording will be device-audio only: %s", e)
            self.available = False

    def stop(self):
        self._stop = True
