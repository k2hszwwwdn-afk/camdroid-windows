"""PhoneCam: view the Android phone's camera stream on this PC."""

import socket
import subprocess
import sys
import threading

import numpy as np
from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QMainWindow, QVBoxLayout, QWidget

PORT = 4748
WIDTH, HEIGHT = 1280, 720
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


class StreamThread(QThread):
    frame = Signal(object)
    status = Signal(str)

    def __init__(self, host: str, usb: bool) -> None:
        super().__init__()
        self.host = host
        self.usb = usb
        self._stopping = False
        self._sock: socket.socket | None = None
        self._proc: subprocess.Popen | None = None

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

            while not self._stopping:
                data = self._proc.stdout.read(frame_bytes)
                if len(data) != frame_bytes:
                    break
                self.frame.emit(np.frombuffer(data, np.uint8).reshape(HEIGHT, WIDTH, 3).copy())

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


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("PhoneCam")
        self.resize(960, 600)

        self.source_box = QComboBox()
        self.source_box.addItems(SOURCES.keys())
        self.source_box.currentTextChanged.connect(self.select_source)

        self.video = QLabel("Choose a source")
        self.video.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video.setMinimumSize(640, 360)
        self.status = QLabel("")

        layout = QVBoxLayout()
        layout.addWidget(self.source_box)
        layout.addWidget(self.video, stretch=1)
        layout.addWidget(self.status)
        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.thread: StreamThread | None = None
        self.select_source(self.source_box.currentText())

    def select_source(self, name: str) -> None:
        if self.thread is not None:
            self.thread.stop()
            self.thread.wait()
        host, usb = SOURCES[name]
        self.thread = StreamThread(host, usb)
        self.thread.frame.connect(self.show_frame)
        self.thread.status.connect(self.status.setText)
        self.thread.start()

    def show_frame(self, frame: np.ndarray) -> None:
        rgb = np.ascontiguousarray(frame[..., ::-1])
        image = QImage(rgb.data, WIDTH, HEIGHT, WIDTH * 3, QImage.Format.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(image).scaled(
            self.video.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.video.setPixmap(pixmap)

    def closeEvent(self, event) -> None:
        if self.thread is not None:
            self.thread.stop()
            self.thread.wait()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("PhoneCam")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
