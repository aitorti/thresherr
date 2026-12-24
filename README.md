# 🌾 Thresherr

**Profile-driven media library standardization — safe, auditable and automated.**

Thresherr is a self-hosted web application that enforces a consistent quality standard across your media libraries. It scans files with `ffprobe`, builds a resolved processing plan from a profile, removes unwanted audio and subtitle tracks, remuxes or transcodes when required, verifies the output, and only then replaces the original file.

The application is split into two cooperating services:

- **App / orchestrator** — owns the SQLite database, the web UI, scanning, profiles, libraries, the job queue and worker coordination.
- **Worker agent** — a lightweight HTTP agent with **no database access** that claims jobs, runs FFmpeg locally, reports progress and finalizes output on its own filesystem.

The app and workers can run on the same Docker host or on different machines, which makes it possible to keep media on a NAS/server and run GPU transcoding elsewhere.

## Features

- **Library-specific Threshing Profiles** — container, video codec, maximum resolution, maximum bitrate, audio codec/languages/defaults, subtitle codec/languages/types/defaults.
- **Safe processing** — temporary output, validation before replacement, optional recycle bin, atomic replacement and per-file history.
- **Hardware acceleration** — CPU, NVIDIA NVENC, VA-API and Intel Quick Sync. The worker probes the selected backend at startup and the app plans jobs using that worker's effective acceleration.
- **Multiple dashboard views** — table, posters and overview with consistent metadata, status and spam-warning indicators.
- **Queue and workers visibility** — live progress, worker state, leases, automatic retries, pause/resume and job history.
- **Remote workers and path mappings** — workers can translate application paths into their own filesystem namespace.
- **Media inspection tools** — stream inspector (ffprobe), processing simulation, metadata cleanup, language detection and logs.
- ***arr ecosystem friendly** — optional Radarr/Sonarr integrations without making them mandatory.
- **Docker Compose deployment** — SQLite by default; no external database required.

## Architecture

```text
Browser
   │
   ▼
┌──────────────────────────────┐        HTTP API         ┌──────────────────────────────┐
│  App (FastAPI + SQLite)      │ ◄─────────────────────► │  Worker agent (no database)  │
│  UI, scanner, profiles,      │   register / claim /    │  claim → ffmpeg → verify     │
│  queue, job planner          │   progress / complete   │  → replace / recycle         │
└──────────────┬───────────────┘                         └──────────────┬───────────────┘
               │                                                        │
               └──────────── media libraries / metadata ───────────────┘
```

The app decides **what** to process and builds the resolved job plan. The worker executes that plan locally and reports the result back over HTTP. Workers have no database access; the app stores per-worker tokens and job state.

## Requirements

- Docker Engine with Docker Compose v2
- Linux host recommended
- Media paths readable by the app; media paths read/write for the worker
- Optional GPU / hardware acceleration device if using NVENC, VA-API or QSV

FFmpeg, MKVToolNix and MediaInfo are included in the Docker image.

## Installation with Docker Compose

### 1. Get the project

```bash
git clone https://github.com/aitorti/thresherr.git
cd thresherr
cp .env.example .env
```

Edit `.env` for your machine:

```dotenv
COMPOSE_NAME=thresherr
APP_CONTAINER_NAME=thresherr-app
WORKER_CONTAINER_NAME=thresherr-worker
APP_PORT=8505
MEDIA_HOST=/mnt/media
MEDIA_TARGET=/media
TEMP_HOST=/var/lib/thresherr/temp
ARR_READ_ONLY=0
WORKER_NAME=worker
```

`TEMP_HOST` is used by the **worker only** and should be a fast local directory for FFmpeg temporary files. The app does not need a host temp directory.

### 2. Start the app first

Starting the app first creates the database and generates the API key used for worker registration:

```bash
docker compose up -d --build app
docker compose logs --tail=100 app
```

Open the UI at `http://<server-ip>:8505`, then open **Settings → General** and copy the generated **API key**.

### 3. Register the worker

Add the API key to `.env` (or to an untracked `docker-compose.override.yml`):

```dotenv
THRESHERR_API_KEY=your-api-key-here
```

Then start the worker:

```bash
docker compose up -d worker
```

Open **System → Workers** in the UI. The worker should appear with its acceleration backend and capabilities.

> Never commit `.env` or `docker-compose.override.yml`. Both are ignored by git.

### 4. Create profiles and libraries

In the UI:

1. Create a **Threshing Profile** for each target standard (for example, Movies 1080p and Series 720p).
2. Add a **Library**, pointing to the media path visible inside the app container (for example `/media/movies`), selecting its profile.
3. Run a scan and review the dashboard.
4. Enqueue files to process them.

## Configuration

`docker-compose.yml` is the generic base configuration. Put machine-specific values in untracked files:

- `.env` — project name, container names, port, media paths, worker name.
- `docker-compose.override.yml` — optional hardware acceleration backend, API key and additional volume mounts.

### Common `.env` values

