"""The panel's web server on the laptop: the VAN DJ page, the show, media files and robot commands."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import audio
from .ai import DEFAULT_INSTRUCTIONS, OUTPUT_RATE, AiConfig, AiError, LiveSession, synthesize
from .config import PROJECT_ROOT, Settings, read_env_file
from .live import AiController, Operator
from .robot import RobotError, RobotLink, make_link
from .show import Show, ShowError, load_show
from .streams import HallOut, Resampler

log = logging.getLogger("van_dj")
WEB = Path(__file__).resolve().parent / "web"
RELEASE_ARM = 99


class Panel:
    def __init__(self, settings: Settings, link: RobotLink, session_factory=LiveSession, tts=synthesize):
        self.settings = settings
        self.link = link
        self.show: Show | None = None
        self.show_error: str | None = None
        self.sockets: set[WebSocket] = set()
        self.mic_task: asyncio.Task | None = None
        self.mic_error: str | None = None
        self.hall = HallOut()
        self.ai = AiController(link, self.hall, self.broadcast, session_factory)
        self.operator = Operator(link, self.broadcast)
        self.tts = tts
        self.reload()

    def ai_config(self) -> AiConfig:
        s = self.settings
        if s.ai_provider != "gemini":
            raise AiError("OpenAI пока не подключён: AI_PROVIDER=gemini в .env")
        if not s.gemini_api_key:
            raise AiError("нет ключа Gemini: python -m van_dj keys")
        show = self.show
        return AiConfig(api_key=s.gemini_api_key, live_model=s.gemini_live_model, tts_model=s.gemini_tts_model,
                        voice=s.gemini_voice, language=s.gemini_language,
                        instructions=(show.ai_instructions if show and show.ai_instructions else DEFAULT_INSTRUCTIONS),
                        tts_style=show.ai_tts_style if show else "",
                        voicevan=s.voicevan_config())

    def reload(self) -> None:
        try:
            self.show = load_show(self.settings.show_file, self.settings.media_dir)
            self.show_error = None
        except ShowError as error:
            self.show_error = str(error)
            log.error("show: %s", error)

    async def broadcast(self, message: dict) -> None:
        text = json.dumps(message, ensure_ascii=False)
        for socket in list(self.sockets):
            try:
                await socket.send_text(text)
            except Exception:  # a closed tab
                self.sockets.discard(socket)

    async def mic_loop(self) -> None:
        self.mic_error = None
        pending = bytearray()
        env_gain = os.environ.get("ROBOT_MIC_GAIN") or read_env_file(PROJECT_ROOT / ".env").get("ROBOT_MIC_GAIN", "2.5")
        mic_gain = max(1.0, min(10.0, float(env_gain)))
        conditioner = audio.MicConditioner(gain=mic_gain)
        try:
            async for frame in self.link.mic_frames():
                boosted = conditioner.process(frame) if frame else b""
                # an empty frame = the robot mic is muted while Van speaks: the AI hears 20 ms of silence
                await self.ai.feed("robot", boosted or bytes(640))
                pending.extend(boosted)
                if len(pending) >= 3200 or not frame:  # ~100 ms, or the robot mic is silent
                    await self.broadcast({"type": "mic", "level": audio.level(bytes(pending)), "silent": not frame})
                    pending.clear()
        except asyncio.CancelledError:
            raise
        except RobotError as error:
            self.mic_error = str(error)
        except Exception as error:
            self.mic_error = f"микрофон: {type(error).__name__}"
        await self.broadcast({"type": "mic", "level": 0.0, "off": True, "error": self.mic_error})

    async def set_mic(self, on: bool) -> None:
        if on and (self.mic_task is None or self.mic_task.done()):
            self.mic_task = asyncio.create_task(self.mic_loop())
        elif not on and self.mic_task is not None:
            self.mic_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.mic_task
            self.mic_task = None


def create_app(settings: Settings, link: RobotLink | None = None, *, session_factory=LiveSession,
               tts=synthesize) -> FastAPI:
    panel = Panel(settings, link or make_link(settings), session_factory, tts)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        await panel.link.start()
        pusher = asyncio.create_task(push_state())
        try:
            yield
        finally:
            pusher.cancel()
            await panel.ai.stop()
            await panel.operator.set(False)
            await panel.set_mic(False)
            await panel.link.close()

    async def push_state() -> None:
        while True:
            await asyncio.sleep(0.5)
            if panel.sockets:
                state = await panel.link.state()
                await panel.broadcast({"type": "state", "robot": state,
                                       "mic": {"on": panel.mic_task is not None and not panel.mic_task.done(),
                                               "error": panel.mic_error},
                                       "ai": panel.ai.public(), "operator": panel.operator.stream is not None})

    app = FastAPI(title="VAN DJ", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.panel = panel
    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.exception_handler(RobotError)
    async def robot_error(_request: Request, error: RobotError):
        return JSONResponse({"error": str(error)}, status_code=409)

    @app.exception_handler(ShowError)
    async def show_error(_request: Request, error: ShowError):
        return JSONResponse({"error": str(error)}, status_code=400)

    @app.exception_handler(AiError)
    async def ai_error(_request: Request, error: AiError):
        return JSONResponse({"error": f"ИИ: {error}"}, status_code=409)

    @app.exception_handler(audio.AudioError)
    async def audio_error(_request: Request, error: audio.AudioError):
        return JSONResponse({"error": f"аудио: {error}"}, status_code=400)

    @app.get("/")
    async def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/config")
    async def config():
        return {"settings": settings.public(), "show": panel.show.public() if panel.show else None,
                "show_error": panel.show_error}

    @app.post("/api/show/reload")
    async def reload_show():
        panel.reload()
        return await config()

    @app.get("/media/{name:path}")
    async def media(name: str):
        root = settings.media_dir.resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    @app.get("/api/state")
    async def state():
        return await panel.link.state()

    @app.websocket("/api/events")
    async def events(socket: WebSocket):
        await socket.accept()
        panel.sockets.add(socket)
        try:
            while True:
                await socket.receive_text()  # keep-alive pings from the page
        except WebSocketDisconnect:
            pass
        finally:
            panel.sockets.discard(socket)

    def show_or_fail() -> Show:
        if panel.show is None:
            raise ShowError(panel.show_error or "сценарий не загружен")
        return panel.show

    @app.post("/api/robot/play")
    async def play(body: dict):
        kind = body.get("kind")
        if kind not in ("cue", "reaction"):
            raise ShowError("kind: cue или reaction")
        clip = show_or_fail().clip(kind, int(body.get("index", -1)))
        if not clip.exists or clip.path is None:
            raise ShowError(f"нет файла {clip.file or '(не указан)'}")
        pcm = await asyncio.to_thread(audio.robot_pcm, clip.path)
        offset = max(0.0, float(body.get("offset") or 0.0))
        start = min(len(pcm), int(offset * audio.ROBOT_RATE) * 2)
        pcm = pcm[start:]
        if not pcm:
            raise ShowError("смещение за концом файла")
        item_id = f"{kind}{int(body['index'])}-{int(time.time() * 1000)}"
        await panel.link.speak_clip(item_id, pcm)
        panel.ai.hold(len(pcm) / (2.0 * audio.ROBOT_RATE))
        return {"id": item_id, "seconds": len(pcm) / (2.0 * audio.ROBOT_RATE)}

    @app.post("/api/robot/live")
    async def live(request: Request, id: str, end: bool = False):
        pcm = await request.body()
        if len(pcm) % 2 or len(pcm) > 1 << 20:
            raise ShowError("PCM16 моно 16 кГц, до 1 МБ за запрос")
        await panel.link.speak_live(id, pcm, end)
        return {"id": id}

    @app.post("/api/robot/stop")
    async def stop():
        await panel.link.stop_speech()
        return {"stopped": True}

    @app.post("/api/robot/volume")
    async def volume(body: dict):
        value = int(body.get("volume", -1))
        if not 0 <= value <= 100:
            raise ShowError("громкость 0..100")
        await panel.link.set_volume(value)
        return {"volume": value}

    @app.post("/api/robot/gesture")
    async def gesture(body: dict):
        show = show_or_fail()
        match = next((g for g in show.gestures if g["key"] == body.get("key")), None)
        if match is None:
            raise ShowError("нет такого жеста")
        action_id = RELEASE_ARM if body.get("release") else match["action_id"]
        if not settings.motion_enabled:
            raise RobotError("движения выключены: ROBOT_MOTION_ENABLED=0 в .env")
        if action_id != RELEASE_ARM and action_id not in settings.tested_gestures:
            raise RobotError(f"жест {action_id} не проверен: добавьте его в ROBOT_TESTED_GESTURES после проверки")
        await panel.link.gesture(action_id)
        return {"id": action_id}

    @app.post("/api/robot/mic")
    async def mic(body: dict):
        await panel.set_mic(bool(body.get("on")))
        return {"on": bool(body.get("on"))}

    # ---------------------------------------------------------------- LIVE AI, operator, MANUAL
    @app.websocket("/api/audio")
    async def audio_socket(socket: WebSocket):
        """Binary in: laptop microphone, PCM16 mono 16 kHz. Binary out: hall audio (see HallOut). Text: control."""
        await socket.accept()
        panel.hall.sockets.add(socket)
        try:
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                data = message.get("bytes")
                if data:
                    data = data[: len(data) - len(data) % 2]
                    if panel.operator.stream is not None:
                        await panel.operator.feed(data)
                        panel.ai.hold(0.5)  # the robot mic hears the operator through the robot speaker
                    await panel.ai.feed("laptop", data)
                elif message.get("text"):
                    try:
                        control = json.loads(message["text"])
                    except ValueError:
                        continue
                    if control.get("type") == "operator":
                        await panel.operator.set(bool(control.get("on")))
                    elif control.get("type") == "busy":  # a cue or a reaction is playing in the hall
                        panel.ai.browser_busy = bool(control.get("on"))
        except WebSocketDisconnect:
            pass
        finally:
            panel.hall.sockets.discard(socket)
            if not panel.hall.sockets:
                panel.ai.browser_busy = False
                await panel.operator.set(False)

    @app.post("/api/ai")
    async def ai(body: dict):
        if not body.get("on"):
            await panel.ai.stop()
            await panel.set_mic(False)
            return panel.ai.public()
        source = body.get("source", "robot")
        output = body.get("output", "hall")
        if source not in ("robot", "laptop") or output not in ("hall", "robot"):
            raise ShowError("source: robot|laptop, output: hall|robot")
        config = panel.ai_config()
        await panel.set_mic(source == "robot")
        await panel.ai.start(config, source, output, bool(body.get("echo", True)))
        return panel.ai.public()

    @app.post("/api/ai/config")
    async def ai_settings(body: dict):
        panel.ai.configure(output=body.get("output"), echo=body.get("echo"))
        return panel.ai.public()

    @app.post("/api/ai/cancel")
    async def ai_cancel():
        await panel.ai.cancel_answer()
        return panel.ai.public()

    @app.post("/api/manual")
    async def manual(body: dict):
        text = str(body.get("text") or "").strip()
        output = body.get("output", "hall")
        if not text or len(text) > 2000:
            raise ShowError("текст: от 1 до 2000 символов")
        if output not in ("hall", "robot"):
            raise ShowError("output: hall|robot")
        pcm = await panel.tts(panel.ai_config(), text)
        seconds = len(pcm) / (2.0 * OUTPUT_RATE)
        if output == "robot":
            item_id = f"manual-{int(time.time() * 1000)}"
            await panel.link.speak_clip(item_id, Resampler(OUTPUT_RATE, audio.ROBOT_RATE).process(pcm))
        else:
            if not panel.hall.sockets:
                raise ShowError("панель не подключена к звуку зала — обновите страницу")
            item_id = None
            await panel.hall.play(pcm, OUTPUT_RATE)
        panel.ai.hold(seconds)
        return {"id": item_id, "seconds": seconds, "output": output}

    @app.get("/api/robot/camera.mjpg")
    async def camera():
        frames = panel.link.camera_frames()
        try:
            first = await anext(frames)
        except StopAsyncIteration:
            raise RobotError("камера не прислала кадров") from None

        async def body():
            frame = first
            try:
                while True:
                    if frame:
                        yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                               + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
                    frame = await anext(frames)
            except (StopAsyncIteration, RobotError):
                return
            finally:
                await frames.aclose()

        return StreamingResponse(body(), media_type="multipart/x-mixed-replace; boundary=frame",
                                 headers={"Cache-Control": "no-store"})

    return app
