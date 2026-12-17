"""The robot through the stage agent on PC2: one SSH session starts the agent and forwards its socket.

    ssh -L 127.0.0.1:<local port>:<stage dir>/run/agent.sock unitree@<PC2> 'sh <stage dir>/run_agent.sh'

The agent stops when this SSH session ends. The session is restarted while the panel runs. The ssh client of
the laptop is used (OpenSSH, on Windows 10+, macOS and Linux), with the user's keys or the key from .env.
"""

from __future__ import annotations

import logging
import shlex
import socket
import struct
import subprocess
import threading
import time
from collections import deque
from typing import AsyncIterator

import httpx

from ..config import Settings
from .base import RobotError, RobotLink

log = logging.getLogger("van_dj.pc2")
HEADER = struct.Struct("!I")
AGENT_HEADERS = {"X-Van-Stage": "1"}


def ssh_base(settings: Settings) -> list[str]:
    command = ["ssh", "-p", str(settings.pc2_ssh_port), "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
               "-o", "StrictHostKeyChecking=" + ("yes" if settings.pc2_poco_tunnel else "accept-new"),
               "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"]
    if settings.pc2_poco_tunnel:
        # DHCP changes the address. Pin the host key already verified over Ethernet.
        command += ["-4", "-F", "NUL", "-o", "HostKeyAlias=192.168.123.164", "-o", "ForwardAgent=no"]
    if settings.pc2_ssh_key:
        command += ["-i", settings.pc2_ssh_key, "-o", "IdentitiesOnly=yes"]
    return command


def target(settings: Settings) -> str:
    return f"{settings.pc2_user}@{settings.pc2_host}" if settings.pc2_user else settings.pc2_host


def agent_command(settings: Settings) -> list[str]:
    """The ssh command line that runs the agent and forwards its socket to the laptop's loopback."""
    env = {
        "VAN_PC2_PYTHON": settings.pc2_python,
        "VAN_PC2_INTERFACE": settings.pc2_interface,
        "VAN_PC2_SPEAKER_SOCKET": settings.pc2_speaker_socket,
        "VAN_MOTION_ENABLED": "1" if settings.motion_enabled else "0",
        "VAN_TESTED_GESTURES": ",".join(str(i) for i in sorted(settings.tested_gestures)),
        "VAN_ROBOT_VOLUME": "" if settings.robot_volume is None else str(settings.robot_volume),
    }
    remote = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    remote += " exec sh " + shlex.quote(settings.pc2_dir.rstrip("/") + "/run_agent.sh")
    forward = f"127.0.0.1:{settings.agent_local_port}:{settings.pc2_dir.rstrip('/')}/run/agent.sock"
    if settings.pc2_poco_tunnel:
        forward = f"127.0.0.1:{settings.agent_local_port}:127.0.0.1:18789"
    return ssh_base(settings) + ["-T", "-o", "ExitOnForwardFailure=yes", "-L", forward, target(settings), remote]


