# Thresherr Worker Agent

Thresherr uses two cooperating processes:

- **App (orchestrator)** — owns SQLite, the UI, scanning, profiles, libraries and the job queue. It decides what to process and builds the resolved job plan.
- **Worker agent (`worker_agent.py`)** — has no database access. It registers with the app over HTTP, long-polls for jobs, runs FFmpeg locally, reports progress and finalizes output on its own filesystem.

Both services can run on the same Docker host or on different machines.

## Worker lifecycle

1. `POST /api/worker/register` with `X-Api-Key` (the app's global API key) returns a per-worker token. The app stores the token hashed; the agent keeps the token in `THRESHERR_WORKER_TOKEN_FILE` (default `/data/worker/token` in Docker) so restarts do not create duplicate worker rows.
2. `POST /api/worker/heartbeat` updates `last_seen`, status, version, capabilities (acceleration backend and path mappings) and runtime metrics.
3. `POST /api/worker/claim` long-polls (up to 25 seconds by default). The app claims the next queued media file, builds the job plan using the worker's effective acceleration and returns:
   - `job_id`, `media_id`, `input_path`, `temp_path`, `output_path`
   - `recycle` (`enabled` / `path`), `lease_seconds`, `job_plan`
4. `POST /api/worker/jobs/{id}/progress` updates progress and renews the lease.
5. `POST /api/worker/jobs/{id}/complete` applies final metadata and records job history. `POST /api/worker/jobs/{id}/fail` records the error and schedules automatic retries.

**Leases** last 180 seconds and are renewed by progress updates and heartbeats. An expired lease marks the job `expired` and requeues the media file. Failed jobs are retried automatically twice, five minutes apart, and remain `failed` for manual review after that.

**Pause/resume** is available from **System → Status**, **Tasks** or **Workers**. While paused, claim returns no job but workers continue heartbeating.

## Docker Compose configuration

`docker-compose.yml` is the generic base configuration. Machine-specific values live in untracked files:

- `.env` — project and container names, port, media paths, worker name. `TEMP_HOST` is used by the **worker only**; the app does not mount it.
- `docker-compose.override.yml` — hardware acceleration backend, `THRESHERR_API_KEY` (bootstrap key for worker registration) and optional extra mounts. Never commit this file.

Relevant environment variables for the worker service:

| Variable | Description |
|---|---|
| `THRESHERR_ORCHESTRATOR_URL` | App URL (defaults to `http://app:8000` inside Compose; set the app host URL for a remote worker) |
| `THRESHERR_API_KEY` | Global API key used to register the worker |
| `THRESHERR_WORKER_NAME` | Friendly worker name shown in the UI |
| `THRESHERR_WORKER_TOKEN_FILE` | Persistent per-worker token file |
| `THRESHERR_PATH_MAPPINGS` | Optional JSON mapping `{"/app/path": "/worker/path"}` |
| `THRESHERR_ACCEL` | Injected by `hwaccel.transcoding.yml` (`cpu` / `nvenc` / `vaapi` / `qsv`) |

Example `.env`:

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

## First start

1. Start the app and open **Settings → General**; copy the generated API key.
2. Set `THRESHERR_API_KEY` in `.env` or in `docker-compose.override.yml` and configure your media and temp paths.
3. Start the worker: `docker compose up -d worker`.
4. Check **System → Workers** for the registered agent and its capabilities.

The worker container intentionally does not mount the database. It mounts:

- application code (`./app`)
- the media library
- the worker-only temp directory (`TEMP_HOST` → `/temp`)
- `./data/recycle_bin` and `./data/worker` (persistent token)

The app container does not mount `TEMP_HOST`; it only contains an empty `/temp` directory so the library form's temp-path picker can browse it. The app never writes media temporaries: FFmpeg and `.thresherr.*` working files live on the worker.

## Split installation

When the app and worker run on different hosts:

1. On the **app host** start only the `app` service:
   ```bash
   docker compose up -d --build app
   ```
   Only the app needs `/data` and the media mounts. It does not need a host temp directory.

2. Add extra media disks through a compose override, for example:
   ```yaml
   services:
     app:
       volumes:
         - /mnt/movies:/media/movies
         - /mnt/series:/media/tv
   ```

3. On the **worker host** mount the shared media read/write at the same container paths (`/media/movies`, `/media/tv`) or use `THRESHERR_PATH_MAPPINGS`. Mount a fast local disk as `/temp` there and point the worker at the app with `THRESHERR_ORCHESTRATOR_URL`.

4. Register the worker using the app's API key (`THRESHERR_API_KEY`). The worker token is persisted in `/data/worker/token`.

5. Start only the worker on that host:
   ```bash
   docker compose up -d --no-deps worker
   ```

6. For a remote worker, `/data/recycle_bin` is local to the worker unless mapped or shared. Map it with `THRESHERR_PATH_MAPPINGS` or mount a shared recycle directory if the app must see recycled originals.

## Remote workers and path mappings

If the worker's filesystem paths differ from the app's, declare mappings in the worker environment:

```json
{"/media/movies": "/mnt/app-media/movies", "/media/tv": "/mnt/app-media/tv"}
```

The app translates `input_path`, `temp_path`, `output_path`, `recycle.path` and `job_plan.input.path` to the worker namespace on claim, and translates the worker's `final_path` back to the app namespace on completion.

## Protocol tests

`app/tests/test_worker_protocol.py` uses a disposable SQLite database and simulated inspection/planning (no FFmpeg, no real media jobs):

```bash
docker compose exec app env THRESHERR_DB_PATH=/tmp/thresherr_test_protocol.db \
  python3 tests/test_worker_protocol.py
```

The suite covers pause/resume, lease expiry and requeueing, failure and retry exhaustion, completion, history bookkeeping and path mappings.
