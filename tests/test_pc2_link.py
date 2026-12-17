"""The laptop's Pc2Robot against the real stage agent (unix socket instead of the SSH forward)."""

import shlex
import threading
from pathlib import Path

import httpx
import pytest

from test_stage_agent import FakeAudioClient, bridge_mod, stage_agent, wait_for
from van_dj.config import Settings
from van_dj.robot.base import RobotError
from van_dj.robot.pc2 import AGENT_HEADERS, Pc2Robot, agent_command


class FakeMic:
    def __init__(self):
        self.frames = [b"\x10\x00" * 320, b"", b"\x20\x00" * 320]

    def start(self):
        pass

    def read_frame(self, timeout_sec=0.1):
        return self.frames.pop(0) if self.frames else None

    def close(self):
        pass


def fake_camera():
    for index in range(3):
        yield b"\xff\xd8jpeg%d\xff\xd9" % index


@pytest.fixture
def link(tmp_path):
    client = FakeAudioClient()
    stop = threading.Event()
    speaker_sock = tmp_path / "speaker.sock"
    bridge = bridge_mod.SpeakerBridge(client, app_name="t", log=lambda m: None)
    threading.Thread(target=bridge_mod.serve, args=(str(speaker_sock), bridge, stop), daemon=True).start()
    assert wait_for(speaker_sock.exists)
    sock = tmp_path / "run" / "agent.sock"
    options = stage_agent.build_parser().parse_args(["--socket", str(sock), "--speaker-socket", str(speaker_sock)])
    options.gestures = set()
    options.camera_helper = Path("fake")
    speaker = stage_agent.R1SpeakerOutput(calls_factory=stage_agent.bridge_calls_factory(str(speaker_sock)), app_name="t")
    control = stage_agent.R1BridgeClient(str(speaker_sock), timeout_sec=3.0)
    speech = stage_agent.Speech(speaker, control)
    robot = stage_agent.RobotHelper(None)
    server = stage_agent.StageServer(sock, options, fake_camera, FakeMic, speech, robot)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    pc2 = Pc2Robot(Settings(robot_mode="pc2", pc2_host="robot"))
    pc2.client = httpx.AsyncClient(base_url="http://127.0.0.1:18787", headers=AGENT_HEADERS,
                                   transport=httpx.AsyncHTTPTransport(uds=str(sock)))
    pc2.session.ready.set()
    yield pc2, client
    server.shutdown()
    server.server_close()
    speaker.close()
    control.close()
    stop.set()


async def test_state_speech_and_stop(link):
    pc2, client = link
    state = await pc2.state()
    assert state["online"] is True and state["bridge"]["ok"] is True
    assert state["robot"]["error"] == "helper not built"
    await pc2.speak_clip("cue0-1", b"\x01\x00" * 16000)
    assert wait_for(lambda: client.played())
    await pc2.stop_speech()
    assert wait_for(lambda: ("stop",) in client.calls)
    await pc2.set_volume(55)
    assert ("volume", 55) in client.calls
    await pc2.client.aclose()


async def test_refusals_become_robot_errors(link):
    pc2, _ = link
    with pytest.raises(RobotError, match="disabled"):
        await pc2.gesture(17)
    pc2.session.ready.clear()
    with pytest.raises(RobotError, match="PC2"):
        await pc2.stop_speech()
    assert (await pc2.state())["online"] is False
    await pc2.client.aclose()


async def test_camera_and_mic_frames(link):
    pc2, _ = link
    frames = [frame async for frame in pc2.camera_frames()]
    assert frames == [b"\xff\xd8jpeg%d\xff\xd9" % i for i in range(3)]
    mic = [frame async for frame in pc2.mic_frames()]
    assert [len(f) for f in mic] == [640, 0, 640]
    await pc2.client.aclose()


def test_ssh_command_starts_the_agent_and_forwards_its_socket():
    settings = Settings(robot_mode="pc2", pc2_host="192.168.50.20", pc2_ssh_key="/k/id", motion_enabled=True,
                        tested_gestures=frozenset({26, 17}), robot_volume=60)
    command = agent_command(settings)
    assert command[0] == "ssh" and "unitree@192.168.50.20" in command
    assert command[command.index("-L") + 1] == "127.0.0.1:18787:/home/unitree/van-stage/run/agent.sock"
    assert command[command.index("-i") + 1] == "/k/id"
    remote = shlex.split(command[-1])
    assert "VAN_MOTION_ENABLED=1" in remote and "VAN_TESTED_GESTURES=17,26" in remote and "VAN_ROBOT_VOLUME=60" in remote
    assert remote[-3:] == ["exec", "sh", "/home/unitree/van-stage/run_agent.sh"]
    safe = agent_command(Settings(robot_mode="pc2", pc2_host="h"))
    assert "VAN_MOTION_ENABLED=0" in shlex.split(safe[-1])
