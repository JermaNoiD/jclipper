"""Finished clips in OUTPUT_DIR, with JSON metadata sidecars, logs and thumbnails."""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field

from . import media as ff
from .names import EPISODE_CODE_RE, ParsedClipName, extract_year, parse_clip_basename

# Where a clip came from: a tag every clip has, set by JClipper (not removable). Order = filter order.
SOURCES = {'movie': ('Movie', 'fa-film'), 'tv': ('TV', 'fa-tv'), 'upload': ('Upload', 'fa-upload'),
           'supercut': ('Supercut', 'fa-layer-group')}

log = logging.getLogger('jclipper.clips')


@dataclass
class Clip:
    name: str
    path: str
    format: str
    size: int
    created: float
    title: str
    start: float | None = None
    end: float | None = None
    resolution: str = ''
    flags: tuple = ()
    media_id: str = ''
    options: dict = field(default_factory=dict)
    s3: dict = field(default_factory=dict)
    favorite: bool = False
    tags: tuple = ()
    supercut: dict = field(default_factory=dict)  # {'lines': [{media_id, title, start, end}], 'skipped': [...]}
    thumb_at: float | None = None  # chosen thumbnail time (seconds into the clip); None = the default
    lines: str = ''  # what's said in it (subtitle lines), shown in fine print and searchable
    kind: str = ''  # 'movie' | 'tv', recorded when made from the library

    @property
    def source(self) -> str:
        """'movie', 'tv', 'upload' or 'supercut'. Clips made before this was recorded: an episode code in the
        title (Show - S01E02) means TV."""
        if self.is_upload:
            return 'upload'
        if self.supercut:
            return 'supercut'
        if self.kind in SOURCES:
            return self.kind
        return 'tv' if EPISODE_CODE_RE.search(self.title or '') else 'movie'

    @property
    def source_label(self) -> str:
        return SOURCES[self.source][0]

    @property
    def source_icon(self) -> str:
        return SOURCES[self.source][1]

    @property
    def duration(self) -> float | None:
        if self.start is None or self.end is None:
            return None
        return max(0.0, self.end - self.start)

    @property
    def mime(self) -> str:
        return ff.MIME_TYPES.get(self.format, 'application/octet-stream')

    @property
    def is_audio(self) -> bool:
        return self.format in ff.AUDIO_FORMATS

    @property
    def is_upload(self) -> bool:
        """Added from a file (Upload on the Clips page) rather than made from the library."""
        return 'upload' in self.flags

    @property
    def is_gif(self) -> bool:
        return self.format == 'gif'

    @property
    def thumb_time(self) -> float:
        """Where the thumbnail and the share poster are taken from: the chosen frame, else the middle
        (GIFs: the first frame)."""
        if self.thumb_at is not None:
            return self.thumb_at
        return 0.0 if self.is_gif else (self.duration or 0) / 2

    @property
    def thumb_version(self) -> int | None:
        """Cache-buster for thumbnail URLs once a frame was chosen (thumbnails are cached for a day)."""
        return None if self.thumb_at is None else int(self.thumb_at * 1000)

    @property
    def year(self) -> int | None:
        """Release year from the title ('Heat (1995)'), for the Clips page filter."""
        return extract_year(self.title) if not self.supercut else None

    @property
    def edit_settings(self) -> dict:
        """The settings it was made with, in the editor's terms ('Edit a copy'). Clips made before
        v2.10 didn't record the timing shift, captions or subtitle position: those get the defaults."""
        o = self.options or {}
        return {
            'format': self.format, 'scale': o.get('scale', 1.0), 'audio_index': o.get('audio_index', 0),
            'crf': o.get('crf', 23), 'preset': o.get('preset', 'veryfast'), 'silent': bool(o.get('silent')),
            'burn_subs': bool(o.get('burn_subs')), 'sub_offset': o.get('sub_offset') or 0.0,
            'sub_style': o.get('sub_style') or 'classic', 'sub_position': o.get('sub_position') or 'bottom',
            'top_text': o.get('top_text') or '', 'bottom_text': o.get('bottom_text') or '',
            'target_mb': o.get('target_mb') or 0,
        }

    @property
    def parsed(self) -> ParsedClipName:
        return ParsedClipName(self.title, self.start, self.end, self.resolution, self.flags)


