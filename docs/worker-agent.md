# Thresherr Phase 2 — HTTP worker agent

Thresherr is split into two processes:

- **app (orchestrator)** — owns SQLite, the UI, the scanner, profiles and the
  job queue. It decides what to process and builds the resolved `job_plan`.
- **worker agent (`worker_agent.py`)** — has **no database access**. It
  registers with the app over HTTP, long-polls for jobs, runs FFmpeg locally,
  reports progress and finalizes the output on its own filesystem.

Both can run in the same Docker host or on different machines.

## Worker lifecycle

1. `POST /api/worker/register` with `X-Api-Key` (the app's global API key)
   returns a per-worker token. The token is stored hashed by the app; the agent
   keeps it in `THRESHERR_WORKER_TOKEN_FILE` (default `/data/worker/token` in
   Docker) so restarts do not create a new worker row.
2. `POST /api/worker/heartbeat` updates `last_seen`, status, version and
   capabilities (accel backend, path mappings).
3. `POST /api/worker/claim` long-polls (up to 25 s by default). The app claims
   the next `queued` `MediaFile`, builds the job plan using the **worker's
   effective acceleration** and returns:
   - `job_id`, `media_id`, `input_path`, `temp_path`, `output_path`
   - `recycle` (`enabled`/`path`), `lease_seconds`, `job_plan`
4. `POST /api/worker/jobs/{id}/progress` updates progress and renews the lease.
5. `POST /api/worker/jobs/{id}/complete` applies final metadata/path and records
   `job_history`; `POST /api/worker/jobs/{id}/fail` records the error and
   schedules automatic retries.

**Leases** last 180 s and are renewed by progress/heartbeat. An expired lease
marks the job `expired` and requeues the media file. Failed jobs are retried
automatically twice, 5 minutes apart; after that they remain `failed` for
manual review.

**Pause/resume** is controlled from System → Status, Tasks or Workers. While
paused, claim returns no job but the worker keeps heartbeating.

## Docker Compose configuration

`docker-compose.yml` is the generic base. Machine-specific values live in
untracked files:

- `.env` — project/container names, port, media/temp paths, worker name.
- `docker-compose.override.yml` — hwaccel backend and `THRESHERR_API_KEY`
  (bootstrap key for worker registration; never commit it).

Relevant environment variables for the worker service:

| Variable | Meaning |
|---|---|
| `THRESHERR_ORCHESTRATOR_URL` | App URL (`http://app:8000` inside Compose) |
| `THRESHERR_API_KEY` | Global API key used once to register the worker |
| `THRESHERR_WORKER_NAME` | Friendly worker name (e.g. `dev-worker`) |
| `THRESHERR_WORKER_TOKEN_FILE` | Persistent per-worker token file |
| `THRESHERR_PATH_MAPPINGS` | Optional JSON mapping `{"/app/path": "/worker/path"}` |
| `THRESHERR_ACCEL` | Injected by `hwaccel.transcoding.yml` (`cpu`/`nvenc`/`vaapi`/`qsv`) |

Example `.env` for the workshop:

```dotenv
COMPOSE_NAME=thresherr-dev
APP_CONTAINER_NAME=thresherr-dev-app
WORKER_CONTAINER_NAME=thresherr-dev-worker
APP_PORT=8506
MEDIA_HOST=/mnt/test500gb
MEDIA_TARGET=/media/test_g
TEMP_HOST=/temp
ARR_READ_ONLY=1
WORKER_NAME=dev-worker
```

## First start (generic install)

1. Start the app and open Settings → General; copy the generated **API key**.
2. Put it in `.env` (or in `docker-compose.override.yml`) as
   `THRESHERR_API_KEY=...` and set your media/temp paths.
3. Start the worker: `docker compose up -d worker`.
4. Check **System → Workers** for the registered agent and its capabilities.

The worker container intentionally does not mount the database. It mounts:

- application code (`./app`)
- the media library and temp directory
- `./data/recycle_bin` and `./data/worker` (persistent token)

## Remote workers and path mappings

If the worker's paths differ from the app's, add mappings in its capabilities
via `THRESHERR_PATH_MAPPINGS`:

```json
{"/media/test_g": "/mnt/media", "/temp": "/worker/tmp", "/data/recycle_bin": "/mnt/recycle"}
```

The app translates `input_path`, `temp_path`, `output_path`, `recycle.path` and
`job_plan.input.path` to the worker namespace on claim, and translates the
worker's `final_path` back to the app namespace on complete.

## Simulated protocol tests

`app/tests/test_phase2_protocol.py` runs against a disposable SQLite DB and
fake inspection/plan (no FFmpeg, no real jobs):

```bash
docker exec thresherr-dev-app env THRESHERR_DB_PATH=/tmp/thresherr_test_phase2.db \
  python3 tests/test_phase2_protocol.py
```

It covers pause/resume, lease expiry/requeue, fail + retry exhaustion, complete,
history bookkeeping and path mappings.
