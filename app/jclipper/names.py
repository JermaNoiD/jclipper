"""Pure helpers for timestamps, display names and clip filenames (no I/O)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------

_TS_RE = re.compile(r'^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:[.,]\d+)?)\s*$')


def parse_timestamp(value) -> float:
    """Parse 'HH:MM:SS,mmm' / 'HH:MM:SS.mmm' / 'MM:SS' / plain seconds into seconds.

    Raises ValueError on anything malformed, so callers can reject bad input
    instead of silently clipping the wrong range.
    """
    if value is None:
        raise ValueError('missing timestamp')
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError('negative timestamp')
        return float(value)
    text = str(value).strip()
    if re.fullmatch(r'\d+(?:\.\d+)?', text):
        return float(text)
    m = _TS_RE.match(text)
    if not m:
        raise ValueError(f'invalid timestamp: {value!r}')
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = float(m.group(3).replace(',', '.'))
    if minutes >= 60 or seconds >= 60:
        raise ValueError(f'invalid timestamp: {value!r}')
    return hours * 3600 + minutes * 60 + seconds


def format_timestamp(seconds: float, sep: str = ',') -> str:
    """Seconds -> 'HH:MM:SS,mmm' (SRT style)."""
    total_ms = int(round(max(0.0, seconds) * 1000))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f'{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}'


def format_duration(seconds: float) -> str:
    """Human friendly duration: '4.2s', '1m 05s', '1h 02m'."""
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f'{seconds:.1f}s'
    if seconds < 3600:
        m, s = divmod(int(round(seconds)), 60)
        return f'{m}m {s:02d}s'
    h, rem = divmod(int(round(seconds)), 3600)
    return f'{h}h {rem // 60:02d}m'


def format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f'{size:.0f} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} GB'


# ---------------------------------------------------------------------------
# Display names
# ---------------------------------------------------------------------------

def extract_year(name: str) -> int | None:
    """Release year from a movie folder/file name.

    'Heat (1995)' -> 1995, 'Blade Runner 2049 (2017)' -> 2017, 'Heat.1995.1080p' -> 1995,
    '2012.2009.1080p' -> 2009. A '(YYYY)' wins; otherwise the last year-like token that isn't
    the very first word (titles like '1917' or '2012').
    """
    paren = re.findall(r'\(((?:19|20)\d{2})\)', name)
    if paren:
        return int(paren[-1])
    years = [int(m.group(1)) for m in re.finditer(r'(?:^|[\s._\[-])((?:19|20)\d{2})(?=$|[\s._\]-])', name)
             if m.start(1) > 0]
    return years[-1] if years else None


def clean_movie_name(name: str) -> str:
    """'The.Matrix.1999.1080p.BluRay' -> 'The Matrix 1999'. Keeps '(1999)' style names intact."""
    name = re.sub(r'\.', ' ', name)
    year_match = re.search(r'(\s|\.)(\(?\d{4}\)?)(\s|\.|$)', name)
    if year_match:
        name = name[:year_match.end(2)]
    return re.sub(r'\s+', ' ', name).strip()


EPISODE_CODE_RE = re.compile(r'(S\d+E\d+|\d+x\d+)', re.IGNORECASE)

# Quality/codec tags that mark the start of the "technical" part of an episode filename.
QUALITY_TAG_RE = re.compile(
    r'(?:^|[.\s\-_])(?:\d{3,4}p|4k|web[\s.\-]?dl|web[\s.\-]?rip|web|hulu|amzn|netflix|bluray|'
    r'blu[\s.\-]?ray|bdremux|bdrip|hdtv|dvd|ddp?[\d.]+|eac3|aac|ac3|opus|h[\s.\-]?26[45]|hevc|x26[45]|av1)',
    re.IGNORECASE,
)


def episode_code(filename: str) -> str | None:
    m = EPISODE_CODE_RE.search(os.path.splitext(os.path.basename(filename))[0])
    return m.group(0).upper() if m else None


def episode_title(filename: str) -> str:
    """Episode title parsed from a filename, e.g. 'Show.S01E02.The.Title.1080p' -> 'The Title'."""
    stem = os.path.splitext(os.path.basename(filename))[0]
    m = EPISODE_CODE_RE.search(stem)
    if not m:
        return ''
    rest = stem[m.end():]
    tag = QUALITY_TAG_RE.search(rest)
    title = rest[:tag.start()] if tag else rest
    return re.sub(r'[.\s\-_]+', ' ', title).strip()


def episode_display_name(show: str, filename: str) -> str | None:
    code = episode_code(filename)
    if not code:
        return None
    title = episode_title(filename)
    return f'{show} - {code} - {title}' if title else f'{show} - {code}'


# ---------------------------------------------------------------------------
# Clip filenames
#
#   <Title>_<HH-MM-SS.mmm>_to_<HH-MM-SS.mmm>_<WxH>[_silent][_subs][_N].<ext>
#
# The structured metadata sidecar (see clips.py) is the source of truth for new
# clips; parsing is kept for clips created by older versions.
# ---------------------------------------------------------------------------

FILE_TS_RE = re.compile(r'^\d{2}-\d{2}-\d{2}\.\d{3}$')
RES_RE = re.compile(r'^\d+x\d+(?:p\d+(?:\.\d+)?)?$')
_FLAG_TOKENS = {'silent', 'subs', 'captions', 'supercut'}


def slug(text: str) -> str:
    """Filesystem/URL-friendly title fragment: spaces/dots -> '_', unsafe chars removed."""
    text = re.sub(r'[\\/:*?"<>|]+', '', text)
    text = re.sub(r'[\s.]+', '_', text.strip())
    return re.sub(r'_+', '_', text).strip('_') or 'clip'


def file_ts(seconds: float) -> str:
    return format_timestamp(seconds, sep='.').replace(':', '-')


def build_clip_basename(title: str, start: float, end: float, width: int | None, height: int | None,
                        flags: list[str] | None = None) -> str:
    parts = [slug(title), file_ts(start), 'to', file_ts(end)]
    if width and height:
        parts.append(f'{width}x{height}')
    parts.extend(flags or [])
    return '_'.join(parts)


@dataclass
class ParsedClipName:
    title: str
    start: float | None = None
    end: float | None = None
    resolution: str = ''
    flags: tuple = ()

    @property
    def time_res(self) -> str:
        """Legacy '<start>_to_<end>_<res>' fragment used for S3 object keys."""
        bits = []
        if self.start is not None and self.end is not None:
            bits += [file_ts(self.start), 'to', file_ts(self.end)]
        if self.resolution:
            bits.append(self.resolution)
        return '_'.join(bits)


def _file_ts_to_seconds(token: str) -> float:
    h, m, s = token.split('-')
    return int(h) * 3600 + int(m) * 60 + float(s)


def parse_clip_basename(basename: str) -> ParsedClipName:
    stem = os.path.splitext(os.path.basename(basename))[0]
    parts = stem.split('_')
    to_idx = next((i for i in range(1, len(parts) - 1)
                   if parts[i].lower() == 'to' and FILE_TS_RE.match(parts[i - 1]) and FILE_TS_RE.match(parts[i + 1])),
                  None)
    if to_idx is None:
        return ParsedClipName(title=_title_from_parts(parts) or 'Video Clip')
    rest = parts[to_idx + 2:]
    resolution = ''
    flags = []
    for tok in rest:
        if not resolution and RES_RE.match(tok):
            resolution = tok
        elif tok.lower() in _FLAG_TOKENS:
            flags.append(tok.lower())
    return ParsedClipName(
        title=_title_from_parts(parts[:to_idx - 1]) or 'Video Clip',
        start=_file_ts_to_seconds(parts[to_idx - 1]),
        end=_file_ts_to_seconds(parts[to_idx + 1]),
        resolution=resolution,
        flags=tuple(flags),
    )


def _title_from_parts(parts: list[str]) -> str:
    parts = [p for p in parts if p]
    title = ' '.join(parts)
    # TV clips are named 'Show_-_S01E02'; restore the spaced dash.
    title = re.sub(r'\s+-\s+', ' - ', title)
    return re.sub(r'\s+', ' ', title).strip()
