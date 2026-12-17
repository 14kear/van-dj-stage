"""The panel's HTTP API with the mock robot."""

import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from van_dj.config import Settings
from van_dj.robot.mock import MockRobot
from van_dj.server import create_app


@pytest.fixture
def make_client(media):
    root, show = media

    def make(**overrides):
        settings = replace(Settings(show_file=show, media_dir=root, open_browser=False), **overrides)
        robot = MockRobot(motion_enabled=settings.motion_enabled, tested_gestures=settings.tested_gestures)
        return TestClient(create_app(settings, robot)), robot

    return make


def test_page_config_and_media(make_client):
    client, _ = make_client()
    with client:
        assert "VAN DJ" in client.get("/").text
        assert client.get("/static/app.js").status_code == 200
        config = client.get("/api/config").json()
        assert config["show"]["cues"][0]["audio"]["url"] == "/media/phrases/one.wav"
        assert config["settings"]["robot_mode"] == "mock"
        assert client.get("/media/phrases/one.wav").content[:4] == b"RIFF"
        assert client.get("/media/../show.toml").status_code == 404
        assert client.get("/media/%2e%2e/show.toml").status_code == 404


def test_robot_playback_with_offset(make_client):
    client, robot = make_client()
    with client:
        reply = client.post("/api/robot/play", json={"kind": "cue", "index": 0, "offset": 0.5})
        assert reply.status_code == 200
        assert reply.json()["seconds"] == pytest.approx(1.0, abs=0.01)
        assert robot.speaking["id"] == reply.json()["id"]
        assert client.post("/api/robot/stop").status_code == 200
        assert robot.speaking is None


def test_missing_file_is_a_clear_error(make_client):
    client, _ = make_client()
    with client:
        reply = client.post("/api/robot/play", json={"kind": "cue", "index": 1})
        assert reply.status_code == 400 and "missing.wav" in reply.json()["error"]


def test_gestures_gated_by_env(make_client):
    client, _ = make_client()
    with client:
        reply = client.post("/api/robot/gesture", json={"key": "clap"})
        assert reply.status_code == 409 and "ROBOT_MOTION_ENABLED" in reply.json()["error"]
    client, _ = make_client(motion_enabled=True, tested_gestures=frozenset({17}))
    with client:
        reply = client.post("/api/robot/gesture", json={"key": "wave"})
        assert reply.status_code == 409 and "не проверен" in reply.json()["error"]
        assert client.post("/api/robot/gesture", json={"key": "clap"}).json() == {"id": 17}
        time.sleep(0.01)
        assert client.post("/api/robot/gesture", json={"key": "clap"}).status_code == 409  # still running


def test_events_stream_state_and_mic(make_client):
    client, _ = make_client()
    with client, client.websocket_connect("/api/events") as socket:
        state = socket.receive_json()
        assert state["type"] == "state" and state["robot"]["online"] is True
        client.post("/api/robot/mic", json={"on": True})
        seen = {socket.receive_json()["type"] for _ in range(6)}
        assert "mic" in seen
        client.post("/api/robot/mic", json={"on": False})


def test_volume_and_camera_in_mock(make_client):
    client, robot = make_client()
    with client:
        assert client.post("/api/robot/volume", json={"volume": 35}).status_code == 200
        assert robot.volume == 35
        assert client.post("/api/robot/volume", json={"volume": 101}).status_code == 400
        reply = client.get("/api/robot/camera.mjpg")
        assert reply.status_code == 409 and "имитации" in reply.json()["error"]
