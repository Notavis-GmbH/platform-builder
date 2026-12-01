# cam-gpio

Start/stop the camera and the video recording with GPIO inputs on the Raspberry Pi 5.
It runs as its own Docker service, talks to the camera only over Redis, and serves a small web page.

| Action           | Redis channel                    | Message                                          | Reply                                        |
|------------------|----------------------------------|--------------------------------------------------|----------------------------------------------|
| Camera start/stop | `camera_control` (backend → ZMQ) | `{"command":"start_camera"\|"stop_camera","camera_id":0}` | `camera_status`: `{"status":"started"\|"stopped"}` |
| Recording        | `cam1` (= camera `CAMERA_NAME`)  | `STORE_VIDEO_START@<ms>` / `STORE_VIDEO_STOP@<ms>` | none (state tracked by cam-gpio)             |
| Snapshot (UI)    | `cam1`                           | `STORE_IMAGE@<ms>`                               | none                                         |

The current state is also written to the Redis key `cam_gpio:state` for other services.

## Wiring (defaults)

| Function         | GPIO (BCM) | Header pin | Default mode      |
|------------------|------------|------------|-------------------|
| Camera on/off    | 23         | 16         | switch (level)    |
| Recording on/off | 24         | 18         | switch (level)    |

The default is active low with internal pull-up: wire a switch or button between the GPIO and GND (e.g. pin 14 or 20).
**3.3 V only.** Never connect 5 V or 24 V PLC signals directly; use an optocoupler.
Don't use GPIO 18, which the vc-trigger service drives.

Pins, mode, pull and debounce can be changed at runtime in the web page.
They are stored in `../settings/cam-gpio/camGpioSettings.json`.

* **Switch (level):** input active → on, inactive → off.
* **Button (toggle):** each press flips the state.

## Behaviour

* Starting a recording while the camera is stopped starts the camera first, waits for `started`, then sends `STORE_VIDEO_START` (`auto_start_camera`).
* Stopping the camera while recording sends `STORE_VIDEO_STOP` first (`stop_recording_with_camera`).
* At service start, a switch that is already active runs its ON action. An inactive switch never stops anything at start-up (`apply_level_on_startup`).
* All actions run one after another in a single queue.

## Run / develop

```bash
docker compose up -d --build cam-gpio      # UI: http://<pi>/camgpio/  or  http://<pi>:8502/
CAM_GPIO_MOCK=1                            # no GPIO access; inputs can be simulated in the UI
```

API: `GET api/state`, `POST api/camera/{start|stop}`, `POST api/recording/{start|stop}`,
`POST api/snapshot`, `GET|PUT api/settings`, `POST api/simulate/{camera|recording}/{active|inactive}` (mock only).
OpenAPI docs: `api/docs`.
