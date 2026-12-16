# Clipia

Full-stack SaaS for automated vertical short video generation.

**Status: paused since July 2026.** 492 commits on `main` and 231 backend tests. The project is not in active development and stays public as an engineering reference. There is no hosted instance.

## Repository layout

| Path | Contents |
|---|---|
| `app/` | FastAPI backend, auth, credits ledger, payments, observability and Celery workers |
| `alembic/` | PostgreSQL schema migrations |
| `frontend/` | Next.js 16 + React 19 web app and Remotion 4 video editor/renderer |
| `tests/` | Backend pytest suite (231 tests) |
| `docker-compose.yml` | Local PostgreSQL 16, Redis 7 and optional backend/worker services |
| `.env.example` | Environment variable template |

## Stack

**Backend**

- Python 3.12+, FastAPI, Uvicorn, Pydantic Settings
- Celery + Redis 7 for asynchronous generation and rendering jobs
- PostgreSQL 16 via async SQLAlchemy (`asyncpg`), migrations with Alembic
- LLM & STT providers: Anthropic, OpenAI, Groq (Whisper)
- Voice synthesis: ElevenLabs, Edge-TTS
- Video composition: MoviePy on FFmpeg, pydub
- Auth, rate limiting & billing: JWT (`python-jose`, `passlib/bcrypt`), `slowapi`, Mercado Pago, Stripe

**Frontend**

- Next.js 16, React 19, TypeScript, Tailwind CSS 4
- Remotion 4 (`@remotion/player`, `@remotion/renderer`, captions, transitions)
- Playwright for end-to-end tests

## How the pieces fit

The Next.js web app talks to the FastAPI backend. Long-running work (script generation, voice synthesis, transcription and rendering) executes asynchronously in Celery workers backed by Redis. Application state, jobs and the credit ledger live in PostgreSQL managed via Alembic. Video composition uses MoviePy/FFmpeg on the backend and Remotion 4 in the editor layer.

## Running locally

1. Copy `.env.example` to `.env` and fill in provider keys (or supply them via system environment variables; `pydantic-settings` reads env vars with precedence).
2. Start local PostgreSQL and Redis:

```bash
docker compose up postgres redis -d
```

3. Apply database migrations and start the API + worker (or run the full container stack with `docker compose --profile prod up -d`):

```bash
alembic upgrade head
uvicorn app.main:app --reload --port 8005
celery -A app.worker.celery_app worker -l info --concurrency=1
```

4. Start the frontend from `frontend/`:

```bash
cd frontend
npm install
npm run dev
```

## Tests

- Backend: `pytest` (runs the suite in `tests/`)
- Frontend unit & E2E: `npm run test:editor-unit` and `npm run test:e2e` inside `frontend/`

## Author

Guilherme Braga · [gbbragadev.com](https://gbbragadev.com) · [github.com/gbbragadev](https://github.com/gbbragadev)