class AgentSession:
    """Keeps the SSH session with the agent alive in a background thread."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.process: subprocess.Popen | None = None
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.errors: deque[str] = deque(maxlen=20)
        self.detail = "подключение…"
        self.thread = threading.Thread(target=self._run, name="van-pc2-ssh", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        while not self.stopping.is_set():
            self.ready.clear()
            self.detail = f"SSH {target(self.settings)}…"
            try:
                if self.settings.pc2_poco_tunnel:
                    # Select a source address without sending a datagram. Both stage LANs are /24.
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
                        route.connect((self.settings.pc2_host, 22))
                        local_ip = route.getsockname()[0]
                    if local_ip.rsplit(".", 1)[0] != self.settings.pc2_host.rsplit(".", 1)[0]:
                        self.detail = f"Ожидаю сеть робота · {self.settings.pc2_host}"
                        self.stopping.wait(1)
                        continue
                self.process = subprocess.Popen(agent_command(self.settings), stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                                encoding="utf-8", errors="replace")
            except OSError as error:
                self.detail = f"ssh не запускается: {error}"
                self.stopping.wait(5)
                continue
            threading.Thread(target=self._read_stderr, args=(self.process,), daemon=True).start()
            if self.settings.pc2_poco_tunnel:
                threading.Thread(target=self._keep_alive, args=(self.process,), daemon=True).start()
            for line in self.process.stdout:
                if line.startswith("ready "):
                    self.ready.set()
                    self.detail = "на связи"
            code = self.process.wait()
            self.ready.clear()
            if self.stopping.is_set():
                break
            last = self.errors[-1] if self.errors else f"ssh завершился с кодом {code}"
            self.detail = f"нет связи: {last}"
            log.warning("agent session ended (%s): %s", code, last)
            self.stopping.wait(3)

    def _keep_alive(self, process: subprocess.Popen) -> None:
        while process.poll() is None and not self.stopping.wait(4):
            try:
                process.stdin.write("ping\n")
                process.stdin.flush()
            except (OSError, ValueError):
                return  # SSH closed or the panel is stopping.

    def _read_stderr(self, process: subprocess.Popen) -> None:
        for line in process.stderr:
            line = line.strip()
            if line:
                self.errors.append(line)
                log.info("pc2: %s", line)

    def close(self) -> None:
        self.stopping.set()
        process = self.process
        if process is not None and process.poll() is None:
            try:
                process.stdin.close()  # the agent sees EOF and stops
            except OSError:
                pass
            try:
                process.wait(3)
            except subprocess.TimeoutExpired:
                process.terminate()


class Pc2Robot(RobotLink):
    kind = "pc2"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.session = AgentSession(settings)
        self.client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{settings.agent_local_port}",
                                        headers=AGENT_HEADERS, timeout=httpx.Timeout(5.0, read=30.0),
                                        trust_env=False)

    async def start(self) -> None:
        self.session.start()

    async def close(self) -> None:
        await self.client.aclose()
        self.session.close()

    def _require(self) -> None:
        if not self.session.ready.is_set():
            raise RobotError(f"PC2 {self.session.detail}")

    async def _post(self, path: str, **kwargs) -> dict:
        self._require()
        try:
            response = await self.client.post(path, **kwargs)
        except httpx.HTTPError as error:
            raise RobotError(f"PC2 не отвечает: {type(error).__name__}") from None
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code >= 400:
            raise RobotError(payload.get("error") or f"PC2 ответил {response.status_code}")
        return payload

    async def state(self) -> dict:
        if not self.session.ready.is_set():
            return {"online": False, "detail": self.session.detail}
        try:
            response = await self.client.get("/state", timeout=2.0)
            response.raise_for_status()
            state = response.json()
        except (httpx.HTTPError, ValueError) as error:
            return {"online": False, "detail": f"агент не отвечает: {type(error).__name__}"}
        state.update(online=True, detail="на связи")
        return state

    async def speak_clip(self, item_id: str, pcm: bytes) -> None:
        await self._post("/speak", params={"id": item_id}, content=pcm,
                         headers={"Content-Type": "application/octet-stream"})

    async def speak_live(self, item_id: str, pcm: bytes, end: bool) -> None:
        await self._post("/speak", params={"id": item_id, "live": "1", "end": "1" if end else "0"}, content=pcm,
                         headers={"Content-Type": "application/octet-stream"})

    async def stop_speech(self) -> None:
        await self._post("/stop")

    async def set_volume(self, volume: int) -> None:
        await self._post("/volume", json={"volume": int(volume)})

    async def gesture(self, action_id: int) -> None:
        await self._post("/gesture", json={"id": int(action_id)})

    async def _frames(self, path: str) -> AsyncIterator[bytes]:
        self._require()
        async with self.client.stream("GET", path, timeout=httpx.Timeout(5.0, read=10.0)) as response:
            if response.status_code != 200:
                await response.aread()
                try:
                    message = response.json().get("error")
                except ValueError:
                    message = None
                raise RobotError(message or f"PC2 ответил {response.status_code}")
            buffer = bytearray()
            async for chunk in response.aiter_raw():
                buffer.extend(chunk)
                while len(buffer) >= HEADER.size:
                    (size,) = HEADER.unpack_from(buffer)
                    if len(buffer) < HEADER.size + size:
                        break
                    frame = bytes(buffer[HEADER.size:HEADER.size + size])
                    del buffer[:HEADER.size + size]
                    yield frame

    def camera_frames(self) -> AsyncIterator[bytes]:
        return self._frames("/camera")

    def mic_frames(self) -> AsyncIterator[bytes]:
        return self._frames("/mic")


def run_ssh(settings: Settings, remote: str, timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(ssh_base(settings) + [target(settings), remote], text=True, timeout=timeout,
                          check=False)


def wait_ready(session: AgentSession, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if session.ready.wait(0.2):
            return True
    return False
