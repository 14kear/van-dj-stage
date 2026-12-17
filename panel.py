"""Local-only VAN DJ on PC2. No .env, cloud clients, SSH, or arm commands."""
import asyncio
import hashlib
import ipaddress
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs

BASE = Path(__file__).resolve().parent
sys.path[:0] = [str(BASE), str(BASE / "lib")]

import httpx
import uvicorn
from starlette.requests import HTTPConnection, Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from van_dj import audio
from van_dj.config import Settings
from van_dj.robot.pc2 import AGENT_HEADERS, Pc2Robot
from van_dj.server import create_app

IP = "192.168.50.1"
PORT = 8780
ORIGIN = f"https://{IP}:{PORT}"
NETWORK = ipaddress.ip_network("192.168.50.0/24")
LOGIN = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Вход · VAN DJ</title>
<style>body{font:18px system-ui;background:#10141c;color:white;display:grid;place-items:center;height:95vh}
form{max-width:20rem;padding:1.5rem}input,button{display:block;box-sizing:border-box;font:inherit;width:100%;padding:.8rem;margin:1rem 0;border-radius:10px;border:0}button{background:#4cd6b4;cursor:pointer}p{color:#fda}</style>
<form action="/login" method="post"><h1>VAN DJ</h1><label>Код доступа<input name="code" type="password" autocomplete="off" maxlength="64" required autofocus></label><button>Открыть пульт</button><p>MESSAGE</p></form></html>"""


class Gate:
    def __init__(self, app, digest):
        self.app = app
        self.digest = digest
        self.sessions = {}
        self.attempts = {}

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind == "lifespan":
            return await self.app(scope, receive, send)
        req = HTTPConnection(scope)
        ip = req.client.host
        origin = req.headers.get("origin")
        allowed = (ipaddress.ip_address(ip) in NETWORK and
                   req.headers.get("host") == f"{IP}:{PORT}" and
                   (origin == ORIGIN or (not origin and scope.get("method") in ("GET", "HEAD"))))
        now = time.monotonic()
        sid = req.cookies.get("__Host-van", "")
        valid = self.sessions.get(sid, 0) > now
        if kind == "websocket" and (not allowed or not valid):
            return await send({"type": "websocket.close", "code": 1008})
        headers = {"Cache-Control": "no-store", "X-Frame-Options": "DENY"}
        if not allowed:
            response = PlainTextResponse("Forbidden", 403)
        elif req.url.path == "/login" and scope.get("method") == "POST":
            recent = [t for t in self.attempts.get(ip, []) if now - t < 60]
            if len(recent) >= 6:
                response = HTMLResponse(LOGIN.replace("MESSAGE", "Повтори через минуту."), 429, headers)
            elif not req.headers.get("content-length", "").isdigit() or int(req.headers["content-length"]) > 256:
                response = PlainTextResponse("Invalid request", 400)
            else:
                data = await Request(scope, receive).body()
                code = parse_qs(data.decode("utf8", "replace")).get("code", [""])[0].strip()
                if secrets.compare_digest(hashlib.sha256(code.encode()).hexdigest(), self.digest):
                    self.attempts.pop(ip, None)
                    self.sessions = {k: t for k, t in self.sessions.items() if t > now}
                    if len(self.sessions) >= 32:
                        self.sessions.pop(next(iter(self.sessions)))
                    sid = secrets.token_urlsafe(32)
                    self.sessions[sid] = now + 28800
                    response = RedirectResponse("/", 303, headers)
                    response.set_cookie("__Host-van", sid, secure=True, httponly=True, samesite="strict", max_age=28800)
                else:
                    self.attempts[ip] = recent + [now]
                    response = HTMLResponse(LOGIN.replace("MESSAGE", "Проверь код."), 401, headers)
        elif not valid:
            response = HTMLResponse(LOGIN.replace("MESSAGE", ""), 200, headers) if req.url.path == "/" else PlainTextResponse("Login required", 401)
        else:
            return await self.app(scope, receive, send)
        await response(scope, receive, send)


class LocalRobot(Pc2Robot):
    def __init__(self):
        self.client = httpx.AsyncClient(
            base_url="http://localhost", headers=AGENT_HEADERS, trust_env=False,
            transport=httpx.AsyncHTTPTransport(uds=str(BASE / "run/panel.sock")),
            timeout=httpx.Timeout(5.0, read=30.0))

    async def start(self):
        pass

    async def close(self):
        await self.client.aclose()

    def _require(self):
        pass

    async def state(self):
        try:
            r = await self.client.get("/state", timeout=2)
            r.raise_for_status()
            return dict(r.json(), online=True, detail="на связи")
        except (httpx.HTTPError, ValueError):
            return {"online": False, "detail": "Нет связи с агентом PC2"}


def isolated_ap():
    info = subprocess.check_output(["/usr/sbin/iw", "dev", "wlan0", "info"], text=True)
    lines = {line.strip() for line in info.splitlines()}
    if not {"type AP", "ssid Unitree-AP"}.issubset(lines):
        return False
    for family in ("-4", "-6"):
        routes = subprocess.check_output(["/usr/sbin/ip", family, "route", "show", "table", "all"], text=True)
        if any(line.startswith("default ") for line in routes.splitlines()):
            return False
    return True


def make_panel():
    settings = Settings(host=IP, port=PORT, robot_mode="pc2", pc2_host=IP, open_browser=False,
                        show_file=BASE / "show/offline.toml", media_dir=BASE / "media",
                        audio_output="hall", motion_enabled=False)
    audio.MAX_SECONDS = 300
    app = create_app(settings, LocalRobot())
    if app.state.panel.show_error:
        raise RuntimeError(app.state.panel.show_error)
    return Gate(app, (BASE / "code.sha256").read_text().strip())


async def main():
    while not isolated_ap():
        await asyncio.sleep(4)
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"wlan0")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((IP, PORT))
        sock.listen(64)
        server = uvicorn.Server(uvicorn.Config(
            make_panel(), host=IP, port=PORT, proxy_headers=False, access_log=False,
            ssl_keyfile=str(BASE / "server.key"), ssl_certfile=str(BASE / "server.crt"),
            ws_max_size=1048576, timeout_graceful_shutdown=4, log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not task.done():
                await asyncio.sleep(2)
                if not isolated_ap():
                    break
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    if sys.argv[1:] == ["agent"]:
        sys.path.insert(0, str(BASE / "agent"))
        import stage_agent
        stage_agent.MAX_SPEECH_BYTES = 300 * 16000 * 2
        helpers = Path.home() / "van-stage/build"
        stage_agent.main(["--socket", str(BASE / "run/panel.sock"), "--interface", "eth10",
                          "--camera-helper", str(helpers / "van_stage_camera"),
                          "--robot-helper", str(helpers / "van_stage_robot")])
    else:
        asyncio.run(main())
