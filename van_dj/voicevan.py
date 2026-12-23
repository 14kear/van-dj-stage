"""Custom cloned voice TTS via Vertex AI (service-account JWT signed by openssl, streaming SSE PCM16 24 kHz).

The private key file stays strictly local on this machine and is only passed by path to ``openssl dgst``; neither
the private key nor the short-lived OAuth2 access token is ever logged or included in error messages.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import time
import wave
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import httpx
import numpy as np

from .audio import resample, to_pcm16

log = logging.getLogger("van_dj.voicevan")

OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
VERTEX_API_HOST = "https://aiplatform.googleapis.com"
TARGET_RATE = 24000


class VoiceVanError(RuntimeError):
    pass


@dataclass(frozen=True)
class VoiceVanConfig:
    project: str
    voice_id: str
    sa_email: str
    sa_key_id: str
    sa_key_file: str
    model: str = "gemini-3.8-flash-tts"
    proxy: str = ""
    output_gain: float = 1.0

    @property
    def configured(self) -> bool:
        return bool(self.project and self.voice_id and self.sa_email and self.sa_key_id and self.sa_key_file)


def _b64url(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _parse_rate(mime_type: str) -> int:
    for part in mime_type.split(";"):
        part = part.strip().lower()
        if part.startswith("rate="):
            try:
                return int(part.split("=", 1)[1].strip())
            except ValueError:
                pass
    return TARGET_RATE


def _resample_pcm16(pcm: bytes, source_rate: int, target_rate: int = TARGET_RATE) -> bytes:
    even = len(pcm) & ~1
    if even < 2:
        return b""
    pcm = pcm[:even]
    if source_rate == target_rate or source_rate <= 0:
        return pcm
    samples = np.frombuffer(pcm, "<i2").astype(np.float32) / 32768.0
    return to_pcm16(resample(samples, source_rate, target_rate))


def _boost_output_pcm16(pcm: bytes, gain: float) -> bytes:
    """Boost quiet VoiceVan TTS output with smooth soft limiting so it plays loud without clipping."""
    if not pcm or gain == 1.0:
        return pcm
    even = len(pcm) & ~1
    if even < 2:
        return pcm
    x = np.frombuffer(pcm[:even], dtype="<i2").astype(np.float32) * (gain / 32768.0)
    y = np.where(np.abs(x) <= 0.8, x, np.sign(x) * (0.8 + 0.18 * np.tanh((np.abs(x) - 0.8) / 0.18)))
    return np.clip(np.round(y * 32767.0), -32768, 32767).astype("<i2").tobytes()


def decode_audio_chunk(raw: bytes, mime_type: str = "") -> bytes:
    """Convert a Vertex AI audio payload (raw audio/l16 or audio/wav) into PCM16 mono 24 kHz bytes."""
    if not raw:
        return b""
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(raw), "rb") as wav:
                channels = wav.getnchannels()
                width = wav.getsampwidth()
                rate = wav.getframerate()
                frames = wav.readframes(wav.getnframes())
        except (wave.Error, EOFError):
            return b""
        if width != 2:
            raise VoiceVanError(f"неподдерживаемая разрядность WAV: {width * 8} бит")
        if channels > 1:
            arr = np.frombuffer(frames, "<i2").astype(np.float32).reshape(-1, channels).mean(axis=1) / 32768.0
            pcm = to_pcm16(resample(arr, rate, TARGET_RATE)) if rate != TARGET_RATE else to_pcm16(arr)
            return pcm
        return _resample_pcm16(frames, rate, TARGET_RATE)
    rate = _parse_rate(mime_type)
    return _resample_pcm16(raw, rate, TARGET_RATE)


def _sanitize_error(raw: bytes, token: str = "") -> str:
    try:
        err = json.loads(raw).get("error") or {}
        text = f"{err.get('status') or ''} {(err.get('message') or '')[:240]}".strip()
    except Exception:
        text = raw[:200].decode("utf-8", "replace")
    if token:
        text = text.replace(token, "<redacted>")
    return text or "unknown error"


TokenProvider = Callable[[], Awaitable[str]]


class VoiceVanClient:
    """Async Vertex AI custom-voice TTS client with cached OAuth2 token and persistent HTTP keep-alive."""

    def __init__(
        self,
        config: VoiceVanConfig,
        *,
        client: httpx.AsyncClient | None = None,
        token_provider: TokenProvider | None = None,
    ):
        self.config = config
        self._owned_client = client is None
        self._client = client
        self._token_provider = token_provider
        self._token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: dict = {"timeout": httpx.Timeout(60.0, connect=15.0)}
            if self.config.proxy:
                kwargs["proxy"] = self.config.proxy
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def close(self) -> None:
        if self._owned_client and self._client is not None:
            client, self._client = self._client, None
            await client.aclose()

    async def _sign_jwt(self) -> str:
        key_path = Path(self.config.sa_key_file).expanduser()
        if not key_path.is_file():
            raise VoiceVanError(f"не найден ключ голоса: {key_path.name}")
        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT", "kid": self.config.sa_key_id}
        claim = {
            "iss": self.config.sa_email,
            "scope": "https://www.googleapis.com/auth/cloud-platform",
            "aud": OAUTH_TOKEN_URL,
            "iat": now,
            "exp": now + 3600,
        }
        msg = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8")) + b"." + _b64url(
            json.dumps(claim, separators=(",", ":")).encode("utf-8")
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                "openssl", "dgst", "-sha256", "-sign", str(key_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            sig, stderr = await proc.communicate(msg)
        except OSError as error:
            raise VoiceVanError(f"openssl недоступен: {type(error).__name__}") from None
        if proc.returncode != 0 or not sig:
            detail = stderr.decode("utf-8", "replace").strip()[:160]
            raise VoiceVanError(f"ошибка подписи JWT: {detail or proc.returncode}")
        return (msg + b"." + _b64url(sig)).decode("ascii")

    async def get_token(self, *, force_refresh: bool = False) -> str:
        if self._token_provider is not None:
            return await self._token_provider()
        now = time.monotonic()
        if not force_refresh and self._token and now < self._token_expires_at:
            return self._token
        async with self._token_lock:
            now = time.monotonic()
            if not force_refresh and self._token and now < self._token_expires_at:
                return self._token
            assertion = await self._sign_jwt()
            try:
                reply = await self._http().post(
                    OAUTH_TOKEN_URL,
                    data={
                        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                        "assertion": assertion,
                    },
                )
            except httpx.HTTPError as error:
                raise VoiceVanError(f"нет связи с OAuth2: {type(error).__name__}") from None
            if reply.status_code != 200:
                try:
                    data = reply.json()
                    msg = data.get("error_description") or data.get("error") or ""
                except Exception:
                    msg = reply.text[:160]
                raise VoiceVanError(f"OAuth2 {reply.status_code}: {msg}".strip())
            payload = reply.json()
            token = payload.get("access_token") or ""
            if not token:
                raise VoiceVanError("OAuth2 не вернул access_token")
            expires_in = int(payload.get("expires_in") or 3600)
            self._token = token
            self._token_expires_at = time.monotonic() + max(60, expires_in - 300)
            return self._token

    async def warm(self) -> None:
        """Pre-fetch OAuth2 token in the background so the first utterance has no auth delay."""
        try:
            await self.get_token()
        except Exception as error:
            log.debug("voicevan warm skipped: %s", error)

    def _stream_url(self) -> str:
        return (
            f"{VERTEX_API_HOST}/v1/projects/{self.config.project}/locations/global/"
            f"publishers/google/models/{self.config.model}:streamGenerateContent?alt=sse"
        )

    def _request_body(self, text: str) -> dict:
        return {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"voice": self.config.voice_id}},
            },
        }

    async def synthesize_stream(self, text: str) -> AsyncIterator[bytes]:
        """Stream PCM16 mono 24 kHz chunks for `text` via Vertex AI SSE."""
        text = text.strip()
        if not text:
            return
        url = self._stream_url()
        body = self._request_body(text)

        for attempt in range(2):
            token = await self.get_token(force_refresh=(attempt > 0))
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            got_audio = False
            leftover = b""
            try:
                async with self._http().stream("POST", url, json=body, headers=headers) as response:
                    if response.status_code == 401 and attempt == 0 and self._token_provider is None:
                        await response.aread()
                        continue
                    if response.status_code != 200:
                        raw = await response.aread()
                        raise VoiceVanError(f"VoiceVan TTS {response.status_code}: {_sanitize_error(raw, token)}")
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload_str = line[5:].strip()
                        if not payload_str or payload_str == "[DONE]":
                            continue
                        try:
                            payload = json.loads(payload_str)
                        except ValueError:
                            continue
                        for cand in payload.get("candidates") or ():
                            for part in (cand.get("content") or {}).get("parts") or ():
                                inline = part.get("inlineData") or {}
                                data_b64 = inline.get("data")
                                if not data_b64:
                                    continue
                                pcm = decode_audio_chunk(base64.b64decode(data_b64), inline.get("mimeType") or "")
                                if not pcm:
                                    continue
                                if leftover:
                                    pcm = leftover + pcm
                                    leftover = b""
                                if len(pcm) % 2:
                                    leftover = pcm[-1:]
                                    pcm = pcm[:-1]
                                if pcm:
                                    got_audio = True
                                    yield _boost_output_pcm16(pcm, self.config.output_gain)
            except httpx.HTTPError as error:
                raise VoiceVanError(f"нет связи с VoiceVan TTS: {type(error).__name__}") from None
            if not got_audio:
                raise VoiceVanError("VoiceVan TTS не вернул звук")
            return

    async def synthesize(self, text: str) -> bytes:
        """Synthesize a full phrase to PCM16 mono 24 kHz bytes."""
        chunks = [chunk async for chunk in self.synthesize_stream(text)]
        return b"".join(chunks)


_shared_clients: dict[VoiceVanConfig, VoiceVanClient] = {}


def get_shared_client(config: VoiceVanConfig) -> VoiceVanClient:
    """Reuse one VoiceVanClient per config so MANUAL calls share the OAuth2 token and TLS connection."""
    client = _shared_clients.get(config)
    if client is None:
        client = VoiceVanClient(config)
        _shared_clients[config] = client
    return client
