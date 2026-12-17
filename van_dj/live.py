"""LIVE AI and the operator microphone: who listens, where the answer sounds, and echo blocking."""

from __future__ import annotations

import time
from typing import Awaitable, Callable

from .ai import AiConfig, LiveHandler, LiveSession, OUTPUT_RATE
from .robot import RobotLink
from .streams import HallOut, RobotLive

Broadcast = Callable[[dict], Awaitable[None]]


class AiController(LiveHandler):
    def __init__(self, link: RobotLink, hall: HallOut, broadcast: Broadcast, session_factory=LiveSession):
        self.link = link
        self.hall = hall
        self.broadcast = broadcast
        self.session_factory = session_factory
        self.session: LiveSession | None = None
        self.source = "robot"
        self.output = "hall"
        self.echo = True
        self.status = "off"
        self.detail = ""
        self.robot_out = RobotLive(link, OUTPUT_RATE, "ai", self._robot_error)
        self.speaking_until = 0.0
        self.hold_until = 0.0      # a clip on the robot or a MANUAL phrase
        self.browser_busy = False  # a cue or a reaction plays in the hall

    def hold(self, seconds: float) -> None:
        """Something else speaks for `seconds`: with echo blocking the AI must not hear it."""
        self.hold_until = max(self.hold_until, time.monotonic() + seconds + 0.3)

    @property
    def active(self) -> bool:
        return self.session is not None

    def public(self) -> dict:
        return {"status": self.status, "detail": self.detail, "source": self.source, "output": self.output}

    async def start(self, config: AiConfig, source: str, output: str, echo: bool) -> None:
        await self.stop()
        self.source, self.output, self.echo = source, output, echo
        self.robot_out = RobotLive(self.link, OUTPUT_RATE, "ai", self._robot_error)
        self.session = self.session_factory(config, self)
        await self.on_status("connecting")
        self.session.start()

    async def stop(self) -> None:
        session, self.session = self.session, None
        if session is not None:
            await session.close()
            await self._silence()
        await self.on_status("off")

    def configure(self, *, output: str | None = None, echo: bool | None = None) -> None:
        if output in ("hall", "robot"):
            self.output = output
        if echo is not None:
            self.echo = echo

    def _gated(self) -> bool:
        now = time.monotonic()
        playing = (self.hall.busy or self.robot_out.busy or self.browser_busy
                   or now < self.speaking_until or now < self.hold_until)
        return self.echo and playing

    async def feed(self, source: str, pcm16k: bytes) -> None:
        """Microphone audio from the robot or the laptop; only the chosen source goes to the AI."""
        if self.session is None or source != self.source or not pcm16k:
            return
        # While Van speaks and echo blocking is on, the AI hears silence instead of its own voice.
        await self.session.send_audio(bytes(len(pcm16k)) if self._gated() else pcm16k)

    async def cancel_answer(self) -> None:
        """Esc / stop: silence the current answer; the conversation goes on listening."""
        if self.session is not None and hasattr(self.session, "cancel_speech"):
            await self.session.cancel_speech()
        await self._silence()

    async def _silence(self) -> None:
        self.speaking_until = self.hold_until = 0.0
        await self.hall.flush()
        if self.robot_out.item_id is not None or self.robot_out.busy:
            await self.robot_out.cancel()

    # -- LiveHandler
    async def on_audio(self, pcm24: bytes) -> None:
        self.speaking_until = time.monotonic() + 0.5
        if self.output == "robot":
            await self.robot_out.write(pcm24)
        else:
            await self.hall.play(pcm24, OUTPUT_RATE)

    async def on_interrupted(self) -> None:
        await self._silence()
        await self.broadcast({"type": "ai_text", "who": "system", "text": "перебили"})

    async def on_turn_complete(self) -> None:
        if self.output == "robot":
            await self.robot_out.end()
        await self.broadcast({"type": "ai_turn"})

    async def on_text(self, who: str, text: str) -> None:
        await self.broadcast({"type": "ai_text", "who": who, "text": text})

    async def on_status(self, status: str, detail: str = "") -> None:
        if status == "error":
            self.session = None
        self.status, self.detail = status, detail
        await self.broadcast({"type": "ai", **self.public()})

    async def _robot_error(self, message: str) -> None:
        await self.broadcast({"type": "ai_text", "who": "system", "text": "робот: " + message})


class Operator:
    """Hold-to-talk: the laptop microphone straight into the robot speaker."""

    def __init__(self, link: RobotLink, broadcast: Broadcast):
        self.link = link
        self.broadcast = broadcast
        self.stream: RobotLive | None = None

    async def _error(self, message: str) -> None:
        await self.broadcast({"type": "operator", "on": self.stream is not None, "error": message})

    async def set(self, on: bool) -> None:
        if on and self.stream is None:
            self.stream = RobotLive(self.link, 16000, "op", self._error)
        elif not on and self.stream is not None:
            stream, self.stream = self.stream, None
            await stream.end()
        await self.broadcast({"type": "operator", "on": self.stream is not None})

    async def feed(self, pcm16k: bytes) -> None:
        if self.stream is not None:
            await self.stream.write(pcm16k)
