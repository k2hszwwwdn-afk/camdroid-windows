"""PySide6 window: live preview plus controls for the image adjustments."""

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
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .filters import apply_filters
from .sources import (
    FrameSource,
    PatternSource,
    V4L2Source,
    VideoFileSource,
    list_video_devices,
)

FPS = 30
TEST_PATTERN = "Test pattern"
FILE_OPTION = "Video file…"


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
        self.source_box.addItems(list_video_devices())
        self.source_box.currentTextChanged.connect(self.set_source)

        self.sharpness = self._slider("Sharpness", 0, 200, 0)
        self.tint = self._slider("Tint (green ↔ magenta)", -100, 100, 0)
        self.saturation = self._slider("Saturation", 0, 200, 100)
        self.grayscale = QCheckBox("Black and white")

        controls = QVBoxLayout()
        controls.addWidget(QLabel("Source"))
        controls.addWidget(self.source_box)
        for slider in (self.sharpness, self.tint, self.saturation):
            controls.addWidget(slider["label"])
            controls.addWidget(slider["slider"])
        controls.addWidget(self.grayscale)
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
            elif name == FILE_OPTION:
                path, _ = QFileDialog.getOpenFileName(self, "Open video file")
                if not path:
                    self.source_box.setCurrentText(TEST_PATTERN)
                    return
                self.source = VideoFileSource(path)
            else:
                self.source = V4L2Source(name)
        except RuntimeError as exc:
            QMessageBox.warning(self, "Source error", str(exc))
            self.source_box.setCurrentText(TEST_PATTERN)

    def next_frame(self) -> None:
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
