from pathlib import Path

import pytest

from van_dj.config import load_settings, read_env_file

ROOT = Path(__file__).resolve().parent.parent


def test_env_file_comments_quotes_and_empty_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text('A=1 # note\nB=   # empty with a comment\nC="quoted # kept"\nexport D=x\n# E=no\n', encoding="utf-8")
    assert read_env_file(env) == {"A": "1", "B": "", "C": "quoted # kept", "D": "x"}


def test_template_gives_a_safe_mock_setup():
    settings = load_settings(ROOT / "env.example", environ={})
    assert settings.robot_is_mock
    assert settings.motion_enabled is False and settings.tested_gestures == frozenset()
    assert settings.audio_output == "hall"
    assert settings.show_file == ROOT / "show" / "show.toml"


def test_pc2_needs_a_host(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ROBOT_MODE=pc2\n", encoding="utf-8")
    assert load_settings(env, environ={}).robot_is_mock
    settings = load_settings(env, environ={"PC2_HOST": "192.168.50.20", "ROBOT_TESTED_GESTURES": "17, 26"})
    assert not settings.robot_is_mock
    assert settings.tested_gestures == frozenset({17, 26})


def test_public_settings_hide_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OPENAI_API_KEY=sk-secret\nUNITREE_AES_KEY=abc\n", encoding="utf-8")
    public = load_settings(env, environ={}).public()
    assert "sk-secret" not in str(public) and "abc" not in str(public)
    assert public["gpt_configured"] is True


@pytest.mark.parametrize("line", ["VAN_AUDIO_OUTPUT=both", "ROBOT_MODE=webrtc", "ROBOT_VOLUME=120"])
def test_bad_values_are_refused(tmp_path, line):
    env = tmp_path / ".env"
    env.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(env, environ={})


def test_keys_command_updates_env_in_place(tmp_path):
    from van_dj.keys import set_values

    env = tmp_path / ".env"
    env.write_text("VAN_PORT=8780\nOPENAI_API_KEY=   # comment\n# GEMINI_API_KEY=old\n", encoding="utf-8")
    set_values(env, {"OPENAI_API_KEY": "sk-new", "GEMINI_API_KEY": "AIza-x"})
    assert env.read_text(encoding="utf-8") == (
        "VAN_PORT=8780\nOPENAI_API_KEY=sk-new\n# GEMINI_API_KEY=old\nGEMINI_API_KEY=AIza-x\n")
    assert env.stat().st_mode & 0o777 == 0o600
    settings = load_settings(env, environ={})
    assert settings.openai_api_key == "sk-new" and settings.gemini_api_key == "AIza-x"
