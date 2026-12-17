#!/usr/bin/env python3
"""Vasily R1 speaker bridge: a unix-socket front for Unitree's AudioClient.

Python 3.8+, the standard library and Unitree's own ``unitree_sdk2py`` only (imported, never modified or
vendored). Our app runs on its own CPython 3.12, where cyclonedds (needed by unitree_sdk2py) may have no aarch64
wheel; this bridge runs under the robot's python3 that has unitree_sdk2py and does nothing but AudioClient calls:
PlayStream, PlayStop, SetVolume and GetVolume.

    python3 tools/r1_speaker_bridge.py --socket /opt/vasily/run/speaker.sock --interface eth0
    python3 tools/r1_speaker_bridge.py --interface eth0 --check     # one GetVolume, print it, exit

This file is the one place that knows the SDK calls and the wire protocol: robot_rag.assistant.r1_audio imports
it for both of its transports ("bridge" over the socket, "inprocess" with a direct AudioClient).

Wire protocol v1: every message is a u32 big-endian body length, then the body: u8 type + payload.
Requests (one reply each, in order):
  0x01 PCM     u8 len(stream_id), stream_id (ASCII), PCM 16-bit LE mono 16 kHz  -> PlayStream(app, id, pcm)
  0x02 STOP    -                                         -> PlayStop(app): barge-in / cancel, never a normal end
  0x03 VOLUME  u8 0..100                                 -> SetVolume(volume)
  0x04 PING    -                                         -> GetVolume(), the connectivity probe
Replies:
  0x80 OK      i32 big-endian SDK return code, then optional UTF-8 JSON (PING: the GetVolume data)
  0x81 ERROR   UTF-8 message
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import signal
import socket
import stat
import struct
import sys
import threading

PROTOCOL_VERSION = 1
MSG_PCM = 0x01
MSG_STOP = 0x02
MSG_VOLUME = 0x03
MSG_PING = 0x04
MSG_OK = 0x80
MSG_ERROR = 0x81
MAX_BODY_BYTES = 1 << 20  # ~32 s of PCM: far above one chunk, small enough to refuse garbage
MAX_STREAM_ID_BYTES = 64
_HEADER = struct.Struct(">I")
_CODE = struct.Struct(">i")

# Unitree SDK, confirmed in unitree_sdk2_python 814556d / unitree_sdk2 b7fec60: service "voice", the same protocol
# as C++ r1::AudioClient. PlayStream(app_name, stream_id, pcm bytes) -> (code, data); PlayStop(app_name) -> 0;
# SetVolume(int 0..100); GetVolume() is harmless and serves as the probe.
SDK_CHANNEL_MODULE = "unitree_sdk2py.core.channel"
SDK_AUDIO_MODULE = "unitree_sdk2py.g1.audio.g1_audio_client"
DEFAULT_APP_NAME = "vasily"
DEFAULT_SDK_TIMEOUT_SEC = 10.0
RUN_DIR_FALLBACK = "/opt/vasily/run"
MAX_CONCURRENT_CLIENTS = 8
MID_FRAME_TIMEOUT_SEC = 30.0

_channel_lock = threading.Lock()
_channel_state = {}


class ProtocolError(ValueError):
    """A malformed frame; the connection cannot be resynchronised."""


class BridgeError(RuntimeError):
    """The bridge answered ERROR."""


class BridgeStartError(RuntimeError):
    """The socket cannot be bound (another bridge runs, or the path is not a socket)."""


# --------------------------------------------------------------------------- wire protocol


def encode_frame(msg_type, payload=b""):
    if not 0 <= int(msg_type) <= 0xFF:
        raise ProtocolError("BAD_MESSAGE_TYPE")
    body_len = 1 + len(payload)
    if body_len > MAX_BODY_BYTES:
        raise ProtocolError("FRAME_TOO_LARGE")
    return _HEADER.pack(body_len) + bytes((int(msg_type),)) + bytes(payload)


def recv_exact(sock, size):
    chunks = []
    remaining = size
    while remaining:
        chunk = sock.recv(min(remaining, 65536))
        if not chunk:
            raise ConnectionError("PEER_CLOSED")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(sock, *, mid_frame_timeout=None):
    """Return (type, payload), or None when the peer closed cleanly between frames."""
    first = sock.recv(1 if mid_frame_timeout is not None else _HEADER.size)
    if not first:
        return None
    can_timeout = (
        mid_frame_timeout is not None
        and hasattr(sock, "gettimeout")
        and hasattr(sock, "settimeout")
    )
    prev_timeout = sock.gettimeout() if can_timeout else None
    if can_timeout:
        sock.settimeout(float(mid_frame_timeout))
    try:
        header = first if len(first) == _HEADER.size else first + recv_exact(sock, _HEADER.size - len(first))
        (body_len,) = _HEADER.unpack(header)
        if not 1 <= body_len <= MAX_BODY_BYTES:
            raise ProtocolError("BAD_FRAME_LENGTH")
        body = recv_exact(sock, body_len)
        return body[0], body[1:]
    finally:
        if can_timeout:
            try:
                sock.settimeout(prev_timeout)
            except OSError:
                pass


def encode_pcm(stream_id, pcm):
    try:
        sid = str(stream_id).encode("ascii")
    except UnicodeEncodeError:
        raise ProtocolError("BAD_STREAM_ID") from None
    if not 1 <= len(sid) <= MAX_STREAM_ID_BYTES:
        raise ProtocolError("BAD_STREAM_ID")
    if len(pcm) % 2:
        raise ProtocolError("ODD_PCM_LENGTH")
    return bytes((len(sid),)) + sid + bytes(pcm)


def decode_pcm(payload):
    if not payload:
        raise ProtocolError("EMPTY_PCM_FRAME")
    size = payload[0]
    if not 1 <= size <= MAX_STREAM_ID_BYTES or len(payload) < 1 + size:
        raise ProtocolError("BAD_STREAM_ID")
    try:
        stream_id = bytes(payload[1 : 1 + size]).decode("ascii")
    except UnicodeDecodeError:
        raise ProtocolError("BAD_STREAM_ID") from None
    pcm = bytes(payload[1 + size :])
    if len(pcm) % 2:
        raise ProtocolError("ODD_PCM_LENGTH")
    return stream_id, pcm


def encode_ok(code, data=None):
    payload = _CODE.pack(int(code))
    if data is not None:
        payload += json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
    return encode_frame(MSG_OK, payload)


def encode_error(message):
    return encode_frame(MSG_ERROR, str(message).encode("utf-8")[:1024])


def decode_reply(msg_type, payload):
    """(code, data) for OK; BridgeError for ERROR; ProtocolError for anything else."""
    if msg_type == MSG_ERROR:
        raise BridgeError(bytes(payload).decode("utf-8", "replace") or "BRIDGE_ERROR")
    if msg_type != MSG_OK or len(payload) < _CODE.size:
        raise ProtocolError("BAD_REPLY")
    (code,) = _CODE.unpack(bytes(payload[: _CODE.size]))
    rest = bytes(payload[_CODE.size :])
    try:
        data = json.loads(rest.decode("utf-8")) if rest else None
    except ValueError:
        raise ProtocolError("BAD_REPLY_DATA") from None
    return code, data


def sdk_code(result):
    """AudioClient calls return a code or (code, data); 0 is success."""
    if isinstance(result, tuple):
        result = result[0] if result else 0
    if result is None:
        return 0
    if isinstance(result, bool):
        return 0 if result else -1
    try:
        return int(result)
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------- Unitree SDK


def open_audio_client(network_interface=None, timeout_sec=DEFAULT_SDK_TIMEOUT_SEC,
                      import_module=importlib.import_module, channel_state=None):
    """Build Unitree's AudioClient; the DDS channel factory is initialised once per process."""
    channel = import_module(SDK_CHANNEL_MODULE)
    audio = import_module(SDK_AUDIO_MODULE)
    state = _channel_state if channel_state is None else channel_state
    with _channel_lock:
        if "interface" not in state:
            channel.ChannelFactoryInitialize(0, network_interface)
            state["interface"] = network_interface
    client = audio.AudioClient()
    client.SetTimeout(float(timeout_sec))
    client.Init()
    return client


