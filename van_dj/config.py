"""Settings from .env (next to the project) and the process environment. Empty values mean "not set"."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .voicevan import VoiceVanConfig

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; # comments; optional single or double quotes around the value."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if value.startswith("#"):
            value = ""  # an empty value followed by a comment
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def _ids(value: str) -> frozenset[int]:
    ids = set()
    for part in value.replace(";", ",").split(","):
        part = part.strip()
        if part:
            ids.add(int(part))
    return frozenset(ids)


def _flag(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on", "да")


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8780
    open_browser: bool = True
    show_file: Path = PROJECT_ROOT / "show" / "show.toml"
    media_dir: Path = PROJECT_ROOT / "media"
    audio_output: str = "hall"

    robot_mode: str = "mock"
    pc2_host: str = ""
    pc2_user: str = "unitree"
    pc2_ssh_port: int = 22
    pc2_ssh_key: str = ""
    pc2_poco_tunnel: bool = False
    pc2_dir: str = "/home/unitree/van-stage"
    pc2_python: str = "/opt/vasily/venv/bin/python"
    pc2_interface: str = "eth10"
    pc2_speaker_socket: str = "/opt/vasily/run/speaker.sock"
    pc2_unitree_sdk: str = "/home/unitree/unitree_sdk2"
    agent_local_port: int = 18787
    robot_volume: int | None = None

    motion_enabled: bool = False
    tested_gestures: frozenset[int] = field(default_factory=frozenset)

    r1_serial: str = ""
    unitree_aes_key: str = ""

    openai_api_key: str = ""
    openai_model: str = ""
    openai_voice: str = ""
    gemini_api_key: str = ""
    ai_provider: str = "gemini"
    gemini_live_model: str = "gemini-live-1"
    gemini_tts_model: str = "gemini-3.8-flash-tts"
    gemini_voice: str = "Charon"
    gemini_language: str = "ru"

    voicevan_enabled: bool = True
    voicevan_project: str = ""
    voicevan_voice_id: str = ""
    voicevan_sa_email: str = ""
    voicevan_sa_key_id: str = ""
    voicevan_sa_key_file: str = ""
    voicevan_tts_model: str = "gemini-3.8-flash-tts"
    voicevan_proxy: str = ""
    voicevan_gain: float = 3.2

    @property
    def voicevan_configured(self) -> bool:
        return bool(
            self.voicevan_enabled
            and self.voicevan_project
            and self.voicevan_voice_id
            and self.voicevan_sa_email
            and self.voicevan_sa_key_id
            and self.voicevan_sa_key_file
        )

    def voicevan_config(self) -> VoiceVanConfig | None:
        if not self.voicevan_configured:
            return None
        return VoiceVanConfig(
            project=self.voicevan_project,
            voice_id=self.voicevan_voice_id,
            sa_email=self.voicevan_sa_email,
            sa_key_id=self.voicevan_sa_key_id,
            sa_key_file=self.voicevan_sa_key_file,
            model=self.voicevan_tts_model,
            proxy=self.voicevan_proxy,
            output_gain=self.voicevan_gain,
        )

    @property
    def robot_is_mock(self) -> bool:
        return self.robot_mode != "pc2" or not self.pc2_host

    def public(self) -> dict:
        """What the browser may see (no keys, no paths)."""
        return {
            "audio_output": self.audio_output,
            "robot_mode": "mock" if self.robot_is_mock else "pc2",
            "robot_host": "" if self.robot_is_mock else self.pc2_host,
            "motion_enabled": self.motion_enabled,
            "tested_gestures": sorted(self.tested_gestures),
            "gpt_configured": bool(self.openai_api_key),
            "gemini_configured": bool(self.gemini_api_key),
            "ai_provider": self.ai_provider,
            "ai_ready": self.ai_provider == "gemini" and bool(self.gemini_api_key),
            "ai_voice": "Ван (клон)" if self.voicevan_configured else self.gemini_voice,
            "custom_voice": self.voicevan_configured,
        }


def load_settings(env_file: Path | None = None, environ: dict[str, str] | None = None) -> Settings:
    env = read_env_file(env_file or PROJECT_ROOT / ".env")
    env.update({
        k: v
        for k, v in (os.environ if environ is None else environ).items()
        if k.startswith(("VAN_", "PC2_", "ROBOT_", "R1_", "UNITREE_", "OPENAI_", "GEMINI_", "AI_", "VOICEVAN_", "TTS_"))
    })

    def get(key: str, default: str = "") -> str:
        value = env.get(key, "")
        return value if value != "" else default

    def get_any(*keys: str, default: str = "") -> str:
        for key in keys:
            value = env.get(key, "")
            if value != "":
                return value
        return default

    def path(key: str, default: Path) -> Path:
        value = get(key)
        if not value:
            return default
        candidate = Path(value).expanduser()
        return candidate if candidate.is_absolute() else PROJECT_ROOT / candidate

    def opt_path(*keys: str) -> str:
        value = get_any(*keys)
        if not value:
            return ""
        candidate = Path(value).expanduser()
        return str(candidate if candidate.is_absolute() else PROJECT_ROOT / candidate)

    output = get("VAN_AUDIO_OUTPUT", "hall").lower()
    if output not in ("hall", "robot"):
        raise ValueError("VAN_AUDIO_OUTPUT must be hall or robot")
    mode = get("ROBOT_MODE", "mock").lower()
    if mode not in ("mock", "pc2"):
        raise ValueError("ROBOT_MODE must be mock or pc2")
    provider = get("AI_PROVIDER", "gemini").lower()
    if provider not in ("gemini", "openai"):
        raise ValueError("AI_PROVIDER must be gemini or openai")
    volume = get("ROBOT_VOLUME")
    if volume and not 0 <= int(volume) <= 100:
        raise ValueError("ROBOT_VOLUME must be 0..100")

    return Settings(
        host=get("VAN_HOST", "127.0.0.1"),
        port=int(get("VAN_PORT", "8780")),
        open_browser=_flag(get("VAN_OPEN_BROWSER", "1")),
        show_file=path("VAN_SHOW_FILE", PROJECT_ROOT / "show" / "show.toml"),
        media_dir=path("VAN_MEDIA_DIR", PROJECT_ROOT / "media"),
        audio_output=output,
        robot_mode=mode,
        pc2_host=get("PC2_HOST"),
        pc2_user=get("PC2_USER", "unitree"),
        pc2_ssh_port=int(get("PC2_SSH_PORT", "22")),
        pc2_ssh_key=get("PC2_SSH_KEY"),
        pc2_dir=get("PC2_STAGE_DIR", "/home/unitree/van-stage"),
        pc2_python=get("PC2_PYTHON", "/opt/vasily/venv/bin/python"),
        pc2_interface=get("PC2_INTERFACE", "eth10"),
        pc2_speaker_socket=get("PC2_SPEAKER_SOCKET", "/opt/vasily/run/speaker.sock"),
        pc2_unitree_sdk=get("PC2_UNITREE_SDK", "/home/unitree/unitree_sdk2"),
        agent_local_port=int(get("PC2_AGENT_LOCAL_PORT", "18787")),
        robot_volume=int(volume) if volume else None,
        motion_enabled=_flag(get("ROBOT_MOTION_ENABLED", "0")),
        tested_gestures=_ids(get("ROBOT_TESTED_GESTURES")),
        r1_serial=get("R1_SERIAL"),
        unitree_aes_key=get("UNITREE_AES_KEY"),
        openai_api_key=get("OPENAI_API_KEY"),
        openai_model=get("OPENAI_REALTIME_MODEL"),
        openai_voice=get("OPENAI_VOICE"),
        gemini_api_key=get("GEMINI_API_KEY"),
        ai_provider=provider,
        gemini_live_model=get("GEMINI_LIVE_MODEL", "gemini-live-1"),
        gemini_tts_model=get("GEMINI_TTS_MODEL", "gemini-3.8-flash-tts"),
        gemini_voice=get("GEMINI_VOICE", "Charon"),
        gemini_language=get("GEMINI_LANGUAGE", "ru"),
        voicevan_enabled=_flag(get("VOICEVAN_ENABLED", "1")),
        voicevan_project=get_any("VOICEVAN_PROJECT", "TTS_PROJECT"),
        voicevan_voice_id=get_any("VOICEVAN_VOICE_ID", "TTS_VOICE_ID"),
        voicevan_sa_email=get_any("VOICEVAN_SA_EMAIL", "TTS_SA_EMAIL"),
        voicevan_sa_key_id=get_any("VOICEVAN_SA_KEY_ID", "TTS_SA_KEY_ID"),
        voicevan_sa_key_file=opt_path("VOICEVAN_SA_KEY_FILE", "TTS_SA_KEY_FILE"),
        voicevan_tts_model=get("VOICEVAN_TTS_MODEL", "gemini-3.8-flash-tts"),
        voicevan_proxy=get("VOICEVAN_PROXY", ""),
        voicevan_gain=max(0.5, min(6.0, float(get("VOICEVAN_GAIN", "3.2")))),
    )
