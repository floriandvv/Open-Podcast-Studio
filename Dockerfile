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

# A flat folder export has the same sources but loses subdirectories.
# Restore the canonical layout in the image only for that build context.
RUN set -eu; \
    if [ ! -f calls/jitsi.py ]; then \
        mkdir -p calls; \
        mv jitsi.py mirotalk.py webhooks.py call.js admin.js \
           mirotalk-podcast-config.js mod_openpodcast_lifecycle.lua calls/; \
    fi; \
    if [ ! -d locale ]; then mkdir -p locale; mv de.json en.json locale/; fi; \
    test -r calls/admin.js && test -r calls/call.js && test -r locale/de.json && test -r locale/en.json

USER podcast

EXPOSE 8000

CMD ["python", "server.py"]
