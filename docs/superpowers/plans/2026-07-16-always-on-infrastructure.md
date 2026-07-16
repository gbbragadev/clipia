# Clipia and Traco Urbano Always-On Infrastructure Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep Clipia and Traco Urbano usable from the Samsung notebook 24/7 while using the desktop as an optional GPU render worker and Google Drive as encrypted archive/backup.

**Architecture:** The notebook owns public tunnels, databases, Redis, APIs, web apps, monitoring, active media and a concurrency-one CPU fallback worker. Clipia selects one immutable render target per `JobDispatch`; the desktop advertises a Redis heartbeat and may be woken by WoL before the dispatcher falls back to the notebook. The existing Go status page becomes the internal control plane and exposes a sanitized LAN-only Kindle view.

**Tech Stack:** Windows 11, PowerShell, Tailscale, WSL2/Docker, FastAPI, SQLAlchemy/Alembic, Celery/Redis, Next.js, Go/SQLite, rclone crypt, Cloudflare Tunnel.

## Global Constraints

- Active PostgreSQL, Redis and media remain on the notebook SSD; Google Drive is never a live filesystem or database volume.
- Redis, PostgreSQL and SMB are reachable only over Tailscale or localhost; public access remains Cloudflare Tunnel only.
- A `JobDispatch` chooses `desktop` or `notebook` once before publish; retries reuse that target and never debit twice.
- Desktop heartbeat interval is 30 seconds and TTL is 90 seconds; WoL fallback wait is 180 seconds.
- Queues are exactly `control`, `render.desktop`, and `render.notebook`.
- Notebook render concurrency is one and CPU is the default; QSV is disabled until the reference benchmark is at least 30 percent faster without visual, audio or subtitle regression.
- Editable/intermediate retention is 30 days, local final retention is 90 days, Drive archive is indefinite, and local free-space reserve is 150 GiB.
- Backups retain 14 daily, 8 weekly, 12 monthly copies remotely and the latest 3 locally.
- No task may restart Docker, WSL, production services, tunnels or scheduled tasks during automated tests.
- Every production behavior change follows RED, GREEN, focused regression, commit, independent review.

---

### Task 1: Clipia immutable render routing

**Files:**
- Create: `app/worker/execution_routing.py`
- Create: `tests/test_worker_execution_routing.py`
- Modify: `app/config.py`
- Modify: `app/db/models.py`
- Modify: `app/worker/celery_app.py`
- Modify: `app/worker/tasks.py`
- Create: `alembic/versions/20260716_0001_job_dispatch_execution_target.py`

**Interfaces:**
- Produces: `ExecutionTarget = Literal["desktop", "notebook"]`.
- Produces: `choose_execution_target(redis_client, wake_sender, wait, settings) -> ExecutionTarget`.
- Produces: nullable `JobDispatch.execution_target` and `JobDispatch.route_decided_at`; the target becomes immutable once persisted.
- Consumes: Redis key `clipia:workers:desktop`, whose value is JSON and whose TTL proves freshness.

- [ ] Write tests proving fresh heartbeat selects desktop, stale heartbeat sends one WoL and waits at most 180 seconds, missing desktop selects notebook once, and an existing dispatch target bypasses heartbeat/WoL.
- [ ] Run `python -m pytest tests/test_worker_execution_routing.py -q` and confirm failures are caused by missing routing interfaces.
- [ ] Add settings for queue names, heartbeat key/TTL and wake timeout; implement the pure routing service with injected clock/wait/wake dependencies.
- [ ] Add the Alembic migration with a check constraint for `desktop|notebook`, map the columns in SQLAlchemy and persist the selected target before calling Celery.
- [ ] Route every signature in generation and rerender chains to the persisted queue; route beat/reconcile/cleanup to `control`.
- [ ] Run the focused routing/outbox tests plus `python -m pytest tests/test_job_operation_integrity.py tests/test_worker_execution_routing.py -q`.
- [ ] Commit `feat(worker): add immutable desktop notebook routing`.

### Task 2: Clipia worker heartbeat and render connectivity

