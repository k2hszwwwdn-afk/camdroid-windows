"""Image adjustments applied to every frame, independent of the video source."""

import cv2
import numpy as np


def apply_filters(
    frame: np.ndarray,
    sharpness: float = 0.0,
    tint: float = 0.0,
    saturation: float = 1.0,
    grayscale: bool = False,
) -> np.ndarray:
    """Return a new BGR frame with the adjustments applied.

    sharpness: 0 (off) to 2 (strong unsharp mask).
    tint: -1 (green) to 1 (magenta).
    saturation: 0 (gray) to 2 (double saturation), 1 is unchanged.
    grayscale: True for black and white.
    """
    out = frame

    if tint:
        gain = np.array([1 + tint * 0.3, 1 - tint * 0.3, 1 + tint * 0.3], dtype=np.float32)
        out = np.clip(out.astype(np.float32) * gain, 0, 255).astype(np.uint8)

    if saturation != 1.0:
        hsv = cv2.cvtColor(out, cv2.COLOR_BGR2HSV).astype(np.float32)
        hsv[..., 1] = np.clip(hsv[..., 1] * saturation, 0, 255)
        out = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)

    if sharpness > 0:
        blurred = cv2.GaussianBlur(out, (0, 0), 3)
        out = cv2.addWeighted(out, 1 + sharpness, blurred, -sharpness, 0)

    if grayscale:
        gray = cv2.cvtColor(out, cv2.COLOR_BGR2GRAY)
        out = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)

    return out
