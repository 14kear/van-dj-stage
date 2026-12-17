"""LIVE AI (Gemini Live session), MANUAL (TTS), streaming plumbing and their panel endpoints — no network."""

import asyncio
import base64
import io
import json
import time
import wave
from dataclasses import replace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from van_dj.ai import AiConfig, AiError, LiveHandler, LiveSession, setup_message, strip_wav, synthesize
from van_dj.config import Settings
from van_dj.live import AiController
from van_dj.robot.mock import MockRobot
from van_dj.server import create_app
from van_dj.streams import HallOut, Resampler, RobotLive


def tone(rate: int, seconds: float, freq: float = 440.0) -> bytes:
    t = np.arange(int(rate * seconds)) / rate
    return (np.sin(2 * np.pi * freq * t) * 12000).astype("<i2").tobytes()


def dominant(pcm: bytes, rate: int) -> float:
    x = np.frombuffer(pcm, "<i2").astype(float)
    spectrum = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    return np.fft.rfftfreq(len(x), 1 / rate)[spectrum.argmax()]


# ---------------------------------------------------------------- streams
def test_resampler_streaming_matches_rate_and_pitch():
    source = tone(24000, 1.0)
    whole = Resampler(24000, 16000).process(source)
    r = Resampler(24000, 16000)
    chunked = b"".join(r.process(source[i:i + 962]) for i in range(0, len(source), 962))  # odd chunk sizes
    assert abs(len(whole) // 2 - 16000) <= 2
    assert abs(len(chunked) - len(whole)) <= 4
    assert dominant(chunked, 16000) == pytest.approx(440, abs=3)
    assert Resampler(16000, 16000).process(source) == source


async def test_robot_live_posts_in_chunks_and_ends():
    robot = MockRobot(motion_enabled=False, tested_gestures=frozenset())
    calls = []
    original = robot.speak_live

    async def spy(item_id, pcm, end):
        calls.append((item_id, len(pcm), end))
        await original(item_id, pcm, end)

    robot.speak_live = spy
    live = RobotLive(robot, 24000, "ai", lambda message: asyncio.sleep(0))
    for _ in range(5):
        await live.write(tone(24000, 0.1))
    await live.end()
    assert calls[-1][2] is True and all(not end for _, _, end in calls[:-1])
    assert len({item for item, _, _ in calls}) == 1
    assert sum(n for _, n, _ in calls) == pytest.approx(16000, abs=200)  # 0.5 s at 16 kHz
    assert live.busy


# ---------------------------------------------------------------- Gemini Live session
class FakeSocket:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.got_audio = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, text):
        self.sent.append(json.loads(text))
        if "realtimeInput" in self.sent[-1]:
            self.got_audio.set()

    async def recv(self):
        return json.dumps(self.replies.pop(0))

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.got_audio.wait()  # answer only after the mic sent something
        if not self.replies:
            await asyncio.sleep(3600)
        return json.dumps(self.replies.pop(0))


class Recorder(LiveHandler):
    def __init__(self):
        self.events = []
        self.done = asyncio.Event()

    async def on_audio(self, pcm24):
        self.events.append(("audio", len(pcm24)))

    async def on_interrupted(self):
        self.events.append(("interrupted",))

    async def on_turn_complete(self):
        self.events.append(("turn",))
        self.done.set()

    async def on_text(self, who, text):
        self.events.append(("text", who, text))

    async def on_status(self, status, detail=""):
        self.events.append(("status", status))


def audio_part(pcm: bytes) -> dict:
    return {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(pcm).decode()}}


def test_setup_message():
    setup = setup_message(AiConfig("k", voice="Kore", instructions="Ты Ван"), handle="h1")["setup"]
    assert setup["model"] == "models/gemini-live-1"
    assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Kore"
    assert setup["systemInstruction"]["parts"][0]["text"] == "Ты Ван"
    assert setup["sessionResumption"] == {"handle": "h1"}
    assert "k" not in json.dumps(setup_message(AiConfig("secret-key")))


