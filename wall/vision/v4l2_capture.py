"""One bounded ffmpeg child, video only, configured by-id path, no disk frames."""
import os
import selectors
import subprocess
import threading
import time
from .models import CameraError


class V4L2Capture:
    def __init__(self, config):
        self.cfg, self.process, self.lock = config, None, threading.Lock()

    def available(self):
        return bool(self.cfg.device_by_id and self.cfg.capture_mode and os.path.exists(self.cfg.device_by_id))

    def cancel(self):
        with self.lock:
            p = self.process
            if p is not None and p.poll() is None:
                p.terminate()

    def capture(self, cancel, max_bytes):
        if not self.available():
            raise CameraError('device_missing', 503)
        mode = self.cfg.capture_mode
        cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-f', 'v4l2',
               '-input_format', 'mjpeg', '-video_size', f"{mode['width']}x{mode['height']}",
               '-i', self.cfg.device_by_id, '-an']
        if self.cfg.warmup_s:
            # Output-side seek drops the warm-up packets without decoding; MJPG frames are all key frames.
            cmd += ['-ss', f'{self.cfg.warmup_s:.3f}']
        cmd += ['-frames:v', '1', '-c:v', 'copy', '-f', 'image2pipe', 'pipe:1']
        with self.lock:
            if cancel.is_set():
                raise CameraError('cancelled')
            if self.process is not None:
                raise CameraError('camera_busy')
            p = self.process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        data = bytearray()
        deadline = time.monotonic() + 2.0
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(p.stdout, selectors.EVENT_READ)
                while True:
                    if cancel.is_set():
                        raise CameraError('cancelled')
                    if time.monotonic() >= deadline:
                        raise CameraError('capture_timeout', 503)
                    if not selector.select(0.05):
                        continue
                    chunk = os.read(p.stdout.fileno(), min(65536, max_bytes + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise CameraError('frame_too_large', 413)
            if p.wait(timeout=max(0.01, deadline - time.monotonic())) != 0:
                raise CameraError('capture_failed', 503)
            return bytes(data)
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            p.stdout.close()
            data.clear()
            with self.lock:
                self.process = None
