"""Offline unit tests for VoiceVan custom cloned voice (config, SSE client, MANUAL fallback, LIVE pipeline)."""

import asyncio
import base64
import io
import json
import wave

import httpx
import numpy as np
import pytest

from van_dj.ai import AiConfig, LiveHandler, LiveSession, split_sentences, synthesize
from van_dj.config import load_settings
from van_dj.live import AiController
from van_dj.robot.mock import MockRobot
from van_dj.streams import HallOut
from van_dj.voicevan import VoiceVanClient, VoiceVanConfig, VoiceVanError, decode_audio_chunk


def tone(rate: int, seconds: float, freq: float = 440.0) -> bytes:
    t = np.arange(int(rate * seconds)) / rate
    return (np.sin(2 * np.pi * freq * t) * 12000).astype("<i2").tobytes()


def wav_bytes(pcm: bytes, rate: int, channels: int = 1) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return out.getvalue()


def test_split_sentences():
    assert split_sentences("Привет! Как дела? Отлично") == (["Привет!", "Как дела?"], "Отлично")
    assert split_sentences("Давление 2.") == ([], "Давление 2.")
    assert split_sentences("Давление 2.5 бар. Всё норм.") == (["Давление 2.5 бар.", "Всё норм."], "")
    assert split_sentences("Цена 500. Беру!") == (["Цена 500.", "Беру!"], "")
    assert split_sentences("«Да!» Погнали…") == (["«Да!»", "Погнали…"], "")


def test_decode_audio_chunk():
    pcm24 = tone(24000, 0.1)
    assert decode_audio_chunk(pcm24, "audio/l16; rate=24000; channels=1") == pcm24
    assert decode_audio_chunk(wav_bytes(pcm24, 24000), "audio/wav") == pcm24
    pcm16 = tone(16000, 0.1)
    up = decode_audio_chunk(pcm16, "audio/l16; rate=16000; channels=1")
    assert abs(len(up) - len(pcm24)) <= 4


def test_voicevan_settings_hidden_from_public(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "GEMINI_API_KEY=AIza-test\n"
        "VOICEVAN_PROJECT=proj-1\n"
        "VOICEVAN_VOICE_ID=voice_secret_id\n"
        "VOICEVAN_SA_EMAIL=sa@proj.iam.gserviceaccount.com\n"
        "VOICEVAN_SA_KEY_ID=keyid-secret-123\n"
        "VOICEVAN_SA_KEY_FILE=/tmp/secret.key\n",
        encoding="utf-8",
    )
    settings = load_settings(env, environ={})
    assert settings.voicevan_configured is True
    public = settings.public()
    assert public["custom_voice"] is True
    assert public["ai_voice"] == "Ван (клон)"
    serialized = json.dumps(public, ensure_ascii=False)
    for secret in ("voice_secret_id", "keyid-secret-123", "/tmp/secret.key", "sa@proj"):
        assert secret not in serialized

    disabled = load_settings(env, environ={"VOICEVAN_ENABLED": "0"})
    assert disabled.voicevan_configured is False
    assert disabled.public()["custom_voice"] is False
    assert disabled.public()["ai_voice"] == "Charon"


def _vv_config() -> VoiceVanConfig:
    return VoiceVanConfig(
        project="proj-1",
        voice_id="voice_abc",
        sa_email="sa@proj-1.iam.gserviceaccount.com",
        sa_key_id="kid-1",
        sa_key_file="/nonexistent/key",
        model="gemini-3.8-flash-tts",
    )


def _sse_body(chunks: list[bytes], mime: str = "audio/l16; rate=24000; channels=1") -> bytes:
    lines = []
    for chunk in chunks:
        payload = {
            "candidates": [{
                "content": {
                    "parts": [{"inlineData": {"mimeType": mime, "data": base64.b64encode(chunk).decode("ascii")}}]
                }
            }]
        }
        lines.append("data: " + json.dumps(payload))
    return ("\n\n".join(lines) + "\n\n").encode("utf-8")


async def test_voicevan_client_sse_and_error_sanitization():
    c1, c2 = tone(24000, 0.05), tone(24000, 0.05, 660.0)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=_sse_body([c1, c2]), headers={"content-type": "text/event-stream"})

    async def tok():
        return "ya29.super-secret-token"

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        vv = VoiceVanClient(_vv_config(), client=http, token_provider=tok)
        out = await vv.synthesize("Привет, Ван!")
    assert out == c1 + c2
    assert seen["auth"] == "Bearer ya29.super-secret-token"
    assert seen["body"]["generationConfig"]["speechConfig"]["voiceConfig"]["voice"] == "voice_abc"

    def fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text='{"error":{"status":"PERMISSION_DENIED","message":"bad ya29.super-secret-token"}}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as http:
        vv = VoiceVanClient(_vv_config(), client=http, token_provider=tok)
        with pytest.raises(VoiceVanError) as exc:
            await vv.synthesize("Привет")
    assert "ya29.super-secret-token" not in str(exc.value)
    assert "403" in str(exc.value)


