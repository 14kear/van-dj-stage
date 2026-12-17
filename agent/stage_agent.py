"""VAN DJ stage agent on R1 PC2: robot speaker, microphones, camera and gestures for the stage laptop.

Forked from r1_telepresence/server.py (PC2 snapshot, r1-local-tools-eeb5967): same owner-only unix socket, same
camera helper framing, same microphone stream. The speaker goes through the existing speaker bridge with
robot_rag.assistant.r1_audio (vendored unchanged from robot-consul). Gestures and telemetry go through the
van_stage_robot helper, built against the Unitree SDK2 already installed on PC2.

The laptop reaches the socket only through SSH:
    ssh -L 127.0.0.1:18787:/home/unitree/van-stage/run/agent.sock unitree@PC2 ...

Nothing here changes the robot's configuration, firmware or other services. Motion is refused unless the agent
was started with --allow-motion and the gesture id is in --gestures.
"""

import argparse
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import struct
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty, Queue
from threading import Event, Lock, Thread
from time import monotonic

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from robot_rag.assistant.r1_audio import (  # noqa: E402
    SAMPLE_RATE,
    R1BridgeClient,
    R1MulticastMicStream,
    R1SpeakerOutput,
    bridge_calls_factory,
)
from robot_rag.voice.contracts import VoiceError  # noqa: E402
from tools.r1_speaker_bridge import BridgeError  # noqa: E402

HEADER = struct.Struct("!I")
MAX_JPEG = 4 << 20
MAX_SPEECH_BYTES = 3 * 60 * SAMPLE_RATE * 2  # 3 minutes of 16 kHz mono PCM16
MAX_CHUNK_BYTES = 1 << 20
WALKING_FSM = frozenset((811, 816, 830, 831))  # gestures run only while the robot walks/balances
RELEASE_ARM = 99
STREAM_ID = re.compile(r"[A-Za-z0-9_.:-]{1,48}")


# --------------------------------------------------------------------------- camera (from r1_telepresence)


def read_pipe(fd, size, deadline):
    result = bytearray()
    while len(result) < size:
        remaining = deadline - monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise TimeoutError("Camera helper stopped sending frames")
        data = os.read(fd, size - len(result))
        if not data:
            raise EOFError("Camera helper stopped")
        result.extend(data)
    return bytes(result)


def camera_frames(command):
    with subprocess.Popen(command, stdout=subprocess.PIPE, bufsize=0) as process:
        try:
            fd = process.stdout.fileno()
            while True:
                deadline = monotonic() + 4
                size, = HEADER.unpack(read_pipe(fd, HEADER.size, deadline))
                if size > MAX_JPEG:
                    raise ValueError("Invalid camera frame length")
                yield read_pipe(fd, size, deadline)
        finally:
            if process.poll() is None:
                process.kill()


# --------------------------------------------------------------------------- speaker


