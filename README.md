# JClipper

**Make clips, GIFs and soundbites from your own movie and TV library, by searching for what was said.**

Type a line you remember, pick it from the results, trim it, and download a clip ready to post. JClipper runs in Docker next to your Plex/Jellyfin library and uses the subtitle files you already have to find quotes and time clips.

![The home page: search across every movie and episode](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/home.jpg)

**What it does**

- **Finds quotes across your whole library.** It forgives typos and missing words, and finds lines split across two subtitles.
- **Makes clips in four formats:** MP4, GIF, MP3 or WAV, with an accurate preview before you encode.
- **Adds text:** burned-in subtitles in a few styles, or your own top/bottom meme captions.
- **Fits Discord:** pick a size limit and JClipper makes the clip fit it.
- **Builds supercuts:** every match of a quote, stitched into one video.
- **Keeps a clip library:** favourites, tags, search by quote, a phone-friendly reaction board, and uploads of your own clips.
- **Shares links (optional):** upload to your own S3 bucket (MinIO, RustFS, AWS…) and get a link with a rich preview.
- **Fetches missing subtitles (optional):** through Bazarr, including Whisper transcriptions.
- **Works on phones:** add it to your home screen.

## Quick start

You need Docker with Docker Compose.

1. **Get the config files** and make your own copies:
   ```bash
   cp .env.sample .env
   cp docker-compose-sample.yml docker-compose.yml
   ```
2. **Point it at your library.** In `docker-compose.yml`, set the `volumes` to your folders:

   | In the container | What goes there |
   |---|---|
   | `/movies`, `/tv` | Your library. Mounted read-only; JClipper never changes it. |
   | `/output` | Finished clips. A NAS share is fine. |
   | `/data` | JClipper's settings and search index. Keep the named Docker volume from the sample: this must be on the Docker host's own disk, not a network share. |

3. **Set the user.** JClipper doesn't run as root. Set `user:` in the compose file to the owner of your output folder (`ls -ln /path/to/output`; on a Synology share that's usually `1024:100`).
4. **Start it:**
   ```bash
   docker compose up -d
   ```
   Then open `http://<your server>:5000`.

Everything else (share links, Bazarr, defaults) is set on the **Settings** page, the gear icon in the top right.

## How to arrange your library

JClipper reads the same layout Plex, Jellyfin, Radarr and Sonarr use. If those apps are happy with your library, JClipper will be too.

```
/movies
├── Heat (1995)
│   ├── Heat (1995).mkv
│   └── Heat (1995).en.srt
└── Office Space (1999)
    ├── Office Space (1999).mp4
    └── Office Space (1999).srt

/tv
└── Night Shift Diner
    ├── Season 1
    │   ├── Night Shift Diner - S01E01 - Grand Opening.mkv
    │   └── Night Shift Diner - S01E01 - Grand Opening.en.srt
    └── Season 2
        └── ...
```

**Movies:**
- **One folder per movie** named `Title (Year)` works best. The folder name becomes the title on your clips, and the year feeds the year filter.
- Loose files are fine too. Release-style names are tidied up: `Heat.1995.1080p.BluRay.mkv` shows as "Heat 1995", with the year picked up.
- **Several libraries:** mount each one as a subfolder, for example `/movies/4k` and `/movies/kids`. Each subfolder becomes a library you can filter by on the Movies page.

**TV:** the layout must be exactly **Show → Season folder → episode files**.
- Videos sitting directly in a show folder, or nested deeper than the season folder, aren't found.
- Put `S01E02` in each episode's file name, so episodes get their code and title. `Show - S01E02 - Title.mkv` and `Show.S01E02.Title.1080p.mkv` both work.
- **More than one TV folder:** list them comma-separated in `TV_SHOWS_DIRS` (`/tv,/anime`), and mount each.

