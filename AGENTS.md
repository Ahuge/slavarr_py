# AGENTS.md

## Project
Discord bot (`discord.py`) integrating with Radarr/Sonarr, Plex (optional), and Transmission (optional). Runs a FastAPI webhook server on port 3001 in the same process.

## Entry Point
```bash
python -m src.discord_app.main
```
Docker CMD: `python -m discord_app.main` (workdir `/app/src`)

## Setup
1. Copy `.env.example` to `.env` and fill in credentials
2. `python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`
3. Run the entry point above

## Testing
```bash
PYTHONPATH=src python -m pytest tests/ -v
```
No linter or typechecker configured.

## Architecture
- `src/discord_app/main.py` – entry point; runs Discord bot + uvicorn concurrently via `asyncio.gather`
- `src/discord_app/discord_bot.py` – `SlavarrBot` class, all slash commands (`/movie_add`, `/series_add`, `/movie_status`, `/series_status`, `/movie_versions`, `/series_versions`, `/movie_optimize`, `/series_optimize`, `/replacements`, `/feedback`, `/help`), add flows, and tracking loops
- `src/discord_app/version_picker.py` – browse and grab releases; `src/discord_app/replacer.py` – gets a picked version into the library (swapping any existing file) using Radarr/Sonarr manual import (the bot never deletes files); `src/discord_app/optimizer.py` – asks Plex to make x264 copies for old TVs, one at a time; `src/discord_app/request_tracker.py` – messages people when what they added is ready; `src/discord_app/about.py` – `/help`, the welcome message and release messages (list new commands in `HELP`); `src/discord_app/feedback.py` – the `/feedback` form, which becomes a public GitHub issue (never put Discord names in it); `src/discord_app/stuck.py` – every 30 minutes, messages `OWNER_DISCORD_ID` about finished downloads Radarr/Sonarr can't import (off without it; never deletes); `src/discord_app/misnamed.py` – used by it to import a season's one missing episode when its file is named after the whole season; `src/discord_app/ui.py` – shared `SafeView` base (use it for every view)
- `src/discord_app/services/` – `radarr.py`, `sonarr.py`, `plex.py`, `transmission.py`, `github.py` (async HTTP clients)
- `src/discord_app/webhook.py` – FastAPI app with `/healthz` (GET) and `/` (POST for Radarr/Sonarr events)
- `src/discord_app/db.py` – SQLAlchemy SQLite with `User`, `UserEvent`, `Replacement`, `Optimization`, `Request`, `StuckDownload` and `Announcement` tables
- `src/discord_app/config.py` – Pydantic `Settings`; loads env via `python-dotenv`

## Key Conventions
- All services are async and use `httpx` for HTTP calls
- Bot registers slash commands globally via `tree.sync()` in `setup_hook`
- DB uses `StaticPool` with `check_same_thread=False` (single-threaded asyncio, safe)
- Sonarr is conditionally initialized only if `SONARR_URL` is set; Plex and Transmission similarly optional
- Radarr and Sonarr are required (no None guards); missing credentials will crash at startup

## Docker
- `docker-compose.yml` – QNAP NAS paths (`/share/CACHEDEV1_DATA/...`)
- `docker-compose.yml.local` – local dev paths (Windows/WSL at `/mnt/d/Discord/slavarr_py`)
- SQLite DB persisted via volume at `/app/data`
- Port 3001 exposed for webhook

## Deploying
Merging to `dev` deploys by itself: GitHub builds the image and the `nas-jobs` container on the NAS (`scripts/nas-jobs`) installs it. That container also backs up app settings and updates the media apps; after changing it, run `scripts/nas-jobs/install.sh`. `plex-recover.sh` is separate: it runs on the NAS itself and restarts Plex after a crash or power cut (`install-plex-recovery.sh`). To deploy by hand:
```bash
scripts/deploy.sh          # test, build, publish and deploy the current commit to the NAS
scripts/deploy.sh --check  # show what is running; changes nothing
```
Needs `scripts/deploy.env` (see `scripts/deploy.env.example`). It rolls back by itself if the bot isn't healthy; `--rollback` goes back by hand. `scripts/nas.sh` is the part that runs on the NAS. The tag on the NAS is the one that counts; the one in this repo's `docker-compose.yml` is not updated.

Full guide, including first-time setup, file locations and troubleshooting: `docs/deployment.md`. The Radarr/Sonarr settings the bot depends on are in `docs/media-settings.md`; update it when you change them.

## Environment Quirks
- `DB_PATH` has duplicate definition in `.env` (line 18: `/app/data/slavarr.db`, line 38: `slavarr.db`) - later one takes precedence with python-dotenv
- `RADARR_URL`/`SONARR_URL` are `.rstrip("/")` in config – trailing slashes are stripped automatically
- `SONARR_URL`/`SONARR_API_KEY` in `.env` - Sonarr IS fully wired (not placeholder)

## Workflow
- **Always create a branch** for any code changes (don't commit directly to main)
- Make **logical commits** – one feature, fix, or refactor per commit with a clear message
- Warn the user if not on a feature branch before making changes
