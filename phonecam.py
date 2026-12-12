"""PhoneCam: view the Android phone's camera stream on this PC."""

import ctypes
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PySide6.QtCore import QEvent, QRectF, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QKeySequence, QPainter, QPalette, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QMainWindow, QProgressBar, QPushButton, QScrollArea, QSlider, QSplitter, QTabWidget,
    QVBoxLayout, QWidget,
)

if os.name == "nt":
    # The Windows build has no console, so every helper process (ffmpeg, adb) would flash its own window.
    class _QuietPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs) -> None:
            kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
            super().__init__(*args, **kwargs)

    subprocess.Popen = _QuietPopen

PORT = 4748
WIDTH, HEIGHT = 3840, 2160
VIRTUAL_CAMERA_LABELS = ("CamDroid", "PhoneCam")  # v4l2loopback card labels; install.sh sets "CamDroid"
OUT_W, OUT_H = 1920, 1080
SNAPSHOT_DIR = Path.home() / "Pictures" / "PhoneCam"
SETTINGS_FILE = Path.home() / ".config" / "phonecam" / "settings.json"
ICON_FILE = Path(__file__).resolve().parent / "icons" / "camdroid.png"
MASCOT_FILE = Path(__file__).resolve().parent / "icons" / "camdroid_mascot.png"
MASCOT_LIVE_FILE = Path(__file__).resolve().parent / "icons" / "camdroid_mascot_live.png"
DEFAULT_LOOK = {
    "sharpness": 0, "tint": 0, "saturation": 0, "brightness": 0, "contrast": 0,
    "bw": False, "rotation": 0, "gain_db": 0, "mute": False,
}
DESKTOP_SOURCE = "Desktop"
SOURCES = {
    "Phone (Wi-Fi)": ("", False),  # set from the Source tab; saved in settings
    "Phone (USB)": ("127.0.0.1", True),
    DESKTOP_SOURCE: ("", False),
}
CONTROL_PORT = 4749
AUDIO_PORT = 4750
PAIR_PORT = 4751
PHONE_MIC = "Phone (audio)"
PHONE_RESOLUTIONS = [("4K (3840x2160)", 3840, 2160), ("1080p (1920x1080)", 1920, 1080)]
PHONE_BITRATES = [("10 Mbps", 10_000_000), ("20 Mbps", 20_000_000), ("40 Mbps", 40_000_000)]



def _feed(sock: socket.socket, proc: subprocess.Popen) -> None:
    """Copy bytes from the phone socket into ffmpeg until the phone closes it."""
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            proc.stdin.write(data)
            proc.stdin.flush()
    except OSError:
        pass
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass


def adjust_image(img: np.ndarray, sharpness: float, tint: float, saturation: float,
                 brightness: float, contrast: float, bw: bool) -> np.ndarray:
    """Apply the Image panel settings to a BGR uint8 frame. Slider values are -100..100; 0 is neutral."""
    out = img.astype(np.float32)
    if sharpness != 0:
        blur = cv2.GaussianBlur(out, (0, 0), 1.5)
        out = out + (sharpness / 100.0) * (out - blur)
    gray = cv2.cvtColor(np.clip(out, 0, 255).astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32)
    if bw:
        out = np.repeat(gray[:, :, None], 3, axis=2)
    else:
        out = gray[:, :, None] + (out - gray[:, :, None]) * (1.0 + saturation / 100.0)
    out[:, :, 1] -= tint * 0.5
    out[:, :, 0] += tint * 0.25
    out[:, :, 2] += tint * 0.25
    out = (out - 128.0) * (1.0 + contrast / 100.0) + 128.0 + brightness * 0.9
    return np.clip(out, 0, 255).astype(np.uint8)


SNAP_ZONE = 3


def _slider(lo: int, hi: int, value: int) -> QSlider:
    """Horizontal slider that snaps to 0 (center) when it comes within SNAP_ZONE of it."""
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(lo, hi)
    slider.setValue(value)
    slider.valueChanged.connect(
        lambda v: slider.setValue(0) if v != 0 and abs(v) <= SNAP_ZONE else None
    )
    return slider


def set_quiet(widget, setter, value) -> None:
    """Set a widget's value without firing its change signals (used when restoring saved state)."""
    widget.blockSignals(True)
    setter(value)
    widget.blockSignals(False)


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def find_virtual_camera() -> str | None:
    """The v4l2loopback device with a CamDroid label, found by name so the device number can change."""
    for name_file in sorted(Path("/sys/class/video4linux").glob("video*/name")):
        try:
            label = name_file.read_text().strip()
        except OSError:
            continue
        if label in VIRTUAL_CAMERA_LABELS:
            return f"/dev/{name_file.parent.name}"
    return None


def save_settings(data: dict) -> None:
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(data, indent=2))


class NotPaired(OSError):
    """The phone must be paired on the Security tab before the stream can connect."""


def _make_identity(cert: Path, key: Path) -> None:
    """Self-signed P-256 certificate: openssl when installed, otherwise the cryptography package (Windows)."""
    try:
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
             "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "36500",
             "-subj", "/CN=CamDroid-PC"],
            check=True, capture_output=True,
        )
        return
    except FileNotFoundError:
        pass
    from datetime import timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "CamDroid-PC")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=36500))
        .sign(private, hashes.SHA256())
    )
    key.write_bytes(private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))


def pc_identity() -> tuple[str, str]:
    """This PC's TLS certificate and key; created once."""
    folder = SETTINGS_FILE.parent
    cert, key = folder / "pc-cert.pem", folder / "pc-key.pem"
    if not (cert.exists() and key.exists()):
        folder.mkdir(parents=True, exist_ok=True)
        _make_identity(cert, key)
        key.chmod(0o600)
    return str(cert), str(key)


def pc_fingerprint() -> str:
    cert, _ = pc_identity()
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(Path(cert).read_text())).hexdigest()


def open_phone(host: str, port: int, pinned: str | None, timeout: float) -> ssl.SSLSocket:
    """Connect over TLS with this PC's certificate; the phone must show the pinned fingerprint."""
    if pinned is None and port != PAIR_PORT:
        raise NotPaired("Phone not paired: open the Security tab and pair it")
    cert, key = pc_identity()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # the phone is checked by fingerprint below, not by a CA
    context.load_cert_chain(cert, key)
    raw = socket.create_connection((host, port), timeout=timeout)
    try:
        sock = context.wrap_socket(raw)
    except OSError:
        raw.close()
        raise
    fingerprint = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
    if pinned is not None and fingerprint != pinned:
        sock.close()
        raise NotPaired("Phone certificate changed: pair it again on the Security tab")
    return sock


class FindPhoneThread(QThread):
    """Look for a CamDroid phone advertising itself on the local network (mDNS)."""

    found = Signal(str)
    failed = Signal(str)

    def run(self) -> None:
        try:
            from zeroconf import IPVersion, ServiceBrowser, Zeroconf
        except ImportError:
            self.failed.emit("Install zeroconf (pip install -r requirements.txt) to find the phone")
            return
        zc = Zeroconf()
        found: list[str] = []

        class Listener:
            def add_service(self, zc_, type_, name):
                info = zc_.get_service_info(type_, name, timeout=2000)
                if info is not None:
                    addresses = info.parsed_addresses(IPVersion.V4Only)  # IPv4 only, like the rest of the app
                    if addresses:
                        found.append(addresses[0])

            def update_service(self, zc_, type_, name):
                pass

            def remove_service(self, zc_, type_, name):
                pass

        browser = ServiceBrowser(zc, "_camdroid._tcp.local.", Listener())
        deadline = time.monotonic() + 10
        while not found and time.monotonic() < deadline:
            self.msleep(100)
        browser.cancel()
        zc.close()
        if found:
            self.found.emit(found[0])
        else:
            self.failed.emit("No CamDroid phone found on this network. Make sure the app is open on the phone.")


