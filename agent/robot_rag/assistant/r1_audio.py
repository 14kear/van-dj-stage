"""Unitree R1 EDU on-robot audio for Vasily: the raw microphone multicast and the AudioClient speaker.

Nothing here opens a socket, imports Unitree's SDK or starts a thread on import or construction, and every
network/SDK edge is injectable, so tests need neither the SDK nor a robot.

* Microphones: UDP multicast 239.168.123.161:5555, joined (IP_ADD_MEMBERSHIP) on the local interface whose
  IPv4 is 192.168.123.x; PCM 16 kHz mono s16le in 5120-byte datagrams (160 ms). The robot sends it only in its
  wake-up mode, so long silences without datagrams are normal.
* Speaker: Unitree's AudioClient (service "voice"). PlayStream(app_name, stream_id, pcm) with a fresh stream_id
  per answer (the same id continues from the robot's cache, a new id interrupts); PlayStop(app_name) only on
  barge-in or cancel, never at a normal end, because it would cut queued audio.

The SDK calls and the speaker wire protocol live in one place, ``tools/r1_speaker_bridge.py`` (stdlib plus
unitree_sdk2py, Python 3.8). Transport "bridge" (default) talks to that bridge over a unix socket, so the SDK may
live in the robot's own python3; transport "inprocess" builds the AudioClient here, when the SDK imports in our
venv. Our code only imports and calls the SDK; it never modifies or vendors it.
"""
from array import array
from collections import deque
from dataclasses import dataclass
import importlib
import ipaddress
import math
from queue import Empty, Full, Queue
import socket
import struct
import sys
from threading import Event, Lock, Thread, current_thread
import time
from time import monotonic
from typing import Any, Callable

from ..voice.contracts import VoiceError

SAMPLE_RATE = 16000
R1_MIC_GROUP = "239.168.123.161"
R1_MIC_PORT = 5555
R1_INTERNAL_SUBNET = "192.168.123.0/24"
_SIOCGIFADDR = 0x8915  # Linux ioctl: primary IPv4 address of a network interface
_PACING_EPSILON_SEC = 0.001  # waits shorter than this are not worth taking
BRIDGE_MODULE = "tools.r1_speaker_bridge"


def _warn_stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- local interfaces


def list_ipv4_interfaces() -> list[tuple[str, str]]:
    """(name, IPv4) of the local interfaces on Linux, via SIOCGIFADDR; [] where that is unavailable."""
    if not sys.platform.startswith("linux"):
        return []
    try:
        import fcntl
        names = [name for _index, name in socket.if_nameindex()]
    except (ImportError, OSError):
        return []
    found: list[tuple[str, str]] = []
    for name in names:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR, struct.pack("256s", name.encode("utf-8")[:15]))
            found.append((name, socket.inet_ntoa(packed[20:24])))
        except OSError:
            continue
        finally:
            probe.close()
    return found


def _ipv4(value: str, code: str) -> str:
    try:
        address = ipaddress.ip_address(str(value))
    except ValueError:
        raise VoiceError(code) from None
    if address.version != 4 or address.is_multicast or address.is_unspecified:
        raise VoiceError(code)
    return str(address)


def _subnet(value: str) -> ipaddress.IPv4Network:
    try:
        net = ipaddress.ip_network(str(value), strict=False)
    except ValueError:
        raise VoiceError("INVALID_LOCAL_SUBNET") from None
    if net.version != 4:
        raise VoiceError("INVALID_LOCAL_SUBNET")
    return net


def resolve_interface_ipv4(
    *,
    interface_ip: str | None = None,
    network_interface: str | None = None,
    local_subnet: str = R1_INTERNAL_SUBNET,
    lister: Callable[[], list[tuple[str, str]]] = list_ipv4_interfaces,
) -> str:
    """Local IPv4 to join the mic group on: explicit, else that of the named interface, else the one in the subnet."""
    if interface_ip:
        return _ipv4(interface_ip, "INVALID_R1_INTERFACE_IP")
    pairs = list(lister())
    if network_interface:
        for name, ip in pairs:
            if name == network_interface:
                return _ipv4(ip, "INVALID_R1_INTERFACE_IP")
        raise VoiceError(f"R1_INTERFACE_NOT_FOUND:{network_interface}")
    net = _subnet(local_subnet)
    for _name, ip in pairs:
        if ipaddress.ip_address(ip) in net:
            return ip
    raise VoiceError(f"R1_INTERFACE_NOT_FOUND: no local IPv4 in {net}; set audio_stream.interface_ip")


def resolve_interface_name(
    *,
    network_interface: str | None = None,
    local_subnet: str = R1_INTERNAL_SUBNET,
    lister: Callable[[], list[tuple[str, str]]] = list_ipv4_interfaces,
) -> str | None:
    """Interface name for Unitree's DDS: explicit, else the one on the internal subnet, else None (SDK default)."""
    if network_interface:
        return network_interface
    net = _subnet(local_subnet)
    for name, ip in lister():
        if ipaddress.ip_address(ip) in net:
            return name
    return None


# --------------------------------------------------------------------------- microphone


def _udp_socket():
    return socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)


