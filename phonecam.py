"""PhoneCam: view the Android phone's camera stream on this PC."""

import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PySide6.QtCore import QEvent, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QGroupBox, QHBoxLayout, QLabel, QMainWindow, QProgressBar,
    QPushButton, QSlider, QVBoxLayout, QWidget,
)

PORT = 4748
WIDTH, HEIGHT = 3840, 2160
VIRTUAL_CAMERA = "/dev/video0"
OUT_W, OUT_H = 1920, 1080
SNAPSHOT_DIR = Path.home() / "Pictures" / "PhoneCam"
SOURCES = {
    "Phone (Wi-Fi)": ("192.168.1.210", False),
    "Phone (USB)": ("127.0.0.1", True),
}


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


class StreamThread(QThread):
    status = Signal(str)

    def __init__(self, host: str, usb: bool) -> None:
        super().__init__()
        self.host = host
        self.usb = usb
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
                self._sock = socket.create_connection((self.host, PORT), timeout=5)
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


def list_mics() -> tuple[list[str], str]:
    """Return (input device names, default input) from PipeWire/PulseAudio, skipping monitor sources."""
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
    """Capture one microphone with ffmpeg and report its loudness as 0..1 for the level meter."""

    level = Signal(float)
    CHUNK_BYTES = 640  # 20 ms of 16 kHz mono 16-bit audio

    def __init__(self, device: str) -> None:
        super().__init__()
        self.device = device
        self._stopping = False
        self._proc: subprocess.Popen | None = None

    def stop(self) -> None:
        self._stopping = True
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()

    def run(self) -> None:
        self._proc = subprocess.Popen(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "pulse", "-i", self.device,
                "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1",
            ],
            stdout=subprocess.PIPE,
        )
        while not self._stopping:
            data = self._proc.stdout.read(self.CHUNK_BYTES)
            if len(data) < self.CHUNK_BYTES:
                break
            samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(samples ** 2)))
            db = 20.0 * np.log10(max(rms, 1e-6))
            self.level.emit(min(1.0, max(0.0, (db + 60.0) / 60.0)))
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
        failure = None
        try:
            while not self._stopping:
                serial, data = self.get_frame()
                if data is None or serial == last:
                    self.msleep(5)
                    continue
                last = serial
                frame = render_frame(data, self.get_settings(), OUT_W, OUT_H)
                self._proc.stdin.write(frame.tobytes())
        except (OSError, ValueError):
            failure = "Virtual camera stopped"
        finally:
            if self._proc.poll() is None:
                self._proc.kill()
            self._proc.wait()
        if failure and not self._stopping:
            lines = self._proc.stderr.read().decode(errors="replace").strip().splitlines()
            self.error.emit(f"{failure}: {lines[-1] if lines else self.device}")


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("PhoneCam")
        self.resize(960, 600)

        self.video = QLabel("Choose a source")
        self.video.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video.setMinimumSize(640, 360)

        self.source_box = QComboBox()
        self.source_box.addItems(SOURCES.keys())
        self.source_box.currentTextChanged.connect(self.select_source)
        self.status = QLabel("")
        self.status.setWordWrap(True)

        self.mic: MicThread | None = None
        self._retired_mics: set[MicThread] = set()
        self.vcam: VirtualCamThread | None = None
        self._retired_vcams: set[VirtualCamThread] = set()
        panels_layout = QHBoxLayout()
        panels_layout.addWidget(self._source_panel())
        panels_layout.addWidget(self._video_panel())
        panels_layout.addWidget(self._image_panel())
        panels_layout.addWidget(self._audio_panel())
        panels_layout.addWidget(self._output_panel())
        self.panels_widget = QWidget()
        self.panels_widget.setLayout(panels_layout)

        self.fullscreen_button = QPushButton("Full screen")
        self.fullscreen_button.clicked.connect(self.toggle_fullscreen)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self.exit_fullscreen)
        fullscreen_row = QHBoxLayout()
        fullscreen_row.addStretch(1)
        fullscreen_row.addWidget(self.fullscreen_button)

        layout = QVBoxLayout()
        layout.addWidget(self.video, stretch=1)
        layout.addLayout(fullscreen_row)
        layout.addWidget(self.panels_widget)
        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.thread: StreamThread | None = None
        self._retired: set[StreamThread] = set()
        self._shown_serial = -1
        self._fps_since: float | None = None
        self._fps_serial = 0
        self.live_settings = self.current_settings()
        self.paint_timer = QTimer(self)
        self.paint_timer.timeout.connect(self.show_latest)
        self.paint_timer.start(33)
        self.select_source(self.source_box.currentText())
        self.select_mic(self.mic_box.currentText())

    def _video_panel(self) -> QGroupBox:
        box = QGroupBox("Video")
        layout = QVBoxLayout(box)
        layout.addWidget(QLabel("Rotation"))
        self.rotation_box = QComboBox()
        self.rotation_box.addItems(["0°", "90°", "180°", "270°"])
        layout.addWidget(self.rotation_box)
        self.fps_label = QLabel("FPS: --")
        layout.addWidget(self.fps_label)
        layout.addStretch(1)
        return box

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
        self.mic_box = QComboBox()
        mics, default = list_mics()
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
        self.level_bar.setTextVisible(False)
        layout.addWidget(self.level_bar)
        self.mute_check = QCheckBox("Mute")
        layout.addWidget(self.mute_check)
        layout.addWidget(QLabel("Volume"))
        self.volume_slider = _slider(0, 100, 100)
        self.volume_slider.setTickInterval(10)
        layout.addWidget(self.volume_slider)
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
            self.mic = MicThread(name)
            self.mic.level.connect(self.on_mic_level)
            self.mic.start()

    def on_mic_level(self, level: float) -> None:
        if self.mute_check.isChecked():
            self.level_bar.setValue(0)
            return
        gain = self.volume_slider.value() / 100.0
        self.level_bar.setValue(int(min(1.0, level * gain) * 100))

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
        s = {name.lower(): slider.value() for name, slider in self.sliders.items()}
        s["bw"] = self.bw_check.isChecked()
        s["rotation"] = self.rotation_box.currentIndex()
        return s

    def latest_raw(self) -> tuple[int, bytes | None]:
        return self.thread.latest_frame() if self.thread is not None else (0, None)

    def toggle_virtual_camera(self) -> None:
        if self.vcam is not None:
            self._stop_virtual_camera("Off")
            return
        if not os.path.exists(VIRTUAL_CAMERA):
            self.output_status.setText(f"{VIRTUAL_CAMERA} not found. Load v4l2loopback first.")
            return
        self.vcam = VirtualCamThread(VIRTUAL_CAMERA, self.latest_raw, lambda: self.live_settings)
        self.vcam.error.connect(self.on_vcam_error)
        self.vcam.start()
        self.vcam_button.setText("Stop virtual camera")
        self.output_status.setText(f"Running on {VIRTUAL_CAMERA}")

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
        layout.addWidget(self.status)
        layout.addStretch(1)
        return box

    def select_source(self, name: str) -> None:
        """Switch sources without blocking the GUI; the old thread winds down in the background."""
        if self.thread is not None:
            old = self.thread
            old.status.disconnect()
            old.stop()
            self._retired.add(old)
            old.finished.connect(lambda t=old: self._retired.discard(t))
        host, usb = SOURCES[name]
        self.thread = StreamThread(host, usb)
        self._shown_serial = -1
        self._fps_since = None
        self.fps_label.setText("FPS: --")
        self.thread.status.connect(self.status.setText)
        self.thread.start()

    def show_latest(self) -> None:
        """Paint the newest frame at display rate; never queue frames behind a slow window."""
        self.live_settings = self.current_settings()
        if self.thread is None:
            return
        serial, data = self.thread.latest_frame()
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
        self._retire_vcam()
        for thread in [self.thread, *self._retired, self.mic, *self._retired_mics,
                       *self._retired_vcams]:
            if thread is not None:
                thread.stop()
                thread.wait()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("PhoneCam")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