class PhoneControlThread(QThread):
    """Send one command line to the phone's control port. Only failures are reported."""

    error = Signal(str)

    def __init__(self, host: str, usb: bool, line: str, pinned: str | None) -> None:
        super().__init__()
        self.host = host
        self.usb = usb
        self.line = line
        self.pinned = pinned

    def run(self) -> None:
        if self.usb:
            subprocess.run(
                ["adb", "forward", f"tcp:{CONTROL_PORT}", f"tcp:{CONTROL_PORT}"],
                capture_output=True,
            )
        try:
            with open_phone(self.host, CONTROL_PORT, self.pinned, timeout=3) as sock:
                sock.sendall((self.line + "\n").encode())
        except OSError as exc:
            self.error.emit(f"Could not change phone settings: {exc}")


class PairThread(QThread):
    """Prove the PIN to the phone. The proof covers both certificates, so a man-in-the-middle fails."""

    done = Signal(bool, str)  # (paired, phone fingerprint or message)

    def __init__(self, host: str, usb: bool, pin: str) -> None:
        super().__init__()
        self.host = host
        self.usb = usb
        self.pin = pin

    def run(self) -> None:
        if self.usb:
            subprocess.run(
                ["adb", "forward", f"tcp:{PAIR_PORT}", f"tcp:{PAIR_PORT}"],
                capture_output=True,
            )
        try:
            with open_phone(self.host, PAIR_PORT, None, timeout=5) as sock:
                phone_fp = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
                message = f"camdroid-pair|{phone_fp}|{pc_fingerprint()}".encode()
                proof = hmac.new(self.pin.encode(), message, hashlib.sha256).hexdigest()
                sock.sendall(f"PAIR {proof}\n".encode())
                reply = sock.makefile("r").readline().strip()
        except OSError as exc:
            self.done.emit(False, f"Pairing failed: {exc}")
            return
        if reply == "OK":
            self.done.emit(True, phone_fp)
        else:
            self.done.emit(False, "Wrong PIN, or the phone's pairing window is closed. "
                                  "Tap Pair a PC on the phone and try again.")