class R1MulticastMicStream:
    """AudioStreamSource for the R1 microphones: multicast PCM16 datagrams re-chunked into exact 20 ms frames.

    read_frame() returns a frame, b"" while running with nothing new (the mic is silent outside wake-up mode),
    and None once stopped. A daemon thread receives with a short socket timeout, so stop() returns within about
    recv_timeout_sec and never blocks shutdown; socket errors reopen the socket after reopen_delay_sec.
    all_zero_last_second() is the cheap check for a mic that sends datagrams of zero samples only.
    """

    def __init__(
        self,
        *,
        group: str = R1_MIC_GROUP,
        port: int = R1_MIC_PORT,
        interface_ip: str | None = None,
        network_interface: str | None = None,
        local_subnet: str = R1_INTERNAL_SUBNET,
        sample_rate: int = SAMPLE_RATE,
        frame_ms: int = 20,
        channels: int = 1,
        max_queue_frames: int = 250,
        recv_timeout_sec: float = 0.2,
        recv_buffer_bytes: int = 1 << 18,
        reopen_delay_sec: float = 0.5,
        silence_warning_sec: float = 5.0,
        socket_factory: Callable[[], Any] | None = None,
        interface_lister: Callable[[], list[tuple[str, str]]] | None = None,
        clock: Callable[[], float] = monotonic,
        warn: Callable[[str], None] | None = None,
    ):
        if sample_rate != SAMPLE_RATE or channels != 1 or frame_ms not in (10, 20, 30):
            raise VoiceError("INVALID_AUDIO_STREAM_CONFIG")
        try:
            group_ip = ipaddress.ip_address(str(group))
        except ValueError:
            raise VoiceError("INVALID_R1_MIC_GROUP") from None
        if group_ip.version != 4 or not group_ip.is_multicast:
            raise VoiceError("INVALID_R1_MIC_GROUP")
        if type(port) is not int or not 1 <= port <= 65535:
            raise VoiceError("INVALID_R1_MIC_PORT")
        if interface_ip:
            _ipv4(interface_ip, "INVALID_R1_INTERFACE_IP")
        _subnet(local_subnet)
        self.group = str(group_ip)
        self.port = port
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.frame_bytes = (sample_rate * frame_ms // 1000) * 2
        self.recv_timeout_sec = max(0.01, float(recv_timeout_sec))
        self.recv_buffer_bytes = int(recv_buffer_bytes)
        self.reopen_delay_sec = max(0.0, float(reopen_delay_sec))
        self.silence_warning_sec = float(silence_warning_sec)
        self._configured_ip = interface_ip
        self._network_interface = network_interface
        self._local_subnet = local_subnet
        self._socket_factory = socket_factory or _udp_socket
        self._lister = interface_lister or list_ipv4_interfaces
        self._clock = clock
        self._warn = warn or _warn_stderr
        self._queue: Queue[bytes | None] = Queue(maxsize=max(16, int(max_queue_frames)))
        self._residual = bytearray()
        self._recent = bytearray()  # the last second of received PCM, for rms_last_second()
        self._recent_max = sample_rate * 2
        self._buf_lock = Lock()
        self._stop_ev = Event()
        self._thread: Thread | None = None
        self._running = False
        self._started_at = 0.0
        self._silence_warned = False
        self._zero_warned = False
        self._zero_run_since: float | None = None
        self.interface_ip: str | None = None
        self.bound_to_group = False
        self.datagrams = 0
        self.frames = 0
        self.overflow_drops = 0
        self.odd_datagrams = 0
        self.socket_errors = 0
        self.reopen_count = 0
        self.last_source: str | None = None
        self.last_datagram_at: float | None = None
        self.last_nonzero_at: float | None = None

    def _open_socket(self, interface_ip: str):
        try:
            sock = self._socket_factory()
        except OSError:
            raise VoiceError("R1_MIC_SOCKET_FAILED") from None
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.recv_buffer_bytes)
            except OSError:
                pass
            try:
                # Bound to the group address, only datagrams sent to this group reach us (no unicast to :5555).
                sock.bind((self.group, self.port))
                self.bound_to_group = True
            except OSError:
                sock.bind(("", self.port))  # platforms that cannot bind a group address
                self.bound_to_group = False
            mreq = struct.pack("=4s4s", socket.inet_aton(self.group), socket.inet_aton(interface_ip))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(self.recv_timeout_sec)
        except OSError:
            self._close_socket(sock)
            raise VoiceError("R1_MIC_MULTICAST_JOIN_FAILED") from None
        return sock

    @staticmethod
    def _close_socket(sock) -> None:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def start(self) -> None:
        if self._running:
            return
        interface_ip = resolve_interface_ipv4(
            interface_ip=self._configured_ip,
            network_interface=self._network_interface,
            local_subnet=self._local_subnet,
            lister=self._lister,
        )
        sock = self._open_socket(interface_ip)
        while True:  # stale frames and a sentinel left by a previous stop()
            try:
                self._queue.get_nowait()
            except Empty:
                break
        with self._buf_lock:
            self._residual.clear()
            self._recent.clear()
        self.interface_ip = interface_ip
        self._stop_ev.clear()
        self._started_at = float(self._clock())
        self._silence_warned = False
        self._zero_warned = False
        self._zero_run_since = None
        self._running = True
        self._thread = Thread(target=self._receive_loop, args=(sock,), name="vasily-r1-mic", daemon=True)
        self._thread.start()

    def _receive_loop(self, sock) -> None:
        try:
            while not self._stop_ev.is_set():
                if sock is None:
                    if self._stop_ev.wait(self.reopen_delay_sec):
                        break
                    try:
                        sock = self._open_socket(self.interface_ip or "")
                    except VoiceError:
                        continue
                    self.reopen_count += 1
                try:
                    data, source = sock.recvfrom(65536)
                except socket.timeout:
                    self._check_silence()
                    continue
                except OSError:
                    if self._stop_ev.is_set():
                        break
                    self.socket_errors += 1
                    self._close_socket(sock)
                    sock = None
                    continue
                self._accept(data, source)
        finally:
            self._close_socket(sock)

    def _accept(self, data: bytes, source) -> None:
        if not data or self._stop_ev.is_set():
            return
        if self._local_subnet and source and source[0]:
            try:
                src_ip = ipaddress.ip_address(str(source[0]))
                net = ipaddress.ip_network(self._local_subnet, strict=False)
                if src_ip not in net and not src_ip.is_loopback:
                    return
            except ValueError:
                return
        if len(data) % 2:  # keep sample alignment: a stray byte would shift every later sample
            data = data[:-1]
            self.odd_datagrams += 1
            if not data:
                return
        now = float(self._clock())
        self.datagrams += 1
        self.last_source = str(source[0]) if source else None
        self.last_datagram_at = now
        self._silence_warned = False
        if data.count(0) == len(data):  # C-speed: an all-zero datagram has an RMS of exactly 0
            if self._zero_run_since is None:
                self._zero_run_since = now
        else:
            self.last_nonzero_at = now
            self._zero_run_since = None
            self._zero_warned = False
        frames: list[bytes] = []
        with self._buf_lock:
            self._recent.extend(data)
            if len(self._recent) > self._recent_max:
                del self._recent[: len(self._recent) - self._recent_max]
            self._residual.extend(data)
            while len(self._residual) >= self.frame_bytes:
                frames.append(bytes(self._residual[: self.frame_bytes]))
                del self._residual[: self.frame_bytes]
        for frame in frames:
            if self._queue.full():
                try:
                    self._queue.get_nowait()
                    self.overflow_drops += 1
                except Empty:
                    pass
            try:
                self._queue.put_nowait(frame)
                self.frames += 1
            except Full:
                self.overflow_drops += 1
        if not self._zero_warned and self.all_zero_last_second():
            self._zero_warned = True
            self._warn(
                f"R1_MIC_ALL_ZERO: microphone datagrams on {self.group}:{self.port} carry only zero samples "
                "(RMS 0 over the last second)"
            )

    def all_zero_last_second(self, window_sec: float = 1.0) -> bool:
        """True when datagrams keep arriving but every sample of the last ``window_sec`` was 0."""
        now = float(self._clock())
        return (
            self.last_datagram_at is not None
            and now - self.last_datagram_at < window_sec
            and self._zero_run_since is not None
            and now - self._zero_run_since >= window_sec
        )

    def rms_last_second(self) -> float:
        """RMS of the last second of received samples (0.0 before any audio)."""
        with self._buf_lock:
            raw = bytes(self._recent)
        if not raw:
            return 0.0
        samples = array("h")
        samples.frombytes(raw)
        if sys.byteorder != "little":
            samples.byteswap()
        return math.sqrt(sum(s * s for s in samples) / len(samples))

    def _check_silence(self) -> None:
        if self.silence_warning_sec <= 0 or self._silence_warned:
            return
        since = self.last_datagram_at if self.last_datagram_at is not None else self._started_at
        silent_for = float(self._clock()) - since
        if silent_for >= self.silence_warning_sec:
            self._silence_warned = True
            self._warn(
                f"R1_MIC_SILENT: no microphone audio on {self.group}:{self.port} via {self.interface_ip} "
                f"for {silent_for:.0f}s (the robot sends it only in wake-up mode)"
            )

    def drain(self) -> int:
        """Discard queued stale mic frames without closing the stream."""
        dropped = 0
        saw_sentinel = False
        while True:
            try:
                item = self._queue.get_nowait()
            except Empty:
                break
            if item is None:
                saw_sentinel = True
            else:
                dropped += 1
        with self._buf_lock:
            self._residual.clear()
        if saw_sentinel:
            try:
                self._queue.put_nowait(None)
            except Full:
                pass
        return dropped

    def read_frame(self, timeout_sec: float = 0.1) -> bytes | None:
        if not self._running and self._queue.empty():
            return None
        try:
            return self._queue.get(timeout=max(0.001, float(timeout_sec)))
        except Empty:
            return b"" if self._running else None

    def stop(self) -> None:
        self._running = False
        self._stop_ev.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not current_thread():
            thread.join(timeout=self.recv_timeout_sec + 0.3)
        with self._buf_lock:
            self._residual.clear()
        try:
            self._queue.put_nowait(None)
        except Full:
            try:
                self._queue.get_nowait()
            except Empty:
                pass
            try:
                self._queue.put_nowait(None)
            except Full:
                pass

    def close(self) -> None:
        self.stop()

    def stats(self) -> dict[str, Any]:
        age = None if self.last_datagram_at is None else max(0.0, float(self._clock()) - self.last_datagram_at)
        return {
            "group": self.group,
            "port": self.port,
            "interface_ip": self.interface_ip,
            "bound_to_group": self.bound_to_group,
            "datagrams": self.datagrams,
            "frames": self.frames,
            "overflow_drops": self.overflow_drops,
            "odd_datagrams": self.odd_datagrams,
            "socket_errors": self.socket_errors,
            "reopen_count": self.reopen_count,
            "last_source": self.last_source,
            "last_datagram_age_sec": age,
            "all_zero_last_second": self.all_zero_last_second(),
        }


