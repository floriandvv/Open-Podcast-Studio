# Open Podcast Studio

A lightweight, self-hosted web application for remote podcast recording. Each guest records a separate browser-based track; the Host manages the room, guests, recording state, markers and optional live calls.

## What it does

- **Separate guest tracks:** Guests record in their browsers. Audio is uploaded in chunks and finalized into individual WAV tracks on the server.
- **Session outputs:** Create MP3 session mixdowns for listening and optional video output, depending on the recording profile and available codecs.
- **Host studio:** Manage the lobby, guest readiness, recording start/stop, microphone requests and markers such as `ad`, `cut_in` and `cut_out`.
- **Media setup:** Configure reusable audio/video profiles and select guest microphones or cameras. Preview layout and rotation controls do not change the recorded camera format.
- **Monitoring and recovery:** Review live levels, clipping events, upload state and finalization diagnostics. Chunked uploads and persisted chunks help recover from connection interruptions.
- **Optional live calls:** Use public or self-hosted Jitsi, JaaS or MiroTalk SFU. Live-call media is separate from the Open Podcast recording pipeline.
- **Administration:** Manage rooms, invitation tokens, roles, consent text, retention, upload policy, branding, localization and recording exports.

## Documentation

- [Wiki home](https://github.com/floriandvv/Open-Podcast-Studio/wiki)
- [Installation and Quickstart](https://github.com/floriandvv/Open-Podcast-Studio/wiki/Installation-and-Quickstart)
- [Admin Guide](https://github.com/floriandvv/Open-Podcast-Studio/wiki/Admin-Guide)
- [Recording Workflow](https://github.com/floriandvv/Open-Podcast-Studio/wiki/Recording-Workflow)
- [Live Calls: MiroTalk and Jitsi](https://github.com/floriandvv/Open-Podcast-Studio/wiki/Live-Calls:-MiroTalk-and-Jitsi)
- [Deployment and Operations](https://github.com/floriandvv/Open-Podcast-Studio/wiki/Deployment-and-Operations)

## Requirements

- Docker Engine (recommended); the repository includes a Dockerfile.
- Python 3.10 or newer for a non-container installation
- FFmpeg and `ffprobe` on `PATH`; an MP3 encoder such as `libmp3lame` is needed for mixdowns
- A current browser with `MediaRecorder`, `getUserMedia` and WebSocket support
- Microphone/camera permissions for the devices and recording modes in use

## Recommended deployment: Docker Compose

Docker Compose with the public GitHub Container Registry image is the preferred deployment method. The included `docker-compose.yml` uses `ghcr.io/floriandvv/openpodcast:latest` and persists application state in `./data:/data`. The image runs as an unprivileged user (UID `10001`) and includes FFmpeg.

Keep `docker-compose.yml` and `.env` in the same directory. The Compose file is:

```yaml
services:
  openpodcast:
    image: ghcr.io/floriandvv/openpodcast:latest
    pull_policy: always
    container_name: openpodcast
    restart: unless-stopped
    env_file:
      - .env
    environment:
      DATA_DIR: /data
    ports:
      - "127.0.0.1:8000:8000"
    volumes:
      - ./data:/data
```

For a production deployment behind an HTTPS reverse proxy, use this minimal `.env`:

```dotenv
DATA_DIR=/data
STUDIO_PRODUCTION=1
STUDIO_ALLOWED_ORIGINS=https://podcast.example.org
```

Replace the example origin with the exact public origin guests and hosts use. Do not include a path or trailing slash. For local-only testing without HTTPS, set `STUDIO_PRODUCTION=0` and do not expose the instance publicly.

Prepare persistent storage for the container user:

```bash
mkdir -p ./data
sudo chown 10001:10001 ./data
sudo chmod 700 ./data
```

Start or update the service:

```bash
docker compose pull
docker compose up
```

The first-start log includes a random one-time Admin password. Sign in as `admin`, save it securely and change it through Admin. The Host account has no password until one is set in Admin.

The `latest` tag is mutable and is refreshed by the pull command. For reproducible deployments, pin an explicit release tag or digest instead.

### Traefik and forwarded HTTPS headers

With `STUDIO_PRODUCTION=1`, the app must see the external request as HTTPS/WSS. When Traefik terminates TLS and forwards plain HTTP to the container, Uvicorn must trust Traefik's forwarded headers. The Compose file passes `.env` into the container with `env_file`.

Set `FORWARDED_ALLOW_IPS` to Traefik's **actual peer IP on the shared Docker network**, for example:

```dotenv
FORWARDED_ALLOW_IPS=172.28.0.3
```

This is only an example: container IPs can change after a container or network is recreated. Prefer a reserved Traefik IP, or trust the actual CIDR of an isolated network containing only trusted proxies, for example `172.28.0.0/16`. Do not write an interface address such as `172.28.0.3/16` as a network CIDR; the network would be `172.28.0.0/16`. Avoid `FORWARDED_ALLOW_IPS=*` in production. Uvicorn accepts trusted IPs or networks; only trust proxies that overwrite forwarded headers 【Uvicorn settings】(https://www.uvicorn.org/settings/).

If the app returns `HTTPS/WSS required`, first confirm that `FORWARDED_ALLOW_IPS` is present inside the container and matches the proxy's actual source address. Also confirm Traefik sends `X-Forwarded-Proto: https`.


Sign in as `admin`, save the password securely and change it through Admin. The Host account has no password until one is set in Admin. No `DEFAULT_ADMIN_PASSWORD` or `DEFAULT_HOST_PASSWORD` variable is used by this release.

## Alternative: local Python

For development, create and activate a Python virtual environment, install the dependencies listed in `requirements.txt`, then run `python server.py`. The default listener is port `8000`. Complete first-run setup from the server log and Admin panel.

For remote guests, put either deployment behind HTTPS and configure the reverse proxy for WebSockets and large uploads. Do not expose the development server directly to the public internet.


## License

GNU General Public License v3.0 or later. See [`LICENSE`](LICENSE).
