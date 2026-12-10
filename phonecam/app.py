"""PySide6 window: live preview plus controls for the image adjustments."""

import subprocess
import sys

import cv2
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .audio import MicSource, list_mics
from .filters import apply_filters
from .sources import (
    FrameSource,
    PatternSource,
    PHONE_WIFI_HOST,
    PhoneSource,
    V4L2Source,
    VideoFileSource,
    forward_phone_usb,
    list_video_devices,
)

FPS = 30
TEST_PATTERN = "Test pattern"
FILE_OPTION = "Video file…"
PHONE_OPTION = "Phone (4K over USB)"
PHONE_WIFI_OPTION = "Phone (Wi-Fi)"


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("PhoneCam")
        self.source: FrameSource | None = None

        self.preview = QLabel("No source")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(640, 360)

        self.source_box = QComboBox()
        self.source_box.addItem(TEST_PATTERN)
        self.source_box.addItem(FILE_OPTION)
        self.source_box.addItem(PHONE_OPTION)
        self.source_box.addItem(PHONE_WIFI_OPTION)
        self.source_box.addItems(list_video_devices())
        self.source_box.currentTextChanged.connect(self.set_source)

        self.sharpness = self._slider("Sharpness", 0, 200, 0)
        self.tint = self._slider("Tint (green ↔ magenta)", -100, 100, 0)
        self.saturation = self._slider("Saturation", 0, 200, 100)
        self.grayscale = QCheckBox("Black and white")

        self.mic: MicSource | None = None
        self.mic_box = QComboBox()
        self.mic_box.addItem("No microphone", None)
        for pulse_name, label in list_mics():
            self.mic_box.addItem(label, pulse_name)
        self.mic_box.addItem("Phone mic (not connected)", None)
        phone_index = self.mic_box.count() - 1
        self.mic_box.model().item(phone_index).setEnabled(False)
        self.mic_box.currentIndexChanged.connect(self.set_mic)
        self.mute = QCheckBox("Mute")
        self.level = QProgressBar()
        self.level.setRange(0, 100)
        self.level.setTextVisible(False)

        controls = QVBoxLayout()
        controls.addWidget(QLabel("Source"))
        controls.addWidget(self.source_box)
        for slider in (self.sharpness, self.tint, self.saturation):
            controls.addWidget(slider["label"])
            controls.addWidget(slider["slider"])
        controls.addWidget(self.grayscale)
        controls.addWidget(QLabel("Microphone"))
        controls.addWidget(self.mic_box)
        controls.addWidget(self.mute)
        controls.addWidget(self.level)
        controls.addStretch()

        root = QHBoxLayout()
        root.addWidget(self.preview, stretch=1)
        side = QWidget()
        side.setLayout(controls)
        side.setFixedWidth(260)
        root.addWidget(side)
        container = QWidget()
        container.setLayout(root)
        self.setCentralWidget(container)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.next_frame)
        self.timer.start(1000 // FPS)

        self.set_source(TEST_PATTERN)

    def _slider(self, title: str, lo: int, hi: int, value: int) -> dict:
        label = QLabel(title)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(lo, hi)
        slider.setValue(value)
        return {"label": label, "slider": slider}

    def set_source(self, name: str) -> None:
        if self.source is not None:
            self.source.close()
            self.source = None
        try:
            if name == TEST_PATTERN:
                self.source = PatternSource()
            elif name == PHONE_OPTION:
                self.source = PhoneSource()
            elif name == PHONE_WIFI_OPTION:
                self.source = PhoneSource(host=PHONE_WIFI_HOST)
            elif name == FILE_OPTION:
                path, _ = QFileDialog.getOpenFileName(self, "Open video file")
                if not path:
                    self.source_box.setCurrentText(TEST_PATTERN)
                    return
                self.source = VideoFileSource(path)
            else:
                self.source = V4L2Source(name)
        except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            QMessageBox.warning(self, "Source error", str(exc))
            self.source_box.setCurrentText(TEST_PATTERN)

    def set_mic(self, _index: int) -> None:
        if self.mic is not None:
            self.mic.close()
            self.mic = None
        pulse_name = self.mic_box.currentData()
        if pulse_name:
            try:
                self.mic = MicSource(pulse_name)
            except OSError as exc:
                QMessageBox.warning(self, "Microphone error", str(exc))
                self.mic_box.setCurrentIndex(0)

    def update_level(self) -> None:
        if self.mic is None or self.mute.isChecked():
            self.level.setValue(0)
        else:
            self.level.setValue(int(self.mic.level * 100))

    def next_frame(self) -> None:
        self.update_level()
        if self.source is None:
            return
        frame = self.source.read()
        if frame is None:
            return
        frame = apply_filters(
            frame,
            sharpness=self.sharpness["slider"].value() / 100,
            tint=self.tint["slider"].value() / 100,
            saturation=self.saturation["slider"].value() / 100,
            grayscale=self.grayscale.isChecked(),
        )
        self.show_frame(frame)

    def show_frame(self, frame) -> None:
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb.shape
        image = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(image).scaled(
            self.preview.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.preview.setPixmap(pixmap)

    def closeEvent(self, event) -> None:
        if self.mic is not None:
            self.mic.close()
        if self.source is not None:
            self.source.close()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("PhoneCam")
    window = MainWindow()
    window.resize(1000, 600)
    window.show()
    return app.exec()
