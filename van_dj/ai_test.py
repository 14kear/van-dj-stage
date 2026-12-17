"""python -m van_dj ai-test — does the voice AI work with the key from .env?

1. MANUAL: Gemini TTS speaks a phrase                           → media/tests/ai-tts.wav
2. LIVE: that phrase as a question goes into Gemini Live, the answer → media/tests/ai-live.wav
Prints statuses and transcripts only, never the key. Needs internet on the laptop, not the robot.
"""

from __future__ import annotations

import asyncio
import time
import wave
from pathlib import Path

from .ai import INPUT_RATE, OUTPUT_RATE, AiError, LiveHandler, LiveSession, synthesize
from .config import Settings
from .server import Panel
from .robot.mock import MockRobot
from .streams import Resampler

QUESTION = "Ван, привет! Расскажи в одном предложении, кто ты такой?"


def save(path: Path, pcm: bytes, rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)


class Collect(LiveHandler):
    def __init__(self):
        self.audio = bytearray()
        self.text = {"hall": "", "van": ""}
        self.done = asyncio.Event()
        self.status = ""
        self.detail = ""

    async def on_audio(self, pcm24):
        self.audio.extend(pcm24)

    async def on_text(self, who, text):
        self.text[who] = self.text.get(who, "") + text

    async def on_turn_complete(self):
        if self.audio:
            self.done.set()

    async def on_status(self, status, detail=""):
        self.status, self.detail = status, detail
        print(f"  Live: {status} {detail}".rstrip(), flush=True)
        if status == "error":
            self.done.set()


async def _run(settings: Settings) -> int:
    panel = Panel(settings, MockRobot(motion_enabled=False, tested_gestures=frozenset()))
    try:
        config = panel.ai_config()
    except AiError as error:
        print("ИИ:", error)
        return 1
    out_dir = settings.media_dir / "tests"
    print(f"Голос {config.voice}, Live {config.live_model}, TTS {config.tts_model}")

    print("1. MANUAL — озвучка текста…", flush=True)
    started = time.monotonic()
    try:
        speech = await synthesize(config, QUESTION)
    except AiError as error:
        print("  ошибка:", error)
        return 1
    save(out_dir / "ai-tts.wav", speech, OUTPUT_RATE)
    print(f"  ok: {len(speech) / (2 * OUTPUT_RATE):.1f} с звука за {time.monotonic() - started:.1f} с → {out_dir / 'ai-tts.wav'}")

    print("2. LIVE — задаю этот вопрос голосом…", flush=True)
    handler = Collect()
    session = LiveSession(config, handler)
    session.start()
    try:
        await asyncio.wait_for(session.ready.wait(), 20)
    except TimeoutError:
        await session.close()
        print("  Gemini Live не ответил на настройку за 20 с", handler.detail)
        return 1
    question = Resampler(OUTPUT_RATE, INPUT_RATE).process(speech) + bytes(INPUT_RATE * 2 * 2)  # + 2 s of silence
    step = INPUT_RATE * 2 * 40 // 1000
    asked = time.monotonic()
    for i in range(0, len(question), step):  # in real time, like a microphone
        await session.send_audio(question[i:i + step])
        await asyncio.sleep(0.04)
    try:
        while not handler.done.is_set():
            await session.send_audio(bytes(step))
            await asyncio.sleep(0.04)
            if time.monotonic() - asked > 40:
                raise TimeoutError
    except TimeoutError:
        print("  нет ответа за 40 с")
    await session.close()
    print("  услышал:", handler.text.get("hall", "").strip() or "—")
    print("  ответил:", handler.text.get("van", "").strip() or "—")
    if not handler.audio:
        return 1
    save(out_dir / "ai-live.wav", bytes(handler.audio), OUTPUT_RATE)
    print(f"  ok: {len(handler.audio) / (2 * OUTPUT_RATE):.1f} с ответа → {out_dir / 'ai-live.wav'}")
    return 0


def main(settings: Settings) -> int:
    return asyncio.run(_run(settings))
