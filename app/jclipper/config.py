"""Application configuration, read once from environment variables."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None or val.strip() == '':
        return default
    return val.strip().lower() in ('1', 'true', 'yes', 'on')


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, '').strip() or default)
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

    s3_endpoint: str = ''
    s3_region: str = ''
    s3_bucket: str = ''
    s3_key: str = ''
    s3_secret: str = ''
    s3_link_format: str = 'presigned'
    s3_public_url: str = ''
    share_expiry_days: float = 7

    bazarr_url: str = ''
    bazarr_api_key: str = ''
    bazarr_provider: str = ''  # provider to download from (e.g. 'whisperai'); '' = best-scoring candidate
    bazarr_path_map: list = field(default_factory=list)  # [(bazarr_prefix, local_prefix), ...]

    ffmpeg_log: bool = False
    scan_log: bool = False

    @property
    def s3_enabled(self) -> bool:
        return all([self.s3_endpoint, self.s3_region, self.s3_bucket, self.s3_key, self.s3_secret])

    @property
    def bazarr_enabled(self) -> bool:
        return bool(self.bazarr_url and self.bazarr_api_key)

    @property
    def meta_dir(self) -> str:
        """Hidden folder inside OUTPUT_DIR for clip metadata, logs and thumbnails."""
        return os.path.join(self.output_dir, '.jclipper')

    @classmethod
    def from_env(cls) -> 'Config':
        tv_raw = os.getenv('TV_SHOWS_DIRS') or os.getenv('TV_SHOWS_DIR') or '/tv'
        temp_dir = os.getenv('TEMP_DIR', '/tmp/jclipper')
        return cls(
            movies_dir=os.path.abspath(os.getenv('MOVIES_DIR', '/movies')),
            tv_dirs=[os.path.abspath(p) for p in _list(tv_raw)],
            output_dir=os.path.abspath(os.getenv('OUTPUT_DIR', '/output')),
            data_dir=os.path.abspath(os.getenv('DATA_DIR', '/data')),
            temp_dir=os.path.abspath(temp_dir),
            preview_cache_dir=os.path.abspath(os.getenv('PREVIEW_CACHE_DIR') or os.path.join(temp_dir + '-previews')),
            default_language=(os.getenv('DEFAULT_LANGUAGE', 'en').strip() or 'en').lower(),
            video_exts=tuple(e.lower().lstrip('.') for e in _list(os.getenv('VIDEO_EXTENSIONS', 'mp4,mkv,avi,mov,wmv,flv'))),
            excluded_folders=frozenset(p.lower() for p in _list(os.getenv('EXCLUDED_FOLDERS', ''))),
            secret_key=os.getenv('SECRET_KEY') or secrets.token_hex(32),
            preview_height=_int('PREVIEW_HEIGHT', 360),
            preview_max_cache=_int('PREVIEW_MAX_CACHE', 20),
            preview_pad_seconds=_int('PREVIEW_PAD_SECONDS', 15),
            gif_fps=_int('GIF_FPS', 15),
            max_concurrent_jobs=max(1, _int('MAX_CONCURRENT_JOBS', 1)),
            max_clip_seconds=max(1, _int('MAX_CLIP_SECONDS', 600)),
            s3_endpoint=os.getenv('S3_ENDPOINT', ''),
            s3_region=os.getenv('S3_REGION', ''),
            s3_bucket=os.getenv('S3_BUCKET', ''),
            s3_key=os.getenv('S3_KEY', ''),
            s3_secret=os.getenv('S3_SECRET', ''),
            s3_link_format=os.getenv('S3_LINK_FORMAT', 'presigned').strip().lower() or 'presigned',
            s3_public_url=os.getenv('S3_PUBLIC_URL', '').strip(),
            share_expiry_days=max(0, _int('SHARE_EXPIRY_DAYS', 7)),
            bazarr_url=os.getenv('BAZARR_URL', '').strip().rstrip('/'),
            bazarr_api_key=os.getenv('BAZARR_API_KEY', '').strip(),
            bazarr_provider=os.getenv('BAZARR_PROVIDER', '').strip().lower(),
            bazarr_path_map=_path_map(os.getenv('BAZARR_PATH_MAP', '')),
            ffmpeg_log=_bool('FFMPEG_LOG_ENABLED', False),
            scan_log=_bool('STARTUP_SCAN_LOG_ENABLED', False),
        )
