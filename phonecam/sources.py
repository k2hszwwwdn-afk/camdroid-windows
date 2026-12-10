"""Video sources. Each returns BGR frames, so the UI and filters never depend on the origin.

Phase 1 uses PatternSource and V4L2 devices. The phone feed will be a new
subclass of FrameSource, and nothing else needs to change.
"""

import glob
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


class PhoneSource(FFmpegSource):
    """The PhoneCam Android app's H.264 stream over USB (adb forward) or Wi-Fi.

    Reconnects (and re-forwards the USB port) when the stream stalls.
    """

    PORT = 4748

    def __init__(self, host: str = "127.0.0.1", width: int = 1280, height: int = 720) -> None:
        self._usb = host == "127.0.0.1"
        super().__init__(
            ["-fflags", "nobuffer", "-i", f"tcp://{host}:{self.PORT}"],
            name=f"Phone {host}:{self.PORT}", width=width, height=height,
            stall_seconds=3.0,
        )

    def _before_spawn(self) -> None:
        if self._usb:
            forward_phone_usb(self.PORT)


def forward_phone_usb(port: int = PhoneSource.PORT) -> None:
    """Forward the phone's stream port over USB so the PC can reach it on localhost."""
    subprocess.run(
        ["adb", "forward", f"tcp:{port}", f"tcp:{port}"],
        check=True, capture_output=True,
    )
