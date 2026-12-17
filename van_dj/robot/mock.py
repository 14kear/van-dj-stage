"""A robot that exists only in the panel: speech timing, battery, FSM and gesture replies, no hardware."""

from __future__ import annotations

import asyncio
import math
import random
import struct
import time
from typing import AsyncIterator

from .base import RobotError, RobotLink

WALKING_FSM = (811, 816, 830, 831)


class MockRobot(RobotLink):
    kind = "mock"

    def __init__(self, *, motion_enabled: bool, tested_gestures: frozenset[int]):
        self.motion_enabled = motion_enabled
        self.tested = tested_gestures
        self.speaking: dict | None = None
        self.last: dict | None = None
        self.volume = 70
        self.gesture_state: dict | None = None
        self.held: int | None = None

    def _speech(self) -> dict:
        if self.speaking is not None and self.speaking["seconds"] is not None:
            elapsed = time.monotonic() - self.speaking["started"]
            if elapsed >= self.speaking["seconds"]:
                self.last = {"id": self.speaking["id"], "kind": self.speaking["kind"], "ok": True}
                self.speaking = None
        if self.speaking is None:
            return {"speaking": None, "last": self.last}
        return {"speaking": {"id": self.speaking["id"], "kind": self.speaking["kind"],
                             "elapsed": round(time.monotonic() - self.speaking["started"], 2),
                             "seconds": self.speaking["seconds"]}, "last": self.last}

    async def state(self) -> dict:
        if self.gesture_state and self.gesture_state.get("running") and time.monotonic() >= self.gesture_state["until"]:
            self.gesture_state = {"id": self.gesture_state["id"], "code": 0, "running": False}
        return {
            "online": True, "detail": "имитация",
            "bridge": {"ok": True, "volume": self.volume},
            "speech": self._speech(),
            "robot": {"available": True, "battery": 87, "fsm": 811, "error": None,
                      "gesture": {k: v for k, v in (self.gesture_state or {}).items() if k != "until"} or None},
            "motion": {"allowed": self.motion_enabled, "gestures": sorted(self.tested)},
            "camera": True,
        }

    async def speak_clip(self, item_id: str, pcm: bytes) -> None:
        self.speaking = {"id": item_id, "kind": "clip", "started": time.monotonic(), "seconds": len(pcm) / 32000.0}

    async def speak_live(self, item_id: str, pcm: bytes, end: bool) -> None:
        if self.speaking is None or self.speaking["id"] != item_id:
            self.speaking = {"id": item_id, "kind": "live", "started": time.monotonic(), "seconds": None, "sent": 0.0}
        self.speaking["sent"] += len(pcm) / 32000.0
        if end:
            self.speaking["seconds"] = self.speaking["sent"]

    async def stop_speech(self) -> None:
        if self.speaking is not None:
            self.last = {"id": self.speaking["id"], "kind": self.speaking["kind"], "ok": False}
        self.speaking = None

    async def set_volume(self, volume: int) -> None:
        self.volume = int(volume)

    async def gesture(self, action_id: int) -> None:
        if not self.motion_enabled:
            raise RobotError("движения выключены на агенте")
        if action_id != 99 and action_id not in self.tested:
            raise RobotError(f"жест {action_id} не в списке проверенных")
        if self.gesture_state and self.gesture_state.get("running"):
            raise RobotError("робот ещё выполняет предыдущий жест")
        self.gesture_state = {"id": action_id, "code": None, "running": True, "until": time.monotonic() + 2.0}

    async def camera_frames(self) -> AsyncIterator[bytes]:
        raise RobotError("в режиме имитации камеры нет")
        yield b""  # pragma: no cover

    async def mic_frames(self) -> AsyncIterator[bytes]:
        phase = 0.0
        while True:
            await asyncio.sleep(0.1)
            loud = 0.15 + 0.12 * math.sin(phase) + random.random() * 0.05
            phase += 0.3
            samples = [int(32767 * loud * math.sin(2 * math.pi * 220 * i / 16000)) for i in range(1600)]
            yield struct.pack("<1600h", *samples)
