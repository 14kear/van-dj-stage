"""The PC2 stage agent against the real speaker bridge (fake AudioClient) and a fake gesture helper."""

import http.client
import importlib.util
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent / "pc2" / "agent"
sys.path.insert(0, str(AGENT_DIR))
spec = importlib.util.spec_from_file_location("stage_agent", AGENT_DIR / "stage_agent.py")
stage_agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage_agent)
bridge_mod = sys.modules["tools.r1_speaker_bridge"]


class FakeAudioClient:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def _log(self, *call):
        with self.lock:
            self.calls.append(call)

    def PlayStream(self, app, stream_id, pcm):
        self._log("play", stream_id, len(pcm))
        return 0, None

    def PlayStop(self, app):
        self._log("stop")
        return 0

    def SetVolume(self, volume):
        self._log("volume", volume)
        return 0

    def GetVolume(self):
        return 0, {"volume": 60}

    def played(self):
        with self.lock:
            return [c for c in self.calls if c[0] == "play"]


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("127.0.0.1", 18787, timeout=10)
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(str(self.unix_path))


def request(path, method, url, body=None, headers=None):
    conn = UnixHTTP(path)
    sent = {"X-Van-Stage": "1"}
    sent.update(headers or {})
    conn.request(method, url, body=body, headers=sent)
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, (json.loads(data) if data else None)


HELPER = """\
#!{python}
import json, sys, threading, time
def report():
    while True:
        print(json.dumps({{"type": "state", "battery": 77, "fsm": 811, "battery_age_ms": 5, "fsm_age_ms": 5}}), flush=True)
        time.sleep(0.05)
threading.Thread(target=report, daemon=True).start()
for line in sys.stdin:
    words = line.split()
    if words[:1] == ["gesture"]:
        time.sleep(0.2)
        print(json.dumps({{"type": "gesture", "id": int(words[1]), "code": 0}}), flush=True)
"""


@pytest.fixture
def agent(tmp_path_factory):
    def start(*extra):
        base = Path(tmp_path_factory.mktemp("ag"))
        client = FakeAudioClient()
        stop = threading.Event()
        speaker_sock = base / "speaker.sock"
        bridge = bridge_mod.SpeakerBridge(client, app_name="test", log=lambda m: None)
        threading.Thread(target=bridge_mod.serve, args=(str(speaker_sock), bridge, stop), daemon=True).start()
        for _ in range(100):
            if speaker_sock.exists():
                break
            time.sleep(0.02)
        helper = base / "helper.py"
        helper.write_text(HELPER.format(python=sys.executable))
        helper.chmod(0o755)
        argv = ["--socket", str(base / "run" / "agent.sock"), "--speaker-socket", str(speaker_sock),
                "--robot-helper", str(helper), *extra]
        options = stage_agent.build_parser().parse_args(argv)
        options.gestures = stage_agent.parse_ids(options.gestures)
        speaker = stage_agent.R1SpeakerOutput(
            calls_factory=stage_agent.bridge_calls_factory(str(speaker_sock), timeout_sec=3.0), app_name="t")
        control = stage_agent.R1BridgeClient(str(speaker_sock), timeout_sec=3.0)
        speech = stage_agent.Speech(speaker, control)
        robot = stage_agent.RobotHelper([str(helper), "lo"])
        server = stage_agent.StageServer(options.socket, options, None, None, speech, robot)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append((server, speaker, control, robot, stop))
        return options.socket, client

    started = []
    yield start
    for server, speaker, control, robot, stop in started:
        server.shutdown()
        server.server_close()
        speaker.close()
        control.close()
        if robot.process is not None:
            robot.process.kill()
        stop.set()