**Files:**
- Create: `app/worker/worker_heartbeat.py`
- Create: `tests/test_worker_heartbeat.py`
- Modify: `app/services/remotion.py`
- Modify: `app/config.py`
- Modify: `scripts/_run-worker.ps1`
- Create: `scripts/run-notebook-worker.ps1`
- Create: `scripts/benchmark-qsv.ps1`

**Interfaces:**
- Consumes: `WORKER_EXECUTION_TARGET=desktop|notebook` and Redis heartbeat settings from Task 1.
- Produces: desktop heartbeat JSON `{target, hostname, pid, device, updated_at}` refreshed every 30 seconds with TTL 90.
- Produces: `RENDER_BACKEND_URL`, defaulting to `http://127.0.0.1:8005` for compatibility.

- [ ] Write failing tests for heartbeat payload/TTL, disabled heartbeat on notebook/control workers, and Remotion URLs built from `RENDER_BACKEND_URL`.
- [ ] Run the focused tests and record RED.
- [ ] Implement heartbeat through Celery worker lifecycle signals without starting background threads during imports/tests.
- [ ] Make worker launchers subscribe to exactly one named queue; notebook launcher sets concurrency one, `DEVICE=cpu`, and BelowNormal process priority.
- [ ] Add a non-mutating QSV benchmark script that compares the same reference input against libx264, writes JSON results and never enables QSV automatically.
- [ ] Run focused tests, Ruff and PowerShell contract tests.
- [ ] Commit `feat(worker): advertise desktop capacity and remote render backend`.

### Task 3: Clipia archive ledger and encrypted backup tooling

**Files:**
- Create: `app/services/job_archive.py`
- Create: `tests/test_job_archive.py`
- Modify: `app/db/models.py`
- Create: `alembic/versions/20260716_0002_job_archives.py`
- Create: `scripts/archive-completed-jobs.ps1`
- Create: `scripts/backup-services.ps1`
- Create: `scripts/test-backup-restore.ps1`
- Create: `tests/test_windows_archive_backup_contract.py`

**Interfaces:**
- Produces: one `JobArchive` per job with states `pending|uploaded|verified|purged|failed`, manifest path, verification timestamp, purge timestamp and last error.
- Produces: manifest JSON containing job id, relative paths, sizes, SHA-256 hashes, archive timestamp and application commit.
- Consumes: `CLIPIA_RCLONE_CRYPT_REMOTE`; no crypt password or Drive token is stored in the repository.

- [ ] Write failing service tests proving upload failure/hash mismatch never purges local data, verified final files purge only after 90 days, and intermediate files wait 30 days.
- [ ] Run RED tests.
- [ ] Implement the archive ledger/migration and an injected archive service; use relative paths only.
- [ ] Add PowerShell wrappers for rclone `copy` (never `sync`), `pg_dump -Fc`, SQLite backup, 14/8/12 rotation, latest-three local retention and a 150 GiB reserve gate.
- [ ] Add dry-run and fixture-based contract tests; tests must not contact Google Drive or real databases.
- [ ] Run archive tests, migration tests, Ruff and PowerShell contracts.
- [ ] Commit `feat(storage): add verified archive and backup lifecycle`.

### Task 4: Traco Urbano deep readiness

**Files (repository `C:\Projects\Traco Urbano\.worktrees\always-on-infra`):**
- Modify: `apps/web/src/app/api/health/route.ts`
- Create: `apps/web/src/app/api/health/deep/route.ts`
- Create: `apps/web/src/lib/deepHealth.ts`
- Create: `apps/web/src/lib/deepHealth.test.ts`
- Modify: `infra/docker-compose.yml`
- Create: `scripts/run-notebook-services.ps1`

**Interfaces:**
- Produces: `GET /app/api/health/deep` returning HTTP 200 with `{status:"healthy", checks:{database,engine}}` only when both dependencies are up; otherwise HTTP 503 and sanitized component status.
- Consumes: internal `TRACO_ENGINE_URL`, default `http://127.0.0.1:8010`.

- [ ] Write failing tests for healthy, database-down, engine-down, timeout and redacted-error responses.
- [ ] Run `npm.cmd --prefix apps/web test` and confirm RED.
- [ ] Implement the deep health adapter with explicit timeout and no exception/internal URL leakage.
- [ ] Add notebook service launcher and compose healthchecks without changing public engine exposure.
- [ ] Run web tests/typecheck and engine health tests.
- [ ] Commit `feat(ops): add deep readiness for notebook hosting`.