class StreamThread(QThread):
    status = Signal(str)

    def __init__(self, host: str, usb: bool, pinned: str | None) -> None:
        super().__init__()
        self.host = host
        self.usb = usb
        self.pinned = pinned
        self._stopping = False
        self._sock: socket.socket | None = None
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._latest: bytes | None = None
        self._serial = 0

    def latest_frame(self) -> tuple[int, bytes | None]:
        """Return (serial, newest raw BGR frame). Older frames are dropped on purpose."""
        with self._lock:
            return self._serial, self._latest

    def stop(self) -> None:
        self._stopping = True
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()

    def run(self) -> None:
        frame_bytes = WIDTH * HEIGHT * 3
        while not self._stopping:
            if self.usb:
                subprocess.run(
                    ["adb", "forward", f"tcp:{PORT}", f"tcp:{PORT}"],
                    capture_output=True,
                )
            try:
                self._sock = open_phone(self.host, PORT, self.pinned, timeout=5)
            except OSError as exc:
                self.status.emit(f"Cannot reach phone: {exc}")
                self.msleep(1000)
                continue
            self._sock.settimeout(None)
            self.status.emit("Connected, waiting for video")

            self._proc = subprocess.Popen(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "h264", "-i", "pipe:0",
                    "-vf", f"scale={WIDTH}:{HEIGHT}",
                    "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            threading.Thread(target=_feed, args=(self._sock, self._proc), daemon=True).start()

            announced = False
            while not self._stopping:
                data = self._proc.stdout.read(frame_bytes)
                if len(data) != frame_bytes:
                    break
                if not announced:
                    announced = True
                    self.status.emit("Streaming")
                with self._lock:
                    self._latest = data
                    self._serial += 1

            self.stop_connection()
            if not self._stopping:
                self.status.emit("Stream ended, reconnecting")
                self.msleep(1000)

    def stop_connection(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.kill()
            self._proc.wait()
            self._proc = None


def _dshow_mics() -> tuple[list[str], str]:
    """Windows: audio capture devices from ffmpeg's DirectShow listing."""
    try:
        listing = subprocess.run(
            ["ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True, text=True, timeout=10,
        ).stderr
    except (OSError, subprocess.SubprocessError):
        return [], ""
    names = re.findall(r'"([^"]+)" \(audio\)', listing)
    return names, (names[0] if names else "")


def list_mics() -> tuple[list[str], str]:
    """Return (input device names, default input) from PipeWire/PulseAudio, skipping monitor sources."""
    if os.name == "nt":
        return _dshow_mics()
    try:
        listing = subprocess.run(
            ["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=3,
        ).stdout
        default = subprocess.run(
            ["pactl", "get-default-source"], capture_output=True, text=True, timeout=3,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return [], ""
    names = [line.split("\t")[1] for line in listing.splitlines()
             if "\t" in line and not line.split("\t")[1].endswith(".monitor")]
    return names, default


class MicThread(QThread):
    """Capture one microphone with ffmpeg and report its loudness as 0..1 for the level meter.

    PHONE_MIC reads the phone's microphone over the network and retries while the phone is
    unreachable, e.g. during a resolution change.
    """

    level = Signal(float)  # loudness in dBFS, floored at -60
    CHUNK_BYTES = 640  # 20 ms of 16 kHz mono 16-bit audio

    def __init__(self, device: str, host: str = "", usb: bool = False, pinned: str | None = None) -> None:
        super().__init__()
        self.device = device
        self.host = host
        self.usb = usb
        self.pinned = pinned
        self._stopping = False
        self._proc: subprocess.Popen | None = None
        self._sock: ssl.SSLSocket | None = None

    def stop(self) -> None:
        self._stopping = True
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()

    def run(self) -> None:
        if self.device == PHONE_MIC:
            self._run_phone()
        else:
            self._run_local()

    def _emit_level(self, data: bytes) -> None:
        samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(samples ** 2)))
        db = 20.0 * np.log10(max(rms, 1e-6))
        self.level.emit(max(-60.0, float(db)))

    def _run_phone(self) -> None:
        while not self._stopping:
            if self.usb:
                subprocess.run(
                    ["adb", "forward", f"tcp:{AUDIO_PORT}", f"tcp:{AUDIO_PORT}"],
                    capture_output=True,
                )
            try:
                sock = open_phone(self.host, AUDIO_PORT, self.pinned, timeout=3)
            except OSError:
                self.msleep(1000)
                continue
            self._sock = sock
            sock.settimeout(None)
            pending = b""
            try:
                while not self._stopping:
                    data = sock.recv(self.CHUNK_BYTES)
                    if not data:
                        break
                    pending += data
                    while len(pending) >= self.CHUNK_BYTES:
                        self._emit_level(pending[:self.CHUNK_BYTES])
                        pending = pending[self.CHUNK_BYTES:]
            except OSError:
                pass
            finally:
                sock.close()
                self._sock = None
            if not self._stopping:
                self.msleep(1000)

    def _run_local(self) -> None:
        source = ["-f", "dshow", "-i", f"audio={self.device}"] if os.name == "nt" \
            else ["-f", "pulse", "-i", self.device]
        self._proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", *source,
             "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"],
            stdout=subprocess.PIPE,
        )
        while not self._stopping:
            data = self._proc.stdout.read(self.CHUNK_BYTES)
            if len(data) < self.CHUNK_BYTES:
                break
            self._emit_level(data)
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.wait()


def render_frame(data: bytes, s: dict, out_w: int, out_h: int) -> np.ndarray:
    """Render a raw 4K frame with the Image and Video settings, fitted and centered in out_w x out_h."""
    turns = s["rotation"]
    odd = turns % 2 == 1
    rot_w, rot_h = (HEIGHT, WIDTH) if odd else (WIDTH, HEIGHT)
    scale = min(out_w / rot_w, out_h / rot_h)
    tw, th = int(rot_w * scale), int(rot_h * scale)
    pre_size = (th, tw) if odd else (tw, th)  # (width, height) before rotation
    frame = np.frombuffer(data, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)
    frame = cv2.resize(frame, pre_size, interpolation=cv2.INTER_AREA)
    frame = adjust_image(
        frame, s["sharpness"], s["tint"], s["saturation"], s["brightness"], s["contrast"], s["bw"],
    )
    if turns:
        frame = np.ascontiguousarray(np.rot90(frame, k=-turns))
    h, w = frame.shape[:2]
    canvas = np.zeros((out_h, out_w, 3), dtype=np.uint8)
    y0, x0 = (out_h - h) // 2, (out_w - w) // 2
    canvas[y0:y0 + h, x0:x0 + w] = frame
    return canvas


class VirtualCamThread(QThread):
    """Feed rendered frames into a v4l2loopback device so other apps see this camera."""

    error = Signal(str)

    def __init__(self, device: str, get_frame, get_settings) -> None:
        super().__init__()
        self.device = device
        self.get_frame = get_frame
        self.get_settings = get_settings
        self._stopping = False
        self._proc: subprocess.Popen | None = None

    def stop(self) -> None:
        self._stopping = True
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()

    def run(self) -> None:
        fmt = subprocess.run(
            ["v4l2-ctl", "-d", self.device,
             f"--set-fmt-video-out=width={OUT_W},height={OUT_H},pixelformat=YU12"],
            capture_output=True, text=True, timeout=5,
        )
        if fmt.returncode != 0:
            detail = (fmt.stderr or fmt.stdout).strip() or "unknown error"
            self.error.emit(f"Cannot set {self.device} to {OUT_W}x{OUT_H}: {detail}. Close apps using the camera and try again.")
            return
        try:
            self._proc = subprocess.Popen(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{OUT_W}x{OUT_H}", "-r", "30",
                    "-i", "pipe:0", "-pix_fmt", "yuv420p", "-f", "v4l2", self.device,
                ],
                stdin=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            self.error.emit(f"Cannot start ffmpeg: {exc}")
            return
        last = -1
        frame = None
        failure = None
        try:
            while not self._stopping:
                serial, data = self.get_frame()
                if data is not None and serial != last:
                    last = serial
                    frame = render_frame(data, self.get_settings(), OUT_W, OUT_H)
                if frame is not None:
                    self._proc.stdin.write(frame.tobytes())
                self.msleep(33)
        except (OSError, ValueError):
            failure = "Virtual camera stopped"
        finally:
            if self._proc.poll() is None:
                self._proc.kill()
            self._proc.wait()
        if failure and not self._stopping:
            lines = self._proc.stderr.read().decode(errors="replace").strip().splitlines()
            self.error.emit(f"{failure}: {lines[-1] if lines else self.device}")


SCREEN_HELPER = Path(__file__).resolve().parent / "screen_share.py"
DESKTOP_FPS = 15
UNITY_CAPTURE_DEVICE = "Unity Video Capture"


class UnityCaptureSender:
    """Writes RGBA frames into the shared memory of the Unity Capture DirectShow filter (capture 0).

    The filter creates the mutex, events and mapping while an app has the camera open, so this
    sender only works while that app is receiving. Layout follows Source/shared.inl in schellingb/UnityCapture.
    """

    HEADER_BYTES = 32
    FORMAT_UINT8 = 0
    SYNCHRONIZE = 0x00100000
    EVENT_MODIFY_STATE = 0x0002
    FILE_MAP_WRITE = 0x0002
    INFINITE = 0xFFFFFFFF

    def __init__(self) -> None:
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k = self._k32
        handle = ctypes.c_void_p
        k.OpenMutexA.restype = handle
        k.OpenMutexA.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_char_p]
        k.OpenEventA.restype = handle
        k.OpenEventA.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_char_p]
        k.OpenFileMappingA.restype = handle
        k.OpenFileMappingA.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_char_p]
        k.CreateEventA.restype = handle
        k.CreateEventA.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_char_p]
        k.MapViewOfFile.restype = ctypes.c_void_p
        k.MapViewOfFile.argtypes = [handle, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_size_t]
        k.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        k.WaitForSingleObject.argtypes = [handle, ctypes.c_uint32]
        k.ReleaseMutex.argtypes = [handle]
        k.SetEvent.argtypes = [handle]
        k.CloseHandle.argtypes = [handle]
        self._view: int | None = None
        self._mutex = self._event_sent = self._event_want = self._mapping = None

    def _open(self) -> bool:
        """Open what the filter has created so far. The filter needs our 'Want' event before it can create the rest,
        so we create that one ourselves and keep every handle we get between calls."""
        k = self._k32
        if self._view is not None:
            return True
        if self._mutex is None:
            self._mutex = k.OpenMutexA(self.SYNCHRONIZE, False, b"UnityCapture_Mutx")
        if self._event_want is None:
            self._event_want = k.CreateEventA(None, False, False, b"UnityCapture_Want")
        if self._event_sent is None:
            self._event_sent = k.OpenEventA(self.EVENT_MODIFY_STATE, False, b"UnityCapture_Sent")
        if self._mapping is None:
            self._mapping = k.OpenFileMappingA(self.FILE_MAP_WRITE, False, b"UnityCapture_Data")
        if not (self._mutex and self._event_want and self._event_sent and self._mapping):
            return False
        self._view = k.MapViewOfFile(self._mapping, self.FILE_MAP_WRITE, 0, 0, 0)
        return bool(self._view)

    def ready(self) -> bool:
        return self._open()

    def send(self, rgba: np.ndarray) -> None:
        """Copy one frame into the filter's buffer; the filter shows it as its next frame."""
        k = self._k32
        height, width = rgba.shape[:2]
        # The filter expects bottom-up rows, so flip the frame before copying it in.
        data = np.ascontiguousarray(rgba[::-1]).tobytes()
        view = self._view
        k.WaitForSingleObject(self._mutex, self.INFINITE)
        try:
            header = (ctypes.c_int32 * 8).from_address(view + 4)
            header[0] = width
            header[1] = height
            header[2] = width
            header[3] = self.FORMAT_UINT8
            header[4] = 0
            header[5] = 0
            header[6] = 1000
            ctypes.memmove(view + self.HEADER_BYTES, data, len(data))
        finally:
            k.ReleaseMutex(self._mutex)
        k.SetEvent(self._event_sent)

    def close(self) -> None:
        k = self._k32
        if self._view is not None:
            k.UnmapViewOfFile(self._view)
            self._view = None
        for h in (self._mutex, self._event_want, self._event_sent, self._mapping):
            if h:
                k.CloseHandle(h)
        self._mutex = self._event_want = self._event_sent = self._mapping = None


