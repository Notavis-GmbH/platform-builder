"""Persistent settings for cam-gpio (JSON file, editable from the web page)."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

CONFIG_FILE = Path(os.getenv("CAM_GPIO_CONFIG", "/config/camGpioSettings.json"))


class InputConfig(BaseModel):
    enabled: bool = True
    # BCM GPIO number on the 40-pin header (= line offset on gpiochip0 / RP1).
    pin: int = Field(ge=0, le=27)
    # level:  input active -> ON, input inactive -> OFF (switch)
    # toggle: every activation (inactive -> active) flips the state (push button)
    mode: Literal["level", "toggle"] = "level"
    # active_low=True: input counts as "active" when pulled to GND
    active_low: bool = True
    bias: Literal["pull_up", "pull_down", "disabled"] = "pull_up"
    debounce_ms: int = Field(default=50, ge=0, le=1000)


class Settings(BaseModel):
    camera_id: int = 0
    # Redis channel the camera listens on for STORE_* commands (= CAMERA_NAME)
    camera_name: str = Field(default_factory=lambda: os.getenv("CAMERA_NAME", "cam1"))
    camera: InputConfig = InputConfig(pin=23)
    recording: InputConfig = InputConfig(pin=24)
    # Starting a recording while the camera is stopped starts the camera first
    # (the camera only writes video while it is streaming).
    auto_start_camera: bool = True
    # Stopping the camera while recording sends STORE_VIDEO_STOP first.
    stop_recording_with_camera: bool = True
    # Level mode: if an input is already active at service start, run its
    # ON action. Inactive inputs never trigger a stop at start-up.
    apply_level_on_startup: bool = True


def load() -> Settings:
    try:
        return Settings.model_validate_json(CONFIG_FILE.read_text())
    except FileNotFoundError:
        log.info("No config at %s, writing defaults", CONFIG_FILE)
    except Exception as e:  # corrupt file: keep running on defaults
        log.error("Invalid config %s (%s), using defaults", CONFIG_FILE, e)
        return Settings()
    s = Settings()
    save(s)
    return s


def save(s: Settings) -> None:
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(s.model_dump(), indent=2))
        tmp.replace(CONFIG_FILE)
    except OSError as e:
        log.error("Could not write config %s: %s", CONFIG_FILE, e)
