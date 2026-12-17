#!/usr/bin/env bash
set -euo pipefail

# One-command launcher for VAN DJ on macOS (Apple Silicon / Intel)
# Usage:
#   ./start-mac.sh
# Or straight from GitHub:
#   git clone https://github.com/14kear/van-dj-stage.git ~/van-dj-stage && cd ~/van-dj-stage && ./start-mac.sh

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$REPO_DIR"

echo "=== VAN DJ · Mac Bootstrap ==="

# 1. Create virtualenv & install dependencies
if [ ! -x ".venv/bin/python" ]; then
    if command -v uv >/dev/null 2>&1; then
        echo "[1/5] Creating .venv with uv..."
        uv venv --python 3.12 .venv 2>/dev/null || uv venv .venv
        uv pip install --python .venv/bin/python -e .
    else
        echo "[1/5] Creating .venv with python3..."
        PY_BIN="$(command -v python3.12 || command -v python3)"
        "$PY_BIN" -m venv .venv
        .venv/bin/pip install --upgrade pip
        .venv/bin/pip install -e .
    fi
else
    echo "[1/5] .venv already ready."
fi

# 2. Ensure .env exists
if [ ! -f ".env" ]; then
    cp .env.example .env
    chmod 600 .env
    echo "[2/5] Created .env from .env.example"
else
    chmod 600 .env
    echo "[2/5] Using existing .env"
fi

# 3. Auto-import voicevan-key if present in ~/Downloads/voicevan-key or ./voicevan-key
VV_DIR=""
for candidate in "$REPO_DIR/voicevan-key" "$HOME/Downloads/voicevan-key"; do
    if [ -f "$candidate/voicevan.env" ] && [ -f "$candidate/voicevan-tts.key" ]; then
        VV_DIR="$candidate"
        break
    fi
done

if [ -n "$VV_DIR" ]; then
    echo "[3/5] Found custom voice bundle in $VV_DIR — wiring VOICEVAN_* into .env..."
    .venv/bin/python - "$VV_DIR" << 'PY'
import sys
from pathlib import Path
from van_dj.config import read_env_file
from van_dj.keys import set_values

vv_dir = Path(sys.argv[1])
vv_env = read_env_file(vv_dir / "voicevan.env")
key_file = str((vv_dir / "voicevan-tts.key").resolve())
updates = {
    "VOICEVAN_ENABLED": "1",
    "VOICEVAN_PROJECT": vv_env.get("TTS_PROJECT", vv_env.get("VOICEVAN_PROJECT", "")),
    "VOICEVAN_VOICE_ID": vv_env.get("TTS_VOICE_ID", vv_env.get("VOICEVAN_VOICE_ID", "")),
    "VOICEVAN_SA_EMAIL": vv_env.get("TTS_SA_EMAIL", vv_env.get("VOICEVAN_SA_EMAIL", "")),
    "VOICEVAN_SA_KEY_ID": vv_env.get("TTS_SA_KEY_ID", vv_env.get("VOICEVAN_SA_KEY_ID", "")),
    "VOICEVAN_SA_KEY_FILE": key_file,
    "VOICEVAN_TTS_MODEL": vv_env.get("TTS_MODEL", "gemini-3.8-flash-tts"),
}
updates = {k: v for k, v in updates.items() if v}
set_values(Path(".env"), updates)
print("  Custom voice enabled (key kept local on Mac).")
PY
else
    echo "[3/5] No voicevan-key folder found in ~/Downloads/voicevan-key (using standard Gemini voice)."
fi

# 4. Prompt for GEMINI_API_KEY only if missing in .env
HAS_KEY=$(.venv/bin/python -c 'from van_dj.config import load_settings; print("1" if load_settings().gemini_api_key else "0")')
if [ "$HAS_KEY" != "1" ]; then
    echo "[4/5] GEMINI_API_KEY is not set in .env yet."
    if [ -t 0 ]; then
        .venv/bin/python -m van_dj keys
    else
        echo "ERROR: GEMINI_API_KEY missing in .env. Set GEMINI_API_KEY in .env or run interactively: .venv/bin/python -m van_dj keys"
        exit 1
    fi
else
    echo "[4/5] GEMINI_API_KEY is configured."
fi

# 5. Check robot connectivity (192.168.50.1) and stop standalone panel on PC2 if running
echo "[5/5] Checking robot link (192.168.50.1 over Unitree-AP)..."
if ping -c 1 -W 1000 192.168.50.1 >/dev/null 2>&1; then
    echo "  Robot 192.168.50.1 reachable!"
    ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=4 unitree@192.168.50.1 \
        'systemctl --user stop van-panel.service van-panel-agent.service 2>/dev/null || true' >/dev/null 2>&1 || true
else
    echo "  WARNING: 192.168.50.1 is not reachable yet."
    echo "  - Connect Wi-Fi to Unitree-AP (password: unitree1234)"
    echo "  - Put iPhone USB / USB modem ABOVE Wi-Fi in System Settings -> Network -> Set Service Order"
    echo "  - If Tailscale/VPN intercepts 192.168.50.x, run:"
    echo "      sudo route -n add -net 192.168.50.0/25 -interface en0"
fi

echo ""
echo "Starting VAN DJ on http://127.0.0.1:8780/ ..."
exec .venv/bin/python -m van_dj