### Task 5: Status page strict probes, alerts and Kindle view

**Files (repository `C:\Projects\status-page`):**
- Modify: `apps/api/config.go`
- Modify: `apps/api/checker/checker.go`
- Modify: `apps/api/store/store.go`
- Modify: `apps/api/api/server.go`
- Create: `apps/api/api/kindle.go`
- Create: `apps/api/api/kindle_test.go`
- Modify: `apps/api/checker/checker_test.go`
- Modify: `apps/api/config.yaml`
- Modify: `.gitignore`

**Interfaces:**
- Extends service config with `expected_status`, `timeout_ms`, optional `json_path`, and optional `expected_value`.
- Produces: `GET /kindle`, server-rendered grayscale HTML with meta refresh 60 seconds and only overall, Clipia, Traco, desktop worker, backup, disk and last-update fields.
- Alert transition policy is two consecutive failures, two consecutive successes and 15-minute cooldown.

- [ ] Initialize Git with runtime databases, logs, executables, cookies, secrets and `node_modules` ignored; rotate/remove the existing cookie artifact before the first commit.
- [ ] Write failing checker tests proving HTTP 200 with wrong JSON is down, timeouts are honored and expected status is exact.
- [ ] Implement config/store migration and strict JSON-path comparison while keeping existing services compatible.
- [ ] Write failing Kindle tests proving no tokens, internal URLs, logs, tasks, weather, calendar or business data appear.
- [ ] Implement sanitized Kindle HTML and transition-only alert state.
- [ ] Configure Clipia `/health/deep`, Traco landing/app/deep, desktop heartbeat, backup age and disk reserve probes.
- [ ] Run `go test ./...` and frontend build.
- [ ] Commit `feat: add strict probes and Kindle operations view`.

### Task 6: Notebook bootstrap and cutover package

**Files:**
- Create: `scripts/notebook/bootstrap-notebook.ps1`
- Create: `scripts/notebook/install-startup-tasks.ps1`
- Create: `scripts/notebook/configure-storage-share.ps1`
- Create: `scripts/notebook/configure-cloudflare.ps1`
- Create: `scripts/notebook/smoke-always-on.ps1`
- Create: `tests/test_notebook_bootstrap_contract.py`
- Create: `docs/ALWAYS-ON-RUNBOOK.md`

**Interfaces:**
- Consumes: a local secrets file outside Git plus Tailscale hostnames; scripts refuse to run without administrator rights and support `-WhatIf` where state changes are possible.
- Produces: startup tasks that run without interactive login, WSL2 cap of 6 GiB/4 CPUs, AC no-sleep policy, notebook-only public tunnels and a restricted Clipia media SMB share.

- [ ] Write contract tests for admin guard, no-login startup, WSL limits, AC-only power changes, Tailscale-only firewall rules, secret redaction and Cloudflare `/kindle* -> http_status:404` ordering.
- [ ] Run tests and record RED.
- [ ] Implement idempotent scripts with `-WhatIf`; never create automatic login and never expose Redis/PostgreSQL/SMB publicly.
- [ ] Add the smoke script for desktop-off Clipia login, Traco deep readiness, small CPU render, backup age, external URL checks and service-account startup.
- [ ] Document exact install, rollback, restore and monthly drill procedures.
- [ ] Run all contract tests and static secret scan.
- [ ] Commit `feat(ops): add notebook always-on bootstrap and cutover`.

### Final integration gates

- [ ] Run Clipia full backend suite, Ruff, frontend type generation/typecheck/build and targeted Playwright smoke.
- [ ] Run Traco landing/web tests, typechecks, builds and engine pytest.
- [ ] Run status-page `go test ./...`, frontend build and local HTTP smoke for `/api/health` and `/kindle`.
- [ ] Rehearse backup restore in isolated directories.
- [ ] With desktop worker stopped, prove both public products work and a small Clipia render completes on notebook fallback.
- [ ] With desktop awake, prove heartbeat selects `render.desktop` and one job completes without duplicate debit/finalization.
- [ ] Configure UptimeRobot manually for Clipia, Traco and status page after the notebook tunnels are cut over.