class ClipStore:
    def __init__(self, config):
        self.config = config
        self.output_dir = config.output_dir
        self.meta_dir = os.path.join(config.meta_dir, 'meta')
        self.log_dir = os.path.join(config.meta_dir, 'logs')
        self.thumb_dir = os.path.join(config.meta_dir, 'thumbs')
        self._thumb_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        for d in (self.output_dir, self.meta_dir, self.log_dir, self.thumb_dir):
            os.makedirs(d, exist_ok=True)

    # ----- paths --------------------------------------------------------

    def is_valid_name(self, name: str) -> bool:
        if not name or name != os.path.basename(name) or name.startswith('.') or '\x00' in name:
            return False
        ext = os.path.splitext(name)[1].lower().lstrip('.')
        return ext in ff.FORMATS

    def path_for(self, name: str) -> str | None:
        """Absolute path of a clip if `name` is a valid existing clip, else None."""
        if not self.is_valid_name(name):
            return None
        path = os.path.join(self.output_dir, name)
        return path if os.path.isfile(path) else None

    def _meta_path(self, name: str) -> str:
        return os.path.join(self.meta_dir, name + '.json')

    def log_path(self, name: str) -> str:
        return os.path.join(self.log_dir, name + '.log')

    def thumb_path(self, name: str) -> str:
        return os.path.join(self.thumb_dir, name + '.jpg')

    def unique_name(self, stem: str, ext: str) -> str:
        name = f'{stem}.{ext}'
        n = 2
        while os.path.exists(os.path.join(self.output_dir, name)):
            name = f'{stem}_{n}.{ext}'
            n += 1
        return name

    # ----- metadata -----------------------------------------------------

    def read_meta(self, name: str) -> dict:
        try:
            with open(self._meta_path(name), 'r', encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def write_meta(self, name: str, meta: dict) -> None:
        with self._meta_lock:
            tmp = self._meta_path(name) + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(meta, f, indent=2)
            os.replace(tmp, self._meta_path(name))

    def update_meta(self, name: str, **changes) -> dict:
        meta = self.read_meta(name)
        meta.update(changes)
        self.write_meta(name, meta)
        return meta

    # ----- queries ------------------------------------------------------

    def get(self, name: str) -> Clip | None:
        path = self.path_for(name)
        if not path:
            return None
        try:
            st = os.stat(path)
        except OSError:
            return None
        meta = self.read_meta(name)
        parsed = parse_clip_basename(name)
        return Clip(
            name=name,
            path=path,
            format=os.path.splitext(name)[1].lower().lstrip('.'),
            size=st.st_size,
            created=meta.get('created') or st.st_mtime,
            title=meta.get('title') or parsed.title,
            start=meta.get('start', parsed.start),
            end=meta.get('end', parsed.end),
            resolution=meta.get('resolution') or parsed.resolution,
            flags=tuple(meta.get('flags') or parsed.flags),
            media_id=meta.get('media_id', ''),
            options=meta.get('options') or {},
            s3=meta.get('s3') or {},
            favorite=bool(meta.get('favorite')),
            tags=tuple(meta.get('tags') or ()),
            supercut=meta.get('supercut') or {},
            thumb_at=meta.get('thumb_at'),
            lines=meta.get('lines') or '',
            kind=meta.get('kind') or '',
        )

    def list(self) -> list[Clip]:
        try:
            names = os.listdir(self.output_dir)
        except OSError as e:
            log.error('Cannot list OUTPUT_DIR %s: %s', self.output_dir, e)
            return []
        clips = [c for c in (self.get(n) for n in names if self.is_valid_name(n)) if c]
        clips.sort(key=lambda c: c.created, reverse=True)
        return clips

    def all_tags(self, clips: list[Clip] | None = None) -> list[tuple[str, int]]:
        """[(tag, number of clips)] sorted by use, then name."""
        counts: dict[str, int] = {}
        for c in clips if clips is not None else self.list():
            for t in c.tags:
                counts[t] = counts.get(t, 0) + 1
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    def read_log(self, name: str) -> str:
        try:
            with open(self.log_path(name), 'r', encoding='utf-8', errors='replace') as f:
                return f.read()
        except OSError:
            return ''

    # ----- mutations ----------------------------------------------------

    def add(self, src_path: str, name: str, meta: dict, log_text: str = '') -> Clip:
        """Move a finished file into OUTPUT_DIR (atomic when on the same filesystem)."""
        dest = os.path.join(self.output_dir, name)
        tmp_dest = os.path.join(self.output_dir, f'.{name}.partial')
        shutil.move(src_path, tmp_dest)
        os.replace(tmp_dest, dest)
        meta = dict(meta, created=time.time())
        self.write_meta(name, meta)
        if log_text:
            with open(self.log_path(name), 'w', encoding='utf-8') as f:
                f.write(log_text)
        return self.get(name)

    def _remove_sidecars(self, name: str) -> None:
        for p in (self._meta_path(name), self.log_path(name), self.thumb_path(name)):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass

    def delete(self, name: str) -> bool:
        path = self.path_for(name)
        if not path:
            return False
        os.remove(path)
        self._remove_sidecars(name)
        log.info('Deleted clip %s', name)
        return True

    def delete_all(self) -> tuple[int, int]:
        deleted = failed = 0
        for clip in self.list():
            try:
                self.delete(clip.name)
                deleted += 1
            except OSError as e:
                log.error('Failed to delete %s: %s', clip.name, e)
                failed += 1
        return deleted, failed

    # ----- thumbnails ---------------------------------------------------

    def thumbnail(self, name: str) -> str | None:
        """Path to a JPEG thumbnail for a video/gif clip, generated on first request."""
        clip = self.get(name)
        if not clip or clip.is_audio:
            return None
        thumb = self.thumb_path(name)
        if os.path.exists(thumb) and os.path.getmtime(thumb) >= os.path.getmtime(clip.path) - 1:
            return thumb
        with self._thumb_lock:
            if os.path.exists(thumb):
                return thumb
            try:
                ff.make_thumbnail(clip.path, thumb, at=clip.thumb_time)
            except Exception as e:
                log.warning('Thumbnail failed for %s: %s', name, e)
                return None
        return thumb

    def set_thumbnail(self, name: str, at: float) -> Clip:
        """Use the frame at `at` seconds (into the clip) as its thumbnail."""
        clip = self.get(name)
        if not clip:
            raise KeyError(name)
        self.update_meta(name, thumb_at=round(float(at), 3))
        with self._thumb_lock:
            try:
                os.remove(self.thumb_path(name))
            except FileNotFoundError:
                pass
        self.thumbnail(name)
        return self.get(name)


MAX_TAGS = 12
MAX_TAG_LEN = 32


def clean_tags(raw) -> list[str]:
    """Lower-case, trimmed, de-duplicated tags (order kept). Accepts a list or a comma-separated string."""
    items = raw.split(',') if isinstance(raw, str) else list(raw or [])
    out = []
    for item in items:
        tag = ' '.join(str(item).lower().replace('#', ' ').split())[:MAX_TAG_LEN]
        if tag and tag not in out:
            out.append(tag)
    return out[:MAX_TAGS]
