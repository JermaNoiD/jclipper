"""Application configuration: paths from environment variables, everything else from settings.json
(created from the environment on first start; see settings.py)."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field


def _bool(val: str | None, default: bool) -> bool:
    if val is None or val.strip() == '':
        return default
    return val.strip().lower() in ('1', 'true', 'yes', 'on')


def _int(val: str | None, default: int) -> int:
    try:
        return int((val or '').strip() or default)
    except ValueError:
        return default


def _list(value: str) -> list[str]:
    return [p.strip() for p in value.split(',') if p.strip()]


def _path_map(value: str) -> list[tuple[str, str]]:
    """'/data/movies=/movies,/data/tv=/tv' -> [('/data/movies', '/movies'), ('/data/tv', '/tv')]."""
    pairs = []
    for item in _list(value):
        remote, sep, local = item.partition('=')
        if sep and remote.strip() and local.strip():
            pairs.append((remote.strip().rstrip('/'), local.strip().rstrip('/')))
    return pairs


@dataclass
class Config:
    movies_dir: str = '/movies'
    tv_dirs: list[str] = field(default_factory=lambda: ['/tv'])
    output_dir: str = '/output'
    data_dir: str = '/data'  # local app data (search index); should be local disk, one per container
    temp_dir: str = '/tmp/jclipper'
    preview_cache_dir: str = '/tmp/jclipper-previews'
    default_language: str = 'en'
    video_exts: tuple[str, ...] = ('mp4', 'mkv', 'avi', 'mov', 'wmv', 'flv')
    excluded_folders: frozenset = frozenset()
    secret_key: str = ''

    preview_height: int = 360
    preview_max_cache: int = 20
    preview_pad_seconds: int = 15

    gif_fps: int = 15
    max_concurrent_jobs: int = 1
    max_clip_seconds: int = 600

    s3_on: bool = True  # the S3 switch on the Settings page (sharing also needs the fields below)
    s3_endpoint: str = ''
    s3_region: str = ''
    s3_bucket: str = ''
    s3_key: str = ''
    s3_secret: str = ''
    s3_link_format: str = 'presigned'
    s3_public_url: str = ''
    share_page_head: str = ''  # HTML for every share page's <head> (e.g. an analytics script); never in app pages
    share_expiry_days: float = 7

    bazarr_on: bool = True  # the Bazarr switch on the Settings page
    bazarr_url: str = ''
    bazarr_api_key: str = ''
    bazarr_provider: str = ''  # provider to download from (e.g. 'whisperai'); '' = best-scoring candidate
    bazarr_path_map: list = field(default_factory=list)  # [(bazarr_prefix, local_prefix), ...]

    ffmpeg_log: bool = False
    scan_log: bool = False

    @property
    def s3_enabled(self) -> bool:
        return self.s3_on and all([self.s3_endpoint, self.s3_region, self.s3_bucket, self.s3_key, self.s3_secret])

    @property
    def bazarr_enabled(self) -> bool:
        return self.bazarr_on and bool(self.bazarr_url and self.bazarr_api_key)

    @property
    def meta_dir(self) -> str:
        """Hidden folder inside OUTPUT_DIR for clip metadata, logs and thumbnails."""
        return os.path.join(self.output_dir, '.jclipper')

    @classmethod
    def from_env(cls, use_settings_file: bool = True) -> 'Config':
        """Paths from the environment; the rest from settings.json (which wins), else the environment."""
        from .settings import load_or_seed, settings_path
        tv_raw = os.getenv('TV_SHOWS_DIRS') or os.getenv('TV_SHOWS_DIR') or '/tv'
        temp_dir = os.getenv('TEMP_DIR', '/tmp/jclipper')
        data_dir = os.path.abspath(os.getenv('DATA_DIR', '/data'))
        stored = load_or_seed(settings_path(data_dir)) if use_settings_file else {}

        def get(name: str, default: str = '') -> str:
            return stored[name] if name in stored else os.getenv(name, default)

        return cls(
            movies_dir=os.path.abspath(os.getenv('MOVIES_DIR', '/movies')),
            tv_dirs=[os.path.abspath(p) for p in _list(tv_raw)],
            output_dir=os.path.abspath(os.getenv('OUTPUT_DIR', '/output')),
            data_dir=data_dir,
            temp_dir=os.path.abspath(temp_dir),
            preview_cache_dir=os.path.abspath(os.getenv('PREVIEW_CACHE_DIR') or os.path.join(temp_dir + '-previews')),
            default_language=(get('DEFAULT_LANGUAGE', 'en').strip() or 'en').lower(),
            video_exts=tuple(e.lower().lstrip('.') for e in _list(get('VIDEO_EXTENSIONS', 'mp4,mkv,avi,mov,wmv,flv'))),
            excluded_folders=frozenset(p.lower() for p in _list(get('EXCLUDED_FOLDERS', ''))),
            secret_key=os.getenv('SECRET_KEY') or secrets.token_hex(32),
            preview_height=_int(get('PREVIEW_HEIGHT'), 360),
            preview_max_cache=_int(get('PREVIEW_MAX_CACHE'), 20),
            preview_pad_seconds=_int(get('PREVIEW_PAD_SECONDS'), 15),
            gif_fps=_int(get('GIF_FPS'), 15),
            max_concurrent_jobs=max(1, _int(get('MAX_CONCURRENT_JOBS'), 1)),
            max_clip_seconds=max(1, _int(get('MAX_CLIP_SECONDS'), 600)),
            s3_on=_bool(get('S3_ENABLED'), True),
            s3_endpoint=get('S3_ENDPOINT', ''),
            s3_region=get('S3_REGION', ''),
            s3_bucket=get('S3_BUCKET', ''),
            s3_key=get('S3_KEY', ''),
            s3_secret=get('S3_SECRET', ''),
            s3_link_format=get('S3_LINK_FORMAT', 'presigned').strip().lower() or 'presigned',
            s3_public_url=get('S3_PUBLIC_URL', '').strip(),
            share_page_head=get('SHARE_PAGE_HEAD', '').strip(),
            share_expiry_days=max(0, _int(get('SHARE_EXPIRY_DAYS'), 7)),
            bazarr_on=_bool(get('BAZARR_ENABLED'), True),
            bazarr_url=get('BAZARR_URL', '').strip().rstrip('/'),
            bazarr_api_key=get('BAZARR_API_KEY', '').strip(),
            bazarr_provider=get('BAZARR_PROVIDER', '').strip().lower(),
            bazarr_path_map=_path_map(get('BAZARR_PATH_MAP', '')),
            ffmpeg_log=_bool(get('FFMPEG_LOG_ENABLED'), False),
            scan_log=_bool(get('STARTUP_SCAN_LOG_ENABLED'), False),
        )
