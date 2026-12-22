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

## Recommended deployment: Docker

The preferred deployment is the Docker image built from the repository Dockerfile. It includes FFmpeg, runs as an unprivileged user (UID 10001), and uses `/data` for persistent application state.

Create a persistent host directory and make it writable by the image user. For production behind an HTTPS reverse proxy, use this minimal `.env`:

```dotenv
DATA_DIR=/data
STUDIO_PRODUCTION=1
STUDIO_ALLOWED_ORIGINS=https://podcast.example.org
```

Replace the example origin with the exact public origin guests and hosts will use. Do not include a path or trailing slash. When testing locally without HTTPS, omit `STUDIO_PRODUCTION` (it defaults to `0`).

Prepare the bind-mount directory on the host. The image runs as UID `10001`, so the directory must be owned by that UID and writable/traversable by it:

```bash
mkdir -p ./data
sudo chown 10001:10001 ./data
sudo chmod 700 ./data
```

For an existing data directory, ensure its files and subdirectories are accessible to UID `10001` as needed.



On first startup, a random one-time Admin password is printed to the container log.


Sign in as `admin`, save the password securely and change it through Admin. The Host account has no password until one is set in Admin. No `DEFAULT_ADMIN_PASSWORD` or `DEFAULT_HOST_PASSWORD` variable is used by this release.

## Alternative: local Python

For development, create and activate a Python virtual environment, install the dependencies listed in `requirements.txt`, then run `python server.py`. The default listener is port `8000`. Complete first-run setup from the server log and Admin panel.

For remote guests, put either deployment behind HTTPS and configure the reverse proxy for WebSockets and large uploads. Do not expose the development server directly to the public internet.


## License

GNU General Public License v3.0 or later. See [`LICENSE`](LICENSE).
