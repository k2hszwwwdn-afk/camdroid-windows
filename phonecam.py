"""PhoneCam: view the Android phone's camera stream on this PC."""

import socket
import subprocess
import sys
import threading

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QMainWindow, QVBoxLayout, QWidget

PORT = 4748
WIDTH, HEIGHT = 3840, 2160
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
        self._shown_serial = -1
        self.paint_timer = QTimer(self)
        self.paint_timer.timeout.connect(self.show_latest)
        self.paint_timer.start(33)
        self.select_source(self.source_box.currentText())

    def select_source(self, name: str) -> None:
        if self.thread is not None:
            self.thread.stop()
            self.thread.wait()
        host, usb = SOURCES[name]
        self.thread = StreamThread(host, usb)
        self._shown_serial = -1
        self.thread.status.connect(self.status.setText)
        self.thread.start()

    def show_latest(self) -> None:
        """Paint the newest frame at display rate; never queue frames behind a slow window."""
        if self.thread is None:
            return
        serial, data = self.thread.latest_frame()
        if data is None or serial == self._shown_serial:
            return
        self._shown_serial = serial
        image = QImage(data, WIDTH, HEIGHT, WIDTH * 3, QImage.Format.Format_BGR888)
        pixmap = QPixmap.fromImage(image.scaled(
            self.video.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.FastTransformation,
        ))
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
