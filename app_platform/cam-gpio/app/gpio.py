"""GPIO input watcher (libgpiod v2) with a mock fallback.

Edges are read in a background thread and handed to asyncio via a callback
`on_change(name, active)`, which is only called when the debounced logical
level actually changes.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta
from typing import Callable

from .config import InputConfig

log = logging.getLogger(__name__)

OnChange = Callable[[str, bool], None]


class GpioWatcher:
    def __init__(self, chip: str, mock: bool, on_change: OnChange):
        self.chip = chip
        self.mock = mock
        self.on_change = on_change
        self.levels: dict[str, bool] = {}
        self.error: str | None = None
        self._inputs: dict[str, InputConfig] = {}
        self._req = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    @property
    def mode(self) -> str:
        if self.mock:
            return "mock"
        return "error" if self.error else "hardware"

    # ------------------------------------------------------------ lifecycle
    def configure(self, inputs: dict[str, InputConfig]) -> None:
        """(Re)request lines. Safe to call again after a config change."""
        self.close()
        self._inputs = {n: c for n, c in inputs.items() if c.enabled}
        self.levels = {n: False for n in self._inputs}
        self.error = None
        if self.mock or not self._inputs:
            return

        pins = [c.pin for c in self._inputs.values()]
        if len(set(pins)) != len(pins):
            self.error = "camera and recording input use the same pin"
            log.error(self.error)
            return

        try:
            import gpiod
            from gpiod.line import Bias, Direction, Edge, Value

            bias = {"pull_up": Bias.PULL_UP, "pull_down": Bias.PULL_DOWN,
                    "disabled": Bias.DISABLED}
            def settings(c: InputConfig, events: bool):
                return gpiod.LineSettings(
                    direction=Direction.INPUT,
                    bias=bias[c.bias],
                    active_low=c.active_low,
                    edge_detection=Edge.BOTH if events else Edge.NONE,
                    debounce_period=timedelta(milliseconds=c.debounce_ms if events else 0),
                )

            # Two steps on purpose: the kernel's software debouncer caches the
            # line level when it is set up. GPIO 9-27 default to pull-down, so
            # enabling pull-up and debounce in one go caches a stale LOW
            # (= "active" with active_low) that no edge ever corrects. Apply the
            # bias first, let the line settle, then enable edges + debounce.
            self._req = gpiod.request_lines(self.chip, consumer="cam-gpio", config={
                c.pin: settings(c, False) for c in self._inputs.values()})
            time.sleep(0.1)
            self._req.reconfigure_lines({c.pin: settings(c, True) for c in self._inputs.values()})
            time.sleep(0.02)
            for name, c in self._inputs.items():
                self.levels[name] = self._req.get_value(c.pin) == Value.ACTIVE
            self._value_active = Value.ACTIVE
        except Exception as e:  # missing device, pin busy, ...
            self.error = f"{type(e).__name__}: {e}"
            log.error("GPIO setup on %s failed: %s", self.chip, self.error)
            self._req = None
            return

        log.info("GPIO watching %s: %s", self.chip,
                 {n: c.pin for n, c in self._inputs.items()})
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="gpio")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None
        if self._req:
            try:
                self._req.release()
            except Exception:
                pass
            self._req = None

    # --------------------------------------------------------------- events
    def _run(self) -> None:
        by_pin = {c.pin: n for n, c in self._inputs.items()}
        while not self._stop.is_set():
            try:
                if not self._req.wait_edge_events(timedelta(milliseconds=500)):
                    continue
                touched = {by_pin[e.line_offset] for e in self._req.read_edge_events()
                           if e.line_offset in by_pin}
                # Re-read the level instead of trusting edge types: robust
                # against bursts/bounces that slipped through the debouncer.
                for name in touched:
                    active = self._req.get_value(self._inputs[name].pin) == self._value_active
                    self._set(name, active)
            except Exception as e:
                if self._stop.is_set():
                    return
                self.error = f"{type(e).__name__}: {e}"
                log.exception("GPIO read failed")
                return

    def _set(self, name: str, active: bool) -> None:
        with self._lock:
            if self.levels.get(name) == active:
                return
            self.levels[name] = active
        log.info("GPIO %s (pin %d) -> %s", name, self._inputs[name].pin,
                 "active" if active else "inactive")
        self.on_change(name, active)

    def simulate(self, name: str, active: bool) -> None:
        """Mock mode: drive an input from the web page."""
        if name not in self._inputs:
            raise KeyError(name)
        self._set(name, active)