class UnityCaptureThread(QThread):
    """Windows virtual camera: sends rendered frames to the Unity Capture filter, shown as 'Unity Video Capture'."""

    error = Signal(str)

    def __init__(self, device: str, get_frame, get_settings) -> None:
        super().__init__()
        self.device = device
        self.get_frame = get_frame
        self.get_settings = get_settings
        self._stopping = False

    def stop(self) -> None:
        self._stopping = True

    def run(self) -> None:
        sender = UnityCaptureSender()
        last = -1
        try:
            while not self._stopping:
                if not sender.ready():
                    self.msleep(200)
                    continue
                serial, data = self.get_frame()
                if data is not None and serial != last:
                    last = serial
                    frame = render_frame(data, self.get_settings(), OUT_W, OUT_H)
                    sender.send(cv2.cvtColor(frame, cv2.COLOR_BGR2RGBA))
                self.msleep(33)
        except (OSError, ValueError) as exc:
            if not self._stopping:
                self.error.emit(f"Virtual camera stopped: {exc}")
        finally:
            sender.close()


def _python_with_gi() -> str | None:
    for python in ("/usr/bin/python3", shutil.which("python3")):
        if python and _runs(python, "-c", "import gi"):
            return python
    return None


def _runs(*command: str) -> bool:
    try:
        return subprocess.run(command, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _ffmpeg_has_device(name: str) -> bool:
    try:
        listing = subprocess.run(["ffmpeg", "-hide_banner", "-devices"], capture_output=True,
                                 text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.split()[1:2] == [name] for line in listing.splitlines() if len(line.split()) > 1)


def desktop_command() -> tuple[list[str] | None, str]:
    """Return a command that writes raw BGR frames to stdout, or (None, reason) if this system can't capture."""
    scale = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
             f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2")
    if os.name == "nt":
        if shutil.which("ffmpeg"):
            return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "gdigrab",
                    "-framerate", str(DESKTOP_FPS), "-i", "desktop", "-vf", scale,
                    "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"], ""
        return None, "Desktop capture needs ffmpeg on PATH."
    wayland = os.environ.get("XDG_SESSION_TYPE") == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))
    if wayland:
        python = _python_with_gi()
        if python and SCREEN_HELPER.exists() and shutil.which("gst-launch-1.0") \
                and _runs("gst-inspect-1.0", "pipewiresrc"):
            return [python, str(SCREEN_HELPER)], ""
        return None, ("Desktop on Wayland needs python3-gobject, GStreamer's PipeWire plugin "
                      "(gstreamer1-plugins-pipewire, gst-plugin-pipewire, or gstreamer1.0-pipewire), "
                      "and xdg-desktop-portal with ScreenCast (for example xdg-desktop-portal-kde or -gnome).")
    display = os.environ.get("DISPLAY")
    if display and shutil.which("ffmpeg") and _ffmpeg_has_device("x11grab"):
        return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "x11grab", "-framerate", str(DESKTOP_FPS),
                "-i", display, "-vf", scale,
                "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"], ""
    return None, "No desktop capture here: use an X11 session with ffmpeg, or Wayland with the portal setup."


class DesktopThread(QThread):
    """Capture the whole desktop as raw BGR frames, the same way StreamThread delivers phone frames."""

    status = Signal(str)

    def __init__(self, command: list[str]) -> None:
        super().__init__()
        self.command = command
        self._stopping = False
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._latest: bytes | None = None
        self._serial = 0

    def latest_frame(self) -> tuple[int, bytes | None]:
        with self._lock:
            return self._serial, self._latest

    def stop(self) -> None:
        self._stopping = True
        self._kill()

    def _kill(self) -> None:
        # The helper and GStreamer share a process group, so one signal stops both.
        if self._proc is not None and self._proc.poll() is None:
            try:
                if os.name == "nt":
                    self._proc.kill()
                else:
                    os.killpg(self._proc.pid, signal.SIGTERM)
            except OSError:
                pass

    def run(self) -> None:
        frame_bytes = WIDTH * HEIGHT * 3
        self.status.emit("Waiting for screen share approval")
        try:
            self._proc = subprocess.Popen(self.command, stdout=subprocess.PIPE, start_new_session=True)
        except OSError as exc:
            self.status.emit(f"Cannot start desktop capture: {exc}")
            return
        announced = False
        while not self._stopping:
            data = self._proc.stdout.read(frame_bytes)
            if len(data) != frame_bytes:
                break
            if not announced:
                announced = True
                self.status.emit("Streaming")
            with self._lock:
                self._latest = data
                self._serial += 1
        self._kill()
        self._proc.wait()
        if not self._stopping:
            self.status.emit("Desktop capture ended")


