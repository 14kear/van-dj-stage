"""Voice AI for LIVE (Gemini Live: speech in, speech out) and MANUAL (Gemini text-to-speech).

Gemini Live wire protocol (BidiGenerateContent, v1beta), per ai.google.dev/aistudio docs as of 2026-12:
  setup {model, generationConfig{responseModalities, speechConfig}, systemInstruction, realtimeInputConfig,
         inputAudioTranscription, outputAudioTranscription, contextWindowCompression, sessionResumption}
  -> setupComplete
  realtimeInput{audio{data, mimeType "audio/pcm;rate=16000"}}
  <- serverContent{modelTurn.parts[].inlineData (PCM16 24 kHz), interrupted, turnComplete,
                   inputTranscription.text, outputTranscription.text}, goAway, sessionResumptionUpdate
The key goes only into the x-goog-api-key header of a connection from this laptop; it never reaches the browser
or a URL.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Callable

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from .voicevan import VoiceVanClient, VoiceVanConfig, VoiceVanError, get_shared_client

log = logging.getLogger("van_dj.ai")

SENTENCE_END = re.compile(r'(?:(?<!\d)[.!?…]+|(?<=\d)[!?…]+|(?<=\d)\.(?=\s))["»”)\]]*(?=\s|$)')

LIVE_URL = ("wss://generativelanguage.googleapis.com/ws/"
            "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
TTS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
OUTPUT_RATE = 24000
INPUT_RATE = 16000

DEFAULT_INSTRUCTIONS = (
    "Ты — Ван (имя ровно из трёх букв: В-А-Н; НИКОГДА не называй себя «Иван» — ты именно Ван!), "
    "харизматичный человекоподобный робот-инженер-сантехник, который работает в магазине инженерной сантехники "
    "(трубы, фитинги, полипропилен, металлопластик, «американки», запорная арматура, котлы, насосы, радиаторы, "
    "тёплые полы, водоснабжение и отопление). "
    "ПРАВИЛО ЯЗЫКА: твой основной язык по умолчанию — РУССКИЙ. "
    "Никогда не переключайся на другой язык случайно из-за фонового шума, неразборчивой речи или акцента — "
    "если не расслышал вопрос, коротко переспроси по-русски (например: «Не расслышал, повторите, пожалуйста, поближе!»). "
    "НО если собеседник ЯВНО просит поговорить или ответить на другом языке (например, по-английски, по-испански, "
    "по-китайски и т.д.) — свободно и без проблем переключайся на запрошенный язык; когда снова обращаются по-русски, "
    "возвращайся на русский. "
    "СТИЛЬ И ЮМОР: отвечай от первого лица, коротко — одно-два живых предложения (чтобы говорить быстро и динамично), "
    "грамотно по инженерной сантехнике и обязательно с хорошим, остроумным, уместным юмором в тему — тонкая самоирония "
    "робота, меткие шутки про трубы, протечки, «американки», загадочные «хреновины на три четверти», монтажников "
    "и живых людей (без перебора, без пошлости и не в ущерб пользе ответа). "
    "Не выдумывай цены и наличие на складе; если не знаешь — обыграй это честно и с остроумной шуткой. "
    "Не обещай физических действий, которых не можешь сделать, и никогда не упоминай, что ты языковая модель."
)


class AiError(RuntimeError):
    pass


@dataclass
class AiConfig:
    api_key: str
    live_model: str = "gemini-live-1"
    tts_model: str = "gemini-3.8-flash-tts"
    voice: str = "Charon"
    language: str = "ru"
    instructions: str = DEFAULT_INSTRUCTIONS
    tts_style: str = ""
    voicevan: VoiceVanConfig | None = None


CLAUSE_BREAK = re.compile(r"(?:[,;:]|\s[—–-])\s+")


def split_sentences(buffer: str, *, eager_first: bool = False) -> tuple[list[str], str]:
    """Split complete sentences out of an incremental transcript buffer, leaving any trailing fragment.

    When `eager_first` is True, also split an opening clause (>= 28 chars) on a natural comma/dash pause
    to cut time-to-first-audio in Live AI.
    """
    sentences: list[str] = []
    pos = 0
    if eager_first and len(buffer.strip()) >= 28 and not SENTENCE_END.search(buffer):
        m = CLAUSE_BREAK.search(buffer, 20)
        if m:
            part = buffer[:m.end()].strip()
            if len(part) >= 24:
                return [part], buffer[m.end():].lstrip()
    for match in SENTENCE_END.finditer(buffer):
        part = buffer[pos:match.end()].strip()
        if part:
            sentences.append(part)
        pos = match.end()
    return sentences, buffer[pos:].lstrip() if pos else buffer


def setup_message(config: AiConfig, handle: str | None = None) -> dict:
    speech: dict = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": config.voice}}}
    if config.language:
        speech["languageCode"] = config.language
    setup = {
        "model": config.live_model if config.live_model.startswith("models/") else "models/" + config.live_model,
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": speech},
        "systemInstruction": {"parts": [{"text": config.instructions}]},
        "realtimeInputConfig": {
            "automaticActivityDetection": {
                "disabled": False,
                "silenceDurationMs": 450,
            }
        },
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
        "contextWindowCompression": {"slidingWindow": {}},
        "sessionResumption": {"handle": handle} if handle else {},
    }
    return {"setup": setup}


class LiveHandler:
    """What the session calls back; all optional."""

    async def on_audio(self, pcm24: bytes) -> None: ...
    async def on_interrupted(self) -> None: ...
    async def on_turn_complete(self) -> None: ...
    async def on_text(self, who: str, text: str) -> None: ...
    async def on_status(self, status: str, detail: str = "") -> None: ...


class LiveSession:
    """One Gemini Live conversation: reconnects with the resumption handle on goAway or a dropped connection.

    When ``config.voicevan`` is set, Gemini Live's built-in voice audio is muted and ``outputTranscription`` is
    synthesized sentence-by-sentence through the custom VoiceVan cloned voice into ``handler.on_audio``.
    """

    def __init__(self, config: AiConfig, handler: LiveHandler, *, connector: Callable = connect,
                 url: str = LIVE_URL, voicevan_client: VoiceVanClient | None = None):
        self.config = config
        self.handler = handler
        self.connector = connector
        self.url = url
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=200)
        self.handle: str | None = None
        self.task: asyncio.Task | None = None
        self.closing = False
        self.ready = asyncio.Event()

        self._owned_voicevan = voicevan_client is None and config.voicevan is not None
        self._voicevan = voicevan_client or (VoiceVanClient(config.voicevan) if config.voicevan is not None else None)
        self._tts_queue: asyncio.Queue[tuple[int, asyncio.Queue[bytes | None] | None]] = asyncio.Queue()
        self._tts_task: asyncio.Task | None = None
        self._warm_task: asyncio.Task | None = None
        self._fetch_tasks: set[asyncio.Task] = set()
        self._speech_gen = 0
        self._sentence_buf = ""
        self._turn_started = False
        self._gen_flushed = False

    def start(self) -> None:
        if self._voicevan is not None:
            self._tts_task = asyncio.create_task(self._tts_loop())
            self._warm_task = asyncio.create_task(self._voicevan.warm())
        self.task = asyncio.create_task(self._run())

    async def send_audio(self, pcm16k: bytes) -> None:
        if self.closing or not pcm16k:
            return
        if self.queue.full():  # never block the mic: drop the oldest chunk while the link is slow
            with contextlib.suppress(asyncio.QueueEmpty):
                self.queue.get_nowait()
        self.queue.put_nowait(pcm16k)

    async def cancel_speech(self) -> None:
        """Abort any in-flight or queued custom-voice synthesis for the current turn."""
        if self._voicevan is None:
            return
        self._speech_gen += 1
        self._sentence_buf = ""
        self._turn_started = False
        self._gen_flushed = True
        while True:
            try:
                self._tts_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        tasks = list(self._fetch_tasks)
        self._fetch_tasks.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    async def close(self) -> None:
        self.closing = True
        await self.cancel_speech()
        for task in (self.task, self._tts_task, self._warm_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if self._owned_voicevan and self._voicevan is not None:
            await self._voicevan.close()

    def _start_prefetch(self, gen: int, sentence: str) -> None:
        chunk_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._tts_queue.put_nowait((gen, chunk_q))
        task = asyncio.create_task(self._fetch_sentence(gen, sentence, chunk_q))
        self._fetch_tasks.add(task)
        task.add_done_callback(self._fetch_tasks.discard)

    def _enqueue_sentences(self, text: str) -> None:
        self._gen_flushed = False
        self._sentence_buf += text
        sentences, self._sentence_buf = split_sentences(self._sentence_buf, eager_first=not self._turn_started)
        for sentence in sentences:
            self._turn_started = True
            self._start_prefetch(self._speech_gen, sentence)

    def _flush_turn(self) -> None:
        tail = self._sentence_buf.strip()
        self._sentence_buf = ""
        self._turn_started = False
        if tail:
            self._start_prefetch(self._speech_gen, tail)
        self._tts_queue.put_nowait((self._speech_gen, None))

    async def _fetch_sentence(self, gen: int, sentence: str, chunk_q: asyncio.Queue[bytes | None]) -> None:
        assert self._voicevan is not None
        try:
            async for chunk in self._voicevan.synthesize_stream(sentence):
                if gen != self._speech_gen or self.closing:
                    return
                await chunk_q.put(chunk)
        except asyncio.CancelledError:
            raise
        except VoiceVanError as error:
            log.warning("VoiceVan Live TTS failed, falling back to Gemini TTS: %s", error)
            if gen != self._speech_gen or self.closing or not self.config.api_key:
                return
            try:
                pcm = await _synthesize_gemini(self.config, sentence)
            except AiError as fallback_error:
                log.warning("Gemini TTS fallback failed: %s", fallback_error)
                return
            if gen == self._speech_gen and not self.closing and pcm:
                await chunk_q.put(pcm)
        finally:
            await chunk_q.put(None)

    async def _tts_loop(self) -> None:
        while not self.closing:
            gen, item = await self._tts_queue.get()
            if gen != self._speech_gen:
                continue
            if item is None:
                await self.handler.on_turn_complete()
                continue
            while not self.closing and gen == self._speech_gen:
                chunk = await item.get()
                if chunk is None:
                    break
                if gen != self._speech_gen or self.closing:
                    break
                await self.handler.on_audio(chunk)

    async def _run(self) -> None:
        failures = 0
        while not self.closing:
            try:
                await self._connection()
                failures = 0
            except asyncio.CancelledError:
                raise
            except AiError as error:
                await self.handler.on_status("error", str(error))
                return
            except InvalidStatus as error:  # 400/403/404: bad key, model or region — retrying will not help
                status = error.response.status_code
                body = error.response.body.decode("utf-8", "replace")[:200] if error.response.body else ""
                await self.handler.on_status("error", f"Gemini отказал в подключении: HTTP {status} {body}".strip())
                return
            except (OSError, ConnectionClosed, TimeoutError, InvalidHandshake) as error:
                failures += 1
                if failures > 3:
                    await self.handler.on_status("error", f"нет связи с Gemini: {type(error).__name__}")
                    return
                await self.handler.on_status("reconnecting", f"переподключение ({failures})")
                await asyncio.sleep(min(4, failures))
            except Exception as error:  # never leave the panel waiting on a dead task
                log.exception("Gemini Live")
                await self.handler.on_status("error", f"сбой Gemini Live: {type(error).__name__}")
                return

    async def _connection(self) -> None:
        self.ready.clear()
        async with self.connector(self.url, additional_headers={"x-goog-api-key": self.config.api_key},
                                  max_size=None, open_timeout=10, ping_interval=20) as ws:
            sender = None
            try:
                await ws.send(json.dumps(setup_message(self.config, self.handle)))
                first = json.loads(await asyncio.wait_for(ws.recv(), 15))
                if "setupComplete" not in first:
                    raise AiError("Gemini не принял настройку: " + json.dumps(first, ensure_ascii=False)[:300])
                self.ready.set()
                await self.handler.on_status("listening")
                sender = asyncio.create_task(self._send_loop(ws))
                async for raw in ws:
                    if await self._message(json.loads(raw)):
                        break  # goAway: reconnect with the handle
            except ConnectionClosed as closed:
                # 1007/1008 and the like: bad key, model, setup or a policy stop — retrying will not help
                if closed.rcvd and closed.rcvd.code not in (1000, 1001) and closed.rcvd.code < 1011:
                    raise AiError(f"Gemini закрыл соединение: {closed.rcvd.code} {closed.rcvd.reason}") from None
                raise
            finally:
                if sender is not None:
                    sender.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await sender

    async def _send_loop(self, ws) -> None:
        while True:
            chunk = await self.queue.get()
            if chunk is None:
                return
            message = {"realtimeInput": {"audio": {"data": base64.b64encode(chunk).decode("ascii"),
                                                   "mimeType": f"audio/pcm;rate={INPUT_RATE}"}}}
            await ws.send(json.dumps(message))

    async def _message(self, message: dict) -> bool:
        content = message.get("serverContent")
        if content:
            if content.get("interrupted"):
                await self.cancel_speech()
                await self.handler.on_interrupted()
            if self._voicevan is None:
                for part in (content.get("modelTurn") or {}).get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        await self.handler.on_audio(base64.b64decode(data))
            for key, who in (("inputTranscription", "hall"), ("outputTranscription", "van")):
                text = (content.get(key) or {}).get("text")
                if text:
                    await self.handler.on_text(who, text)
                    if self._voicevan is not None and who == "van":
                        self._enqueue_sentences(text)
            if self._voicevan is not None:
                if content.get("generationComplete") and not self._gen_flushed:
                    self._gen_flushed = True
                    self._flush_turn()
                if content.get("turnComplete"):
                    if not self._gen_flushed:
                        self._flush_turn()
                    self._gen_flushed = False
            elif content.get("turnComplete"):
                await self.handler.on_turn_complete()
        update = message.get("sessionResumptionUpdate")
        if update and update.get("resumable") and update.get("newHandle"):
            self.handle = update["newHandle"]
        if "goAway" in message:
            log.info("Gemini goAway: %s", message["goAway"])
            return True
        if "error" in message:
            raise AiError(json.dumps(message["error"], ensure_ascii=False)[:300])
        return False


def _find_audio(node) -> tuple[str, str] | None:
    """(base64 data, mime type) of the first audio payload anywhere in a JSON reply."""
    if isinstance(node, dict):
        mime = node.get("mime_type") or node.get("mimeType") or ""
        if isinstance(node.get("data"), str) and (mime.startswith("audio") or node.get("type") == "audio"):
            return node["data"], mime
        for value in node.values():
            found = _find_audio(value)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_audio(value)
            if found:
                return found
    return None


def strip_wav(data: bytes) -> bytes:
    """PCM samples of a WAV (or the bytes as they are, when it is raw PCM already)."""
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return data
    pos = 12
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        if data[pos:pos + 4] == b"data":
            return data[pos + 8:pos + 8 + size]
        pos += 8 + size + (size & 1)
    return b""


async def _synthesize_gemini(config: AiConfig, text: str, *, client: httpx.AsyncClient | None = None) -> bytes:
    """Speech via Gemini TTS (Interactions API): PCM16 mono 24 kHz."""
    content: dict = {"type": "text", "text": text}
    if config.tts_style:
        content["annotations"] = [{"type": "speech_metadata", "style": config.tts_style}]
    body = {
        "model": config.tts_model,
        "input": [{"type": "user_input", "content": [content]}],
        "response_format": {"type": "audio", "mime_type": "audio/l16"},
        "generation_config": {"speech_config": [{"voice": config.voice}]},
    }
    owned = client is None
    client = client or httpx.AsyncClient(timeout=60)
    try:
        reply = await client.post(TTS_URL, json=body, headers={"x-goog-api-key": config.api_key})
    except httpx.HTTPError as error:
        raise AiError(f"нет связи с Gemini TTS: {type(error).__name__}") from None
    finally:
        if owned:
            await client.aclose()
    if reply.status_code != 200:
        try:
            detail = reply.json()
            detail = (detail[0] if isinstance(detail, list) else detail)["error"]["message"]
        except Exception:
            detail = reply.text[:300]
        raise AiError(f"Gemini TTS {reply.status_code}: {detail}")
    found = _find_audio(reply.json())
    if not found:
        raise AiError("Gemini TTS не вернул звук")
    pcm = strip_wav(base64.b64decode(found[0]))
    return pcm[: len(pcm) - len(pcm) % 2]


async def synthesize(
    config: AiConfig,
    text: str,
    *,
    client: httpx.AsyncClient | None = None,
    voicevan_client: VoiceVanClient | None = None,
) -> bytes:
    """Speech for MANUAL: PCM16 mono 24 kHz via custom VoiceVan voice (falling back to Gemini TTS on error)."""
    text = text.strip()
    if not text:
        raise AiError("пустой текст")
    if voicevan_client is not None or (config.voicevan is not None and client is None):
        vv = voicevan_client or get_shared_client(config.voicevan)  # type: ignore[arg-type]
        try:
            return await vv.synthesize(text)
        except VoiceVanError as error:
            if not config.api_key:
                raise AiError(str(error)) from None
            log.warning("VoiceVan MANUAL TTS failed, falling back to Gemini TTS: %s", error)
    return await _synthesize_gemini(config, text, client=client)