class Speech:
    """What the robot says: one current item, either a whole clip or a live stream of chunks.

    A new item supersedes the previous one (fresh stream_id, as r1_audio does); stop() cancels it with PlayStop.
    """

    def __init__(self, speaker, control):
        self.speaker = speaker          # R1SpeakerOutput
        self.control = control          # R1BridgeClient for STOP / VOLUME / PING
        self.lock = Lock()
        self.current = None             # dict: id, kind, started, seconds, done, ok, cancel Event
        self.live_queue = None
        self.last = None

    def _begin(self, item_id, kind, seconds):
        with self.lock:
            previous = self.current
            if previous is not None:
                previous["cancel"].set()
            item = {"id": item_id, "kind": kind, "started": monotonic(), "seconds": seconds,
                    "done": False, "ok": None, "cancel": Event()}
            self.current = item
            self.live_queue = None
        return item

    def _end(self, item, ok):
        with self.lock:
            item["done"] = True
            item["ok"] = bool(ok)
            if self.current is item:
                self.current = None
                self.last = {k: item[k] for k in ("id", "kind", "ok")}

    def play_clip(self, item_id, pcm):
        item = self._begin(item_id, "clip", len(pcm) / (2.0 * SAMPLE_RATE))
        player = self.speaker.player()

        def run():
            ok = False
            try:
                ok = player.play_pcm(pcm, lambda: not item["cancel"].is_set())
            except Exception as error:  # the bridge vanished, the robot refused: report, never crash the agent
                log("speech %s failed: %s" % (item_id, error))
            finally:
                self._end(item, ok)

        Thread(target=run, name="van-clip", daemon=True).start()
        return item

    def live_chunk(self, item_id, pcm, end):
        with self.lock:
            item = self.current
            queue = self.live_queue if item is not None and item["id"] == item_id and item["kind"] == "live" else None
        if queue is None:
            item = self._begin(item_id, "live", None)
            queue = Queue()
            stream = self.speaker.open_stream()
            with self.lock:
                self.live_queue = queue

            def run():
                ok = False
                try:
                    while not item["cancel"].is_set():
                        try:
                            data = queue.get(timeout=5.0)
                        except Empty:
                            break  # the laptop stopped sending: end what was sent
                        if data is None:
                            break
                        stream.write(data)
                    if item["cancel"].is_set():
                        stream.abort()
                    else:
                        ok = stream.finish()
                except Exception as error:
                    log("live speech %s failed: %s" % (item_id, error))
                finally:
                    stream.close()
                    self._end(item, ok)

            Thread(target=run, name="van-live", daemon=True).start()
        if pcm:
            queue.put(pcm)
        if end:
            queue.put(None)
        return item

    def stop(self):
        with self.lock:
            item = self.current
        if item is not None:
            item["cancel"].set()
        self.speaker.stop()
        try:  # also stop sound this agent does not track (a clip of an earlier run, the robot's own TTS)
            self.control.stop("")
        except (VoiceError, BridgeError) as error:
            log("PlayStop failed: %s" % error)

    def state(self):
        with self.lock:
            item = self.current
            last = self.last
        if item is None:
            return {"speaking": None, "last": last}
        elapsed = monotonic() - item["started"]
        return {"speaking": {"id": item["id"], "kind": item["kind"], "elapsed": round(elapsed, 2),
                             "seconds": item["seconds"]}, "last": last}


# --------------------------------------------------------------------------- gestures and telemetry


class RobotHelper:
    """The van_stage_robot process: JSON lines out (state, gesture results), text commands in."""

    def __init__(self, command):
        self.command = command
        self.lock = Lock()
        self.state = {"available": False, "battery": None, "fsm": None, "error": None, "gesture": None}
        self.process = None
        if command:
            Thread(target=self._run, name="van-robot", daemon=True).start()
        else:
            self.state["error"] = "helper not built"

    def _run(self):
        while True:
            try:
                self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                text=True, bufsize=1)
                with self.lock:
                    self.state.update(available=True, error=None)
                for line in self.process.stdout:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    with self.lock:
                        if message.get("type") == "state":
                            self.state.update(battery=message.get("battery"), fsm=message.get("fsm"),
                                              battery_age_ms=message.get("battery_age_ms"),
                                              fsm_age_ms=message.get("fsm_age_ms"))
                        elif message.get("type") == "gesture":
                            self.state["gesture"] = {"id": message.get("id"), "code": message.get("code"),
                                                     "running": False}
                code = self.process.wait()
                error = "helper exited with code %s" % code
            except OSError as exc:
                error = "helper failed to start: %s" % exc
            with self.lock:
                self.state.update(available=False, error=error)
            log(error)
            Event().wait(3.0)

    def gesture(self, action_id):
        with self.lock:
            if not self.state["available"] or self.process is None:
                return "helper unavailable"
            current = self.state.get("gesture") or {}
            if current.get("running"):
                return "busy"
            fsm = self.state.get("fsm")
            if action_id != RELEASE_ARM and fsm is not None and fsm not in WALKING_FSM:
                return "robot is not in the walking state (fsm %s)" % fsm
            self.state["gesture"] = {"id": action_id, "code": None, "running": True}
            try:
                self.process.stdin.write("gesture %d\n" % action_id)
                self.process.stdin.flush()
            except OSError as exc:
                self.state["gesture"] = None
                return "helper write failed: %s" % exc
        return None

    def snapshot(self):
        with self.lock:
            return dict(self.state)


