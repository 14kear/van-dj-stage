"""Live audio plumbing on the laptop: resampling, the hall stream to the browser, live streams to the robot.

Formats: the laptop microphone arrives as PCM16 mono 16 kHz (the browser converts), AI voices come as PCM16 mono
24 kHz, the robot speaker takes PCM16 mono 16 kHz.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Awaitable, Callable

import numpy as np

from .robot import RobotError, RobotLink


def _lowpass(cutoff: float, taps: int = 97) -> np.ndarray:
    """Windowed-sinc low-pass; cutoff in cycles per sample."""
    n = np.arange(taps) - (taps - 1) / 2
    h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.hamming(taps)
    return h / h.sum()


class Resampler:
    """Streaming rational resampler (up/down with one FIR), keeps state between chunks. PCM16 in, PCM16 out."""

    def __init__(self, source: int, target: int):
        from math import gcd

        g = gcd(source, target)
        self.up, self.down = target // g, source // g
        self.passthrough = source == target
        # cutoff at 90 % of the lower Nyquist, on the upsampled rate
        self.h = _lowpass(0.45 / max(self.up, self.down)) * self.up
        self.state = np.zeros(len(self.h) - 1)
        self.phase = 0

    def process(self, pcm: bytes) -> bytes:
        if self.passthrough or not pcm:
            return pcm
        x = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], "<i2").astype(np.float64)
        up = np.zeros(len(x) * self.up)
        up[:: self.up] = x
        buffer = np.concatenate([self.state, up])
        y = np.convolve(buffer, self.h, "valid")
        self.state = buffer[-(len(self.h) - 1):]
        out = y[self.phase:: self.down]
        self.phase = (self.phase - len(y)) % self.down
        return np.clip(np.round(out), -32768, 32767).astype("<i2").tobytes()


class HallOut:
    """PCM to every open panel tab, which plays it in order on the hall speakers (Web Audio)."""

    def __init__(self):
        self.sockets: set = set()
        self.playing_until = 0.0  # monotonic estimate of when the queued hall audio ends

    async def _send(self, payload, binary: bool) -> None:
        for socket in list(self.sockets):
            try:
                if binary:
                    await socket.send_bytes(payload)
                else:
                    await socket.send_text(payload)
            except Exception:  # a closed tab
                self.sockets.discard(socket)

    async def play(self, pcm: bytes, rate: int) -> None:
        if not pcm:
            return
        now = time.monotonic()
        self.playing_until = max(self.playing_until, now) + len(pcm) / (2.0 * rate)
        # one byte of header: 1 = 16 kHz, 2 = 24 kHz
        await self._send(bytes((2 if rate == 24000 else 1,)) + pcm, True)

    async def flush(self) -> None:
        self.playing_until = 0.0
        await self._send(json.dumps({"type": "flush"}), False)

    @property
    def busy(self) -> bool:
        return time.monotonic() < self.playing_until


class RobotLive:
    """A live stream to the robot speaker in ~200 ms posts (one stream id per utterance)."""

    def __init__(self, link: RobotLink, source_rate: int, prefix: str, on_error: Callable[[str], Awaitable[None]]):
        self.link = link
        self.resampler = Resampler(source_rate, 16000)
        self.prefix = prefix
        self.on_error = on_error
        self.item_id: str | None = None
        self.pending = bytearray()
        self.lock = asyncio.Lock()
        self.playing_until = 0.0

    async def write(self, pcm: bytes) -> None:
        async with self.lock:
            if self.item_id is None:
                self.item_id = f"{self.prefix}-{int(time.time() * 1000)}"
            self.pending.extend(self.resampler.process(pcm))
            if len(self.pending) >= 6400:  # 200 ms at 16 kHz
                await self._post(False)

    async def end(self) -> None:
        async with self.lock:
            if self.item_id is not None:
                await self._post(True)
                self.item_id = None

    async def cancel(self) -> None:
        async with self.lock:
            self.pending.clear()
            self.item_id = None
            self.playing_until = 0.0
        try:
            await self.link.stop_speech()
        except RobotError as error:
            await self.on_error(str(error))

    async def _post(self, end: bool) -> None:
        chunk = bytes(self.pending)
        self.pending.clear()
        now = time.monotonic()
        self.playing_until = max(self.playing_until, now) + len(chunk) / 32000.0
        try:
            await self.link.speak_live(self.item_id, chunk, end)
        except RobotError as error:
            await self.on_error(str(error))

    @property
    def busy(self) -> bool:
        return time.monotonic() < self.playing_until + 0.4
