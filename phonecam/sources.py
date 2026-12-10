"""Video sources. Each returns BGR frames, so the UI and filters never depend on the origin.

Phase 1 uses PatternSource and V4L2 devices. The phone feed will be a new
subclass of FrameSource, and nothing else needs to change.
"""

import glob
import socket
import subprocess
import threading
import time
from abc import ABC, abstractmethod

import cv2
import numpy as np


class FrameSource(ABC):
    name: str = "source"

    @abstractmethod
    def read(self) -> np.ndarray | None:
        """Return the next BGR frame, or None if no frame is available."""

    def close(self) -> None:
        """Release resources. Safe to call more than once."""


class PatternSource(FrameSource):
    """Generated moving pattern, used to test the pipeline without a camera."""

    name = "Test pattern"

    def __init__(self, width: int = 1280, height: int = 720) -> None:
        self.width = width
        self.height = height
        self._start = time.monotonic()

    def read(self) -> np.ndarray:
        t = time.monotonic() - self._start
        frame = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        frame[..., 0] = np.linspace(0, 255, self.width, dtype=np.uint8)[None, :]
        frame[..., 1] = np.linspace(0, 255, self.height, dtype=np.uint8)[:, None]
        x = int((np.sin(t) * 0.4 + 0.5) * self.width)
        y = int(self.height / 2)
        cv2.circle(frame, (x, y), 60, (255, 255, 255), -1)
        cv2.putText(
            frame, "PhoneCam test", (40, 80),
            cv2.FONT_HERSHEY_SIMPLEX, 1.5, (255, 255, 255), 3,
        )
        return frame


class FFmpegSource(FrameSource):
    """Reads frames through an ffmpeg subprocess that pipes raw BGR frames to us.

    Used for V4L2 devices because OpenCV's V4L2 backend cannot open them on this system.
    If stall_seconds is set, the input is restarted when no new frame arrives in that time.
    """

    def __init__(self, input_args: list[str], name: str, width: int, height: int,
                 stall_seconds: float | None = None) -> None:
        self.name = name
        self.width = width
        self.height = height
        self._stall_seconds = stall_seconds
        self._frame_bytes = width * height * 3
        self._cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            *input_args,
            "-vf", f"scale={width}:{height}",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
        ]
        self._latest: np.ndarray | None = None
        self._last_frame_time = time.monotonic()
        self._lock = threading.Lock()
        self._spawn()

    def _before_spawn(self) -> None:
        """Hook for sources that need setup before ffmpeg connects."""

    def _spawn(self) -> None:
        self._before_spawn()
        try:
            self._proc = subprocess.Popen(self._cmd, stdout=subprocess.PIPE)
        except FileNotFoundError as exc:
            raise RuntimeError("ffmpeg is not installed") from exc
        self._last_frame_time = time.monotonic()
        self._reader = threading.Thread(target=self._read_loop, args=(self._proc,), daemon=True)
        self._reader.start()

    def _read_loop(self, proc: subprocess.Popen) -> None:
        """Keep only the newest frame so a slow consumer never stalls the stream."""
        stdout = proc.stdout
        while stdout is not None:
            data = stdout.read(self._frame_bytes)
            if len(data) != self._frame_bytes:
                return
            frame = np.frombuffer(data, dtype=np.uint8).reshape(self.height, self.width, 3)
            with self._lock:
                self._latest = frame
                self._last_frame_time = time.monotonic()

    def _stop_process(self) -> None:
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.wait()
        self._reader.join(timeout=1)

    def read(self) -> np.ndarray | None:
        if self._stall_seconds is not None:
            with self._lock:
                stalled = time.monotonic() - self._last_frame_time > self._stall_seconds
            if stalled:
                self._stop_process()
                self._spawn()
        with self._lock:
            return self._latest

    def close(self) -> None:
        self._stop_process()


class V4L2Source(FFmpegSource):
    """A camera device such as /dev/video0."""

    def __init__(self, device: str, width: int = 640, height: int = 480) -> None:
        super().__init__(
            ["-f", "v4l2", "-video_size", f"{width}x{height}", "-i", device],
            name=device, width=width, height=height,
        )


class VideoFileSource(FFmpegSource):
    """A video file played on a loop, for testing without a camera."""

    def __init__(self, path: str, width: int = 640, height: int = 480) -> None:
        super().__init__(
            ["-re", "-stream_loop", "-1", "-i", path],
            name=path, width=width, height=height,
        )


def list_video_devices() -> list[str]:
    return sorted(glob.glob("/dev/video*"))


PHONE_WIFI_HOST = "192.168.1.210"  # the phone's Wi-Fi IP, shown in the PhoneCam app


class PhoneSource(FrameSource):
    """The PhoneCam Android app's H.264 stream, read over one TCP connection.

    Bytes go straight into ffmpeg's stdin and decoded frames come out of its stdout.
    The connection is only re-opened when the phone closes it.
    """

    PORT = 4748

    def __init__(self, host: str = "127.0.0.1", width: int = 1280, height: int = 720) -> None:
        self.name = f"Phone {host}:{self.PORT}"
        self.width = width
        self.height = height
        self._host = host
        self._frame_bytes = width * height * 3
        self._latest: np.ndarray | None = None
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._sock: socket.socket | None = None
        self._proc: subprocess.Popen | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._closed.is_set():
            try:
                if self._host == "127.0.0.1":
                    forward_phone_usb(self.PORT)
                self._sock = socket.create_connection((self._host, self.PORT), timeout=5)
                self._sock.settimeout(None)
            except (OSError, subprocess.CalledProcessError):
                self._closed.wait(1.0)
                continue
            self._stream_once()
            self._closed.wait(1.0)

    def _stream_once(self) -> None:
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-fflags", "nobuffer", "-flags", "low_delay",
            "-f", "h264", "-i", "pipe:0",
            "-vf", f"scale={self.width}:{self.height}",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
        ]
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        feeder = threading.Thread(target=self._feed, args=(self._sock, self._proc), daemon=True)
        feeder.start()
        stdout = self._proc.stdout
        while stdout is not None and not self._closed.is_set():
            data = stdout.read(self._frame_bytes)
            if len(data) != self._frame_bytes:
                break
            frame = np.frombuffer(data, dtype=np.uint8).reshape(self.height, self.width, 3)
            with self._lock:
                self._latest = frame
        self._teardown()
        feeder.join(timeout=1)

    def _feed(self, sock: socket.socket, proc: subprocess.Popen) -> None:
        try:
            while not self._closed.is_set():
                data = sock.recv(65536)
                if not data:
                    break
                proc.stdin.write(data)
                proc.stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

    def _teardown(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.kill()
            self._proc.wait()
            self._proc = None

    def read(self) -> np.ndarray | None:
        with self._lock:
            return self._latest

    def close(self) -> None:
        self._closed.set()
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._thread.join(timeout=3)
        self._teardown()


def forward_phone_usb(port: int = PhoneSource.PORT) -> None:
    """Forward the phone's stream port over USB so the PC can reach it on localhost."""
    subprocess.run(
        ["adb", "forward", f"tcp:{port}", f"tcp:{port}"],
        check=True, capture_output=True,
    )
