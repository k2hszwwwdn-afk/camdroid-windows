# PhoneCam (Linux)

Shows the Android PhoneCam app's camera stream on this PC.

Choose a source in the dropdown:
- **Phone (Wi-Fi):** connects to the phone's IP (edit `SOURCES` in `phonecam.py`).
- **Phone (USB):** runs `adb forward tcp:4748 tcp:4748` and connects to localhost.

## Run

    .venv/bin/python phonecam.py

Requires `ffmpeg`, `adb`, and Python packages `numpy` and `PySide6`.