async def test_live_session_round_trip():
    pcm = tone(24000, 0.1)
    socket = FakeSocket([
        {"setupComplete": {}},
        {"serverContent": {"inputTranscription": {"text": "Привет, Ван"}}},
        {"sessionResumptionUpdate": {"newHandle": "abc", "resumable": True}},
        {"serverContent": {"modelTurn": {"parts": [audio_part(pcm)]}, "outputTranscription": {"text": "Привет!"}}},
        {"serverContent": {"turnComplete": True}},
    ])
    urls = []

    def connector(url, **kwargs):
        urls.append((url, kwargs["additional_headers"]))
        return socket

    handler = Recorder()
    session = LiveSession(AiConfig("KEY"), handler, connector=connector, url="wss://fake")
    session.start()
    await session.send_audio(b"\x01\x00" * 320)
    await asyncio.wait_for(handler.done.wait(), 2)
    await session.close()
    assert urls == [("wss://fake", {"x-goog-api-key": "KEY"})]
    assert "setup" in socket.sent[0]
    audio = socket.sent[1]["realtimeInput"]["audio"]
    assert audio["mimeType"] == "audio/pcm;rate=16000" and base64.b64decode(audio["data"]) == b"\x01\x00" * 320
    assert ("status", "listening") in handler.events
    assert ("text", "hall", "Привет, Ван") in handler.events
    assert ("audio", len(pcm)) in handler.events and ("text", "van", "Привет!") in handler.events
    assert handler.events[-1] == ("turn",)
    assert session.handle == "abc"


async def test_live_session_refused_handshake_is_an_error():
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    def connector(url, **kwargs):
        raise InvalidStatus(Response(403, "Forbidden", Headers(), b"API key not valid"))

    handler = Recorder()
    session = LiveSession(AiConfig("KEY"), handler, connector=connector, url="wss://fake")
    session.start()
    await asyncio.wait_for(session.task, 2)
    assert handler.events[-1] == ("status", "error")


async def test_live_session_rejected_setup_is_an_error():
    handler = Recorder()
    socket = FakeSocket([{"error": {"message": "bad model"}}])
    session = LiveSession(AiConfig("KEY"), handler, connector=lambda url, **kw: socket, url="wss://fake")
    session.start()
    await asyncio.wait_for(session.task, 2)
    assert handler.events[-1] == ("status", "error")


# ---------------------------------------------------------------- TTS
def wav_bytes(pcm: bytes, rate: int) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(pcm)
    return out.getvalue()


