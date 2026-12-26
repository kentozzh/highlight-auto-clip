import math
import subprocess
from array import array
from pathlib import Path

import pytest


WIDTH = 64
HEIGHT = 48
LEVELS = tuple(range(25, 226, 10))
RATE = 48000


def ffmpeg(*args: str) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
        capture_output=True,
        check=True,
    ).stdout


@pytest.fixture(scope="module")
def marked_episode(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("episode")
    raw = directory / "frames.rgb"
    raw.write_bytes(b"".join(bytes([level]) * (WIDTH * HEIGHT * 3) for level in LEVELS))
    audio = directory / "tones.pcm"
    samples = array("h")
    for frame in range(len(LEVELS)):
        frequency = 200 + frame * 50
        samples.extend(
            int(14000 * math.sin(2 * math.pi * frequency * i / RATE))
            for i in range(RATE // 10)
        )
    audio.write_bytes(samples.tobytes())
    source = directory / "marked.mp4"
    ffmpeg(
        "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", f"{WIDTH}x{HEIGHT}",
        "-framerate", "10", "-i", str(raw),
        "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", str(audio),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    )
    return source


@pytest.fixture(scope="module")
def rotated_vfr(marked_episode: Path) -> Path:
    intermediate = marked_episode.with_name("variable.mp4")
    ffmpeg(
        "-i", str(marked_episode), "-vf", r"select=not(eq(mod(n\,3)\,1)),setsar=2",
        "-fps_mode", "passthrough", "-an", "-c:v", "libx264", str(intermediate),
    )
    source = intermediate.with_name("rotated.mp4")
    ffmpeg(
        "-display_rotation", "90", "-i", str(intermediate),
        "-c", "copy", "-output_ts_offset", "2.5", str(source),
    )
    return source