async def test_manual_synthesize_uses_voicevan_and_falls_back():
    vv_pcm = tone(24000, 0.1)
    gemini_pcm = tone(24000, 0.1, 880.0)

    class StubVV:
        def __init__(self, fail: bool = False):
            self.fail = fail
            self.calls = []

        async def synthesize(self, text: str) -> bytes:
            self.calls.append(text)
            if self.fail:
                raise VoiceVanError("offline")
            return vv_pcm

    cfg = AiConfig("KEY", voicevan=_vv_config())
    vv_ok = StubVV(fail=False)
    assert await synthesize(cfg, "Привет!", voicevan_client=vv_ok) == vv_pcm
    assert vv_ok.calls == ["Привет!"]

    # When VoiceVan fails, falls back to Gemini TTS
    def gemini_reply(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"steps": [{"content": [
            {"type": "audio", "mime_type": "audio/l16", "data": base64.b64encode(gemini_pcm).decode()}]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(gemini_reply)) as http:
        out = await synthesize(cfg, "Привет!", client=http, voicevan_client=StubVV(fail=True))
    assert out == gemini_pcm


class FakeLiveSocket:
    def __init__(self, replies):
        self.replies = list(replies)
        self.got_audio = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, text):
        if "realtimeInput" in json.loads(text):
            self.got_audio.set()

    async def recv(self):
        return json.dumps(self.replies.pop(0))

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.got_audio.wait()
        if not self.replies:
            await asyncio.sleep(3600)
        return json.dumps(self.replies.pop(0))


class FakeVoiceVanStream:
    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.spoken: list[str] = []
        self.warmed = False

    async def warm(self) -> None:
        self.warmed = True

    async def close(self) -> None:
        pass

    async def synthesize_stream(self, text: str):
        self.spoken.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        yield b"\x22\x00" * (len(text) * 10)


class Recorder(LiveHandler):
    def __init__(self):
        self.audio: list[bytes] = []
        self.events: list[tuple] = []
        self.done = asyncio.Event()
        self.interrupted = asyncio.Event()

    async def on_audio(self, pcm24: bytes) -> None:
        self.audio.append(pcm24)
        self.events.append(("audio", len(pcm24)))

    async def on_interrupted(self) -> None:
        self.events.append(("interrupted",))
        self.interrupted.set()

    async def on_turn_complete(self) -> None:
        self.events.append(("turn",))
        self.done.set()

    async def on_text(self, who: str, text: str) -> None:
        self.events.append(("text", who, text))

    async def on_status(self, status: str, detail: str = "") -> None:
        self.events.append(("status", status))


async def test_live_session_voicevan_mutes_native_and_streams_sentences():
    native_audio = base64.b64encode(b"\x99\x00" * 500).decode()
    socket = FakeLiveSocket([
        {"setupComplete": {}},
        {"serverContent": {
            "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": native_audio}}]},
            "outputTranscription": {"text": "Привет, я Ван! "},
        }},
        {"serverContent": {
            "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": native_audio}}]},
            "outputTranscription": {"text": "Трубы в порядке"},
        }},
        {"serverContent": {"generationComplete": True}},
        {"serverContent": {"turnComplete": True}},
    ])
    vv = FakeVoiceVanStream()
    handler = Recorder()
    session = LiveSession(
        AiConfig("KEY", voicevan=_vv_config()),
        handler,
        connector=lambda url, **kw: socket,
        url="wss://fake",
        voicevan_client=vv,
    )
    session.start()
    await session.send_audio(b"\x01\x00" * 320)
    await asyncio.wait_for(handler.done.wait(), 2)
    await asyncio.sleep(0.05)  # allow trailing turnComplete to process without duplicating on_turn_complete
    await session.close()

    assert vv.warmed is True
    assert vv.spoken == ["Привет, я Ван!", "Трубы в порядке"]
    # Native 0x99 audio was muted; only custom 0x22 audio arrived
    assert all(chunk.startswith(b"\x22\x00") for chunk in handler.audio)
    assert len(handler.audio) == 2
    assert handler.events.count(("turn",)) == 1


async def test_live_session_voicevan_cancels_on_interrupt():
    socket = FakeLiveSocket([
        {"setupComplete": {}},
        {"serverContent": {"outputTranscription": {"text": "Первая фраза. Вторая фраза."}}},
        {"serverContent": {"interrupted": True}},
    ])
    vv = FakeVoiceVanStream(delay=0.2)
    handler = Recorder()
    session = LiveSession(
        AiConfig("KEY", voicevan=_vv_config()),
        handler,
        connector=lambda url, **kw: socket,
        url="wss://fake",
        voicevan_client=vv,
    )
    session.start()
    await session.send_audio(b"\x01\x00" * 320)
    await asyncio.wait_for(handler.interrupted.wait(), 2)
    await asyncio.sleep(0.25)
    await session.close()

    assert ("interrupted",) in handler.events
    assert handler.audio == []  # cancelled mid-synthesis before any chunk emitted
    assert ("turn",) not in handler.events


async def test_controller_cancel_answer_aborts_custom_speech():
    robot = MockRobot(motion_enabled=False, tested_gestures=frozenset())
    hall = HallOut()
    cancelled = []

    class DummySession:
        def __init__(self, config, handler):
            pass
        def start(self):
            pass
        async def close(self):
            pass
        async def cancel_speech(self):
            cancelled.append(True)

    ai = AiController(robot, hall, lambda m: asyncio.sleep(0), DummySession)
    await ai.start(AiConfig("k"), "robot", "hall", echo=True)
    await ai.cancel_answer()
    await ai.stop()
    assert cancelled == [True]
