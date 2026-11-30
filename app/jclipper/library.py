"""Media library: scans movie/TV folders, assigns stable IDs and loads subtitles."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field

import srt

from .names import clean_movie_name, episode_code, episode_display_name, extract_year

log = logging.getLogger('jclipper.library')


def make_id(path: str, length: int = 16) -> str:
    return hashlib.sha1(os.path.abspath(path).encode('utf-8', 'surrogateescape')).hexdigest()[:length]


@dataclass
class Media:
    id: str
    kind: str  # 'movie' | 'episode'
    path: str
    srt: str | None  # subtitle file ready to use: an external .srt, or an extracted embedded track
    title: str  # pretty display name
    clip_title: str  # title used in clip filenames
    group: str = ''  # top-level library folder for movies (e.g. 'kids')
    show_id: str = ''
    season_id: str = ''
    year: int | None = None
    # 'external' (.srt next to the video), 'embedded' (text track inside the file), 'image'
    # (picture-based subtitles only), 'none', or 'unknown' (not checked yet).
    sub_state: str = 'unknown'
    track: dict | None = None  # chosen embedded track (SubtitleTrack.to_dict())

    @property
    def has_srt(self) -> bool:
        return bool(self.srt)

    @property
    def available(self) -> bool:
        """Can be clipped now, or once its embedded subtitles are extracted."""
        return self.has_srt or self.sub_state == 'embedded'

    @property
    def bare_title(self) -> str:
        """Title without a trailing year, for lists that show the year in its own column."""
        if not self.year:
            return self.title
        return re.sub(rf'\s*\(?{self.year}\)?\s*$', '', self.title).strip() or self.title

    @property
    def filename(self) -> str:
        return os.path.basename(self.path)


@dataclass
class Season:
    id: str
    name: str
    path: str
    episodes: list[Media] = field(default_factory=list)


@dataclass
class Show:
    id: str
    name: str
    path: str
    root: str
    seasons: list[Season] = field(default_factory=list)

    @property
    def episode_count(self) -> int:
        return sum(len(s.episodes) for s in self.seasons)


@dataclass
class Cue:
    start: float
    end: float
    text: str


_TAG_RE = re.compile(r'<[^>]+>|\{\\[^}]*\}')


def clean_cue_text(text: str) -> str:
    text = _TAG_RE.sub('', text)
    lines = [re.sub(r'\s+', ' ', ln).strip() for ln in text.splitlines()]
    return '\n'.join(ln for ln in lines if ln)


def read_text(path: str) -> str:
    with open(path, 'rb') as f:
        raw = f.read()
    for enc in ('utf-8-sig', 'cp1252'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='ignore')


class Library:
    def __init__(self, config):
        self.config = config
        self._lock = threading.RLock()
        self.movies: list[Media] = []
        self.shows: list[Show] = []
        self._media: dict[str, Media] = {}
        self._shows: dict[str, Show] = {}
        self._seasons: dict[str, tuple[Show, Season]] = {}
        self._cue_cache: dict[tuple, list[Cue]] = {}
        self.scanned_at: float = 0.0
        self.scanning = False
        self.on_scanned: list = []  # callbacks(library) run after every scan
        self.on_subtitles_changed: list = []  # callbacks(media) when a video gains/changes subtitles

    # ----- scanning -----------------------------------------------------

    def _is_video(self, name: str) -> bool:
        return name.lower().rsplit('.', 1)[-1] in self.config.video_exts and '.' in name

    def _excluded(self, name: str) -> bool:
        return name.lower() in self.config.excluded_folders or name.startswith('.')

    def find_srt(self, video_name: str, srts: list[str], folder: str, single_video: bool = True) -> str | None:
        """Best matching SRT for a video, preferring DEFAULT_LANGUAGE.

        An SRT that doesn't share the video's base name is only used when the
        folder holds a single video, so a season folder never borrows another
        episode's subtitles.
        """
        base = os.path.splitext(video_name)[0].lower()
        lang = self.config.default_language
        lowered = {s.lower(): s for s in srts}
        for candidate in (f'{base}.{lang}.srt', f'{base}.srt', f'{base}.{lang}.forced.srt'):
            if candidate in lowered:
                return os.path.join(folder, lowered[candidate])
        same_base = sorted(s for s in srts if s.lower().startswith(base + '.'))
        pool = same_base or (sorted(srts) if single_video else [])
        if not pool:
            return None
        with_lang = [s for s in pool if f'.{lang}.' in s.lower()]
        return os.path.join(folder, (with_lang or pool)[0])

    def scan(self) -> None:
        t0 = time.time()
        with self._lock:
            self.scanning = True
        try:
            movies = self._scan_movies()
            shows = self._scan_tv()
        finally:
            with self._lock:
                self.scanning = False
        media = {m.id: m for m in movies}
        show_map, season_map = {}, {}
        for show in shows:
            show_map[show.id] = show
            for season in show.seasons:
                season_map[season.id] = (show, season)
                for ep in season.episodes:
                    media[ep.id] = ep
        with self._lock:
            self.movies, self.shows = movies, shows
            self._media, self._shows, self._seasons = media, show_map, season_map
            self.scanned_at = time.time()
        log.info('Library scan: %d movies, %d shows, %d episodes in %.1fs',
                 len(movies), len(shows), sum(s.episode_count for s in shows), time.time() - t0)
        for callback in self.on_scanned:
            try:
                callback(self)
            except Exception:
                log.exception('Post-scan hook failed')

    def all_media(self) -> list[Media]:
        with self._lock:
            return list(self._media.values())

    def refresh_external(self, media: Media) -> bool:
        """Re-check one video's folder for an .srt (e.g. after Bazarr downloaded one)."""
        folder = os.path.dirname(media.path)
        try:
            files = os.listdir(folder)
        except OSError:
            return False
        srts = [f for f in files if f.lower().endswith('.srt')]
        videos = [f for f in files if self._is_video(f)]
        found = self.find_srt(media.filename, srts, folder,
                              single_video=media.kind == 'movie' and len(videos) == 1)
        if found:
            changed = found != media.srt
            media.srt, media.sub_state = found, 'external'
            if changed:
                self.subtitles_changed(media)
        return bool(found)

    def _scan_movies(self) -> list[Media]:
        root_dir = self.config.movies_dir
        out = []
        if not os.path.isdir(root_dir):
            log.warning('MOVIES_DIR %s does not exist', root_dir)
            return out
        for root, dirs, files in os.walk(root_dir, followlinks=True):
            dirs[:] = sorted(d for d in dirs if not self._excluded(d))
            srts = [f for f in files if f.lower().endswith('.srt')]
            videos = sorted(f for f in files if self._is_video(f))
            for video in videos:
                path = os.path.join(root, video)
                rel = os.path.relpath(path, root_dir)
                group = rel.split(os.sep)[0] if os.sep in rel else ''
                folder = os.path.basename(root)
                stem = os.path.splitext(video)[0]
                in_own_folder = os.path.abspath(root) != os.path.abspath(root_dir) and len(videos) == 1
                srt_path = self.find_srt(video, srts, root, single_video=len(videos) == 1)
                out.append(Media(
                    id=make_id(path), kind='movie', path=path, srt=srt_path,
                    title=clean_movie_name(stem),
                    clip_title=folder if in_own_folder else clean_movie_name(stem),
                    group=group if group != folder or len(rel.split(os.sep)) > 2 else '',
                    year=extract_year(folder if in_own_folder else stem),
                    sub_state='external' if srt_path else 'unknown',
                ))
                if self.config.scan_log:
                    log.info('Movie: %s (srt: %s)', rel, srt_path)
        out.sort(key=lambda m: m.title.lower())
        return out

    def _scan_tv(self) -> list[Show]:
        shows = []
        for root in self.config.tv_dirs:
            if not os.path.isdir(root):
                log.warning('TV dir %s does not exist', root)
                continue
            for show_name in sorted(os.listdir(root), key=str.lower):
                show_path = os.path.join(root, show_name)
                if self._excluded(show_name) or not os.path.isdir(show_path):
                    continue
                show = Show(id=make_id(show_path, 12), name=show_name, path=show_path, root=root)
                for season_name in sorted(os.listdir(show_path), key=_natural_key):
                    season_path = os.path.join(show_path, season_name)
                    if self._excluded(season_name) or not os.path.isdir(season_path):
                        continue
                    season = Season(id=make_id(season_path, 12), name=season_name, path=season_path)
                    try:
                        files = os.listdir(season_path)
                    except OSError as e:
                        log.warning('Cannot list %s: %s', season_path, e)
                        continue
                    srts = [f for f in files if f.lower().endswith('.srt')]
                    for fname in sorted((f for f in files if self._is_video(f)), key=_natural_key):
                        path = os.path.join(season_path, fname)
                        code = episode_code(fname)
                        ep_srt = self.find_srt(fname, srts, season_path, single_video=False)
                        season.episodes.append(Media(
                            id=make_id(path), kind='episode', path=path, srt=ep_srt,
                            title=episode_display_name(show_name, fname) or clean_movie_name(os.path.splitext(fname)[0]),
                            clip_title=f'{show_name} - {code}' if code else show_name,
                            show_id=show.id, season_id=season.id,
                            sub_state='external' if ep_srt else 'unknown',
                        ))
                    if season.episodes:
                        show.seasons.append(season)
                if show.seasons:
                    shows.append(show)
                    if self.config.scan_log:
                        log.info('TV show: %s (%d seasons)', show_path, len(show.seasons))
        return shows

    # ----- lookup -------------------------------------------------------

    def get(self, media_id: str) -> Media | None:
        with self._lock:
            return self._media.get(media_id)

    def show(self, show_id: str) -> Show | None:
        with self._lock:
            return self._shows.get(show_id)

    def season(self, season_id: str) -> tuple[Show, Season] | tuple[None, None]:
        with self._lock:
            return self._seasons.get(season_id, (None, None))

    def episode_label(self, media: Media) -> str:
        """'S01E02 - Title' or the file stem, for episode lists."""
        code = episode_code(media.filename)
        if media.kind == 'episode' and code and ' - ' in media.title:
            return media.title.split(' - ', 1)[1]
        return clean_movie_name(os.path.splitext(media.filename)[0])

    # ----- subtitles ----------------------------------------------------

    def cues(self, media: Media) -> list[Cue]:
        if not media.srt:
            return []
        try:
            st = os.stat(media.srt)
        except OSError:
            return []
        key = (media.srt, st.st_size, int(st.st_mtime))
        with self._lock:
            cached = self._cue_cache.get(key)
        if cached is not None:
            return cached
        cues = parse_cues(media.srt)
        with self._lock:
            if len(self._cue_cache) > 3000:
                self._cue_cache.clear()
            self._cue_cache[key] = cues
        return cues

    def subtitles_changed(self, media: Media) -> None:
        """Tell listeners (the search index) that a video's subtitle file appeared or changed."""
        for callback in self.on_subtitles_changed:
            try:
                callback(media)
            except Exception:
                log.exception('Subtitle-change hook failed')


def parse_cues(path: str) -> list[Cue]:
    """Clean, sorted cues from an .srt file ([] if it can't be read)."""
    try:
        subs = srt.parse(read_text(path), ignore_errors=True)
        cues = []
        for sub in subs:
            text = clean_cue_text(sub.content)
            if text and sub.end > sub.start:
                cues.append(Cue(sub.start.total_seconds(), sub.end.total_seconds(), text))
        cues.sort(key=lambda c: c.start)
        return cues
    except Exception as e:  # malformed file: show an error instead of a 500
        log.error('Failed to parse subtitles %s: %s', path, e)
        return []


def _natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', s)]
