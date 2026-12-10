"""Video sources. Each returns BGR frames, so the UI and filters never depend on the origin.

Phase 1 uses PatternSource and V4L2 devices. The phone feed will be a new
subclass of FrameSource, and nothing else needs to change.
"""

import glob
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


class V4L2Source(FrameSource):
    """A camera device such as /dev/video0."""

    def __init__(self, device: str, width: int = 1920, height: int = 1080) -> None:
        self.device = device
        self.name = device
        self._cap = cv2.VideoCapture(device, cv2.CAP_V4L2)
        if not self._cap.isOpened():
            raise RuntimeError(f"Could not open {device}")
        self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)

    def read(self) -> np.ndarray | None:
        ok, frame = self._cap.read()
        return frame if ok else None

    def close(self) -> None:
        self._cap.release()


def list_video_devices() -> list[str]:
    return sorted(glob.glob("/dev/video*"))
