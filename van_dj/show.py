"""The show: cues (pre-recorded phrases), slides, gesture pads and reaction pads, from show/show.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import audio

DEFAULT_COLORS = ["#80dfb9", "#bb9cff", "#f6c077", "#75c9ed"]


class ShowError(ValueError):
    pass


@dataclass
class Clip:
    """An audio file under the media folder; missing files are allowed (the cue then runs on its timer)."""

    file: str = ""
    path: Path | None = None
    exists: bool = False
    seconds: float | None = None

    def public(self) -> dict:
        return {"file": self.file, "url": f"/media/{self.file}" if self.exists else None,
                "exists": self.exists, "seconds": self.seconds}


@dataclass
class Show:
    title: str
    timer_sec: int
    cues: list[dict] = field(default_factory=list)
    slides: list[dict] = field(default_factory=list)
    gestures: list[dict] = field(default_factory=list)
    reactions: list[dict] = field(default_factory=list)
    clips: dict[tuple[str, int], Clip] = field(default_factory=dict)
    ai_instructions: str = ""  # system prompt for LIVE AI; empty = the built-in one
    ai_tts_style: str = ""     # how MANUAL phrases are voiced

    def clip(self, kind: str, index: int) -> Clip:
        try:
            return self.clips[(kind, index)]
        except KeyError:
            raise ShowError(f"no {kind} #{index}") from None

    def public(self) -> dict:
        return {"title": self.title, "timer_sec": self.timer_sec, "cues": self.cues, "slides": self.slides,
                "gestures": self.gestures, "reactions": self.reactions}


def _clip(media_dir: Path, value: str) -> Clip:
    if not value:
        return Clip()
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ShowError(f"audio path must be inside the media folder: {value}")
    path = (media_dir / relative).resolve()
    if not path.is_relative_to(media_dir.resolve()):
        raise ShowError(f"audio path must be inside the media folder: {value}")
    exists = path.is_file()
    return Clip(file=relative.as_posix(), path=path, exists=exists, seconds=audio.duration(path) if exists else None)


def _text(item: dict, key: str, where: str, default: str | None = None) -> str:
    value = item.get(key, default)
    if value is None:
        raise ShowError(f"{where}: '{key}' is required")
    if not isinstance(value, str):
        raise ShowError(f"{where}: '{key}' must be text")
    return value.strip()


def load_show(path: Path, media_dir: Path) -> Show:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ShowError(f"show file not found: {path}") from None
    except tomllib.TOMLDecodeError as error:
        raise ShowError(f"{path.name}: {error}") from None

    show = Show(title=_text(data, "title", "show", ""), timer_sec=int(data.get("timer_sec", 300)))

    for index, item in enumerate(data.get("slide", [])):
        where = f"slide {index + 1}"
        show.slides.append({"title": _text(item, "title", where), "text": _text(item, "text", where, "")})

    gesture_keys = set()
    for index, item in enumerate(data.get("gesture", [])):
        where = f"gesture {index + 1}"
        key = _text(item, "key", where)
        action_id = item.get("action_id")
        if not isinstance(action_id, int):
            raise ShowError(f"{where}: 'action_id' must be a number")
        gesture_keys.add(key)
        show.gestures.append({
            "key": key, "label": _text(item, "label", where), "action_id": action_id,
            "icon": _text(item, "icon", where, "✦"), "holds": bool(item.get("holds", False)),
            "color": _text(item, "color", where, DEFAULT_COLORS[index % 4]),
        })

    for index, item in enumerate(data.get("cue", [])):
        where = f"cue {index + 1}"
        clip = _clip(media_dir, _text(item, "audio", where, ""))
        show.clips[("cue", index)] = clip
        gesture = _text(item, "gesture", where, "")
        if gesture and gesture not in gesture_keys:
            raise ShowError(f"{where}: unknown gesture '{gesture}'")
        slide = item.get("slide")
        if slide is not None and (not isinstance(slide, int) or not 1 <= slide <= max(1, len(show.slides))):
            raise ShowError(f"{where}: 'slide' must be 1..{len(show.slides)}")
        show.cues.append({
            "title": _text(item, "title", where), "sub": _text(item, "sub", where, ""),
            "text": _text(item, "text", where, ""), "note": _text(item, "note", where, ""),
            "slide": slide, "gesture": gesture or None,
            "seconds": float(item.get("seconds") or clip.seconds or 30), "audio": clip.public(),
        })

    for index, item in enumerate(data.get("reaction", [])):
        where = f"reaction {index + 1}"
        clip = _clip(media_dir, _text(item, "audio", where, ""))
        show.clips[("reaction", index)] = clip
        show.reactions.append({
            "label": _text(item, "label", where), "color": _text(item, "color", where, DEFAULT_COLORS[index % 4]),
            "seconds": float(item.get("seconds") or clip.seconds or 3), "audio": clip.public(),
        })

    ai = data.get("ai", {})
    if not isinstance(ai, dict):
        raise ShowError("[ai] must be a table")
    show.ai_instructions = _text(ai, "instructions", "ai", "").strip()
    show.ai_tts_style = _text(ai, "tts_style", "ai", "").strip()

    if not show.cues:
        raise ShowError("the show needs at least one [[cue]]")
    return show
