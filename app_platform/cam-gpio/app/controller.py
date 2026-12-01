"""Camera / recording control over Redis.

* Camera start/stop:  JSON on CONTROL_CHANNEL (default "camera_control").
  appBackend forwards it to the camera over ZMQ and answers with
  {"camera_id": 0, "status": "started"|"stopped"} on STATUS_CHANNEL.
* Recording:          "STORE_VIDEO_START@<ms>" / "STORE_VIDEO_STOP@<ms>" /
  "STORE_IMAGE@<ms>" published directly on the camera's CAMERA_NAME channel.
  These have no reply, so the recording state is tracked here.

All actions go through one queue so GPIO edges, web clicks and interlocks
(auto-start camera, stop recording before camera stop) run in order.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import time
from typing import Awaitable, Callable

import redis.asyncio as aioredis

from . import config
from .gpio import GpioWatcher

log = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379")
CONTROL_CHANNEL = os.getenv("CONTROL_CHANNEL", "camera_control")
STATUS_CHANNEL = os.getenv("STATUS_CHANNEL", "camera_status")
STATUS_TIMEOUT = float(os.getenv("CAM_GPIO_STATUS_TIMEOUT", "10"))
# Delay between "camera started" and STORE_VIDEO_START so frames are flowing.
RECORD_AFTER_START_DELAY = float(os.getenv("CAM_GPIO_RECORD_DELAY", "1.0"))
STATE_KEY = os.getenv("CAM_GPIO_STATE_KEY", "cam_gpio:state")


def now_ms() -> str:
    return str(int(time.time() * 1000))


class Controller:
    def __init__(self) -> None:
        self.settings = config.load()
        self.redis: aioredis.Redis | None = None
        self.redis_ok = False
        self.camera = "unknown"          # unknown|starting|started|stopping|stopped
        self.camera_since = time.time()
        self.recording = False
        self.recording_since: float | None = None
        self.events: collections.deque = collections.deque(maxlen=100)
        self._status_cond = asyncio.Condition()
        self._status_seq = 0
        self._queue: asyncio.Queue[tuple[str, Callable[[], Awaitable[None]]]] = asyncio.Queue()
        self._loop = asyncio.get_running_loop()
        self._tasks: list[asyncio.Task] = []
        self.gpio = GpioWatcher(
            chip=os.getenv("CAM_GPIO_CHIP", "/dev/gpiochip0"),
            mock=os.getenv("CAM_GPIO_MOCK", "0").lower() in ("1", "true", "yes", "on"),
            on_change=self._on_gpio_threadsafe,
        )

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self.redis = aioredis.from_url(REDIS_URL, decode_responses=True)
        self.gpio.configure(self._inputs())
        self.note("info", f"service started, GPIO {self.gpio.mode}"
                  + (f" ({self.gpio.error})" if self.gpio.error else ""))
        self._tasks = [asyncio.create_task(self._status_listener()),
                       asyncio.create_task(self._worker())]
        if self.settings.apply_level_on_startup:
            for name, active in self.gpio.levels.items():
                cfg = getattr(self.settings, name)
                if cfg.mode == "level" and active:
                    self.note("info", f"{name} input active at start-up")
                    self.on_input(name, True)

    async def stop(self) -> None:
        self.gpio.close()
        for t in self._tasks:
            t.cancel()
        if self.redis:
            await self.redis.aclose()

    def _inputs(self):
        return {"camera": self.settings.camera, "recording": self.settings.recording}

    def apply_settings(self, s: config.Settings) -> None:
        self.settings = s
        config.save(s)
        self.gpio.configure(self._inputs())
        self.note("info", f"settings saved, GPIO {self.gpio.mode}"
                  + (f" ({self.gpio.error})" if self.gpio.error else ""))

    def note(self, level: str, msg: str) -> None:
        getattr(log, "warning" if level == "warn" else level, log.info)(msg)
        self.events.appendleft({"t": time.time(), "level": level, "msg": msg})

    # --------------------------------------------------------------- inputs
    def _on_gpio_threadsafe(self, name: str, active: bool) -> None:
        self._loop.call_soon_threadsafe(self.on_input, name, active)

    def on_input(self, name: str, active: bool) -> None:
        cfg = getattr(self.settings, name)
        self.note("info", f"GPIO {cfg.pin} ({name}) {'active' if active else 'inactive'}")
        if cfg.mode == "level":
            want = active
        elif active:  # toggle on the activation edge only
            want = (not self._camera_on()) if name == "camera" else (not self.recording)
        else:
            return
        if name == "camera":
            self.request("camera", want, source="gpio")
        else:
            self.request("recording", want, source="gpio")

    def request(self, what: str, on: bool, source: str) -> None:
        label = f"{what} {'on' if on else 'off'} ({source})"
        if what == "camera":
            fn = self._camera_start if on else self._camera_stop
        elif what == "recording":
            fn = self._recording_start if on else self._recording_stop
        elif what == "snapshot":
            fn = self._snapshot
        else:
            raise ValueError(what)
        self._queue.put_nowait((label, fn))

    async def _worker(self) -> None:
        while True:
            label, fn = await self._queue.get()
            try:
                await fn()
            except Exception as e:
                self.note("error", f"{label} failed: {e}")
            await self._publish_state()

    # -------------------------------------------------------------- actions
    def _camera_on(self) -> bool:
        return self.camera in ("started", "starting")

    async def _camera_start(self) -> None:
        if self.camera == "started":
            self.note("info", "camera already started")
            return
        self._set_camera("starting")
        seq = self._status_seq
        await self._publish(CONTROL_CHANNEL, json.dumps(
            {"command": "start_camera", "camera_id": self.settings.camera_id}))
        if await self._wait_status("started", seq):
            self.note("info", "camera started")
        else:
            self._set_camera("unknown")
            raise RuntimeError(f"no 'started' from backend within {STATUS_TIMEOUT:.0f}s")

    async def _camera_stop(self) -> None:
        if self.recording and self.settings.stop_recording_with_camera:
            await self._recording_stop()
        self._set_camera("stopping")
        seq = self._status_seq
        await self._publish(CONTROL_CHANNEL, json.dumps(
            {"command": "stop_camera", "camera_id": self.settings.camera_id}))
        if await self._wait_status("stopped", seq):
            self.note("info", "camera stopped")
        else:
            self._set_camera("unknown")
            raise RuntimeError(f"no 'stopped' from backend within {STATUS_TIMEOUT:.0f}s")

    async def _recording_start(self) -> None:
        if self.recording:
            self.note("info", "recording already running")
            return
        if self.camera != "started":
            if not self.settings.auto_start_camera:
                raise RuntimeError("camera is not started (auto-start disabled)")
            self.note("info", "starting camera for recording")
            await self._camera_start()
            await asyncio.sleep(RECORD_AFTER_START_DELAY)
        await self._publish(self.settings.camera_name, f"STORE_VIDEO_START@{now_ms()}")
        self.recording = True
        self.recording_since = time.time()
        self.note("info", "recording started")

    async def _recording_stop(self) -> None:
        if not self.recording:
            self.note("info", "recording not running")
            return
        await self._publish(self.settings.camera_name, f"STORE_VIDEO_STOP@{now_ms()}")
        self.recording = False
        self.recording_since = None
        self.note("info", "recording stopped")

    async def _snapshot(self) -> None:
        await self._publish(self.settings.camera_name, f"STORE_IMAGE@{now_ms()}")
        self.note("info", "snapshot requested")

    # ---------------------------------------------------------------- redis
    async def _publish(self, channel: str, msg: str) -> int:
        n = await self.redis.publish(channel, msg)
        log.info("PUBLISH %s %s -> %d receiver(s)", channel, msg, n)
        if n == 0:
            self.note("warn", f"nobody listening on '{channel}' for {msg.split('@')[0][:40]}")
        return n

    async def _wait_status(self, want: str, seq: int) -> bool:
        async with self._status_cond:
            try:
                await asyncio.wait_for(self._status_cond.wait_for(
                    lambda: self._status_seq > seq and self.camera == want), STATUS_TIMEOUT)
                return True
            except asyncio.TimeoutError:
                return False

    def _set_camera(self, state: str) -> None:
        if state != self.camera:
            self.camera = state
            self.camera_since = time.time()

    async def _status_listener(self) -> None:
        delay = 1.0
        while True:
            try:
                pubsub = self.redis.pubsub()
                await pubsub.subscribe(STATUS_CHANNEL)
                self.redis_ok = True
                delay = 1.0
                self.note("info", f"redis connected, listening on '{STATUS_CHANNEL}'")
                await self.redis.publish(CONTROL_CHANNEL, json.dumps(
                    {"command": "get_status", "camera_id": self.settings.camera_id}))
                async for msg in pubsub.listen():
                    if msg.get("type") == "message":
                        await self._on_status(msg["data"])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self.redis_ok:
                    self.note("error", f"redis connection lost: {e}")
                self.redis_ok = False
                await asyncio.sleep(delay)
                delay = min(delay * 2, 10)

    async def _on_status(self, data: str) -> None:
        try:
            d = json.loads(data)
        except (TypeError, ValueError):
            return
        if int(d.get("camera_id", 0)) != self.settings.camera_id:
            return
        status = {"start": "started", "stop": "stopped"}.get(d.get("status"), d.get("status"))
        if status not in ("started", "stopped"):
            return
        async with self._status_cond:
            self._set_camera(status)
            self._status_seq += 1
            self._status_cond.notify_all()
        if status == "stopped" and self.recording:
            # The camera writes nothing while stopped; the file is closed.
            self.recording = False
            self.recording_since = None
            self.note("warn", "camera reported stopped, recording ended")
        await self._publish_state()

    async def _publish_state(self) -> None:
        """Mirror the state in a Redis key for other services."""
        try:
            await self.redis.set(STATE_KEY, json.dumps(
                {"camera": self.camera, "recording": self.recording, "t": time.time()}))
        except Exception:
            pass

    # ---------------------------------------------------------------- state
    def snapshot(self) -> dict:
        return {
            "camera": {"state": self.camera, "since": self.camera_since},
            "recording": {"active": self.recording, "since": self.recording_since},
            "redis": {"connected": self.redis_ok, "url": REDIS_URL},
            "gpio": {
                "mode": self.gpio.mode,
                "error": self.gpio.error,
                "chip": self.gpio.chip,
                "levels": self.gpio.levels,
            },
            "settings": self.settings.model_dump(),
            "events": list(self.events)[:50],
        }
