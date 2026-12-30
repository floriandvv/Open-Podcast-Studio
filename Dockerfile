FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

WORKDIR /app

# ffmpeg wird für die Audioverarbeitung benötigt.
# /data enthält die persistenten Anwendungsdaten.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 podcast \
    && useradd --system --uid 10001 --gid podcast \
       --home-dir /nonexistent \
       --shell /usr/sbin/nologin podcast \
    && mkdir -p /data \
    && chown -R podcast:podcast /data

COPY requirements-auth.txt /app/requirements-auth.txt

RUN pip install --no-cache-dir -r /app/requirements-auth.txt

# Übernimmt server.py, die Projektmodule sowie calls/ und locale/.
COPY . /app

RUN test -r ui-dist/login.html && test -r ui-dist/token_error.html && test -r ui-dist/share.html && \
    test -r auth/auth-admin.js && test -r auth/auth-login.js && \
    test -r calls/admin.js && test -r locale/de.json && test -r locale/en.json && test -r marker_migration.py && test -r startup.py && \
    python -c "import auth.auth_routes, auth.auth_store, studio_core, uvicorn"
USER podcast
EXPOSE 8000
CMD ["python", "server.py"]
