FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data

WORKDIR /app

# ffmpeg supplies ffmpeg and ffprobe used by the recording pipeline.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

RUN groupadd --system --gid 10001 openpodcast \
    && useradd --system --uid 10001 --gid openpodcast \
       --home-dir /app --no-create-home --shell /usr/sbin/nologin openpodcast \
    && install -d -o openpodcast -g openpodcast /data

# The repository root contains server.py, calls/, locale/ and the UI assets.
COPY --chown=openpodcast:openpodcast . /app

LABEL org.opencontainers.image.source="https://github.com/floriandvv/openpodcast"

USER openpodcast:openpodcast
EXPOSE 8000
VOLUME ["/data"]

CMD ["python", "server.py"]