def default_socket_path(uid=None):
    uid = os.getuid() if uid is None else int(uid)
    run_user = "/run/user/%d" % uid
    if os.path.isdir(run_user):
        return run_user + "/vasily-speaker.sock"
    return RUN_DIR_FALLBACK + "/speaker.sock"


# --------------------------------------------------------------------------- server


def _log_stderr(message):
    print("r1_speaker_bridge: " + message, file=sys.stderr, flush=True)


def _peer_uid_allowed(conn):
    if not hasattr(socket, "SO_PEERCRED") or not hasattr(os, "getuid"):
        return True
    try:
        cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", cred)
        return uid == os.getuid()
    except OSError:
        return False


def _send_with_timeout(conn, data, timeout_sec):
    can_timeout = timeout_sec is not None and hasattr(conn, "gettimeout") and hasattr(conn, "settimeout")
    prev_timeout = conn.gettimeout() if can_timeout else None
    if can_timeout:
        conn.settimeout(float(timeout_sec))
    try:
        conn.sendall(data)
    finally:
        if can_timeout:
            try:
                conn.settimeout(prev_timeout)
            except OSError:
                pass


class SpeakerBridge:
    """Turns decoded requests into AudioClient calls, one SDK call at a time, and never anything else."""

    def __init__(self, client, app_name=DEFAULT_APP_NAME, log=None):
        self._client = client
        self.app_name = str(app_name)
        self._log = log or _log_stderr
        self._lock = threading.Lock()

    def handle(self, msg_type, payload):
        """Run one request; returns the encoded reply frame."""
        try:
            if msg_type == MSG_PCM:
                stream_id, pcm = decode_pcm(payload)
                with self._lock:
                    result = self._client.PlayStream(self.app_name, stream_id, pcm)
                return encode_ok(sdk_code(result))
            if msg_type == MSG_STOP:
                if payload:
                    raise ProtocolError("STOP_TAKES_NO_PAYLOAD")
                with self._lock:
                    result = self._client.PlayStop(self.app_name)
                return encode_ok(sdk_code(result))
            if msg_type == MSG_VOLUME:
                if len(payload) != 1 or payload[0] > 100:
                    raise ProtocolError("BAD_VOLUME")
                with self._lock:
                    result = self._client.SetVolume(int(payload[0]))
                return encode_ok(sdk_code(result))
            if msg_type == MSG_PING:
                with self._lock:
                    result = self._client.GetVolume()
                data = result[1] if isinstance(result, tuple) and len(result) > 1 else None
                return encode_ok(sdk_code(result), data)
            return encode_error("UNKNOWN_MESSAGE_TYPE")
        except ProtocolError as exc:
            return encode_error(str(exc))
        except Exception as exc:  # an SDK failure is reported to the client, never kills the bridge
            self._log("SDK call failed: %s" % type(exc).__name__)
            return encode_error("SDK_CALL_FAILED:" + type(exc).__name__)

    def serve_connection(self, conn, *, mid_frame_timeout=MID_FRAME_TIMEOUT_SEC):
        """Answer requests on one connected socket until the peer closes it."""
        try:
            while True:
                try:
                    frame = read_frame(conn, mid_frame_timeout=mid_frame_timeout)
                except ProtocolError as exc:
                    try:
                        _send_with_timeout(conn, encode_error(str(exc)), mid_frame_timeout)
                    except OSError:
                        pass
                    return
                except OSError:
                    return
                if frame is None:
                    return
                _send_with_timeout(conn, self.handle(frame[0], frame[1]), mid_frame_timeout)
        except OSError:
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass


def bind_socket(path, mode=0o660):
    """Bind a listening unix socket at ``path``; a stale socket file is replaced, anything else is refused."""
    directory = os.path.dirname(path) or "."
    if not os.path.isdir(directory):
        os.makedirs(directory, mode=0o770, exist_ok=True)
    if os.path.lexists(path):
        if not stat.S_ISSOCK(os.lstat(path).st_mode):
            raise BridgeStartError("refusing to replace %s: not a socket" % path)
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(path)
        except OSError:
            os.unlink(path)  # left behind by a previous run
        else:
            raise BridgeStartError("another bridge is listening on %s" % path)
        finally:
            probe.close()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    try:
        listener.bind(path)
        bound = True
        os.chmod(path, mode)
        listener.listen(4)
    except OSError:
        listener.close()
        if bound:
            try:
                os.unlink(path)
            except OSError:
                pass
        raise
    return listener


def serve(path, bridge, stop_event, mode=0o660, accept_timeout=0.5, log=None):
    """Accept connections until ``stop_event`` is set; each connection is served on its own thread."""
    log = log or _log_stderr
    listener = bind_socket(path, mode)
    slots = threading.Semaphore(MAX_CONCURRENT_CLIENTS)
    log("listening on %s (app_name=%s)" % (path, bridge.app_name))
    try:
        listener.settimeout(accept_timeout)
        while not stop_event.is_set():
            try:
                conn, _addr = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if stop_event.is_set():
                    break
                continue
            if not _peer_uid_allowed(conn):
                log("rejected peer with different uid")
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            if not slots.acquire(blocking=False):
                log("too many concurrent connections")
                try:
                    _send_with_timeout(conn, encode_error("TOO_MANY_CLIENTS"), 1.0)
                except OSError:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            conn.settimeout(None)

            def _serve_and_release(sock=conn):
                try:
                    bridge.serve_connection(sock)
                finally:
                    slots.release()

            threading.Thread(target=_serve_and_release, name="r1-speaker-conn", daemon=True).start()
    finally:
        listener.close()
        try:
            if stat.S_ISSOCK(os.lstat(path).st_mode):
                os.unlink(path)
        except OSError:
            pass