def wait_for(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def pcm_seconds(seconds):
    return b"\x01\x00" * int(16000 * seconds)


def test_socket_is_owner_only_and_needs_the_header(agent):
    sock, _ = agent()
    assert sock.stat().st_mode & 0o777 == 0o600
    status, _ = request(sock, "GET", "/state", headers={"X-Van-Stage": "0"})
    assert status == 403


def test_state_reports_bridge_and_helper(agent):
    sock, _ = agent()
    assert wait_for(lambda: request(sock, "GET", "/state")[1]["robot"]["battery"] == 77)
    status, state = request(sock, "GET", "/state")
    assert status == 200
    assert state["bridge"] == {"ok": True, "volume": 60}
    assert state["robot"]["fsm"] == 811
    assert state["motion"] == {"allowed": False, "gestures": []}
    assert state["camera"] is False


def test_clip_plays_whole_through_the_bridge(agent):
    sock, client = agent()
    pcm = pcm_seconds(0.8)
    status, _ = request(sock, "POST", "/speak?id=cue0-1", pcm, {"Content-Type": "application/octet-stream"})
    assert status == 202
    assert wait_for(lambda: (request(sock, "GET", "/state")[1]["speech"]["last"] or {}).get("id") == "cue0-1")
    state = request(sock, "GET", "/state")[1]["speech"]
    assert state["speaking"] is None and state["last"]["ok"] is True
    assert sum(c[2] for c in client.played()) == len(pcm)
    assert len({c[1] for c in client.played()}) == 1  # one stream_id for the clip


def test_stop_cuts_the_clip_with_playstop(agent):
    sock, client = agent()
    request(sock, "POST", "/speak?id=long", pcm_seconds(4), {"Content-Type": "application/octet-stream"})
    assert wait_for(lambda: client.played())
    assert request(sock, "POST", "/stop")[0] == 200
    assert wait_for(lambda: ("stop",) in client.calls)
    assert wait_for(lambda: (request(sock, "GET", "/state")[1]["speech"]["last"] or {}).get("ok") is False)
    assert sum(c[2] for c in client.played()) < len(pcm_seconds(4))


def test_new_clip_supersedes_the_previous(agent):
    sock, client = agent()
    request(sock, "POST", "/speak?id=a", pcm_seconds(4), {"Content-Type": "application/octet-stream"})
    assert wait_for(lambda: client.played())
    request(sock, "POST", "/speak?id=b", pcm_seconds(0.4), {"Content-Type": "application/octet-stream"})
    assert wait_for(lambda: (request(sock, "GET", "/state")[1]["speech"]["last"] or {}).get("id") == "b")
    assert len({c[1] for c in client.played()}) == 2


def test_live_chunks_share_one_stream(agent):
    sock, client = agent()
    for index, end in ((0, "0"), (1, "0"), (2, "1")):
        status, _ = request(sock, "POST", f"/speak?id=live1&live=1&end={end}", pcm_seconds(0.3),
                            {"Content-Type": "application/octet-stream"})
        assert status == 202
    assert wait_for(lambda: (request(sock, "GET", "/state")[1]["speech"]["last"] or {}).get("id") == "live1")
    assert sum(c[2] for c in client.played()) == 3 * len(pcm_seconds(0.3))
    assert len({c[1] for c in client.played()}) == 1


def test_volume_goes_to_setvolume(agent):
    sock, client = agent()
    assert request(sock, "POST", "/volume", json.dumps({"volume": 40}))[0] == 200
    assert ("volume", 40) in client.calls
    assert request(sock, "POST", "/volume", json.dumps({"volume": 140}))[0] == 400


def test_gestures_refused_without_allow_motion(agent):
    sock, _ = agent("--gestures", "17")
    status, body = request(sock, "POST", "/gesture", json.dumps({"id": 17}))
    assert status == 403 and "disabled" in body["error"]


def test_gestures_only_from_the_tested_list(agent):
    sock, _ = agent("--allow-motion", "--gestures", "17")
    assert wait_for(lambda: request(sock, "GET", "/state")[1]["robot"]["fsm"] == 811)
    status, body = request(sock, "POST", "/gesture", json.dumps({"id": 26}))
    assert status == 403 and "tested" in body["error"]
    assert request(sock, "POST", "/gesture", json.dumps({"id": 17}))[0] == 202
    assert request(sock, "POST", "/gesture", json.dumps({"id": 17}))[0] == 409  # still running
    assert wait_for(lambda: (request(sock, "GET", "/state")[1]["robot"]["gesture"] or {}).get("code") == 0)


def test_helper_scaffolding_is_plain_python():
    # The agent runs under PC2's Python (3.10+), standard library only, plus the vendored modules.
    source = (AGENT_DIR / "stage_agent.py").read_text()
    imports = {line.split()[1].split(".")[0] for line in source.splitlines()
               if line.startswith(("import ", "from ")) and not line.startswith("from robot_rag")
               and not line.startswith("from tools")}
    assert imports <= set(sys.stdlib_module_names)
