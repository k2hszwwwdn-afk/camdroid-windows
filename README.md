# CamDroid (Linux)

Use an Android phone as a webcam. The PC app shows the phone's camera, applies image and audio
controls, and sends the result to a virtual camera for OBS and other apps.

## Install

    ./install.sh

The script checks for the required tools, builds `.venv` from `requirements.txt`, adds a launcher
entry, and offers a one-time sudo step that creates the virtual camera named **CamDroid**.
It prints the package names to install for your distro (Fedora/Bazzite, Debian/Ubuntu, Arch).

Requirements:
- Python 3.10 or newer
- `ffmpeg`, `v4l-utils` (`v4l2-ctl`), `openssl`
- `v4l2loopback` for the virtual camera
- Optional: `adb` (USB phones), `pactl` (phone microphone), and for the Desktop source on Wayland:
  `gst-launch-1.0` with the PipeWire plugin, `python3-gobject`, and `xdg-desktop-portal` with ScreenCast

## Run

Open **CamDroid** from your application menu, or run:

    .venv/bin/python phonecam.py

## Connect a phone

1. On the phone, open CamDroid and tap **Pair a PC**. Note the 6-digit PIN.
2. On the PC, open the **Security** tab, tap **Pair phone...**, and enter the PIN.
3. Choose a source:
   - **Phone (Wi-Fi):** enter the phone's Wi-Fi IP on the **Source** tab (shown on the phone screen).
   - **Phone (USB):** connect by USB; the app runs `adb forward` for you.
   - **Desktop:** shares this screen. On Wayland, KDE or GNOME asks you to approve sharing once.

All traffic between the PC and phone is TLS-encrypted, and only paired PCs can connect.
