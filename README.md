# jclipper
Dockerized web app for easily making clips from your library of movies using .srt subtitle files. 

## Pre-requisites
- Docker and Docker Compose installed

## Installation

Using Docker Compose:

1. Copy the sample config and edit it for your setup:
   ```bash
   cp .env.sample .env
   ```
   Optionally set the `S3_*` values to enable shareable links.

2. Copy the sample compose file and set your volume paths:
   ```bash
   cp docker-compose-sample.yml docker-compose.yml
   ```
   Point the `volumes` at your host directories.

3. Start the container:
   ```bash
   docker compose up -d
   ```
   The app will be accessible at `http://[server IP]:5000`.

All configuration lives in `.env` (loaded via `env_file`). Key values:
- `MOVIES_DIR`, `TV_SHOWS_DIRS`, `OUTPUT_DIR`: paths inside the container. Map your host dirs to these in the compose `volumes`.
- `S3_*`: enable S3 links (leave blank to disable). `S3_LINK_FORMAT` is `basic` or `presigned` (use `presigned` for S3-compatible stores without anonymous read access, e.g. Garage).
- `EXCLUDED_FOLDERS`: comma-separated folder names to skip when scanning (e.g. `@eaDir` on Synology).
- `MAX_CONCURRENT_JOBS`, `MAX_CLIP_SECONDS`, `GIF_FPS`: encoding limits and GIF frame rate.
- `FFMPEG_LOG_ENABLED`, `STARTUP_SCAN_LOG_ENABLED`: extra console logging.

## Usage

### 1. Pick a movie or episode
Choose **Movies** or **TV Shows** (Show → Season → Episode). The library is scanned at startup; use **Rescan library** on the home page after adding media.
Videos need a matching `.srt` next to them (`Movie.srt` or `Movie.en.srt`; `DEFAULT_LANGUAGE` is preferred). Videos without one are greyed out with a *No subtitles* tag. This matches a Plex-style library layout.

For TV shows, **Search all subtitles** finds a quote across every episode of a show (or one season) and jumps straight to it.

### 2. Select the lines
Search for a quote (Enter / Shift+Enter cycles through matches), click the first line, then click the last line. A single line is a valid clip too. Shift-click extends a selection, Esc clears it. **Continue** opens the editor (the preview starts rendering right away).

### 3. Trim and choose the output
- The preview shows your range with some context around it. Drag the yellow handles, type exact times, nudge by ±0.1s, or press **I** / **O** to set start/end at the playhead. Subtitle lines are marked on the timeline. Increase **Context** if you need to reach further.
- **Format**: MP4 (video + audio), GIF (palette-optimised, defaults to ~480px wide), MP3 or WAV (audio only).
- **Size**, **Audio track** (multi-audio files), **Silent**, **Burn in subtitles**, and **Advanced** quality/speed settings for MP4. Your choices are remembered.

**Create clip** shows real progress with an ETA. You can cancel, reload, or leave the page: the clip still finishes and shows up under **Clips**.

### 4. Clips
Each clip has its own page with a player, details, **Download**, **Share** (native share sheet on phones), **Copy link** (S3), **Edit as new clip**, and **Delete**. The **Clips** page lists everything newest first with thumbnails, search and format filters.

Clip metadata, logs and thumbnails live in a hidden `.jclipper` folder inside `OUTPUT_DIR`. Clips made by older versions are still listed.

## Development
- App code: `app/jclipper/` (Flask app factory, library scanner, FFmpeg jobs, previews, S3), templates in `app/templates/`, JS in `app/static/js/`.
- CSS is Tailwind, built into `app/static/dist/` (along with self-hosted Font Awesome) during the Docker build. For local work: `npm install && npm run build` (or `npm run watch`).
- Tests (need `ffmpeg` on PATH): `pip install -r requirements-dev.txt && pytest`.

### Roadmap
- Add GPU encoding support for final clip output (preview encoding is already GPU-accelerated)
- Interface for managing clips stored in your S3 bucket.
