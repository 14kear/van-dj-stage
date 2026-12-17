"""Phrase files to the robot's format: PCM16 little-endian, mono, 16 kHz (what the speaker bridge plays).

WAV (8/16/24/32-bit PCM or 32-bit float, any rate, any channel count) is read here; other formats (mp3, ogg,
m4a, ...) go through ffmpeg when it is on PATH. The hall output plays the original file in the browser.
"""

from __future__ import annotations

import shutil
import subprocess
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np

ROBOT_RATE = 16000
MAX_SECONDS = 300  # match full-show clip (260 s)


class AudioError(ValueError):
    pass


def _read_wav(path: Path) -> tuple[np.ndarray, int]:
    with open(path, "rb") as handle:
        header = handle.read(64)
    if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        raise AudioError("not a WAV file")
    fmt = int.from_bytes(header[20:22], "little")
    if fmt == 3 or (fmt == 0xFFFE and _wav_ext_is_float(path)):
        return _read_float_wav(path)
    try:
        with wave.open(str(path), "rb") as source:
            channels, width, rate = source.getnchannels(), source.getsampwidth(), source.getframerate()
            raw = source.readframes(source.getnframes())
    except wave.Error as error:
        raise AudioError(f"unreadable WAV: {error}") from None
    if width == 1:
        samples = (np.frombuffer(raw, np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 2:
        samples = np.frombuffer(raw, "<i2").astype(np.float32) / 32768.0
    elif width == 3:
        bytes3 = np.frombuffer(raw, np.uint8).reshape(-1, 3)
        ints = (bytes3[:, 0].astype(np.int32) | (bytes3[:, 1].astype(np.int32) << 8)
                | (bytes3[:, 2].astype(np.int32) << 16))
        ints = np.where(ints >= 1 << 23, ints - (1 << 24), ints)
        samples = ints.astype(np.float32) / float(1 << 23)
    elif width == 4:
        samples = np.frombuffer(raw, "<i4").astype(np.float32) / float(1 << 31)
    else:
        raise AudioError(f"unsupported sample width {width}")
    return samples.reshape(-1, channels).mean(axis=1), rate


def _wav_ext_is_float(path: Path) -> bool:
    data = path.read_bytes()[:128]
    index = data.find(b"fmt ")
    # WAVE_FORMAT_EXTENSIBLE: the subformat GUID starts with the format tag (3 = IEEE float)
    return index >= 0 and len(data) > index + 34 and int.from_bytes(data[index + 32:index + 34], "little") == 3


def _read_float_wav(path: Path) -> tuple[np.ndarray, int]:
    data = path.read_bytes()
    pos, channels, rate, bits, payload = 12, 1, 0, 0, None
    while pos + 8 <= len(data):
        chunk, size = data[pos:pos + 4], int.from_bytes(data[pos + 4:pos + 8], "little")
        body = data[pos + 8:pos + 8 + size]
        if chunk == b"fmt ":
            channels = int.from_bytes(body[2:4], "little")
            rate = int.from_bytes(body[4:8], "little")
            bits = int.from_bytes(body[14:16], "little")
        elif chunk == b"data":
            payload = body
        pos += 8 + size + (size & 1)
    if payload is None or not rate or bits not in (32, 64):
        raise AudioError("unsupported float WAV")
    samples = np.frombuffer(payload[: len(payload) - len(payload) % (bits // 8)], "<f4" if bits == 32 else "<f8")
    return samples.astype(np.float32).reshape(-1, max(1, channels)).mean(axis=1), rate


def _read_ffmpeg(path: Path) -> tuple[np.ndarray, int]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioError("only WAV without ffmpeg: install ffmpeg or convert the file to WAV")
    result = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(ROBOT_RATE), "-f", "s16le", "-"],
        capture_output=True, check=False, timeout=120,
    )
    if result.returncode != 0:
        raise AudioError("ffmpeg could not decode the file")
    return np.frombuffer(result.stdout, "<i2").astype(np.float32) / 32768.0, ROBOT_RATE


def resample(samples: np.ndarray, rate: int, target: int = ROBOT_RATE) -> np.ndarray:
    """Band-limited resampling of a whole clip (FFT); exact for speech-length files."""
    if rate == target or samples.size == 0:
        return samples
    count = int(round(samples.size * target / rate))
    spectrum = np.fft.rfft(samples)
    keep = count // 2 + 1
    if keep <= spectrum.size:
        spectrum = spectrum[:keep]
    else:
        spectrum = np.concatenate([spectrum, np.zeros(keep - spectrum.size, spectrum.dtype)])
    return np.fft.irfft(spectrum, count).astype(np.float32) * (count / samples.size)


def to_pcm16(samples: np.ndarray) -> bytes:
    return (np.clip(samples, -1.0, 1.0) * 32767.0).round().astype("<i2").tobytes()


@lru_cache(maxsize=64)
def _robot_pcm_cached(path: str, mtime_ns: int, size: int) -> bytes:
    del mtime_ns, size  # cache key only
    source = Path(path)
    if source.suffix.lower() == ".wav":
        samples, rate = _read_wav(source)
    else:
        samples, rate = _read_ffmpeg(source)
    if samples.size / max(rate, 1) > MAX_SECONDS:
        raise AudioError(f"longer than {MAX_SECONDS} s")
    return to_pcm16(resample(samples, rate))


def robot_pcm(path: Path) -> bytes:
    """PCM16 mono 16 kHz for the robot speaker, cached until the file changes."""
    stat = path.stat()
    return _robot_pcm_cached(str(path), stat.st_mtime_ns, stat.st_size)


def duration(path: Path) -> float | None:
    """Seconds, when cheap to know (WAV header); None otherwise (the browser measures it)."""
    if path.suffix.lower() != ".wav":
        return None
    try:
        with wave.open(str(path), "rb") as source:
            return source.getnframes() / float(source.getframerate())
    except (wave.Error, EOFError, OSError):
        try:
            samples, rate = _read_float_wav(path)
            return samples.size / float(rate)
        except (AudioError, OSError):
            return None


def level(pcm: bytes) -> float:
    """0..1 loudness of a PCM16 chunk (RMS, roughly log-scaled for a meter)."""
    if len(pcm) < 2:
        return 0.0
    samples = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], "<i2").astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(samples * samples)))
    if rms <= 1e-5:
        return 0.0
    return max(0.0, min(1.0, (20.0 * np.log10(rms) + 60.0) / 60.0))


