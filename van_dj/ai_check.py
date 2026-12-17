"""python -m van_dj ai-check — are the OpenAI / Gemini keys valid, and which voice models do they reach?

Prints statuses and model names only, never the keys.
"""

from __future__ import annotations

import httpx

from .config import Settings


def _openai(key: str) -> None:
    try:
        reply = httpx.get("https://api.openai.com/v1/models", headers={"Authorization": "Bearer " + key}, timeout=20)
    except httpx.HTTPError as error:
        print(f"OpenAI: нет связи ({type(error).__name__})")
        return
    if reply.status_code != 200:
        print(f"OpenAI: ошибка {reply.status_code}: {reply.text[:200]}")
        return
    ids = sorted(m["id"] for m in reply.json().get("data", []))
    print("OpenAI: ключ работает")
    print("  realtime:", ", ".join(i for i in ids if "realtime" in i) or "нет")
    print("  tts:", ", ".join(i for i in ids if "tts" in i) or "нет")
    print("  распознавание:", ", ".join(i for i in ids if "transcribe" in i or "whisper" in i) or "нет")


def _gemini(key: str) -> None:
    try:
        reply = httpx.get("https://generativelanguage.googleapis.com/v1beta/models", params={"pageSize": 1000},
                          headers={"x-goog-api-key": key}, timeout=20)
    except httpx.HTTPError as error:
        print(f"Gemini: нет связи ({type(error).__name__})")
        return
    if reply.status_code != 200:
        print(f"Gemini: ошибка {reply.status_code}: {reply.text[:300]}")
        return
    models = reply.json().get("models", [])
    print("Gemini: ключ работает")
    live = [m["name"].removeprefix("models/") for m in models
            if "bidiGenerateContent" in m.get("supportedGenerationMethods", [])]
    print("  live:", ", ".join(live) or "нет")
    print("  tts:", ", ".join(m["name"].removeprefix("models/") for m in models if "tts" in m["name"]) or "нет")


def main(settings: Settings) -> int:
    if not settings.openai_api_key and not settings.gemini_api_key:
        print("Ключей нет в .env: python -m van_dj keys")
        return 1
    if settings.openai_api_key:
        _openai(settings.openai_api_key)
    else:
        print("OpenAI: ключ не задан")
    if settings.gemini_api_key:
        _gemini(settings.gemini_api_key)
    else:
        print("Gemini: ключ не задан")
    return 0