**Subtitles:**
- Put the `.srt` next to the video, with the same name: `Movie.srt` or `Movie.en.srt`.
- When there are several languages, the one matching the **Language** setting is used.
- In a folder with only one video, any `.srt` is used, whatever its name.
- No `.srt`? JClipper also reads text subtitles inside the video file, or can fetch them through Bazarr (see [Where subtitles come from](#where-subtitles-come-from)).

**Skipped:**
- Hidden folders, and folders named in **Skip folders named** (e.g. Synology's `@eaDir`).
- File types not in **Video file types**: by default mp4, mkv, avi, mov, wmv and flv.

## Making a clip

### 1. Find the moment

Use **Search** to look for a line across all your movies or all your TV episodes. Close enough is fine: `youre`, `you're` and `you are` all match, and so do typos and missing words. Results are grouped by title. Pick a line to open it with that line selected, or press **Clip** to go straight to the editor.

![Searching every movie for "coffee"](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/search.jpg)

You can also browse: **Movies**, or **TV Shows** (show → season → episode). **Jump back in** on the home page lists what you clipped from recently.

### 2. Pick the lines

On a movie or episode page you see its subtitles. Click the first line you want, then the last one. One line on its own is fine too. Press **Continue** to open the editor; the preview starts rendering straight away.

![Selecting two lines from Midnight Delivery](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/subtitles.jpg)

Keyboard: Enter / Shift+Enter jumps between search matches, Shift-click extends a selection, and Esc clears it.

### 3. Trim, style and create

![The editor, with meme captions on a GIF](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/editor.jpg)

**Trimming:**
- Drag the yellow handles, type exact times, or nudge by ±0.1s.
- Press **I** / **O** to set the start or end at the playhead.
- Subtitle lines are marked on the timeline. Raise **Context** to reach further either side.

**Format and size:**
- **Format**: MP4, GIF, MP3 or WAV.
- **Size** and **Silent**.
- **Audio track**: the preview plays the track you pick, so a mislabelled language shows up before you encode.
- **Advanced** quality and speed settings for MP4.

**Text on the clip:**
- **Burn in subtitles**, in a *Classic*, *Clean*, *Boxed* or *Meme* style, at the bottom or top.
- **Captions**: your own top and bottom text, meme style. They work for MP4 and GIF, together with subtitles.

**Fit for Discord**: pick 10 MB, 50 MB or 500 MB. JClipper chooses the bitrate and lowers the resolution if needed. Clips that can't fit are refused before encoding starts.

The preview shows exactly what will be burned in, and your choices are remembered. Press **Create clip** to see progress with an ETA. You can leave the page and the clip still finishes.

### 4. Your clips

**The Clips page** holds everything you've made, newest first:

- **Search by quote.** Every clip remembers the lines spoken in it.
- **Filters:** movie or show, tag, year (`1994`, `90s`, `unknown`), type, source and favourites. They stack, and the page address keeps them, so a filtered view can be bookmarked.
- **Source tag:** every clip carries one that JClipper sets and you can't remove: **Movie**, **TV**, **Upload** or **Supercut**. Tap it to show only clips from that source.
- **Favourites and tags:** star clips with ☆ and tag them.
- **Upload:** add your own video, GIF or sound from your computer or phone. Give it a name, tags and an optional quote or description (searchable). With S3 on, you can make a share link with its expiry in the same step.
  - Uploads become clips like any other: favourites, tags, thumbnails, share links, the reaction board. They get the **Upload** source tag.
  - Videos go through the same encoder as clips you make, so every upload plays everywhere and gets rich link previews. That covers MP4s, an iPhone's HEVC `.mov`, `.webm`, `.mkv`… They come out as H.264 MP4, the right way up, with location data removed. GIFs, MP3s and WAVs are kept as they are; other sound (`.m4a`, `.flac`…) becomes MP3. Progress shows on the Clips page.
  - Uploads can be up to 8 GB, and no longer than the longest-clip setting. The page sends big files in 32 MB pieces (retrying any that fail), so reverse-proxy timeouts and body-size limits don't cut them off.

![The Clips page](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/clips.jpg)

**A clip's own page** has:

- **Download** and **Share**.
- **Edit a copy**: the same range and settings, saved as a new clip.
- **New clip from this movie**, and **Delete**.
- A **thumbnail** picker: pause on the frame you like and use it.

![A clip's page](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/clip.jpg)

**On your phone**, switch the Clips page to **Condensed**. It becomes a reaction board: a tight grid where one tap does whatever you pick as the **Tap Action**:

- Open the clip (the default)
- Play it in place
- Play the sound only, as a soundboard
- Copy its share link
- Open the share sheet
- Download it

Add `/clips?view=condensed` to your home screen for one-tap reactions.

| The reaction board | The editor on a phone |
|---|---|
| ![Condensed view on a phone](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/phone-clips.jpg) | ![The editor on a phone](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/phone-editor.jpg) |

### Supercuts

When a search finds two or more lines, **Supercut** stitches them into one MP4. Each line plays in turn with a little padding, letterboxed to one size (480p, 720p or 1080p).

- Untick any lines you don't want.
- Choose the order: as listed, oldest first, newest first or shuffled.
- Optionally show the line and the title on screen.

Limits: up to 60 lines, and no longer in total than the longest-clip setting.

### Subtitles out of sync?

Open **Subtitle timing** in the editor.

**For this clip only:**
- Turn on **Show subtitles** and shift them by ±0.1s or ±1s until they match the speech.
- Or press **Quick sync**: JClipper listens to about 10 minutes of audio around your clip and works out the shift in a few seconds.

Subtitles often drift over a whole movie, so a fix measured near your clip beats one offset for the entire file.

**To fix the file itself (needs Bazarr):**
- **Sync file**: Bazarr re-times the whole `.srt` against the audio.
- **Re-fetch subtitles**: Bazarr replaces the file. Use this when lines are missing or drift apart, which usually means the subtitles belong to a different cut.

## Where subtitles come from

JClipper looks for subtitles in this order:

1. **An `.srt` file next to the video**, such as `Movie.srt` or `Movie.en.srt`. This is the usual Plex layout.
2. **Subtitles inside the video file.**
   - These show an **Embedded** badge.
   - The first time you open one, JClipper copies the track out. That can take a minute or two for a big file; after that it opens instantly.
   - Your library is never written to.
   - Signs-only (forced) tracks are skipped, and normal tracks are preferred over SDH.
3. **Bazarr** (optional).
   - Videos without usable subtitles get a **Find** button: no subtitles at all, or only picture-based ones (PGS/VobSub).
   - JClipper lists every provider's candidates and has Bazarr download the best one, the same as Bazarr's *Manual search*.
   - Set the provider to `whisperai` to always get a Whisper transcription of your exact copy.

Search covers everything the library scan finds. The search index builds in the background after each scan. The first build reads every subtitle file, which takes a few minutes for a large library; later scans only read what changed. Videos with only embedded subtitles become searchable once they've been opened, or after **Read them now** on a show's page.

**Search all subtitles** on a TV show (or on one season) searches just that show. After adding media, use **Rescan library** on the home page.

## Sharing links (optional)

With an S3 bucket (and the **basic** link format), the **Share link** panel on a clip page uploads the clip and gives you a link to a small web page, with a rich preview in Discord and Apple Messages. On iPhones the page's Download button opens the share sheet (Save Video / Save to Files), because Safari won't download videos straight from a link.

Each share lives in its own folder in the bucket:
```
<bucket>/<clip>/clip.mp4   the clip (or .gif / .mp3 / .wav)
<bucket>/<clip>/clip.jpg   preview image
<bucket>/<clip>/clip.html  the link you share
```

**Expiry and removal:**
- Links can expire after anything from a day to a year, or never.
- Expired shares are removed automatically.
- Removing a link, deleting a clip, or **Delete all** also deletes the files from the bucket. If the bucket is unreachable, the deletion is retried later.

**The Shares page** shows everything in the bucket, matched to your clips:

| Status | What it means and what you can do |
|---|---|
| Live / Expires soon | Working links: copy, open, change the expiry, or delete. |
| Expired | About to be removed: extend it or delete it now. |
| Files missing / Gone from bucket | Files were removed outside JClipper: **Repair** re-uploads them, or **Forget**. |
| Not in JClipper | Files that no clip refers to: delete them. |

The page also shows the bucket's size, any deletions waiting to be retried, and the shared page files, with a **Resync** button.

**How often are links opened?** The bucket can't tell JClipper. AWS S3 never reports reads, and RustFS accepts read-event rules but doesn't send them. Instead, paste your analytics service's tracking snippet (Rybbit, Umami, Plausible, Matomo…) into **Settings → S3 sharing → Share page tracking script**. It goes into every share page, and existing pages are updated on the next restart. Each share shows up in your analytics as its own page (`/<bucket>/<clip>/clip.html`). Only people opening the link are counted; link-preview bots don't run scripts. Add your bucket's host name as an allowed domain in the analytics service. This only works with basic links: presigned links share the file without a page.

All share pages use the same style files in `<bucket>/_share/`. JClipper keeps them in sync with `app/static/share/`, so editing those and redeploying restyles every link at once.

## Settings

**What goes where:**
- **`.env` (folder paths only):**
  - `MOVIES_DIR`, `TV_SHOWS_DIRS`, `OUTPUT_DIR` and `DATA_DIR`, plus an optional `SECRET_KEY`.
  - These are paths inside the container, so map your host folders to them in the compose `volumes`.
- **The Settings page (everything else):**
  - Saved to `settings.json` in `/data`.
  - On the first start it's filled in from your environment, so an existing `.env` carries over, keys included. After that, the file wins.

![Settings](https://raw.githubusercontent.com/JermaNoiD/jclipper/main/docs/screenshots/settings.jpg)

- **Applying changes:** most settings apply when you press **Save**. A few are only read at startup, and those offer **Restart now**, which waits for clips in progress to finish.
- **S3 sharing and Bazarr:**
  - Each has an **on/off switch**. Switched off, the service isn't used, and its settings fold away but are kept.
  - Each has a **Test** button that tries what's in the form before you save:
    - S3 checks the bucket, uploads a tiny file, reads it back, and deletes it.
    - Bazarr checks the key, the provider and the folder mapping.
- **Keys and passwords never appear on the page,** because JClipper has no login. The page only shows whether each one is set. To change one, edit `settings.json` (only JClipper's user can read it) and restart.

| Setting | Variable | Default | |
|---|---|---|---|
| Language | `DEFAULT_LANGUAGE` | `en` | Starting audio track, and which subtitles to use |
| Share links expire after | `SHARE_EXPIRY_DAYS` | `7` | Days; `0` = never |
| GIF frame rate | `GIF_FPS` | `15` | |
| Longest clip | `MAX_CLIP_SECONDS` | `600` | Also caps supercuts |
| Preview height / padding / kept | `PREVIEW_HEIGHT`, `PREVIEW_PAD_SECONDS`, `PREVIEW_MAX_CACHE` | `360`, `15`, `20` | The editor's preview |
| Clips made at once | `MAX_CONCURRENT_JOBS` | `1` | Restart needed |
| Video file types | `VIDEO_EXTENSIONS` | `mp4,mkv,avi,mov,wmv,flv` | |
| Skip folders named | `EXCLUDED_FOLDERS` | | e.g. `@eaDir` on Synology |
| Logging | `FFMPEG_LOG_ENABLED`, `STARTUP_SCAN_LOG_ENABLED` | off | |
| S3 sharing | `S3_ENABLED`, `S3_ENDPOINT`, `S3_REGION`, `S3_BUCKET`, `S3_KEY`, `S3_SECRET`, `S3_PUBLIC_URL` | | Restart needed |
| Share page tracking script | `SHARE_PAGE_HEAD` | | HTML added to every share page's `<head>`, e.g. an analytics script. Restart needed; existing pages are updated |
| Link format | `S3_LINK_FORMAT` | `presigned` | `presigned` works with a private bucket but shares only the file, for at most 7 days; `basic` needs a public bucket and gives the rich share pages |
| Bazarr | `BAZARR_ENABLED`, `BAZARR_URL`, `BAZARR_API_KEY`, `BAZARR_PROVIDER`, `BAZARR_PATH_MAP` | | The switch and URL need a restart. `BAZARR_PATH_MAP` translates paths when Bazarr mounts the library differently |

**Bazarr setup:**
- JClipper finds each video in Radarr/Sonarr by its file path.
- The movie or show needs a languages profile in Bazarr.

`SETTINGS_FILE` can point JClipper at a different settings file, for example a throwaway one for a test instance.

### NVIDIA GPU (optional)

**Setup:** pass the GPU through to the container. That's the commented `deploy:` block in `docker-compose-sample.yml`, plus the NVIDIA Container Toolkit on the host. The startup log then shows `nvenc=True`.

**What gets faster:**
- Previews and MP4 clips are encoded on the GPU. A 1080p clip encodes about 3–4× faster.
- Filters such as HDR tone mapping and burned-in text still run on the CPU, so results look the same either way. 4K HDR sources gain less.
- If the GPU is busy or fails, that clip is redone on the CPU automatically.
- GIFs and audio are always made on the CPU.

### Good to know

- **Permissions:** the library only needs to be readable by JClipper's user. If an older version (which ran as root) created files in your output folder, hand them over once: `sudo chown -R 1024:100 /path/to/output`. The startup log warns you if anything isn't writable.
- **Where clip info lives:** each clip's details, thumbnail and log are kept in a hidden `.jclipper` folder inside the output folder. Clips from older versions still show up.
- **Without `/data`:** the search index lives inside the container and is rebuilt after every update.
- **Odd video shapes:** stretched-pixel (anamorphic) sources are converted so clips come out the right shape.

## Development

- **Code:**
  - Python app in `app/jclipper/` (Flask, library scanner, search index, FFmpeg jobs, previews, S3).
  - Templates in `app/templates/`, JavaScript in `app/static/js/`.
- **CSS:** Tailwind, built into `app/static/dist/` during the Docker build. For local work: `npm install && npm run build` (or `npm run watch`).
- **Tests** (need `ffmpeg` on your PATH): `pip install -r requirements-dev.txt && pytest`.
- **Screenshots:** taken from a demo library of generated videos and original dialogue, so no copyrighted material.
