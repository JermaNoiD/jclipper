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
   Set the folder paths there. Everything else (share links, Bazarr, defaults) can also be set later on the **Settings** page (gear icon); values in `.env` are copied into it on the first start.

2. Copy the sample compose file and set your volume paths:
   ```bash
   cp docker-compose-sample.yml docker-compose.yml
   ```
   Point the `volumes` at your host directories:
   - `/movies`, `/tv`: your library, read-only.
   - `/output`: finished clips and their metadata. A NAS share is fine.
   - `/data`: local app data, currently the quote-search index (an SQLite database). It must be on the Docker host's own disk, **not** an NFS/SMB share (SQLite isn't safe on network filesystems), and each JClipper container needs its own (for example a test instance next to production). The sample uses a named Docker volume, which is always local; keep that even if your compose file lives on a NAS. If `/data` isn't mounted, the index is kept inside the container and rebuilt after every redeploy.

   JClipper runs as an unprivileged user, not root. Set `user:` in the compose file to the owner of your output folder (`ls -ln /path/to/output_clips`; for a NAS share, your NAS user and group, e.g. `1024:100` on Synology). The library only needs to be readable by that user. If the output folder or its `.jclipper` metadata was created by an older version running as root, hand it over once: `sudo chown -R 1024:100 /path/to/output_clips`. The log says so at startup if anything there isn't writable.

3. Start the container:
   ```bash
   docker compose up -d
   ```
   The app will be accessible at `http://[server IP]:5000`.

