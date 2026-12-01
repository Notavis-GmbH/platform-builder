# cam-gpio: start/stop camera + video recording via Raspberry Pi 5 GPIOs,
# talking to the camera/backend over Redis. Small web UI on port 8502.
FROM python:3.12-slim AS builder
# gpiod (libgpiod v2 Python bindings) may need compiling on arm64.
RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r /requirements.txt

FROM python:3.12-slim
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir --no-index --find-links=/wheels /wheels/* && rm -rf /wheels
WORKDIR /srv
COPY app ./app
ENV PYTHONUNBUFFERED=1
EXPOSE 8502
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8502/api/health', timeout=3).status == 200 else 1)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8502", "--log-level", "warning"]