class NoWheelComboBox(QComboBox):
    """Drop-downs change only on click; a scroll wheel passing over them scrolls the page instead."""

    def wheelEvent(self, event) -> None:
        event.ignore()


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("CamDroid")
        self.resize(960, 600)

        self.video = QLabel("Choose a source")
        self.video.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video.setMinimumSize(640, 360)

        self.source_box = NoWheelComboBox()
        self.source_box.addItems(SOURCES.keys())
        self.source_box.currentTextChanged.connect(self.select_source)
        self.status = QLabel("")
        self.status.setWordWrap(True)

        self.mic: MicThread | None = None
        self._retired_mics: set[MicThread] = set()
        self.vcam: VirtualCamThread | None = None
        self._retired_vcams: set[VirtualCamThread] = set()
        self.panels_widget = QTabWidget()
        self.panels_widget.addTab(self._scrolled(self._source_panel()), "Source")
        self.panels_widget.addTab(self._scrolled(self._video_panel()), "Video")
        self.panels_widget.addTab(self._scrolled(self._image_panel()), "Image")
        self.panels_widget.addTab(self._scrolled(self._audio_panel()), "Audio")
        self.panels_widget.addTab(self._scrolled(self._output_panel()), "Output")
        self.panels_widget.addTab(self._scrolled(self._presets_panel()), "Presets")
        self.panels_widget.addTab(self._scrolled(self._security_panel()), "Security")

        self.fullscreen_button = QPushButton("Full screen")
        self.fullscreen_button.clicked.connect(self.toggle_fullscreen)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self.exit_fullscreen)

        self.timer_label = QLabel("00:00:00")
        self.timer_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.timer_label.setStyleSheet("font-family: monospace; font-size: 16px;")
        self.live_badge = QLabel("<span style='color:#ff3b30'>●</span> LIVE", self.video)
        self.live_badge.setStyleSheet(
            "background: rgba(0, 0, 0, 170); color: white; font-weight: bold;"
            " padding: 4px 8px; border-radius: 4px;"
        )
        self.live_badge.hide()
        self._live = False
        self._base_icon = QPixmap(str(ICON_FILE))
        self._live_since = 0.0
        self._elapsed_base = 0.0
        self.clock = QTimer(self)
        self.clock.timeout.connect(self._tick)
        self._paused = False
        self._pause_frame: tuple[int, bytes | None] | None = None
        self._paused_at = 0.0

        self.pause_button = QPushButton("Pause")
        self.pause_button.clicked.connect(lambda: self.set_paused(not self._paused))
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self.toggle_stream)
        self.camera_front = False
        self.camera_button = QPushButton("Front camera")
        self.camera_button.clicked.connect(self.toggle_camera)
        metrics = self.pause_button.fontMetrics()
        button_width = max(metrics.horizontalAdvance(t) for t in
                           ("Pause", "Resume", "Stop", "Play", "Front camera", "Back camera",
                            "Full screen", "Exit full screen")) + 32
        button_height = self.fullscreen_button.sizeHint().height()
        for button in (self.pause_button, self.stop_button, self.camera_button, self.fullscreen_button):
            button.setFixedSize(button_width, button_height)
        self._set_play_mode(False)
        controls = QVBoxLayout()
        self.mascot = QLabel()
        self._mascot_idle = QPixmap(str(MASCOT_FILE)).scaledToWidth(
            button_width, Qt.TransformationMode.SmoothTransformation)
        self._mascot_live = QPixmap(str(MASCOT_LIVE_FILE)).scaledToWidth(
            button_width, Qt.TransformationMode.SmoothTransformation)
        self.mascot.setPixmap(self._mascot_idle)
        controls.addWidget(self.mascot, 0, Qt.AlignmentFlag.AlignHCenter)
        controls.addWidget(self.pause_button)
        controls.addWidget(self.stop_button)
        controls.addWidget(self.camera_button)
        controls.addWidget(self.fullscreen_button)

        # Row 0 holds the buttons (left) and the feed, bottom-aligned with the buttons; row 1 holds the timer under the feed.
        feed = QGridLayout()
        feed.addLayout(controls, 0, 0, Qt.AlignmentFlag.AlignBottom)
        feed.addWidget(self.video, 0, 1)
        feed.addWidget(self.timer_label, 1, 1, Qt.AlignmentFlag.AlignHCenter)
        feed.setColumnStretch(1, 1)
        feed.setRowStretch(0, 1)

        layout = QVBoxLayout()
        layout.setContentsMargins(12, 12, 12, 12)
        feed_area = QWidget()
        feed_area.setLayout(feed)
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(feed_area)
        self.splitter.addWidget(self.panels_widget)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 1)
        layout.addWidget(self.splitter)
        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.thread: StreamThread | None = None
        self._retired: set[StreamThread] = set()
        self._shown_serial = -1
        self._fps_since: float | None = None
        self._fps_serial = 0

        data = load_settings()
        self.presets: dict = data.get("presets") if isinstance(data.get("presets"), dict) else {}
        security = data.get("security") if isinstance(data.get("security"), dict) else {}
        self.paired_fp: str | None = security.get("phone_fp") if isinstance(security.get("phone_fp"), str) else None
        network = data.get("network") if isinstance(data.get("network"), dict) else {}
        if isinstance(network.get("phone_ip"), str):
            SOURCES["Phone (Wi-Fi)"] = (network["phone_ip"], False)
            self.ip_edit.setText(network["phone_ip"])
        self.refresh_pair_status()
        self.apply_look(data.get("look") if isinstance(data.get("look"), dict) else {})
        self.refresh_presets()
        saved_source = data.get("source")
        if saved_source in SOURCES:
            set_quiet(self.source_box, self.source_box.setCurrentText, saved_source)
        saved_mic = data.get("mic")
        if saved_mic and self.mic_box.findText(saved_mic) >= 0:
            set_quiet(self.mic_box, self.mic_box.setCurrentText, saved_mic)

        self.live_settings = self.current_settings()
        stream = data.get("stream") if isinstance(data.get("stream"), dict) else {}
        set_quiet(self.resolution_box, self.resolution_box.setCurrentIndex,
                  int(stream.get("resolution", 0)))
        set_quiet(self.bitrate_box, self.bitrate_box.setCurrentIndex,
                  int(stream.get("bitrate", len(PHONE_BITRATES) - 1)))
        self.camera_front = stream.get("camera") == "front"
        self._set_camera_label()
        split = data.get("layout", {}).get("split") if isinstance(data.get("layout"), dict) else None
        if isinstance(split, list) and len(split) == 2 and all(isinstance(n, int) and n > 0 for n in split):
            self.splitter.setSizes(split)
        self._control_threads: set[PhoneControlThread] = set()
        self._stream_config_sent = False
        self.paint_timer = QTimer(self)
        self.paint_timer.timeout.connect(self.show_latest)
        self.paint_timer.start(33)
        self.select_source(self.source_box.currentText())
        self.select_mic(self.mic_box.currentText())

    def _scrolled(self, panel: QGroupBox) -> QScrollArea:
        """Each control tab scrolls, so the tab bar can shrink and the feed gets the spare height."""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setWidget(panel)
        return area

    def _video_panel(self) -> QGroupBox:
        box = QGroupBox("Video")
        layout = QVBoxLayout(box)
        layout.addWidget(QLabel("Rotation"))
        self.rotation_box = NoWheelComboBox()
        self.rotation_box.addItems(["0°", "90°", "180°", "270°"])
        layout.addWidget(self.rotation_box)
        layout.addWidget(QLabel("Phone resolution"))
        self.resolution_box = NoWheelComboBox()
        self.resolution_box.addItems([name for name, _, _ in PHONE_RESOLUTIONS])
        self.resolution_box.currentIndexChanged.connect(self.apply_stream_config)
        layout.addWidget(self.resolution_box)
        layout.addWidget(QLabel("Phone bitrate"))
        self.bitrate_box = NoWheelComboBox()
        self.bitrate_box.addItems([name for name, _ in PHONE_BITRATES])
        self.bitrate_box.setCurrentIndex(len(PHONE_BITRATES) - 1)
        self.bitrate_box.currentIndexChanged.connect(self.apply_stream_config)
        layout.addWidget(self.bitrate_box)
        self.fps_label = QLabel("FPS: --")
        layout.addWidget(self.fps_label)
        layout.addStretch(1)
        return box

    def apply_stream_config(self) -> None:
        """Send the chosen phone resolution and bitrate; the phone restarts and the PC reconnects."""
        if self.thread is None:
            return
        self._send_phone_command(f"SET {self._phone_args()}")

    def _phone_args(self) -> str:
        _, width, height = PHONE_RESOLUTIONS[self.resolution_box.currentIndex()]
        _, bitrate = PHONE_BITRATES[self.bitrate_box.currentIndex()]
        return f"{width} {height} {bitrate} {'front' if self.camera_front else 'back'}"

    def toggle_camera(self) -> None:
        """Switch the phone between back and front cameras; a running stream restarts with the new one."""
        self.camera_front = not self.camera_front
        self._set_camera_label()
        self.save_all()
        if self.thread is not None:
            self.apply_stream_config()

    def _set_camera_label(self) -> None:
        self.camera_button.setText("Back camera" if self.camera_front else "Front camera")

    def _send_phone_command(self, args: str) -> None:
        if self.source_box.currentText() == DESKTOP_SOURCE:
            return
        host, usb = SOURCES[self.source_box.currentText()]
        control = PhoneControlThread(host, usb, args, self.paired_fp)
        control.error.connect(self.status.setText)
        self._control_threads.add(control)
        control.finished.connect(lambda t=control: self._control_threads.discard(t))
        control.start()

    def toggle_stream(self) -> None:
        if self.thread is None:
            self.start_stream()
        else:
            self.stop_stream()

    def stop_stream(self) -> None:
        """Stop the feed on the PC and tell the phone to stop capturing; the phone app stays open."""
        old = self.thread
        old.status.disconnect()
        old.stop()
        self._retired.add(old)
        old.finished.connect(lambda t=old: self._retired.discard(t))
        self.thread = None
        self._shown_serial = -1
        self._fps_since = None
        self.fps_label.setText("FPS: --")
        self.set_live(False)
        self.status.setText("Stopped")
        self._send_phone_command("STOP")
        self._set_play_mode(True)

    def start_stream(self) -> None:
        """Ask the phone to start with the current settings, then connect to it."""
        self._send_phone_command(f"START {self._phone_args()}")
        self._set_play_mode(False)
        self.select_source(self.source_box.currentText())

    def _set_play_mode(self, stopped: bool) -> None:
        if stopped:
            self.stop_button.setText("Play")
            self.stop_button.setStyleSheet("background-color: #2e7d32; color: white;")
        else:
            self.stop_button.setText("Stop")
            self.stop_button.setStyleSheet("background-color: #f1c40f; color: black;")

    def on_stream_status(self, text: str) -> None:
        if text == "Streaming":
            self.set_live(True)
            text = "Live"
            if not self._stream_config_sent:
                self._stream_config_sent = True
                self.status.setText(text)
                self.apply_stream_config()
                return
        else:
            self.set_live(False)
            if text == "Connected, waiting for video":
                text = "Waiting for video"
        self.status.setText(text)

    def set_live(self, live: bool) -> None:
        """A dropped feed holds the time and a reconnect resumes it; only reset_timer() zeroes it."""
        if live and not self._live:
            self._live = True
            self._live_since = time.monotonic()
            self.clock.start(1000)
            self.live_badge.show()
            self.video.setStyleSheet("border: 2px solid #ff3b30;")
            self.mascot.setPixmap(self._mascot_live)
            self._refresh_icon()
        elif not live and self._live:
            self._live = False
            self._elapsed_base += time.monotonic() - self._live_since
            self._tick()
            self.clock.stop()
            self.live_badge.hide()
            self.video.setStyleSheet("")
            self.mascot.setPixmap(self._mascot_idle)
            self._refresh_icon()
            self.set_paused(False)

    def _refresh_icon(self) -> None:
        """Show a red dot on the taskbar icon while live, the same way the LIVE badge shows on the feed."""
        if self._base_icon.isNull():
            return
        pixmap = self._base_icon.copy()
        if self._live:
            size = pixmap.width()
            dot = size * 0.24
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor("white"), size * 0.03))
            painter.setBrush(QColor("#ff3b30"))
            painter.drawEllipse(QRectF(size - dot - size * 0.04, size * 0.04, dot, dot))
            painter.end()
        self.setWindowIcon(QIcon(pixmap))

    def reset_timer(self) -> None:
        """Called only when the user starts a feed (source change or Play)."""
        self._elapsed_base = 0.0
        self._live_since = time.monotonic()
        self._tick()

    def _tick(self) -> None:
        elapsed = self._elapsed_base
        if self._live:
            elapsed += time.monotonic() - self._live_since
        hours, rest = divmod(int(elapsed), 3600)
        minutes, seconds = divmod(rest, 60)
        self.timer_label.setText(f"{hours:02d}:{minutes:02d}:{seconds:02d}")

    def _image_panel(self) -> QGroupBox:
        box = QGroupBox("Image")
        layout = QVBoxLayout(box)
        self.sliders: dict[str, QSlider] = {
            "Sharpness": _slider(-100, 100, 0),
            "Tint": _slider(-100, 100, 0),
            "Saturation": _slider(-100, 100, 0),
            "Brightness": _slider(-100, 100, 0),
            "Contrast": _slider(-100, 100, 0),
        }
        for name, slider in self.sliders.items():
            layout.addWidget(QLabel(name))
            layout.addWidget(slider)
        self.bw_check = QCheckBox("Black and white")
        layout.addWidget(self.bw_check)
        layout.addStretch(1)
        return box

    def _audio_panel(self) -> QGroupBox:
        box = QGroupBox("Audio")
        layout = QVBoxLayout(box)
        self.mic_box = NoWheelComboBox()
        mics, default = list_mics()
        self.mic_box.addItem(PHONE_MIC)
        if mics:
            self.mic_box.addItems(mics)
            if default in mics:
                self.mic_box.setCurrentText(default)
        else:
            self.mic_box.addItem("No microphone found")
        self.mic_box.currentTextChanged.connect(self.select_mic)
        layout.addWidget(self.mic_box)
        self.level_bar = QProgressBar()
        self.level_bar.setRange(0, 100)
        self.level_bar.setTextVisible(True)
        self.level_bar.setFormat("-- dB")
        layout.addWidget(self.level_bar)
        layout.addWidget(QLabel("Gain"))
        self.gain_slider = _slider(-20, 20, 0)
        self.gain_slider.setTickInterval(5)
        self.gain_slider.valueChanged.connect(self._update_gain_label)
        layout.addWidget(self.gain_slider)
        self.gain_label = QLabel("0 dB")
        layout.addWidget(self.gain_label)
        self.mute_check = QCheckBox("Mute")
        layout.addWidget(self.mute_check)
        layout.addStretch(1)
        return box

    def select_mic(self, name: str) -> None:
        """Switch microphones without blocking the GUI; the old capture winds down in the background."""
        if self.mic is not None:
            old = self.mic
            old.level.disconnect()
            old.stop()
            self._retired_mics.add(old)
            old.finished.connect(lambda t=old: self._retired_mics.discard(t))
        self.level_bar.setValue(0)
        self.mic = None
        if name and name != "No microphone found":
            host, usb = SOURCES[self.source_box.currentText()]
            self.mic = MicThread(name, host, usb, self.paired_fp)
            self.mic.level.connect(self.on_mic_level)
            self.mic.start()

    def on_mic_level(self, db: float) -> None:
        if self.mute_check.isChecked():
            self.level_bar.setValue(0)
            self.level_bar.setFormat("Muted")
            return
        adjusted = max(-60.0, min(0.0, db + self.gain_slider.value()))
        self.level_bar.setValue(int((adjusted + 60.0) / 60.0 * 100))
        self.level_bar.setFormat(f"{adjusted:.0f} dB")

    def _update_gain_label(self) -> None:
        self.gain_label.setText(f"{self.gain_slider.value():+d} dB" if self.gain_slider.value() else "0 dB")

    def _output_panel(self) -> QGroupBox:
        box = QGroupBox("Output")
        layout = QVBoxLayout(box)
        self.vcam_button = QPushButton("Start virtual camera")
        self.vcam_button.clicked.connect(self.toggle_virtual_camera)
        layout.addWidget(self.vcam_button)
        snapshot_button = QPushButton("Snapshot")
        snapshot_button.clicked.connect(self.take_snapshot)
        layout.addWidget(snapshot_button)
        self.output_status = QLabel("Off")
        self.output_status.setWordWrap(True)
        layout.addWidget(self.output_status)
        layout.addStretch(1)
        return box

    def current_settings(self) -> dict:
        return self.look_settings()

    def look_settings(self) -> dict:
        s = {name.lower(): slider.value() for name, slider in self.sliders.items()}
        s["bw"] = self.bw_check.isChecked()
        s["rotation"] = self.rotation_box.currentIndex()
        s["gain_db"] = self.gain_slider.value()
        s["mute"] = self.mute_check.isChecked()
        return s

    def apply_look(self, s: dict) -> None:
        """Set the Image, Video, and Audio controls from a settings dict. Missing keys use defaults."""
        value = {k: s.get(k, v) for k, v in DEFAULT_LOOK.items()}
        for name, slider in self.sliders.items():
            set_quiet(slider, slider.setValue, int(value[name.lower()]))
        set_quiet(self.bw_check, self.bw_check.setChecked, bool(value["bw"]))
        set_quiet(self.rotation_box, self.rotation_box.setCurrentIndex, int(value["rotation"]))
        set_quiet(self.gain_slider, self.gain_slider.setValue, int(value["gain_db"]))
        self._update_gain_label()
        set_quiet(self.mute_check, self.mute_check.setChecked, bool(value["mute"]))

    def _presets_panel(self) -> QGroupBox:
        box = QGroupBox("Presets")
        layout = QVBoxLayout(box)
        self.preset_box = NoWheelComboBox()
        layout.addWidget(self.preset_box)
        load_button = QPushButton("Load")
        load_button.clicked.connect(self.load_preset)
        layout.addWidget(load_button)
        save_button = QPushButton("Save as...")
        save_button.clicked.connect(self.save_preset)
        layout.addWidget(save_button)
        delete_button = QPushButton("Delete")
        delete_button.clicked.connect(self.delete_preset)
        layout.addWidget(delete_button)
        reset_button = QPushButton("Reset")
        reset_button.clicked.connect(lambda: self.apply_look(DEFAULT_LOOK))
        layout.addWidget(reset_button)
        layout.addStretch(1)
        return box

    def refresh_presets(self, select: str | None = None) -> None:
        self.preset_box.clear()
        self.preset_box.addItems(sorted(self.presets))
        if select is not None:
            self.preset_box.setCurrentText(select)

    def save_preset(self) -> None:
        name, ok = QInputDialog.getText(self, "Save preset", "Preset name:")
        name = name.strip()
        if ok and name:
            self.presets[name] = self.look_settings()
            self.refresh_presets(select=name)
            self.save_all()

    def load_preset(self) -> None:
        preset = self.presets.get(self.preset_box.currentText())
        if preset is not None:
            self.apply_look(preset)

    def delete_preset(self) -> None:
        name = self.preset_box.currentText()
        if name in self.presets:
            del self.presets[name]
            self.refresh_presets()
            self.save_all()

    def save_all(self) -> None:
        """Write the current source, microphone, look, and presets so the next launch restores them."""
        try:
            save_settings({
                "source": self.source_box.currentText(),
                "mic": self.mic_box.currentText(),
                "stream": {
                    "resolution": self.resolution_box.currentIndex(),
                    "bitrate": self.bitrate_box.currentIndex(),
                    "camera": "front" if self.camera_front else "back",
                },
                "look": self.look_settings(),
                "presets": self.presets,
                "security": {"phone_fp": self.paired_fp},
                "network": {"phone_ip": SOURCES["Phone (Wi-Fi)"][0]},
                "layout": {"split": self.splitter.sizes()},
            })
        except OSError as exc:
            self.status.setText(f"Could not save settings: {exc}")

    def _security_panel(self) -> QGroupBox:
        box = QGroupBox("Security")
        layout = QVBoxLayout(box)
        self.pair_status = QLabel()
        self.pair_status.setWordWrap(True)
        layout.addWidget(self.pair_status)
        layout.addWidget(QLabel("All video, audio, and control traffic is encrypted with TLS. "
                                "Only a phone paired with a PIN can connect."))
        pair_button = QPushButton("Pair phone...")
        pair_button.clicked.connect(self.pair_phone)
        unpair_button = QPushButton("Unpair phone")
        unpair_button.clicked.connect(self.unpair_phone)
        layout.addWidget(pair_button)
        layout.addWidget(unpair_button)
        layout.addStretch(1)
        return box

    def refresh_pair_status(self) -> None:
        if self.paired_fp is None:
            self.pair_status.setText("Not paired. On the phone, tap Pair a PC, then Pair phone here.")
        else:
            self.pair_status.setText(f"Paired (phone fingerprint {self.paired_fp[:16]}...)")

    def pair_phone(self) -> None:
        if self.source_box.currentText() == DESKTOP_SOURCE:
            self.pair_status.setText("Pick a phone source first; Desktop has no phone to pair.")
            return
        pin, ok = QInputDialog.getText(self, "Pair phone", "PIN shown on the phone:")
        pin = pin.strip()
        if not ok or not pin:
            return
        host, usb = SOURCES[self.source_box.currentText()]
        thread = PairThread(host, usb, pin)
        thread.done.connect(self.on_pair_done)
        self._control_threads.add(thread)
        thread.finished.connect(lambda t=thread: self._control_threads.discard(t))
        thread.start()

    def on_pair_done(self, paired: bool, text: str) -> None:
        if not paired:
            self.pair_status.setText(text)
            return
        self.paired_fp = text
        self.refresh_pair_status()
        self.save_all()
        if self.thread is not None:  # reconnect so the stream uses the new pin
            self.select_source(self.source_box.currentText())

    def unpair_phone(self) -> None:
        self.paired_fp = None
        self.refresh_pair_status()
        self.save_all()
        if self.thread is not None:
            self.select_source(self.source_box.currentText())

    def latest_raw(self) -> tuple[int, bytes | None]:
        """Newest frame, or the frozen frame while paused (preview, snapshots, and virtual camera use this)."""
        if self._paused:
            return self._pause_frame or (0, None)
        return self.thread.latest_frame() if self.thread is not None else (0, None)

    def set_paused(self, paused: bool) -> None:
        if paused == self._paused:
            return
        self._paused = paused
        if paused:
            self._pause_frame = self.thread.latest_frame() if self.thread is not None else None
            self._paused_at = time.monotonic()
            if self._live:
                self._tick()
                self.clock.stop()
            self.live_badge.hide()
            self.pause_button.setText("Resume")
            self.pause_button.setStyleSheet("background-color: #2e7d32; color: white;")
        else:
            self._pause_frame = None
            if self._live:
                self._live_since += time.monotonic() - self._paused_at
                self.clock.start(1000)
                self.live_badge.show()
            self.pause_button.setText("Pause")
            self.pause_button.setStyleSheet("")

    def toggle_virtual_camera(self) -> None:
        if self.vcam is not None:
            self._stop_virtual_camera("Off")
            return
        if os.name == "nt":
            device = UNITY_CAPTURE_DEVICE
            thread = UnityCaptureThread(device, self.latest_raw, lambda: self.live_settings)
            self.output_status.setText(
                f"Waiting for an app to open '{device}'. Install Unity Capture first if it's missing."
            )
        else:
            device = find_virtual_camera()
            if device is None:
                self.output_status.setText(
                    "No CamDroid virtual camera found. Set it up once on this computer: "
                    "run install.sh from the CamDroid source folder (it creates the camera with sudo), "
                    "then open CamDroid again."
                )
                return
            thread = VirtualCamThread(device, self.latest_raw, lambda: self.live_settings)
            self.output_status.setText(f"Running on {device}")
        self.vcam = thread
        self.vcam.error.connect(self.on_vcam_error)
        self.vcam.start()
        self.vcam_button.setText("Stop virtual camera")

    def on_vcam_error(self, message: str) -> None:
        self._stop_virtual_camera(message)

    def _stop_virtual_camera(self, message: str) -> None:
        self._retire_vcam()
        self.vcam_button.setText("Start virtual camera")
        self.output_status.setText(message)
    def _retire_vcam(self) -> None:
        if self.vcam is not None:
            old = self.vcam
            old.stop()
            self._retired_vcams.add(old)
            old.finished.connect(lambda t=old: self._retired_vcams.discard(t))
            self.vcam = None

    def take_snapshot(self) -> None:
        """Save the current picture at full 4K with the same settings the display uses."""
        _, data = self.latest_raw()
        if data is None:
            self.output_status.setText("No frame yet")
            return
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        path = SNAPSHOT_DIR / f"snapshot-{datetime.now():%Y%m%d-%H%M%S}.png"
        cv2.imwrite(str(path), render_frame(data, self.current_settings(), WIDTH, HEIGHT))
        self.output_status.setText(f"Saved {path}")

    def _source_panel(self) -> QGroupBox:
        box = QGroupBox("Source")
        layout = QVBoxLayout(box)
        layout.addWidget(self.source_box)
        layout.addWidget(QLabel("Phone Wi-Fi IP (found automatically when the app is open on the phone)"))
        self.ip_edit = QLineEdit(SOURCES["Phone (Wi-Fi)"][0])
        self.ip_edit.setPlaceholderText("e.g. 192.168.1.50")
        self.ip_edit.editingFinished.connect(self.set_phone_ip)
        layout.addWidget(self.ip_edit)
        find_button = QPushButton("Find phone")
        find_button.clicked.connect(self.find_phone)
        layout.addWidget(find_button)
        layout.addWidget(self.status)
        layout.addStretch(1)
        return box

    def find_phone(self) -> None:
        self.status.setText("Looking for the phone on this network...")
        finder = FindPhoneThread()
        finder.found.connect(self.on_phone_found)
        finder.failed.connect(self.status.setText)
        self._control_threads.add(finder)
        finder.finished.connect(lambda t=finder: self._control_threads.discard(t))
        finder.start()

    def on_phone_found(self, ip: str) -> None:
        self.ip_edit.setText(ip)
        self.set_phone_ip()
        self.status.setText(f"Found the phone at {ip}")
        if self.thread is None and self.source_box.currentText() == "Phone (Wi-Fi)":
            self.select_source("Phone (Wi-Fi)")

    def set_phone_ip(self) -> None:
        SOURCES["Phone (Wi-Fi)"] = (self.ip_edit.text().strip(), False)
        self.save_all()

    def select_source(self, name: str) -> None:
        """Switch sources without blocking the GUI; the old thread winds down in the background."""
        if self.thread is not None:
            old = self.thread
            old.status.disconnect()
            old.stop()
            self._retired.add(old)
            old.finished.connect(lambda t=old: self._retired.discard(t))
        if name == DESKTOP_SOURCE:
            command, reason = desktop_command()
            if command is None:
                self.thread = None
                self.set_live(False)
                self.status.setText(reason)
                return
            self.thread = DesktopThread(command)
        else:
            host, usb = SOURCES[name]
            if name == "Phone (Wi-Fi)" and not host:
                self.thread = None
                self.set_live(False)
                self.find_phone()
                return
            self.thread = StreamThread(host, usb, self.paired_fp)
        self._shown_serial = -1
        self._fps_since = None
        self.set_live(False)
        self.fps_label.setText("FPS: --")
        self.thread.status.connect(self.on_stream_status)
        self.thread.start()
        self.reset_timer()
        if self.mic is not None and self.mic.device == PHONE_MIC:
            self.select_mic(PHONE_MIC)

    def show_latest(self) -> None:
        """Paint the newest frame at display rate; never queue frames behind a slow window."""
        self.live_settings = self.current_settings()
        if self.thread is None:
            return
        serial, data = self.latest_raw()
        if data is None or serial == self._shown_serial:
            return
        now = time.monotonic()
        if self._fps_since is None or now - self._fps_since >= 1.0:
            if self._fps_since is not None:
                self.fps_label.setText(f"FPS: {(serial - self._fps_serial) / (now - self._fps_since):.0f}")
            self._fps_since = now
            self._fps_serial = serial
        self._shown_serial = serial
        frame = np.frombuffer(data, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)
        size = self.video.size()
        scale = min(size.width() / WIDTH, size.height() / HEIGHT, 1.0)
        target_w = max(1, int(WIDTH * scale))
        target_h = max(1, int(HEIGHT * scale))
        frame = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
        s = {name: slider.value() for name, slider in self.sliders.items()}
        frame = adjust_image(
            frame, s["Sharpness"], s["Tint"], s["Saturation"], s["Brightness"], s["Contrast"],
            self.bw_check.isChecked(),
        )
        angle = self.rotation_box.currentIndex() * 90
        if angle:
            frame = np.ascontiguousarray(np.rot90(frame, k=-self.rotation_box.currentIndex()))
        h, w = frame.shape[:2]
        image = QImage(frame.data, w, h, w * 3, QImage.Format.Format_BGR888).copy()
        self.video.setPixmap(QPixmap.fromImage(image))
        self.live_badge.adjustSize()
        self.live_badge.move(self.video.width() - self.live_badge.width() - 12, 12)

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def exit_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()

    def changeEvent(self, event) -> None:
        """Keep the panels and button label in sync however the window state changed (Escape, WM, button)."""
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            full = self.isFullScreen()
            self.panels_widget.setVisible(not full)
            self.fullscreen_button.setText("Exit full screen" if full else "Full screen")

    def closeEvent(self, event) -> None:
        self.save_all()
        self._retire_vcam()
        for thread in [self.thread, *self._retired, self.mic, *self._retired_mics,
                       *self._retired_vcams, *self._control_threads]:
            if thread is not None:
                thread.stop()
                thread.wait()
        super().closeEvent(event)