# --------------------------------------------------------------------------- speaker transports


@dataclass(frozen=True)
class R1AudioCalls:
    """The speaker calls our code needs, whatever the transport."""

    play_stream: Callable[[str, str, bytes], Any]
    stop: Callable[[str], Any]
    set_volume: Callable[[int], Any] | None = None
    probe: Callable[[], Any] | None = None
    close: Callable[[], Any] | None = None


def speaker_bridge_module():
    """tools/r1_speaker_bridge.py: the one copy of the wire protocol and of the AudioClient set-up."""
    try:
        return importlib.import_module(BRIDGE_MODULE)
    except ImportError:
        raise VoiceError(
            "R1_SPEAKER_BRIDGE_MODULE_MISSING: tools/r1_speaker_bridge.py must sit next to robot_rag"
        ) from None


def sdk_return_code(result: Any) -> int:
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


def _unix_connector(path: str, timeout_sec: float) -> Callable[[], Any]:
    def _connect():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout_sec)
        try:
            sock.connect(path)
        except OSError:
            sock.close()
            raise
        return sock

    return _connect


class R1BridgeClient:
    """Our end of tools/r1_speaker_bridge.py: one unix-socket connection, one request at a time.

    A broken connection is dropped and reopened by the next request. STOP, VOLUME and PING are retried once on
    a fresh connection; a PCM chunk never is, since the robot may already have queued it.
    """

    def __init__(
        self,
        socket_path: str | None = None,
        *,
        timeout_sec: float = 12.0,
        connector: Callable[[], Any] | None = None,
        wire: Any = None,
    ):
        self.socket_path = socket_path
        self._timeout = float(timeout_sec)
        self._connector = connector
        self._wire = wire
        self._sock = None
        self._lock = Lock()

    def _w(self):
        if self._wire is None:
            self._wire = speaker_bridge_module()
        return self._wire

    def _connect(self):
        if self._connector is None:
            if not self.socket_path:
                self.socket_path = self._w().default_socket_path()
            self._connector = _unix_connector(self.socket_path, self._timeout)
        try:
            return self._connector()
        except OSError:
            raise VoiceError(f"R1_SPEAKER_BRIDGE_UNAVAILABLE:{self.socket_path}") from None

    def _drop(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def request(self, msg_type: int, payload: bytes = b"", *, retry: bool = False) -> tuple[int, Any]:
        wire = self._w()
        frame = wire.encode_frame(msg_type, payload)
        attempts = 2 if retry else 1
        with self._lock:
            sent_retry_used = False
            attempt = 0
            while attempt < attempts:
                if self._sock is None:
                    self._sock = self._connect()
                try:
                    try:
                        self._sock.sendall(frame)
                    except (BrokenPipeError, ConnectionResetError):
                        self._drop()
                        if not sent_retry_used:
                            sent_retry_used = True
                            continue
                        raise
                    reply = wire.read_frame(self._sock)
                    if reply is None:
                        raise ConnectionError("BRIDGE_CLOSED")
                    return wire.decode_reply(reply[0], reply[1])
                except wire.ProtocolError:
                    self._drop()
                    raise VoiceError("R1_SPEAKER_BRIDGE_PROTOCOL_ERROR") from None
                except OSError:
                    self._drop()
                    attempt += 1
                    if attempt >= attempts:
                        raise VoiceError("R1_SPEAKER_BRIDGE_IO_FAILED") from None
        raise VoiceError("R1_SPEAKER_BRIDGE_IO_FAILED")

    def play_stream(self, app_name: str, stream_id: str, pcm: bytes) -> tuple[int, Any]:
        del app_name  # the bridge owns its app_name (--app-name)
        wire = self._w()
        return self.request(wire.MSG_PCM, wire.encode_pcm(stream_id, pcm))

    def stop(self, app_name: str) -> tuple[int, Any]:
        del app_name
        return self.request(self._w().MSG_STOP, retry=True)

    def set_volume(self, volume: int) -> tuple[int, Any]:
        return self.request(self._w().MSG_VOLUME, bytes((int(volume),)), retry=True)

    def ping(self) -> tuple[int, Any]:
        return self.request(self._w().MSG_PING, retry=True)

    def close(self) -> None:
        with self._lock:
            self._drop()


def bridge_calls_factory(
    socket_path: str | None = None,
    *,
    timeout_sec: float = 12.0,
    connector: Callable[[], Any] | None = None,
    wire: Any = None,
) -> Callable[[], R1AudioCalls]:
    """Transport "bridge": R1AudioCalls over the speaker bridge's unix socket."""

    def _build() -> R1AudioCalls:
        client = R1BridgeClient(socket_path, timeout_sec=timeout_sec, connector=connector, wire=wire)
        return R1AudioCalls(
            play_stream=client.play_stream,
            stop=client.stop,
            set_volume=client.set_volume,
            probe=client.ping,
            close=client.close,
        )

    return _build


def inprocess_calls_factory(
    *,
    network_interface: str | None = None,
    local_subnet: str = R1_INTERNAL_SUBNET,
    timeout_sec: float = 10.0,
    lister: Callable[[], list[tuple[str, str]]] = list_ipv4_interfaces,
    wire: Any = None,
) -> Callable[[], R1AudioCalls]:
    """Transport "inprocess": a direct AudioClient, for a venv where unitree_sdk2py imports."""

    def _build() -> R1AudioCalls:
        module = wire or speaker_bridge_module()
        iface = resolve_interface_name(network_interface=network_interface, local_subnet=local_subnet, lister=lister)
        try:
            client = module.open_audio_client(iface, timeout_sec)
        except ImportError:
            raise VoiceError(
                "UNITREE_SDK_UNAVAILABLE: unitree_sdk2py is not importable here; use audio_output.transport=bridge"
            ) from None
        return R1AudioCalls(
            play_stream=lambda app_name, stream_id, pcm: client.PlayStream(app_name, stream_id, bytes(pcm)),
            stop=lambda app_name: client.PlayStop(app_name),
            set_volume=lambda volume: client.SetVolume(int(volume)),
            probe=client.GetVolume,
        )

    return _build


# --------------------------------------------------------------------------- speaker


class _PendingCall:
    __slots__ = ("done", "result", "error")

    def __init__(self):
        self.done = Event()
        self.result: Any = None
        self.error: BaseException | None = None


class _SdkCallQueue:
    """Runs speaker calls one at a time, in submission order, on one lazily started daemon thread.

    A PlayStop submitted after a PlayStream always reaches the robot after it, and a caller that only submits
    (barge-in) never waits for the robot.
    """

    def __init__(self, name: str = "vasily-r1-speaker"):
        self._name = name
        self._q: Queue[tuple[Callable[..., Any], tuple, _PendingCall] | None] = Queue()
        self._thread: Thread | None = None
        self._lock = Lock()
        self._closed = False

    def submit(self, fn: Callable[..., Any], *args) -> _PendingCall:
        pending = _PendingCall()
        with self._lock:
            if self._closed:
                pending.error = VoiceError("R1_SPEAKER_CLOSED")
                pending.done.set()
                return pending
            if self._thread is None or not self._thread.is_alive():
                self._thread = Thread(target=self._run, name=self._name, daemon=True)
                self._thread.start()
            self._q.put((fn, args, pending))
        return pending

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            fn, args, pending = item
            try:
                pending.result = fn(*args)
            except BaseException as exc:  # reported to the waiting caller, never kills the worker
                pending.error = exc
            pending.done.set()

    def close(self, timeout: float = 0.5) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
            self._q.put(None)
        if thread is not None and thread.is_alive() and thread is not current_thread():
            thread.join(timeout=max(0.0, float(timeout)))


def _default_wait(event: Event, timeout: float) -> bool:
    return event.wait(max(0.0, float(timeout)))


def _pcm16_rms_r1(frame: bytes) -> float:
    if not frame:
        return 0.0
    usable = len(frame) - (len(frame) % 2)
    if usable <= 0:
        return 0.0
    samples = array("h")
    samples.frombytes(frame[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    n = len(samples)
    if n == 0:
        return 0.0
    total = 0
    for s in samples:
        total += s * s
    return math.sqrt(total / n)


class R1SpeakerStream:
    """One answer on the robot speaker: one stream_id, chunked PlayStream calls paced against real time.

    write() buffers and sends a chunk when chunk_ms is ready, or as soon as start_ms is ready while the robot
    holds less than start_ms (quick first audio, no underrun). Before each send it waits until at most lead_sec
    of our audio is still queued on the robot, so it never runs more than lead + chunk ahead and the caller is
    paced like a device write. flush() sends a partial chunk, finish() waits until the robot has played it all,
    abort() stops it on the robot (PlayStop) and wakes every wait.
    """

    separate_filler = True  # the answer after a filler gets its own stream_id, which interrupts the filler

    def __init__(self, owner: "R1SpeakerOutput", stream_id: str):
        self._owner = owner
        self.stream_id = str(stream_id)
        self._chunk_bytes = owner.chunk_bytes
        self._start_bytes = owner.start_bytes
        self._start_sec = owner.start_bytes / (2.0 * SAMPLE_RATE)
        self._lead_sec = owner.lead_sec
        self._clock = owner._clock
        self._wait_fn = owner._wait
        self._pending = bytearray()
        self._pending_lock = Lock()
        self._rms_lock = Lock()
        self._rms_segments: deque[tuple[float, float, float]] = deque(maxlen=256)
        self._aborted = Event()
        self._closed = False
        self._t0: float | None = None
        self._sent_bytes = 0
        self.attempted_chunks = 0
        self.chunks_ok = 0
        self.chunks_failed = 0

    @property
    def aborted(self) -> bool:
        return self._aborted.is_set()

    def wait(self, timeout: float) -> bool:
        """Sleep up to ``timeout`` seconds; returns True at once when the stream is aborted."""
        return bool(self._wait_fn(self._aborted, max(0.0, float(timeout))))

    def _sent_sec(self) -> float:
        return self._sent_bytes / (2.0 * SAMPLE_RATE)

    def remaining_sec(self) -> float:
        """Estimate of our audio still queued on the robot."""
        if self._t0 is None:
            return 0.0
        played = max(0.0, float(self._clock()) - self._t0)
        return max(0.0, self._sent_sec() - played)

    def current_ref_rms(self) -> float:
        """Time-aligned peak-hold speaker reference RMS (covers PC1 speaker latency & short pauses)."""
        if self._t0 is None or self._aborted.is_set():
            return 0.0
        played = max(0.0, float(self._clock()) - self._t0)
        if played >= self._sent_sec():
            return 0.0
        win_lo = max(0.0, played - 0.55)
        win_hi = played + 0.05
        recent_lo = max(0.0, played - 2.0)
        peak = 0.0
        recent_max = 0.0
        with self._rms_lock:
            for start_s, end_s, rms in self._rms_segments:
                r = float(rms)
                if end_s > recent_lo and start_s <= win_hi and r > recent_max:
                    recent_max = r
                if end_s > win_lo and start_s <= win_hi and r > peak:
                    peak = r
        return max(peak, recent_max * 0.35)

    def _take(self) -> bytes:
        with self._pending_lock:
            size = len(self._pending)
            if size >= self._chunk_bytes:
                take = self._chunk_bytes
            elif size >= self._start_bytes and self.remaining_sec() < self._start_sec:
                take = size - (size % 2)
            else:
                return b""
            chunk = bytes(self._pending[:take])
            del self._pending[:take]
            return chunk

    def write(self, pcm: bytes) -> None:
        if not pcm or self._closed or self._aborted.is_set():
            return
        with self._pending_lock:
            self._pending.extend(pcm)
        while not self._aborted.is_set():
            chunk = self._take()
            if not chunk:
                return
            self._send(chunk)

    def flush(self) -> None:
        """Send whatever is buffered (a gap in the feed, or the end of the answer)."""
        with self._pending_lock:
            usable = len(self._pending) - (len(self._pending) % 2)
            chunk = bytes(self._pending[:usable])
            self._pending.clear()
        if chunk and not self._aborted.is_set() and not self._closed:
            self._send(chunk)

    def finish(self) -> bool:
        """Send what is left and wait until the robot has played it; False when aborted meanwhile."""
        self.flush()
        while not self._aborted.is_set():
            remaining = self.remaining_sec()
            if remaining <= _PACING_EPSILON_SEC:
                break
            self.wait(remaining)
        return not self._aborted.is_set()

    def _send(self, chunk: bytes) -> None:
        while self._t0 is not None and not self._aborted.is_set():
            excess = self.remaining_sec() - self._lead_sec
            if excess <= _PACING_EPSILON_SEC:
                break
            self.wait(excess)
        if self._aborted.is_set():
            return
        outcome = self._owner._play_chunk(self, chunk)
        if outcome == "skipped":
            return
        if outcome == "ok":
            now = float(self._clock())
            prev_sec = self._sent_sec()
            if self._t0 is None:
                self._t0 = now
            elif now - self._t0 > prev_sec:
                self._t0 = now - prev_sec  # the robot ran dry: playback resumes with this chunk
            self._sent_bytes += len(chunk)
            new_sec = self._sent_sec()
            rms = _pcm16_rms_r1(chunk)
            with self._rms_lock:
                self._rms_segments.append((prev_sec, new_sec, rms))
            self.chunks_ok += 1
        else:
            self.chunks_failed += 1

    def abort(self) -> None:
        """Barge-in / cancel: drop what is buffered and PlayStop it on the robot."""
        if self._aborted.is_set():
            return
        self._aborted.set()
        with self._pending_lock:
            self._pending.clear()
        self._owner._abort_stream(self)

    def _supersede(self) -> None:
        self._aborted.set()
        with self._pending_lock:
            self._pending.clear()

    def close(self) -> None:
        """Release without PlayStop: a normal end, or a successor whose new stream_id interrupts this one."""
        self._closed = True
        with self._pending_lock:
            self._pending.clear()
        self._owner._release(self)


class R1SpeakerPlayer:
    """play(wav, still_current) / stop() for one TTS backend on the shared robot speaker."""

    frame_bytes = 640

    def __init__(self, speaker: "R1SpeakerOutput"):
        self._speaker = speaker
        self._lock = Lock()
        self._stream: R1SpeakerStream | None = None

    def play(self, wav: bytes, still_current: Callable[[], bool]) -> bool:
        from robot_tts.audio import inspect_wav

        from .tts_output import _resample_pcm16_mono

        rate, pcm = inspect_wav(wav)
        if rate != SAMPLE_RATE:
            pcm = _resample_pcm16_mono(pcm, rate, SAMPLE_RATE)
        return self.play_pcm(pcm, still_current)

    def play_pcm(self, pcm: bytes, still_current: Callable[[], bool] | None = None) -> bool:
        current = still_current or (lambda: True)
        stream = self._speaker.open_stream()
        with self._lock:
            self._stream = stream
        try:
            for offset in range(0, len(pcm), self.frame_bytes):
                if stream.aborted:
                    return False
                if not current():
                    stream.abort()
                    return False
                stream.write(pcm[offset : offset + self.frame_bytes])
            stream.flush()
            while not stream.aborted:
                if not current():
                    stream.abort()
                    return False
                remaining = stream.remaining_sec()
                if remaining <= _PACING_EPSILON_SEC:
                    break
                stream.wait(min(remaining, 0.02))
            return not stream.aborted and stream.chunks_ok > 0
        finally:
            with self._lock:
                if self._stream is stream:
                    self._stream = None
            stream.close()

    def stop(self) -> None:
        with self._lock:
            stream = self._stream
        if stream is not None:
            stream.abort()


class R1SpeakerOutput:
    """Unitree R1 speaker through AudioClient.PlayStream (16 kHz mono PCM16, as the gateway sends it).

    A fresh stream_id per answer (open_stream()), PlayStop on barge-in or cancel (abort()/stop()), chunks of
    chunk_ms (0.5 s) paced so that at most lead_ms + chunk_ms (1.5 s; Unitree advises at most ~3 s) of our
    audio waits on the robot. It serves both paths: open_stream() is the output of
    StreamingVoiceGatewayTTSOutput (gateway PCM), and player() gives the play(wav, still_current)/stop() handle
    LocalVoiceTTSOutput and SpeechConnectorTTSOutput expect. All robot calls run in order on one thread.
    """

    emits_audio = True
    active_backend_name = "r1-speaker"

    def __init__(
        self,
        *,
        play_stream: Callable[[str, str, bytes], Any] | None = None,
        stop: Callable[[str], Any] | None = None,
        set_volume: Callable[[int], Any] | None = None,
        probe: Callable[[], Any] | None = None,
        calls_factory: Callable[[], R1AudioCalls] | None = None,
        app_name: str = "vasily",
        chunk_ms: int = 500,
        lead_ms: int = 1000,
        start_ms: int = 200,
        volume: int | None = None,
        clock: Callable[[], float] = monotonic,
        wait: Callable[[Event, float], bool] | None = None,
        stream_id_factory: Callable[[], str] | None = None,
        warn: Callable[[str], None] | None = None,
    ):
        if (play_stream is None) != (stop is None):
            raise ValueError("R1_SPEAKER_NEEDS_PLAY_STREAM_AND_STOP")
        if play_stream is None and calls_factory is None:
            raise ValueError("R1_SPEAKER_BACKEND_REQUIRED")
        if not isinstance(app_name, str) or not app_name.strip():
            raise ValueError("INVALID_R1_APP_NAME")
        if type(chunk_ms) is not int or not 20 <= chunk_ms <= 2000:
            raise ValueError("INVALID_R1_CHUNK_MS")
        if type(lead_ms) is not int or not 0 <= lead_ms <= 3000 or chunk_ms + lead_ms > 3000:
            raise ValueError("INVALID_R1_LEAD_MS")
        if type(start_ms) is not int or not 20 <= start_ms <= chunk_ms:
            raise ValueError("INVALID_R1_START_MS")
        if volume is not None and (type(volume) is not int or not 0 <= volume <= 100):
            raise ValueError("INVALID_R1_VOLUME")
        self._calls = (
            R1AudioCalls(play_stream, stop, set_volume, probe) if play_stream is not None else None
        )
        self._calls_factory = calls_factory
        self.app_name = app_name
        self.chunk_bytes = (SAMPLE_RATE * chunk_ms // 1000) * 2
        self.start_bytes = (SAMPLE_RATE * start_ms // 1000) * 2
        self.lead_sec = lead_ms / 1000.0
        self._volume = volume
        self._volume_applied = False
        self._clock = clock
        self._wait = wait or _default_wait
        self._stream_id_factory = stream_id_factory
        self._warn = warn or _warn_stderr
        self._warned: dict[str, float] = {}
        self._warn_interval_sec = 60.0
        self._state_lock = Lock()
        self._current: R1SpeakerStream | None = None
        self._superseded_playing = False
        self._closed = False
        self._last_stream_id = 0
        self._sdk = _SdkCallQueue()

    # -- robot side: these run on the single speaker thread
    def _ensure_calls(self) -> R1AudioCalls:
        if self._calls is None:
            self._calls = self._calls_factory()
        if self._volume is not None and not self._volume_applied:
            self._volume_applied = True
            if self._calls.set_volume is not None:
                try:
                    code = sdk_return_code(self._calls.set_volume(int(self._volume)))
                except Exception as exc:
                    self._warn_once("volume", f"R1_SPEAKER_SET_VOLUME_FAILED:{type(exc).__name__}")
                else:
                    if code != 0:
                        self._warn_once("volume", f"R1_SPEAKER_SET_VOLUME_FAILED:code={code}")
        return self._calls

    def _sdk_play(self, stream_id: str, chunk: bytes) -> Any:
        return self._ensure_calls().play_stream(self.app_name, stream_id, chunk)

    def _sdk_stop(self) -> Any:
        return self._ensure_calls().stop(self.app_name)

    def _sdk_probe(self) -> int:
        calls = self._ensure_calls()
        if calls.probe is None:
            return 0
        code = sdk_return_code(calls.probe())
        if code != 0:
            raise VoiceError(f"R1_SPEAKER_PROBE_FAILED:code={code}")
        return code

    def _sdk_close(self) -> None:
        calls = self._calls
        if calls is not None and calls.close is not None:
            calls.close()

    def _warn_once(self, key: str, message: str) -> None:
        now = float(self._clock())
        with self._state_lock:
            last = self._warned.get(key)
            if last is not None and (now - last) < self._warn_interval_sec:
                return
            self._warned[key] = now
        self._warn(message)

    def prepare(self, timeout_sec: float = 15.0) -> None:
        """Connect now and probe (GetVolume), so a missing bridge or SDK fails at start, not at the first answer."""
        pending = self._sdk.submit(self._sdk_probe)
        if not pending.done.wait(max(0.0, float(timeout_sec))):
            raise VoiceError("R1_SPEAKER_PROBE_TIMEOUT")
        if isinstance(pending.error, VoiceError):
            raise pending.error
        if pending.error is not None:
            raise VoiceError(f"R1_SPEAKER_PROBE_FAILED:{type(pending.error).__name__}")

    def sync(self, timeout_sec: float = 2.0) -> bool:
        """Wait until every robot call submitted so far has run (tests and orderly shutdown)."""
        return self._sdk.submit(lambda: None).done.wait(max(0.0, float(timeout_sec)))

    # -- stream bookkeeping: never holds a lock while the robot is called
    def _new_stream_id(self) -> str:
        if self._stream_id_factory is not None:
            return str(self._stream_id_factory())
        stamp = int(time.time() * 1000)  # Unitree's own scheme, kept strictly increasing here
        if stamp <= self._last_stream_id:
            stamp = self._last_stream_id + 1
        self._last_stream_id = stamp
        return str(stamp)

    def open_stream(self) -> R1SpeakerStream:
        with self._state_lock:
            previous = self._current
            if previous is not None and previous.attempted_chunks > 0 and previous.remaining_sec() > _PACING_EPSILON_SEC:
                self._superseded_playing = True
            stream = R1SpeakerStream(self, self._new_stream_id())
            if self._closed:
                stream._aborted.set()
                self._current = None
            else:
                self._current = stream
        if previous is not None:
            previous._supersede()  # the robot drops it as soon as the new stream_id starts
        return stream

    def _play_chunk(self, stream: R1SpeakerStream, chunk: bytes) -> str:
        with self._state_lock:
            if stream.aborted or stream is not self._current:
                return "skipped"
            stream.attempted_chunks += 1
            self._superseded_playing = False
            pending = self._sdk.submit(self._sdk_play, stream.stream_id, chunk)
        deadline = time.monotonic() + 15.0
        while not pending.done.wait(0.05):
            if stream.aborted or time.monotonic() >= deadline:
                self._warn_once("play_timeout", "R1_SPEAKER_PLAY_TIMEOUT")
                return "failed"
        if pending.error is not None:
            self._warn_once("play", f"R1_SPEAKER_PLAY_FAILED:{type(pending.error).__name__}: {pending.error}")
            return "failed"
        code = sdk_return_code(pending.result)
        if code != 0:
            self._warn_once("play_code", f"R1_SPEAKER_PLAY_FAILED:code={code}")
            return "failed"
        return "ok"

    def _abort_stream(self, stream: R1SpeakerStream) -> None:
        with self._state_lock:
            if stream is not self._current:
                return  # superseded or released: nothing of ours to stop on the robot
            self._current = None
            was_superseded_playing = self._superseded_playing
            self._superseded_playing = False
            if stream.attempted_chunks == 0 and not was_superseded_playing:
                return  # nothing of it reached the robot
            self._sdk.submit(self._sdk_stop)  # barge-in never waits for the robot

    def _release(self, stream: R1SpeakerStream) -> None:
        with self._state_lock:
            if self._current is stream:
                self._current = None
                self._superseded_playing = False

    # -- public
    def player(self) -> R1SpeakerPlayer:
        return R1SpeakerPlayer(self)

    def stop(self) -> None:
        """Stop whatever this speaker plays right now (PlayStop)."""
        with self._state_lock:
            stream = self._current
        if stream is not None:
            stream.abort()

    def close(self) -> None:
        self.stop()
        with self._state_lock:
            self._closed = True
        self._sdk.submit(self._sdk_close)
        self._sdk.close()


__all__ = [
    "R1AudioCalls",
    "R1BridgeClient",
    "R1MulticastMicStream",
    "R1SpeakerOutput",
    "R1SpeakerPlayer",
    "R1SpeakerStream",
    "R1_INTERNAL_SUBNET",
    "R1_MIC_GROUP",
    "R1_MIC_PORT",
    "bridge_calls_factory",
    "inprocess_calls_factory",
    "list_ipv4_interfaces",
    "resolve_interface_ipv4",
    "resolve_interface_name",
    "sdk_return_code",
    "speaker_bridge_module",
]