@pytest.mark.parametrize("wrap", [False, True])
async def test_synthesize(wrap):
    pcm = tone(24000, 0.2)
    payload = wav_bytes(pcm, 24000) if wrap else pcm
    seen = {}

    def reply(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers["x-goog-api-key"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"steps": [{"content": [
            {"type": "audio", "mime_type": "audio/l16", "data": base64.b64encode(payload).decode()}]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        out = await synthesize(AiConfig("KEY", voice="Charon"), "Привет", client=client)
    assert out == pcm
    assert seen["key"] == "KEY"
    assert seen["body"]["input"][0]["content"][0]["text"] == "Привет"
    assert seen["body"]["generation_config"]["speech_config"][0]["voice"] == "Charon"


async def test_synthesize_errors():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403, text="denied"))) as c:
        with pytest.raises(AiError, match="403"):
            await synthesize(AiConfig("KEY"), "Привет", client=c)
    with pytest.raises(AiError):
        await synthesize(AiConfig("KEY"), "   ")
    assert strip_wav(b"RIFF\x00\x00\x00\x00WAVEjunk") == b""


# ---------------------------------------------------------------- controller: routing and echo blocking
class FakeSession:
    instances = []

    def __init__(self, config, handler):
        self.config, self.handler = config, handler
        self.audio = []
        self.closed = False
        FakeSession.instances.append(self)

    def start(self):
        pass

    async def send_audio(self, pcm):
        self.audio.append(pcm)

    async def close(self):
        self.closed = True


async def test_controller_routes_and_blocks_echo():
    robot = MockRobot(motion_enabled=False, tested_gestures=frozenset())
    hall = HallOut()
    sent = []
    ai = AiController(robot, hall, lambda m: asyncio.sleep(0, sent.append(m)), FakeSession)
    await ai.start(AiConfig("k"), "robot", "hall", echo=True)
    session = ai.session
    await ai.feed("laptop", b"\x05\x00" * 10)      # not the chosen source
    await ai.feed("robot", b"\x05\x00" * 10)
    assert session.audio == [b"\x05\x00" * 10]

    await ai.on_audio(tone(24000, 0.5))           # Van answers in the hall: the mic is gated
    await ai.feed("robot", b"\x05\x00" * 10)
    assert session.audio[-1] == bytes(20)

    await ai.on_interrupted()                     # barge-in clears the gate and flushes the hall
    await ai.feed("robot", b"\x05\x00" * 10)
    assert session.audio[-1] == b"\x05\x00" * 10

    ai.configure(output="robot")
    await ai.on_audio(tone(24000, 0.3))
    await ai.on_turn_complete()
    assert robot.speaking and robot.speaking["kind"] == "live"
    ai.configure(echo=False)
    await ai.feed("robot", b"\x05\x00" * 10)
    assert session.audio[-1] == b"\x05\x00" * 10

    await ai.stop()
    assert session.closed and ai.public()["status"] == "off"
    assert {"type": "ai_turn"} in sent


# ---------------------------------------------------------------- panel endpoints
@pytest.fixture
def ai_client(media):
    root, show = media

    def make(key="KEY"):
        FakeSession.instances.clear()
        settings = replace(Settings(show_file=show, media_dir=root, open_browser=False), gemini_api_key=key)
        robot = MockRobot(motion_enabled=False, tested_gestures=frozenset())

        async def fake_tts(config, text):
            assert config.api_key == key
            return tone(24000, 0.5)

        return TestClient(create_app(settings, robot, session_factory=FakeSession, tts=fake_tts)), robot

    return make


def test_ai_needs_a_key(ai_client):
    client, _ = ai_client(key="")
    with client:
        assert client.get("/api/config").json()["settings"]["ai_ready"] is False
        reply = client.post("/api/ai", json={"on": True})
        assert reply.status_code == 409 and "ключа" in reply.json()["error"]
        assert client.post("/api/manual", json={"text": "Привет"}).status_code == 409


def test_live_ai_with_laptop_mic_and_operator(ai_client):
    client, robot = ai_client()
    with client, client.websocket_connect("/api/audio") as audio_ws:
        reply = client.post("/api/ai", json={"on": True, "source": "laptop", "output": "hall"})
        assert reply.status_code == 200 and reply.json()["status"] == "connecting"
        session = FakeSession.instances[-1]
        assert "Ван" in session.config.instructions
        audio_ws.send_bytes(b"\x07\x00" * 320)
        deadline = time.monotonic() + 2
        while not session.audio and time.monotonic() < deadline:
            time.sleep(0.01)
        assert session.audio == [b"\x07\x00" * 320]

        # operator: the laptop mic goes to the robot speaker
        audio_ws.send_text(json.dumps({"type": "operator", "on": True}))
        audio_ws.send_bytes(b"\x07\x00" * 3200)
        deadline = time.monotonic() + 2
        while not robot.speaking and time.monotonic() < deadline:
            time.sleep(0.01)
        assert robot.speaking and robot.speaking["id"].startswith("op-")

        assert client.post("/api/ai", json={"on": False}).json()["status"] == "off"
        assert session.closed


def test_manual_to_hall_and_robot(ai_client):
    client, robot = ai_client()
    with client:
        assert client.post("/api/manual", json={"text": "Привет", "output": "hall"}).status_code == 400  # no tab
        with client.websocket_connect("/api/audio") as audio_ws:
            reply = client.post("/api/manual", json={"text": "Привет", "output": "hall"})
            assert reply.status_code == 200 and reply.json()["seconds"] == pytest.approx(0.5)
            data = audio_ws.receive_bytes()
            assert data[0] == 2 and len(data) == 1 + 24000
        reply = client.post("/api/manual", json={"text": "Привет", "output": "robot"})
        assert reply.status_code == 200
        assert robot.speaking["id"] == reply.json()["id"]
        assert robot.speaking["seconds"] == pytest.approx(0.5, abs=0.01)