def log(message):
    print("van-stage: %s" % message, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- HTTP over the owner-only socket


class StageServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, socket_path, options, camera_factory, mic_factory, speech, robot):
        self.socket_path = socket_path
        self.bound_socket = None
        self.address_family = socket.AF_UNIX
        self.options = options
        self.camera_factory = camera_factory
        self.mic_factory = mic_factory
        self.speech = speech
        self.robot = robot
        self.camera_lock = Lock()
        self.mic_lock = Lock()
        self.ping_lock = Lock()
        self.bridge_state = None
        self.bridge_checked = 0.0
        super().__init__(str(socket_path), StageRequest)

    def server_bind(self):
        # Bind before starting any workers, so other users never see a writable socket (as r1_telepresence).
        self.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.socket_path.unlink(missing_ok=True)
        previous_mask = os.umask(0o177)
        try:
            self.socket.bind(self.server_address)
            self.bound_socket = self.socket_path.lstat()
        finally:
            os.umask(previous_mask)

    def server_close(self):
        super().server_close()
        if self.bound_socket is not None:
            # A reconnect can bind a replacement before the old SSH session exits.
            try:
                if os.path.samestat(self.bound_socket, self.socket_path.lstat()):
                    self.socket_path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            self.bound_socket = None


class StageRequest(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def address_string(self):
        return "SSH socket"

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_request(self, code="-", size="-"):
        pass

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass

    def allowed(self):
        # The forwarded port is on the laptop's loopback: refuse browsers (no custom header without CORS) and
        # DNS rebinding (Host must be loopback).
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost") or self.headers.get("X-Van-Stage") != "1":
            self.json(403, {"error": "forbidden"})
            return False
        return True

    def json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit):
        size = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not size.isdigit() or int(size) > limit:
            self.json(413 if size.isdigit() else 411, {"error": "bad length"})
            return None
        data = self.rfile.read(int(size))
        if len(data) != int(size):
            self.json(400, {"error": "short body"})
            return None
        return data

    # -- GET
    def do_GET(self):
        if not self.allowed():
            return
        if self.path == "/state":
            self.json(200, self.state())
        elif self.path in ("/camera", "/mic"):
            self.stream()
        else:
            self.json(404, {"error": "not found"})

    def state(self):
        server = self.server
        with server.ping_lock:
            # GetVolume shares the bridge with PlayStream: probe at most every 2 s, not on every poll.
            if server.bridge_state is None or monotonic() - server.bridge_checked > 2.0:
                try:
                    code, data = server.speech.control.ping()
                    volume = data.get("volume") if isinstance(data, dict) else None
                    server.bridge_state = {"ok": code == 0, "volume": volume}
                except (VoiceError, BridgeError) as error:
                    server.bridge_state = {"ok": False, "error": str(error)}
                server.bridge_checked = monotonic()
            bridge = dict(server.bridge_state)
        return {
            "agent": "van-stage/1",
            "bridge": bridge,
            "speech": server.speech.state(),
            "robot": server.robot.snapshot(),
            "motion": {"allowed": server.options.allow_motion, "gestures": sorted(server.options.gestures)},
            "camera": server.options.camera_helper is not None,
        }

    def packet(self, data):
        self.wfile.write(HEADER.pack(len(data)) + data)
        self.wfile.flush()

    def stream(self):
        server = self.server
        is_camera = self.path == "/camera"
        if is_camera and server.options.camera_helper is None:
            self.json(503, {"error": "camera helper not built"})
            return
        lock = server.camera_lock if is_camera else server.mic_lock
        if not lock.acquire(blocking=False):
            self.json(409, {"error": "already streaming"})
            return
        self.close_connection = True
        try:
            if is_camera:
                frames = server.camera_factory()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    for frame in frames:
                        self.packet(frame)
                finally:
                    frames.close()
                return
            mic = server.mic_factory()
            try:
                mic.start()
            except (OSError, VoiceError) as error:
                log("microphone unavailable: %s" % error)
                self.json(503, {"error": "microphone unavailable"})
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while (frame := mic.read_frame(timeout_sec=0.25)) is not None:
                    self.packet(frame)  # b"" keeps the connection alive while the mic is silent
            finally:
                mic.close()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass
        except (OSError, EOFError, ValueError) as error:
            log("%s stream ended: %s" % (self.path, error))
        finally:
            lock.release()

    # -- POST
    def do_POST(self):
        if not self.allowed():
            return
        path, _, query = self.path.partition("?")
        params = dict(part.split("=", 1) for part in query.split("&") if "=" in part)
        speech = self.server.speech
        if path == "/speak":
            item_id = params.get("id", "")
            if not STREAM_ID.fullmatch(item_id):
                self.json(400, {"error": "bad id"})
                return
            live = params.get("live") == "1"
            pcm = self.body(MAX_CHUNK_BYTES if live else MAX_SPEECH_BYTES)
            if pcm is None:
                return
            if len(pcm) % 2 or (not live and not pcm):
                self.json(400, {"error": "PCM16 mono 16 kHz expected"})
                return
            if live:
                speech.live_chunk(item_id, pcm, params.get("end") == "1")
            else:
                speech.play_clip(item_id, pcm)
            self.json(202, {"id": item_id})
        elif path == "/stop":
            speech.stop()
            self.json(200, {"stopped": True})
        elif path == "/volume":
            data = self.body(64)
            if data is None:
                return
            try:
                volume = int(json.loads(data)["volume"])
                if not 0 <= volume <= 100:
                    raise ValueError
                code, _ = speech.control.set_volume(volume)
            except (ValueError, KeyError, TypeError):
                self.json(400, {"error": "volume 0..100 expected"})
                return
            except (VoiceError, BridgeError) as error:
                self.json(503, {"error": str(error)})
                return
            with self.server.ping_lock:
                self.server.bridge_state = None
            self.json(200 if code == 0 else 502, {"code": code})
        elif path == "/gesture":
            data = self.body(64)
            if data is None:
                return
            try:
                action_id = int(json.loads(data)["id"])
            except (ValueError, KeyError, TypeError):
                self.json(400, {"error": "gesture id expected"})
                return
            options = self.server.options
            if not options.allow_motion:
                self.json(403, {"error": "motion is disabled on the agent"})
                return
            if action_id != RELEASE_ARM and action_id not in options.gestures:
                self.json(403, {"error": "gesture %d is not in the tested list" % action_id})
                return
            problem = self.server.robot.gesture(action_id)
            if problem:
                self.json(409, {"error": problem})
                return
            self.json(202, {"id": action_id})
        else:
            self.json(404, {"error": "not found"})


