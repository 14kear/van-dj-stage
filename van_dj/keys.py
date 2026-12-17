"""python -m van_dj keys — ask for API keys (hidden input) and write them into .env.

Other lines of .env stay as they are. A missing .env is created from env.example. An empty answer keeps the
current value. The file is made readable by its owner only.
"""

from __future__ import annotations

import getpass
import os
import re
import shutil
from pathlib import Path

from .config import PROJECT_ROOT

KEYS = (
    ("OPENAI_API_KEY", "Ключ OpenAI (ChatGPT)"),
    ("GEMINI_API_KEY", "Ключ Google Gemini"),
)


def set_values(path: Path, values: dict[str, str]) -> None:
    """Replace KEY=... lines in place (comment after the value is dropped), append the missing ones."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    pending = dict(values)
    for index, line in enumerate(lines):
        match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if match and match.group(1) in pending:
            lines[index] = f"{match.group(1)}={pending.pop(match.group(1))}"
    lines += [f"{key}={value}" for key, value in pending.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:  # Windows: permissions are per user anyway
        pass


def main(env_path: Path | None = None) -> int:
    path = env_path or PROJECT_ROOT / ".env"
    if not path.exists() and (PROJECT_ROOT / "env.example").exists():
        shutil.copyfile(PROJECT_ROOT / "env.example", path)
        print(f"Создан {path} из env.example")
    print(f"Ключи запишутся в {path}. Ввод не отображается; Enter — оставить как есть.\n")
    values = {}
    for key, title in KEYS:
        value = getpass.getpass(f"{title} ({key}): ").strip()
        if value:
            if any(c.isspace() or c in "\"'#" for c in value):
                print(f"  {key}: в ключе пробелы или кавычки — проверьте, что вставлен только ключ. Пропущено.")
                continue
            values[key] = value
    if not values:
        print("Ничего не изменено.")
        return 0
    set_values(path, values)
    print("Записано: " + ", ".join(f"{k} (…{v[-4:]})" for k, v in values.items()))
    return 0
