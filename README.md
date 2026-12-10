# PhoneCam (Linux)

Use an Android phone as a webcam. Phase 1 runs on a test pattern or a V4L2 device. The phone feed replaces the source later without changing the UI or filters.

## Run

    python3 -m venv .venv
    .venv/bin/pip install numpy opencv-python-headless PySide6
    .venv/bin/python -m phonecam

## Test

    .venv/bin/pip install pytest
    QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest

## Layout

- `phonecam/filters.py`: sharpness, tint, saturation, black and white.
- `phonecam/sources.py`: frame sources (test pattern, V4L2 devices).
- `phonecam/app.py`: PySide6 window.
- `packaging/phonecam.desktop`, `icons/phonecam.svg`: launcher entry and icon (Multimedia).
