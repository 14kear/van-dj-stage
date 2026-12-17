import numpy as np
import pytest

from conftest import write_float_wav, write_wav
from van_dj import audio


@pytest.mark.parametrize("rate,channels,width", [(44100, 2, 2), (48000, 1, 3), (16000, 1, 2), (22050, 2, 2)])
def test_wav_becomes_16k_mono_pcm16(tmp_path, rate, channels, width):
    path = write_wav(tmp_path / "a.wav", 1.0, rate=rate, channels=channels, width=width)
    pcm = audio.robot_pcm(path)
    assert len(pcm) == 32000
    samples = np.frombuffer(pcm, "<i2").astype(np.float32) / 32768
    assert 0.3 < np.sqrt(np.mean(samples ** 2)) < 0.4  # a 0.5 sine keeps its level (RMS 0.354)


def test_float_wav(tmp_path):
    path = write_float_wav(tmp_path / "f.wav", 0.5)
    assert len(audio.robot_pcm(path)) == 16000
    assert audio.duration(path) == pytest.approx(0.5)


def test_duration_and_level(tmp_path):
    path = write_wav(tmp_path / "a.wav", 2.0)
    assert audio.duration(path) == pytest.approx(2.0)
    assert audio.level(b"\x00\x00" * 100) == 0.0
    assert audio.level(audio.robot_pcm(path)[:3200]) > 0.8


def test_non_wav_without_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(audio.shutil, "which", lambda name: None)
    path = tmp_path / "a.mp3"
    path.write_bytes(b"ID3fake")
    with pytest.raises(audio.AudioError, match="ffmpeg"):
        audio.robot_pcm(path)


def test_too_long(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "MAX_SECONDS", 1)
    path = write_wav(tmp_path / "long.wav", 1.5, rate=8000, channels=1)
    with pytest.raises(audio.AudioError, match="longer"):
        audio.robot_pcm(path)
