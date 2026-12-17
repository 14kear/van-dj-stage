from __future__ import annotations

from ..config import Settings
from .base import RobotError, RobotLink
from .mock import MockRobot


def make_link(settings: Settings) -> RobotLink:
    if settings.robot_is_mock:
        return MockRobot(motion_enabled=settings.motion_enabled, tested_gestures=settings.tested_gestures)
    from .pc2 import Pc2Robot

    return Pc2Robot(settings)


__all__ = ["RobotError", "RobotLink", "make_link"]
