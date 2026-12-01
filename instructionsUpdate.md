# Quick start: storing video (Matroska) and images via Redis or ZMQ

This short guide shows how to record `.mkv` videos and save PNG snapshots on the
camera. For the full reference (all options, timestamp semantics), see
[STORAGE.md](./STORAGE.md).

## 1. Build with Redis support

Redis commands only work if the binary was built against **hiredis** and
**redis-plus-plus**. Both are already installed in the Docker images
(`docker/Dockerfile.base`, `docker/Dockerfile.build.arm64`). For a native build:

```bash
cd docker
sudo make installHiredis installRedisPlusPlus
```

When you run CMake, check the output. If you see
`Redis storage commands disabled (redis++ and hiredis not both available)`,
the libraries were not found. ZMQ storage commands still work without Redis.

## 2. Start a Redis server

Skip this step if you already have a Redis server.

```bash
docker run -d --name redis -p 6379:6379 redis:7
```

## 3. Start the camera with storage enabled

```bash
docker run -d --name cam --privileged -v /dev:/dev \
  -v /data/recordings:/recordings \
  -v /data/images:/images \
  -e CAMERA_REDIS=redis://<redis-host>:6379 \
  -e CAMERA_NAME=cam1 \
  -e CAMERA_VIDEO_OUTPUTDIR=/recordings \
  -e CAMERA_IMAGE_OUTPUTDIR=/images \
  -e CAMERA_VIDEO_FPS=30 \
  -e CAMERA_VIDEO_MAXFILESIZE=500 \
  -e CAMERA_VIDEO_MAXFILES=20 \
  registry.fls-engineering.de/cam_isp:latest
```

- `CAMERA_NAME` is the Redis channel the camera listens on. Give each camera
  its own name, for example `cam1` and `cam2`.
- `CAMERA_VIDEO_MAXFILESIZE` (MB) and `CAMERA_VIDEO_MAXFRAMESPERFILE` split a
  long recording into several `.mkv` files. A value of `0` turns splitting off.
- `CAMERA_VIDEO_MAXFILES` keeps only the newest N recordings and deletes the
  oldest ones. A value of `0` keeps all files.
- Mount the output directories as volumes, or the files are lost when the
  container is removed.

In the camera log you should see:

```text
Redis storage listener subscribed to channel cam1
```

If the connection fails, the camera keeps retrying every 0.5 to 5 seconds.

## 4. Send commands via Redis

Commands are plain strings published on the `CAMERA_NAME` channel. Anything
after `@` is an optional timestamp. If you leave it out, the camera uses its own
UTC time.

```bash
# Start recording
redis-cli -h <redis-host> PUBLISH cam1 "STORE_VIDEO_START@$(date +%s%3N)"

# Save a single PNG snapshot (also works while recording)
redis-cli -h <redis-host> PUBLISH cam1 "STORE_IMAGE@$(date +%s%3N)"

# Stop recording
redis-cli -h <redis-host> PUBLISH cam1 "STORE_VIDEO_STOP@$(date +%s%3N)"
```

The same commands from Python (`pip install redis`):

```python
import time, redis

r = redis.Redis(host="<redis-host>", port=6379)
ts = lambda: str(int(time.time() * 1000))   # epoch milliseconds

r.publish("cam1", f"STORE_VIDEO_START@{ts()}")
time.sleep(10)
r.publish("cam1", f"STORE_IMAGE@{ts()}")
r.publish("cam1", f"STORE_VIDEO_STOP@{ts()}")
```

Redis pub/sub does not send replies. Check the camera log or the output
directory to confirm that a command worked.

## 5. Alternative: send commands via ZMQ

The control socket (`CAMERA_IPCPORTCONTROL`, default `tcp://0.0.0.0:5540`) is a
REP socket that accepts **msgpack-encoded** JSON and returns a status reply:

```python
import time, zmq, msgpack   # pip install pyzmq msgpack

sock = zmq.Context().socket(zmq.REQ)
sock.connect("tcp://<camera-host>:5540")

def send(cmd):
    sock.send(msgpack.packb(cmd))
    print(msgpack.unpackb(sock.recv()))

ts = lambda: str(int(time.time() * 1000))
send({"command": "store_video", "action": "start", "timestamp": ts()})
time.sleep(10)
send({"command": "store_image", "timestamp": ts()})
send({"command": "store_video", "action": "stop", "timestamp": ts()})
```

A successful reply looks like
`{'status': 'ok', 'queued': True, 'command': 'store_video', ...}`.

## 6. Check the results

```text
/data/recordings/
  recording_<...>.mkv          # H.264 in Matroska
  recording_<...>.mkv.json     # {"startTimestamp": "...", "stopTimestamp": "..."}
/data/images/
  image_<timestamp>_0.png
  image_<timestamp>_0.png.json # {"hostTimestamp": "..."}
```

```bash
cat /data/recordings/*.mkv.json
ffprobe /data/recordings/recording_*.mkv     # inspect codec, duration, fps
ffplay  /data/recordings/recording_*.mkv     # or open in VLC / mpv
```

If a recording was split into several files, every part has a sidecar with the
same start timestamp. The stop timestamp is filled in on all parts when
recording stops.

## Notes and pitfalls

- Commands are queued and run on the **next captured frame**. If the camera is
  not streaming, nothing is written. Use `CAMERA_AUTOSTART` or send the `start`
  command first.
- Timestamps are stored exactly as sent, with no conversion. Use one format
  everywhere, either epoch milliseconds or UTC ISO-8601 such as
  `2026-11-15T10:52:00.123Z`.
- Sending `STORE_VIDEO_START` while already recording is ignored. Sending
  `STORE_VIDEO_STOP` while not recording is also ignored.
- The queue holds up to 64 pending requests. Further requests are rejected.
- If `CAMERA_REDIS` is set but the build has no Redis support, the camera logs
  `CAMERA_REDIS is configured, but this build does not include Redis support`.
- These storage commands are separate from the older `Recording` camera control.