| Variable | Description |
|---|---|
| `COMPOSE_NAME` | Docker Compose project name |
| `APP_CONTAINER_NAME` | App container name |
| `WORKER_CONTAINER_NAME` | Worker container name |
| `APP_PORT` | Web UI port published by the app |
| `MEDIA_HOST` | Host path for the primary media directory |
| `MEDIA_TARGET` | Container path for that media directory |
| `TEMP_HOST` | Worker-only host directory for temporary files |
| `ARR_READ_ONLY` | Prevent writes to *arr applications when set to `1` |
| `WORKER_NAME` | Friendly worker name shown in the UI |
| `THRESHERR_PATH_MAPPINGS` | Optional JSON map of app paths to worker paths |
| `THRESHERR_ORCHESTRATOR_URL` | App URL used by a remote worker (defaults to `http://app:8000` inside Compose) |

### Multiple media locations

Compose can mount as many media directories as you need. Add extra mounts through `docker-compose.override.yml`, for example:

```yaml
services:
  app:
    volumes:
      - /mnt/movies:/media/movies
      - /mnt/series:/media/tv
  worker:
    volumes:
      - /mnt/movies:/media/movies
      - /mnt/series:/media/tv
```

Then create a library for each container path (`/media/movies`, `/media/tv`). App and worker must see the same container paths, or you can use `THRESHERR_PATH_MAPPINGS`.

### Hardware acceleration

The transcode backend is selected in `docker-compose.override.yml` via `hwaccel.transcoding.yml`:

```yaml
services:
  worker:
    extends:
      file: hwaccel.transcoding.yml
      service: nvenc   # cpu | nvenc | vaapi | qsv
```

Supported backends: `cpu`, `nvenc`, `vaapi`, `qsv`. The worker probes the backend on startup and falls back to CPU if it is unavailable; the effective backend is visible in **System → Workers**.

## Running the app and worker on different machines

The app can run on a server with the media disks while a worker runs on a machine with a GPU.

1. Start **only the app** on the app host:
   ```bash
   docker compose up -d --build app
   ```
   Do not start the local worker on that host if another worker will process the queue.

2. Make the media directories available to the worker host (for example through NFS or Samba) with read/write access, and mount them in the worker container at the same paths used by the app (`/media/movies`, `/media/tv`) or configure `THRESHERR_PATH_MAPPINGS`.

3. On the worker host, configure at least:
   ```dotenv
   THRESHERR_ORCHESTRATOR_URL=http://app-host:8505
   THRESHERR_API_KEY=your-api-key-here
   THRESHERR_WORKER_NAME=gpu-worker
   TEMP_HOST=/var/lib/thresherr/temp
   ```
   Mount the media directories, the worker-only temp directory, `./data/worker` (persistent token) and a shared recycle directory if required. Start only the worker:
   ```bash
   docker compose up -d --no-deps worker
   ```

4. If the worker's local paths differ from the app's, set `THRESHERR_PATH_MAPPINGS`, for example:
   ```json
   {"/media/movies": "/mnt/app-media/movies", "/media/tv": "/mnt/app-media/tv"}
   ```

For a remote worker, `/data/recycle_bin` is local to that worker unless it is mapped or shared. Map it with `THRESHERR_PATH_MAPPINGS` or mount a shared directory if the app must manage recycled originals.

See [docs/worker-agent.md](docs/worker-agent.md) for the complete worker protocol and deployment notes.

## Using Thresherr

- **Dashboard** — switch between table, posters and overview views; filter by status, quality, audio/subtitle language, library or metadata spam; open a file to inspect streams, simulate its processing plan or review history.
- **Queue** — enqueue pending files, dequeue, retry failed jobs and follow live progress.
- **System → Workers** — inspect registered workers, acceleration, metrics and current jobs; pause or resume processing.
- **System → Jobs** — review queued, running, completed, failed and expired jobs with attempts, timestamps and errors.
- **System → Logs** — application activity and log files.
- **System → Backups** — database backups and restore workflow.
- **Settings** — profiles, libraries, integrations, metadata cleanup and media-management options.

Processing is intentionally safe:

- the original file is not modified during encoding;
- the temporary output is validated before replacement;
- the original can be moved to a recycle bin;
- completed jobs and failures are recorded in job history;
- failed jobs are retried automatically up to two times, five minutes apart, before remaining failed for manual review.

## Tests

The worker protocol test suite uses a disposable SQLite database and simulated media inspection, so it does not invoke FFmpeg or process real files:

```bash
docker compose exec app env THRESHERR_DB_PATH=/tmp/thresherr_test_protocol.db \
  python3 tests/test_worker_protocol.py
```

It covers pause/resume, lease expiry and requeueing, failure and retry exhaustion, completion, history and path mappings.

## Security notes

- Keep the API key and worker tokens private.
- Do not expose the UI or API directly to the internet without TLS and authentication in front of it.
- Review mounted paths and permissions: the worker needs write access to media directories in order to replace processed files.
- Back up `./data` (SQLite database, settings and backups).

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines. Design principles are described in [docs/vision.md](docs/vision.md).

## License

See [LICENSE](LICENSE).