class MicConditioner:
    """100 Hz high-pass filter (cuts robot fan/motor rumble) + gentle soft-limited gain for PCM16 16 kHz."""

    def __init__(self, gain: float = 2.5, alpha: float = 0.96):
        self.gain = gain
        self.alpha = alpha
        self._prev_x = 0.0
        self._prev_y = 0.0

    def process(self, pcm16: bytes) -> bytes:
        if not pcm16:
            return pcm16
        even = len(pcm16) & ~1
        if even < 2:
            return pcm16
        raw = np.frombuffer(pcm16[:even], dtype="<i2").astype(np.float32) / 32768.0
        # Simple 1st-order high-pass filter across chunks to remove DC & low-frequency motor hum
        out = np.empty_like(raw)
        px, py, a = self._prev_x, self._prev_y, self.alpha
        for i, sample in enumerate(raw):
            y = a * (py + sample - px)
            out[i] = y
            px, py = float(sample), float(y)
        self._prev_x, self._prev_y = px, py
        x = out * self.gain
        y = np.where(np.abs(x) <= 0.7, x, np.sign(x) * (0.7 + 0.3 * np.tanh((np.abs(x) - 0.7) / 0.3)))
        return np.clip(np.round(y * 32767.0), -32768, 32767).astype("<i2").tobytes()
