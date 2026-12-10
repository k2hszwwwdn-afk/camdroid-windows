"""Microphone capture for PhoneCam.

Audio is read by an ffmpeg subprocess on a background thread, so video is never blocked.
The phone microphone is not available yet; it will arrive with the Android app.
"""

import subprocess
import threading

import numpy as np

SAMPLE_RATE = 16000
CHUNK_SAMPLES = 1600  # 100 ms at 16 kHz


def list_mics() -> list[tuple[str, str]]:
    """Return (pulse_name, label) for each microphone input, skipping monitor sources."""
    try:
        out = subprocess.run(
            ["pactl", "list", "short", "sources"],
            capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    mics = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[1]
        if name.startswith("alsa_input.") and not name.endswith(".monitor"):
            mics.append((name, name.removeprefix("alsa_input.")))
    return mics


class MicSource:
    """Captures mono audio from a PulseAudio/PipeWire source and tracks its level."""

    def __init__(self, pulse_name: str) -> None:
        self.name = pulse_name
        self._level = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._proc = subprocess.Popen(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "pulse", "-i", pulse_name,
                "-ac", "1", "-ar", str(SAMPLE_RATE),
                "-f", "s16le", "pipe:1",
            ],
            stdout=subprocess.PIPE,
        )
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        nbytes = CHUNK_SAMPLES * 2
        while not self._stop.is_set() and self._proc.stdout is not None:
            data = self._proc.stdout.read(nbytes)
            if len(data) != nbytes:
                break
            samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768
            rms = float(np.sqrt(np.mean(samples * samples)))
            with self._lock:
                self._level = rms

    @property
    def level(self) -> float:
        """Recent RMS level, 0.0 (silence) to 1.0 (full scale)."""
        with self._lock:
            return min(1.0, self._level * 4)

    def close(self) -> None:
        self._stop.set()
        if self._proc.poll() is None:
            self._proc.kill()
            self._proc.wait()
        self._thread.join(timeout=1)
