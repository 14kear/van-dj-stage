"""What the panel needs from the robot, whatever carries it (the PC2 agent over SSH, or the mock)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import AsyncIterator


class RobotError(RuntimeError):
    """A refusal or failure to show the operator (text is shown as is)."""


class RobotLink(ABC):
    kind = "base"

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    @abstractmethod
    async def state(self) -> dict:
        """{"online", "detail", "bridge", "speech", "robot", "motion", "camera"} — see PC2 agent /state."""

    @abstractmethod
    async def speak_clip(self, item_id: str, pcm: bytes) -> None:
        """Play a whole PCM16 mono 16 kHz clip on the robot speaker; supersedes what plays."""

    @abstractmethod
    async def speak_live(self, item_id: str, pcm: bytes, end: bool) -> None:
        """Append a chunk to a live stream (same id continues, a new id supersedes)."""

    @abstractmethod
    async def stop_speech(self) -> None: ...

    @abstractmethod
    async def set_volume(self, volume: int) -> None: ...

    @abstractmethod
    async def gesture(self, action_id: int) -> None: ...

    @abstractmethod
    def camera_frames(self) -> AsyncIterator[bytes]:
        """JPEG frames until the caller stops iterating."""

    @abstractmethod
    def mic_frames(self) -> AsyncIterator[bytes]:
        """PCM16 mono 16 kHz frames (b"" while the robot mic is silent)."""