def main(argv=None, open_client=open_audio_client):
    parser = argparse.ArgumentParser(description="Vasily R1 speaker bridge: Unitree AudioClient over a unix socket")
    parser.add_argument("--socket", default=None,
                        help="unix socket (default /run/user/<uid>/vasily-speaker.sock, else /opt/vasily/run/speaker.sock)")
    parser.add_argument("--interface", default=None,
                        help="network interface for Unitree DDS, the one on 192.168.123.x, e.g. eth0 (default: SDK's)")
    parser.add_argument("--app-name", default=DEFAULT_APP_NAME, help="AudioClient app_name (default: vasily)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_SDK_TIMEOUT_SEC, help="AudioClient SetTimeout, s")
    parser.add_argument("--volume", type=int, default=None, help="SetVolume 0..100 once at start")
    parser.add_argument("--socket-mode", default="660", help="octal permissions of the socket file (default 660)")
    parser.add_argument("--check", action="store_true", help="probe the speaker with GetVolume and exit")
    args = parser.parse_args(argv)
    if not (0.0 < args.timeout < float("inf")):
        parser.error("--timeout must be a positive finite number")
    if not (args.app_name or "").strip():
        parser.error("--app-name must not be empty")
    if args.volume is not None and not 0 <= args.volume <= 100:
        parser.error("--volume must be 0..100")
    try:
        mode = int(args.socket_mode, 8)
    except ValueError:
        parser.error("--socket-mode must be octal, e.g. 660")
    try:
        client = open_client(args.interface, args.timeout)
    except ImportError as exc:
        _log_stderr("unitree_sdk2py is not importable in this python: %s" % exc)
        return 2
    bridge = SpeakerBridge(client, app_name=args.app_name)
    code, data = _local_call(bridge, MSG_PING)
    if args.check:
        print(json.dumps({"get_volume_code": code, "data": data}, ensure_ascii=False))
        return 0 if code == 0 else 1
    if code != 0:
        _log_stderr("GetVolume returned %s; serving anyway" % code)
    if args.volume is not None:
        code, data = _local_call(bridge, MSG_VOLUME, bytes((args.volume,)))
        if code != 0:
            _log_stderr("SetVolume returned %s (%s)" % (code, data))
    stop_event = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_unused: stop_event.set())
    try:
        serve(args.socket or default_socket_path(), bridge, stop_event, mode=mode)
    except (BridgeStartError, OSError) as exc:
        _log_stderr(str(exc))
        return 2
    return 0


def _local_call(bridge, msg_type, payload=b""):
    """Run one request in-process (start-up probe / volume): (code, data), or (-1, message) on ERROR."""
    frame = bridge.handle(msg_type, payload)
    try:
        return decode_reply(frame[_HEADER.size], frame[_HEADER.size + 1 :])
    except BridgeError as exc:
        return -1, str(exc)


if __name__ == "__main__":
    sys.exit(main())