def apply_windows_theme(app: QApplication) -> None:
    """Follow the Windows light or dark setting, and switch live when it changes."""
    app.setStyle("Fusion")

    def apply(scheme) -> None:
        if scheme != Qt.ColorScheme.Dark:
            app.setPalette(app.style().standardPalette())
            return
        palette = QPalette()
        palette.setColor(QPalette.ColorRole.Window, QColor(32, 32, 32))
        palette.setColor(QPalette.ColorRole.WindowText, QColor(235, 235, 235))
        palette.setColor(QPalette.ColorRole.Base, QColor(24, 24, 24))
        palette.setColor(QPalette.ColorRole.AlternateBase, QColor(40, 40, 40))
        palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(40, 40, 40))
        palette.setColor(QPalette.ColorRole.ToolTipText, QColor(235, 235, 235))
        palette.setColor(QPalette.ColorRole.Text, QColor(235, 235, 235))
        palette.setColor(QPalette.ColorRole.Button, QColor(45, 45, 45))
        palette.setColor(QPalette.ColorRole.ButtonText, QColor(235, 235, 235))
        palette.setColor(QPalette.ColorRole.BrightText, QColor(255, 80, 80))
        palette.setColor(QPalette.ColorRole.Highlight, QColor(46, 125, 50))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
        palette.setColor(QPalette.ColorRole.Link, QColor(120, 180, 255))
        palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(150, 150, 150))
        for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
            palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(120, 120, 120))
        app.setPalette(palette)

    apply(app.styleHints().colorScheme())
    app.styleHints().colorSchemeChanged.connect(apply)


def main() -> int:
    app = QApplication(sys.argv)
    if os.name == "nt":
        apply_windows_theme(app)
    # No installed desktop file has this name, so the taskbar uses the window icon and shows the live dot.
    if sys.platform.startswith("linux"):
        app.setDesktopFileName("camdroid-window")
    app.setApplicationName("CamDroid")
    app.setWindowIcon(QIcon(str(ICON_FILE)))
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
