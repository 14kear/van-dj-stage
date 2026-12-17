"""Portable PCM/ASR contracts. No device, model, transport or network on import."""
from dataclasses import dataclass
from math import isfinite
from typing import Callable, Mapping, Protocol, runtime_checkable
from uuid import UUID


class VoiceError(RuntimeError):
    """Stable, non-sensitive error code (never include audio or driver details)."""


@dataclass(frozen=True)
class PCMFormat:
    sample_rate: int = 16000
    channels: int = 1
    sample_width: int = 2
    byte_order: str = 'little'

    def validate(self):
        if self != PCMFormat():
            raise VoiceError('PCM_FORMAT_UNSUPPORTED')


@dataclass(frozen=True)
class SpeechSession:
    session_id: str
    speech_id: str
    generation: int
    pcm: PCMFormat = PCMFormat()

    def __post_init__(self):
        for value in (self.session_id, self.speech_id):
            try:
                UUID(value)
            except (ValueError, TypeError, AttributeError):
                raise VoiceError('INVALID_SPEECH_ID') from None
        self.pcm.validate()
        if type(self.generation) is not int or self.generation < 1:
            raise VoiceError('INVALID_GENERATION')


@dataclass(frozen=True)
class WordConfidence:
    word: str
    confidence: float | None = None
    start_seconds: float | None = None
    end_seconds: float | None = None


@dataclass(frozen=True)
class ASRPartial:
    """Incremental non-authoritative streaming hypothesis emitted before utterance end.

    Never sent to the consultant/gateway or allowed to mutate cart/orders.
    """

    session: SpeechSession
    text: str
    is_stable: bool
    engine: str
    model: str
    elapsed_seconds: float
    seq: int = 0
    delta: str = ""


@dataclass(frozen=True)
class ASRFinal:
    session: SpeechSession
    text: str
    engine: str
    model: str
    elapsed_seconds: float
    # Scores belong to this engine only. No invented aggregate or cross-engine scale.
    confidence: float | None = None
    words: tuple[WordConfidence, ...] = ()


@dataclass(frozen=True)
class Transcript:
    final: ASRFinal

    @property
    def payload(self):
        """Existing STT_FINAL payload; metadata stays out of the wire payload."""
        return {'kind': 'STT_FINAL', 'text': self.final.text}


class ASRAdapter(Protocol):
    def begin(self, session: SpeechSession) -> None: ...
    def feed(self, session: SpeechSession, pcm: bytes, *, sample_rate: int) -> None: ...
    def finish(self, session: SpeechSession) -> ASRFinal: ...
    def cancel(self, session: SpeechSession) -> None: ...


@runtime_checkable
class StreamingASRAdapter(ASRAdapter, Protocol):
    """Optional extension for ASR engines capable of emitting incremental ASRPartial hypotheses."""

    supports_streaming: bool

    def poll_partial(self, session: SpeechSession) -> ASRPartial | None: ...
    def set_on_partial(self, cb: Callable[[ASRPartial], None] | None) -> None: ...


class TranscriptSink(Protocol):
    def submit(self, transcript: Transcript) -> Mapping | None: ...


class ResponseSink(Protocol):
    def emit(self, response: Mapping) -> None: ...


class CaptureControl(Protocol):
    def poll(self) -> str | None:
        """Return 'stop', 'cancel' or None; must not block."""
        ...


@dataclass(frozen=True)
class Capture:
    chunks: tuple[bytes, ...]
    reason: str  # 'released' or 'limit'; cancellation raises VoiceError
    pcm: PCMFormat = PCMFormat()


class AudioInput(Protocol):
    def capture(self, *, device: int, control: CaptureControl,
                max_seconds: float = 20, on_started=None) -> Capture: ...


def duration_limit(value):
    if not isinstance(value, (int, float)) or not isfinite(value) or not 0 < value <= 20:
        raise VoiceError('CAPTURE_LIMIT_MUST_BE_0_TO_20_SECONDS')
    return value


def validate_pcm(pcm, sample_rate):
    if sample_rate != 16000 or not isinstance(pcm, bytes) or len(pcm) % 2:
        raise VoiceError('INVALID_PCM16_MONO_16000')