**Settings.** Folder paths come from `.env` (loaded via `env_file`): `MOVIES_DIR`, `TV_SHOWS_DIRS`, `OUTPUT_DIR`, `DATA_DIR` are paths inside the container (map your host dirs to these in the compose `volumes`), plus an optional `SECRET_KEY`. Everything else is on the **Settings** page (the gear icon) and stored in `settings.json` in `/data`. On the first start that file is created from your environment variables, so an existing `.env` carries over, keys included; after that the file wins and you can remove those variables from `.env`. Most settings apply as soon as you save; S3, the Bazarr URL and the number of clips made at once are read at startup, and the page offers **Restart now** (it restarts JClipper inside the container, after any clips being made have finished). **S3 sharing** and **Bazarr** each have an on/off switch (`S3_ENABLED`, `BAZARR_ENABLED`; on the first start they're on if that service is fully configured): switched off, the service isn't used and its settings fold away but are kept. Each has a **Test** button that tries the values in the form before you save (S3: finds the bucket, uploads, reads back without a key for basic links, and deletes a tiny test file; Bazarr: connects with the key, checks the provider and the path map's folders). Keys and secrets (`S3_KEY`, `S3_SECRET`, `BAZARR_API_KEY`) are never shown or edited on the page, since JClipper has no login: the page only says whether each is set; change them in `settings.json` (readable only by JClipper's user) and restart. `SETTINGS_FILE` can point to another file (for example a throwaway one for a test instance).

The settings, as variables (for the first start, or to read in `settings.json`):
- `S3_*`: enable share links (leave blank to disable). `S3_LINK_FORMAT=basic` (public bucket) gives rich share pages; `presigned` works with private buckets but only shares the file and expires within 7 days. `SHARE_EXPIRY_DAYS` sets the default link expiry (default 7 days; 0 = never); `S3_PUBLIC_URL` overrides the public base URL.
- `BAZARR_URL`, `BAZARR_API_KEY`, `BAZARR_PROVIDER`, `BAZARR_PATH_MAP`: optional Bazarr connection for fetching missing subtitles (see below).
- `DEFAULT_LANGUAGE` (default `en`): the audio track the editor starts on and the subtitles to prefer.
- `VIDEO_EXTENSIONS`, `EXCLUDED_FOLDERS`: file types to scan, and comma-separated folder names to skip (e.g. `@eaDir` on Synology).
- `PREVIEW_HEIGHT`, `PREVIEW_PAD_SECONDS`, `PREVIEW_MAX_CACHE`: the editor's preview size, the video kept around the selection, and how many previews are cached.
- `MAX_CONCURRENT_JOBS`, `MAX_CLIP_SECONDS`, `GIF_FPS`: encoding limits and GIF frame rate.
- `FFMPEG_LOG_ENABLED`, `STARTUP_SCAN_LOG_ENABLED`: extra console logging.

**NVIDIA GPU (optional).** With an NVIDIA GPU passed through to the container (the commented `deploy:` block in `docker-compose-sample.yml`, plus the NVIDIA Container Toolkit on the host), editor previews and MP4 clips are encoded with NVENC; the startup log shows `nvenc=True`. Filters (HDR tone mapping, burned-in text) still run on the CPU, so the result looks the same either way: a 1080p clip encodes about 3-4 times faster, while 4K HDR sources gain less because tone mapping dominates. The quality setting means the same on both encoders. If a GPU encode fails (for example, all of the card's encoder sessions are busy), that clip is redone on the CPU automatically. GIFs and audio are always CPU.

## Usage

### 1. Find a quote, or pick a movie or episode
**Search** (in the menu, on the home page, and on the Movies and TV Shows pages) finds a line across your whole library: all movies, or all TV episodes. You don't need the exact wording: typos, contractions (`youre`, `you're`, `you are`) and missing words still match, and a quote split over two subtitle lines is found too. Results are grouped by title with timestamps; pick a line to open it already selected, or **Clip** to go straight to the editor. The home page also lists the titles you clipped from recently (**Jump back in**).

**Supercut**: on a search with two or more matches, the **Supercut** button stitches the matching lines into one MP4: each line in turn, with a short pad around it, letterboxed to the same size (480p, 720p or 1080p). Untick lines you don't want, choose the order (as listed, oldest or newest first, or shuffled), and optionally burn in the line and each source's title. Up to 60 lines, within `MAX_CLIP_SECONDS` in total. The supercut shows up under Clips, with its list of lines linking back to the editor.

The search index is built in the background after each scan; the first build reads every subtitle file (a few minutes for a large library), later scans only read new or changed ones. Videos whose subtitles are only embedded in the file become searchable once they've been opened once (or extracted with **Read them now**). Subtitles fetched through Bazarr are picked up automatically.

#### Browsing
Choose **Movies** or **TV Shows** (Show → Season → Episode). The library is scanned at startup; use **Rescan library** on the home page after adding media.

The Movies page filters by library folder, **year** (type `1994`, a decade like `1990s`, or `unknown`), and **subtitle availability** (each choice becomes a removable pill, and several of one kind match any of them), and sorts by title, library, subtitle availability or year: click a column header to sort by it, and click it again to reverse. Season pages filter by subtitle availability too. Filters are remembered.

#### Where subtitles come from
1. **An `.srt` next to the video** (`Movie.srt` or `Movie.en.srt`; `DEFAULT_LANGUAGE` is preferred). This matches a Plex-style library layout.
2. **Subtitles embedded in the video file.** After each scan, JClipper checks videos without an `.srt` for a text subtitle track in your language (it reads only the file header, and the results are cached). These show an **Embedded** badge. The first time you open one, JClipper reads the track out of the file, which can take a minute or two for large files since the whole file has to be read, and keeps a copy in `OUTPUT_DIR/.jclipper/subs/`. After that it opens instantly. Your library is never written to. Forced (signs-only) tracks are skipped, and regular tracks are preferred over SDH.
3. **Bazarr** (optional). Videos with no usable subtitles (none at all, or only picture-based PGS/VobSub subtitles, which can't be searched) get a **Find** button. JClipper does what Bazarr's *Manual search* does: it lists every provider's candidates, picks one, and has Bazarr download exactly that, so minimum scores and fallback settings don't get in the way. Set the provider to `whisperai` (`BAZARR_PROVIDER`) to always use Whisper transcriptions (accurate to your exact copy, unlike downloads that can be for a different cut); leave it blank for the best-scoring candidate. Transcriptions can take a while; the page shows progress, and you can leave and come back.
   Switch **Bazarr** on in Settings and enter its URL (the API key, `BAZARR_API_KEY`, goes in `.env` before the first start or in `settings.json`); **Test Bazarr** checks the connection. JClipper matches videos to Radarr/Sonarr by file path (`BAZARR_PATH_MAP` translates paths if the containers mount the library differently). The movie or show needs a languages profile in Bazarr. Bazarr saves the `.srt` next to the video, and JClipper picks it up.

For TV shows, **Search all subtitles** (or **Search this season**) opens Search limited to that show or season, using the same index and fuzzy matching (and Supercut), with a season picker. If some episodes only have embedded subtitles, **Read them now** makes them searchable.

### 2. Select the lines
Search for a quote (Enter / Shift+Enter cycles through matches), click the first line, then click the last line. A single line is a valid clip too. Shift-click extends a selection, Esc clears it. **Continue** opens the editor (the preview starts rendering right away).

#### Subtitles out of sync?
Open **Subtitle timing** in the clip editor. Nothing changes unless you use it.

**For the clip you're making** (nothing is saved):
- Turn on **Show subtitles** to see the current line over the preview, and shift the timing (±0.1s / ±1s) until lines appear as they're spoken.
- Or press **Quick sync**: JClipper reads about 10 minutes of audio around your selection, detects where people are speaking, and finds the shift (up to ±20s) that lines the subtitles up with it. It takes a few seconds. It only shifts the subtitles when both halves of that stretch agree on the answer; otherwise it shows its best guess, which you can apply and check with **Show subtitles**.

Subtitles often drift over a movie (for example from about 4.5s late at the start to on time at the end), so a single offset for the whole file is usually wrong somewhere; that's why quick sync only looks around your clip.

The selection moves with the subtitles (it was picked from their times), and burned-in subtitles use the new timing.

**To fix the subtitle file itself** (needs Bazarr; JClipper never writes to your library):
- **Sync file**: Bazarr re-times the `.srt` next to the video against its audio, using its own sync. Use it when the whole file is consistently early or late. It reads the whole video, so it can take a few minutes.
- **Re-fetch subtitles**: Bazarr downloads new subtitles and replaces the file (with `BAZARR_PROVIDER=whisperai`, a Whisper transcription of your exact copy). Use it when lines are missing or drift apart, which usually means the subtitles are for a different edition; no sync can fix that.

### 3. Trim and choose the output
- The preview shows your range with some context around it. Drag the yellow handles, type exact times, nudge by ±0.1s, or press **I** / **O** to set start/end at the playhead. Subtitle lines are marked on the timeline. Increase **Context** if you need to reach further.
- **Format**: MP4 (video + audio), GIF (palette-optimised, defaults to ~480px wide), MP3 or WAV (audio only).
- **Size**, **Audio track** (multi-audio files; the preview plays the chosen track, so you can check a mislabelled language before encoding), **Silent**, **Burn in subtitles**, and **Advanced** quality/speed settings for MP4. Your choices are remembered.
- **Subtitle style** (when burning in): *Classic* (as before), *Clean* (bold), *Boxed* (white on a dark box) or *Meme* (big white Impact-style capitals with a black outline), at the bottom or top.
- **Captions**: your own top and/or bottom text in meme style, over the whole clip. Works for MP4 and GIF, and together with subtitles (subtitle lines move up out of the way). The preview shows what will be burned in.
- **Fit for Discord**: off by default. Turn it on and pick 10 MB (free), 50 MB (Nitro Basic) or 500 MB (Nitro); JClipper picks the bitrate, and lowers the resolution (GIF: size and frame rate) as far as needed to stay under the limit, re-encoding smaller if the first try is still too big. Clips too long to fit at all are refused up front.

**Create clip** shows real progress with an ETA. You can cancel, reload, or leave the page: the clip still finishes and shows up under **Clips**.

### 4. Clips
Each clip has its own page with a player, details, **Download**, **Share** (native share sheet on phones), **Edit a copy** (the editor with the same range and settings; saves as a new clip), **New clip from this movie**, and **Delete**, plus **More clips from this movie**. Under the player you can pick the **thumbnail** frame (pause on it, or for GIFs pick a time); it's used on the Clips page and a shared clip's link preview image. The **Clips** page lists everything newest first with thumbnails and search. Each clip remembers the subtitle lines said in it (shown in fine print, tap to unfold), so you can search clips by quote; search ignores punctuation. Filters are added as removable pills: type to find a **movie or show** or a **tag** and pick it from the list, type a **year** (`1994`, `1990s`/`90s` or `unknown`), or pick a **type** or **favourites**: several of one kind match any of them, different kinds must all match, and the filters are kept in the page address. Clips being made show up first with a progress bar.

Star clips (☆ on the thumbnail or the clip page) and give them **tags** (on the clip page; existing tags are suggested). The Clips page filters by favourites and by tag; tapping a tag on a card filters by it.

The Clips page has two views, switched with **Cards / Condensed** under the filter bar and remembered on each device. **Condensed** is a reaction board for your phone: a tight grid of tiles with the same search and filters, where one tap does what you pick as the **Tap Action**: **Open clip** (the default), **Play here** (plays in the tile; tap again to stop), **Play sound only** (a soundboard; audio clips are included), **Copy link** (with S3 configured), **Share** (the share sheet; only offered on devices that can share files, i.e. phones), or **Download**. For Copy link, **Link expires** sets how long the link lasts (default: `SHARE_EXPIRY_DAYS`). Each copy sets the expiry to that from now, longer or shorter, on the same link, so changing it and copying again updates a link you've already shared. Both settings are remembered on each device. Add `/clips?view=condensed` to your home screen for one-tap reactions (old `/board` links open it too).

### 5. Share links (S3)
Turn on **Share links** under S3 sharing in Settings and fill in the endpoint, region and bucket (the keys, `S3_KEY` and `S3_SECRET`, go in `.env` before the first start or in `settings.json`); **Test S3** checks the bucket, uploads and reads back a tiny file, and removes it again. The **Share link** panel on a clip page uploads the clip to its own folder in the bucket:

```
<bucket>/<clip>/clip.mp4   the clip (or .gif / .mp3 / .wav)
<bucket>/<clip>/clip.jpg   preview image
<bucket>/<clip>/clip.html  the link you share
```

`clip.html` carries the Open Graph tags that Discord and Apple Messages use for rich link previews (Facebook Messenger reads the tags but currently won't show a card for self-hosted links). Its look and buttons (Download, Copy link, Share, expiry note; on iPhones and iPads Download opens the share sheet, with Save Video / Save to Files, because Safari won't download videos from a link) come from shared files in `<bucket>/_share/` (`share.css`, `share.html`, `share.js`). JClipper keeps those in sync with `app/static/share/`, so edit them there and redeploy to restyle every share page. If they're missing, a share page simply shows the clip.

Links can expire (never, 1 day ... 1 year; default `SHARE_EXPIRY_DAYS`). Expired shares are removed from the bucket automatically (checked every 10 minutes). **Remove link**, deleting a clip and **Delete all** also delete its files from S3 (including uploads from older versions); if S3 is unreachable the deletion is retried later. Re-sharing a clip re-uploads any of its files that went missing from the bucket.

### 6. Managing the bucket (Shares)
When S3 is configured, the **Shares** page lists everything in the bucket and matches it to your clips:

- **Live** / **Expires soon** (within 3 days): working links, with copy, open, change expiry and delete.
- **Expired**: past its expiry and about to be removed. Extend it or delete it now (**Clean up now** runs the cleanup immediately).
- **Files missing** / **Gone from bucket**: files were removed from the bucket outside JClipper. **Repair** re-uploads them (keeping the link and expiry), or **Forget** stops treating the clip as shared.
- **Not in JClipper**: files no clip refers to (for example, a clip deleted while S3 was down). Delete them one at a time or all at once.
- **Old format**: uploads from versions before 2.1.

It also shows bucket usage, deletions waiting to be retried, and the state of the shared page layout files (with **Resync**).

Clip metadata, logs and thumbnails live in a hidden `.jclipper` folder inside `OUTPUT_DIR`. Clips made by older versions are still listed.

## Development
- App code: `app/jclipper/` (Flask app factory, library scanner, quote-search index, FFmpeg jobs, previews, S3 shares and bucket inventory), templates in `app/templates/`, JS in `app/static/js/`.
- CSS is Tailwind, built into `app/static/dist/` (along with self-hosted Font Awesome) during the Docker build. For local work: `npm install && npm run build` (or `npm run watch`).
- Tests (need `ffmpeg` on PATH): `pip install -r requirements-dev.txt && pytest`.
