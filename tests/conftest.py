import struct
import wave
from pathlib import Path

import numpy as np
import pytest


def write_wav(path: Path, seconds: float, rate: int = 44100, channels: int = 2, width: int = 2, freq: float = 440.0):
    t = np.arange(int(seconds * rate)) / rate
    tone = 0.5 * np.sin(2 * np.pi * freq * t)
    frames = np.repeat(tone[:, None], channels, axis=1).reshape(-1)
    if width == 2:
        raw = (frames * 32767).astype("<i2").tobytes()
    elif width == 3:
        ints = (frames * 8388607).astype(np.int32)
        raw = b"".join(struct.pack("<i", int(v))[:3] for v in ints)
    else:
        raise ValueError(width)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(width)
        out.setframerate(rate)
        out.writeframes(raw)
    return path


def write_float_wav(path: Path, seconds: float, rate: int = 48000):
    samples = (0.25 * np.sin(2 * np.pi * 300 * np.arange(int(seconds * rate)) / rate)).astype("<f4").tobytes()
    fmt = struct.pack("<HHIIHH", 3, 1, rate, rate * 4, 4, 32)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(samples)) + samples
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return path


SHOW = """
title = "Тест"
timer_sec = 60
[[cue]]
title = "Первая"
audio = "phrases/one.wav"
slide = 1
text = "Привет"
[[cue]]
title = "Без файла"
audio = "phrases/missing.wav"
seconds = 12
[[slide]]
title = "Слайд"
[[gesture]]
key = "clap"
label = "Похлопать"
action_id = 17
[[gesture]]
key = "wave"
label = "Помахать"
action_id = 26
[[reaction]]
label = "Спасибо"
audio = "reactions/thanks.wav"
"""


@pytest.fixture
def media(tmp_path):
    root = tmp_path / "media"
    write_wav(root / "phrases" / "one.wav", 1.5)
    write_wav(root / "reactions" / "thanks.wav", 0.5, rate=16000, channels=1)
    show = tmp_path / "show.toml"
    show.write_text(SHOW, encoding="utf-8")
    return root, show
