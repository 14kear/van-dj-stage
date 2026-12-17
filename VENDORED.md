# Переиспользованный код

Файлы скопированы без изменений. Обновлять их нужно копированием из источника, а не правкой на месте.

| Файл здесь | Источник | Версия | SHA-256 |
|---|---|---|---|
| `pc2/agent/robot_rag/assistant/r1_audio.py` | vira888boss/robot-consul `robot_rag/assistant/r1_audio.py` | коммит 2c99d9d (ветка fix/live-1208, 2026-12-09; файл последний раз менялся в e3b5848) | 3d3eb6e2828e54f51508ba0b78fd448eefd737cebdfa9d463de60a51c017f80d |
| `pc2/agent/robot_rag/voice/contracts.py` | robot-consul `robot_rag/voice/contracts.py` (нужен `VoiceError`) | 2c99d9d | a69c023bb28d0f6c8c4d9f83a17a955fb034424e944a8f1e2057eb61c9e76f9d |
| `pc2/agent/tools/r1_speaker_bridge.py` | robot-consul `tools/r1_speaker_bridge.py`; совпадает с `/opt/vasily/app/tools/r1_speaker_bridge.py` на роботе | 2c99d9d | 4c319ce7505ec2c0789d43a16bfcc614c34a71dffd447b4c3c275c5ddad9d825 |
| `pc2/helpers/camera.cpp` | PC2 `~/robot/r1-local-tools-eeb5967…/deploy/robot/r1_telepresence/camera.cpp` (снимок R1-PC2-20261217) | — | ba2d4c2c8e4047c883c84d498ad4f40c618ac9c117e2b58f050f935a2f81bf5f |
| `design/VAN-DJ.html` | макет интерфейса от заказчика | — | — |

Пустые `__init__.py` в `pc2/agent/robot_rag/…` и `pc2/agent/tools/` нужны только для сохранения исходных путей импорта.

Основаны на чужом коде (изменены):

* `pc2/agent/stage_agent.py` — на основе `r1_telepresence/server.py` с PC2: unix-сокет 0600, камера, микрофон. Добавлены воспроизведение фраз, стоп, громкость, жесты.
* `pc2/helpers/CMakeLists.txt` — по образцу `r1_telepresence` и `r1_guard`.

Справочно, без копирования кода: id жестов, коды ошибок и таблица FSM R1 — из legion1581/unitree_webrtc_sdk
(`docs/r1/arm.md`, a9c77cf) и legion1581/unitree_ui (`docs/r1_action_list.md`, 11933b0). Сервис `arm`, api 7106 —
из заголовков Unitree SDK2 на PC2 (`g1/arm/g1_arm_action_api.hpp`).