def parse_ids(value):
    ids = set()
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if part:
            ids.add(int(part))
    return ids


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--socket", type=Path, required=True, help="Owner-only unix socket for the SSH forward")
    parser.add_argument("--interface", default="eth10", help="PC2 interface on 192.168.123.0/24")
    parser.add_argument("--speaker-socket", default="/opt/vasily/run/speaker.sock")
    parser.add_argument("--camera-helper", type=Path, help="Built camera helper (r1_telepresence_camera)")
    parser.add_argument("--robot-helper", type=Path, help="Built van_stage_robot")
    parser.add_argument("--allow-motion", action="store_true", help="Allow gestures (tested ids only)")
    parser.add_argument("--gestures", default="", help="Comma-separated gesture ids that passed a safe test")
    parser.add_argument("--volume", type=int, help="SetVolume once at start (0..100)")
    parser.add_argument("--exit-on-stdin-eof", action="store_true", help="Stop when stdin closes (SSH session)")
    return parser


def main(argv=None):
    options = build_parser().parse_args(argv)
    options.gestures = parse_ids(options.gestures)

    for name in ("camera_helper", "robot_helper"):
        path = getattr(options, name)
        if path is not None and not (path.is_file() and os.access(path, os.X_OK)):
            log("%s %s is missing, the feature is off" % (name.replace("_", " "), path))
            setattr(options, name, None)

    speaker = R1SpeakerOutput(calls_factory=bridge_calls_factory(options.speaker_socket, timeout_sec=3.0),
                              app_name="van-stage", volume=options.volume)
    control = R1BridgeClient(options.speaker_socket, timeout_sec=3.0)
    speech = Speech(speaker, control)
    robot = RobotHelper([str(options.robot_helper), options.interface] if options.robot_helper else None)

    def camera_factory():
        return camera_frames([str(options.camera_helper), options.interface])

    def mic_factory():
        return R1MulticastMicStream(network_interface=options.interface, max_queue_frames=32)

    def stop_process(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_process)
    signal.signal(signal.SIGHUP, stop_process)

    def watch_stdin():
        # Without a tty, a closed SSH session shows up as EOF on stdin rather than SIGHUP: stop with it.
        try:
            while sys.stdin.buffer.read(4096):
                pass
        except OSError:
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    with StageServer(options.socket, options, camera_factory, mic_factory, speech, robot) as server:
        if options.exit_on_stdin_eof:
            Thread(target=watch_stdin, name="van-stdin", daemon=True).start()
        print("ready %s" % options.socket, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            speech.stop()
            speaker.close()
            control.close()
            if robot.process is not None and robot.process.poll() is None:
                robot.process.terminate()


if __name__ == "__main__":
    main()
