import numpy as np

from phonecam.filters import apply_filters
from phonecam.sources import PatternSource


def _frame():
    rng = np.random.default_rng(0)
    return rng.integers(0, 256, size=(48, 64, 3), dtype=np.uint8)


def test_defaults_leave_frame_unchanged():
    frame = _frame()
    assert np.array_equal(apply_filters(frame), frame)


def test_grayscale_gives_equal_channels():
    out = apply_filters(_frame(), grayscale=True)
    assert np.array_equal(out[..., 0], out[..., 1])
    assert np.array_equal(out[..., 1], out[..., 2])


def test_zero_saturation_is_gray():
    out = apply_filters(_frame(), saturation=0.0)
    assert np.all(np.abs(out[..., 0].astype(int) - out[..., 1]) <= 1)
    assert np.all(np.abs(out[..., 1].astype(int) - out[..., 2]) <= 1)


def test_positive_tint_raises_red_and_blue_over_green():
    frame = np.full((4, 4, 3), 100, dtype=np.uint8)
    out = apply_filters(frame, tint=1.0)
    assert out[0, 0, 2] > 100 and out[0, 0, 0] > 100
    assert out[0, 0, 1] < 100


def test_output_shape_and_dtype_preserved():
    out = apply_filters(_frame(), sharpness=1.5, tint=-0.5, saturation=1.8)
    assert out.shape == (48, 64, 3)
    assert out.dtype == np.uint8


def test_test_pattern_source_returns_frame():
    frame = PatternSource(width=320, height=180).read()
    assert frame.shape == (180, 320, 3)


def test_video_file_source_reads_frames(tmp_path):
    import shutil
    import time
    import subprocess

    import pytest

    from phonecam.sources import VideoFileSource

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    video = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=size=320x240:rate=10", "-t", "1", str(video)],
        check=True,
    )
    source = VideoFileSource(str(video), width=160, height=120)
    try:
        frame = None
        for _ in range(100):
            frame = source.read()
            if frame is not None:
                break
            time.sleep(0.05)
    finally:
        source.close()
    assert frame.shape == (120, 160, 3)
