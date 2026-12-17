"""python -m van_dj [run|deploy|check|keys|ai-check|ai-test]

run     start the panel (default) and open it in the browser
deploy  copy pc2/ to the robot's PC2 over SSH and build the helpers there
check   connect to PC2, start the agent, print its state, stop
keys    ask for the OpenAI / Gemini API keys and write them into .env
ai-check  check the API keys and list the voice models they reach
ai-test   speak a phrase with Gemini TTS, ask it in Gemini Live, save both answers as WAV
"""

from __future__ import annotations

import argparse
import json
import logging
import shlex
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from .config import PROJECT_ROOT, Settings, load_settings


def run(settings: Settings) -> int:
    import uvicorn

    from .server import create_app

    url = f"http://{settings.host}:{settings.port}/"
    print(f"VAN DJ: {url}  (робот: {'имитация' if settings.robot_is_mock else settings.pc2_host})", flush=True)
    if settings.open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="warning")
    return 0


def need_pc2(settings: Settings) -> None:
    if not settings.pc2_host:
        sys.exit("PC2_HOST не задан в .env")


def deploy(settings: Settings) -> int:
    from .robot.pc2 import run_ssh, ssh_base, target

    need_pc2(settings)
    stage = settings.pc2_dir.rstrip("/")
    source = PROJECT_ROOT / "pc2"
    print(f"→ {target(settings)}:{stage}")
    if run_ssh(settings, f"mkdir -p {shlex.quote(stage)}/run && chmod 700 {shlex.quote(stage)}/run", 30).returncode:
        return 1
    scp = ["scp", "-r", "-P", str(settings.pc2_ssh_port)] + ssh_base(settings)[3:]
    files = [str(source / name) for name in ("agent", "helpers", "run_agent.sh", "build.sh", "README.md")]
    if subprocess.run(scp + files + [f"{target(settings)}:{stage}/"], check=False).returncode:
        return 1
    # scp keeps the laptop's modes (on Windows often world-writable): the agent runs as unitree, so close it.
    if run_ssh(settings, f"chmod -R go-rwx {shlex.quote(stage)}", 30).returncode:
        return 1
    env = f"VAN_PC2_UNITREE_SDK={shlex.quote(settings.pc2_unitree_sdk)}"
    return run_ssh(settings, f"{env} sh {shlex.quote(stage)}/build.sh").returncode


def check(settings: Settings) -> int:
    import asyncio

    from .robot.pc2 import Pc2Robot, wait_ready

    need_pc2(settings)
    robot = Pc2Robot(settings)

    async def probe():
        await robot.start()
        ok = await asyncio.to_thread(wait_ready, robot.session, 20)
        state = await robot.state()
        await robot.close()
        return ok, state

    ok, state = asyncio.run(probe())
    print(json.dumps(state, ensure_ascii=False, indent=2))
    if not ok:
        for line in robot.session.errors:
            print("  ", line)
    time.sleep(0.5)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="van_dj", description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs="?", default="run", choices=("run", "deploy", "check", "keys", "ai-check", "ai-test"))
    parser.add_argument("--env", type=Path, help="путь к .env (по умолчанию .env в корне проекта)")
    args = parser.parse_args(argv)
    if args.command == "keys":
        from . import keys

        return keys.main(args.env)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    settings = load_settings(args.env)
    if args.command == "ai-check":
        from . import ai_check

        return ai_check.main(settings)
    if args.command == "ai-test":
        from . import ai_test

        return ai_test.main(settings)
    return {"run": run, "deploy": deploy, "check": check}[args.command](settings)


if __name__ == "__main__":
    sys.exit(main())
