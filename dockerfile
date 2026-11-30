# Stage 1: front-end assets (Tailwind CSS build + self-hosted Font Awesome)
FROM node:20-alpine AS assets
WORKDIR /build
COPY package.json package-lock.json tailwind.config.js ./
RUN npm ci --no-audit --no-fund --loglevel=error
COPY app/templates app/templates
COPY app/static app/static
RUN npm run build

# Stage 2: Python dependencies
FROM python:3.12-slim AS python-builder
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --target=/install -r requirements.txt && \
    find /install -name 'gunicorn' -type f -exec cp {} /install/bin/ \; && \
    chmod +x /install/bin/gunicorn

# Stage 3: runtime image
FROM python:3.12-slim
WORKDIR /app

# Distribution FFmpeg includes NVENC/NVDEC support, so previews render on the GPU
# when one is available; otherwise everything falls back to software encoding.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=python-builder /install /usr/local/lib/python3.12/site-packages
COPY --from=python-builder /install/bin/gunicorn /usr/local/bin/gunicorn
ENV PYTHONPATH=/usr/local/lib/python3.12/site-packages \
    PYTHONUNBUFFERED=1

COPY app/ .
COPY --from=assets /build/app/static/dist ./static/dist

ENV MOVIES_DIR=/movies \
    TEMP_DIR=/tmp/jclipper \
    VIDEO_EXTENSIONS=mp4,mkv,avi,mov,wmv,flv \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache

# Run unprivileged. Default 1000:1000; override with `user:` in compose (any uid works:
# /data is world-writable so a fresh named volume is too, and temp files live in /tmp).
RUN groupadd -g 1000 jclipper && useradd -u 1000 -g 1000 -M -d /tmp -s /usr/sbin/nologin jclipper \
    && mkdir -p /data /output && chmod 1777 /data && chown 1000:1000 /output
USER 1000:1000

EXPOSE 5000
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=4).status == 200 else 1)"

# One worker: jobs, previews and the library index live in process memory.
# Threads serve page/API/stream requests while encodes run in background threads.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "8", "--timeout", "120", "app:app"]
