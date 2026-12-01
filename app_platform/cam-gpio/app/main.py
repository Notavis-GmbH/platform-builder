"""cam-gpio: start/stop the camera and video recording via Raspberry Pi GPIOs.

Serves a small web page at "/" (all URLs relative, so it works both directly
on its port and behind nginx at /camgpio/).
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from .config import Settings
from .controller import Controller

logging.basicConfig(
    level=os.getenv("CAM_GPIO_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

RECORDINGS_DIR = Path(os.getenv("RECORDINGS_DIR", "/recordings"))
STATIC = Path(__file__).parent / "static"

ctl: Controller | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global ctl
    ctl = Controller()
    await ctl.start()
    yield
    await ctl.stop()


app = FastAPI(title="cam-gpio", lifespan=lifespan, docs_url="/api/docs",
              openapi_url="/api/openapi.json")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/state")
def state():
    s = ctl.snapshot()
    s["files"] = recent_recordings()
    return s


@app.post("/api/camera/{action}")
def camera(action: Literal["start", "stop"]):
    ctl.request("camera", action == "start", source="web")
    return {"queued": True}


@app.post("/api/recording/{action}")
def recording(action: Literal["start", "stop"]):
    ctl.request("recording", action == "start", source="web")
    return {"queued": True}


@app.post("/api/snapshot")
def snapshot():
    ctl.request("snapshot", True, source="web")
    return {"queued": True}


@app.post("/api/simulate/{name}/{level}")
def simulate(name: Literal["camera", "recording"], level: Literal["active", "inactive"]):
    if ctl.gpio.mode != "mock":
        raise HTTPException(409, "simulation is only available in mock mode")
    try:
        ctl.gpio.simulate(name, level == "active")
    except KeyError:
        raise HTTPException(409, f"input '{name}' is disabled")
    return {"ok": True}


@app.get("/api/settings")
def get_settings():
    return ctl.settings


@app.put("/api/settings")
def put_settings(s: Settings):
    ctl.apply_settings(s)
    return ctl.settings


def recent_recordings(limit: int = 8) -> list[dict]:
    try:
        files = [p for p in RECORDINGS_DIR.iterdir() if p.suffix == ".mkv"]
    except OSError:
        return []
    out = []
    for p in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        st = p.stat()
        out.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime})
    return out
