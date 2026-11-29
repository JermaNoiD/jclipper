"""FFmpeg/FFprobe integration: probing, command building and a progress-aware runner."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
from collections import deque
from dataclasses import dataclass, field

log = logging.getLogger('jclipper.media')

AUDIO_FORMATS = ('mp3', 'wav')
VIDEO_FORMATS = ('mp4', 'gif')
FORMATS = ('mp4', 'gif', 'mp3', 'wav')
PRESETS = ('ultrafast', 'superfast', 'veryfast', 'faster', 'fast', 'medium', 'slow', 'slower', 'veryslow')
MIME_TYPES = {
    'mp4': 'video/mp4',
    'gif': 'image/gif',
    'mp3': 'audio/mpeg',
    'wav': 'audio/wav',
}

# ISO 639-1 -> 639-2 codes, used to pick a default audio stream from DEFAULT_LANGUAGE.
LANG_3 = {'en': 'eng', 'fr': 'fre', 'es': 'spa', 'de': 'ger', 'it': 'ita', 'pt': 'por',
          'ru': 'rus', 'zh': 'chi', 'ja': 'jpn', 'ko': 'kor', 'nl': 'dut', 'sv': 'swe'}


class FFmpegError(RuntimeError):
    def __init__(self, message: str, log_tail: str = ''):
        super().__init__(message)
        self.log_tail = log_tail


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# Probing
# ---------------------------------------------------------------------------

@dataclass
class AudioStream:
    index: int  # n-th audio stream (for -map 0:a:N)
    language: str
    codec: str
    channels: int | None
    title: str = ''

    @property
    def label(self) -> str:
        bits = [self.language.capitalize() if self.language else 'Unknown']
        detail = [self.codec.upper()] if self.codec else []
        if self.channels:
            detail.append({1: 'mono', 2: 'stereo', 6: '5.1', 8: '7.1'}.get(self.channels, f'{self.channels} ch'))
        if self.title:
            detail.append(self.title)
        if detail:
            bits.append(f"({', '.join(detail)})")
        return ' '.join(bits)


@dataclass
class MediaInfo:
    width: int = 0
    height: int = 0
    duration: float = 0.0
    fps: float = 0.0
    video_codec: str = ''
    audio: list[AudioStream] = field(default_factory=list)

    @property
    def has_video(self) -> bool:
        return self.width > 0 and self.height > 0

    @property
    def audio_codec(self) -> str:
        return self.audio[0].codec if self.audio else ''

    @property
    def browser_playable(self) -> bool:
        return self.video_codec == 'h264' and (not self.audio or self.audio_codec in ('aac', 'mp3'))


_info_cache: dict[tuple, MediaInfo] = {}
_info_lock = threading.Lock()


def _parse_rate(rate: str) -> float:
    try:
        num, _, den = (rate or '0/1').partition('/')
        den_f = float(den or 1)
        return float(num) / den_f if den_f else 0.0
    except ValueError:
        return 0.0


def probe(path: str) -> MediaInfo:
    """ffprobe a file (cached by path+size+mtime). Raises FFmpegError if the file is unreadable."""
    try:
        st = os.stat(path)
    except OSError as e:
        raise FFmpegError(f'Cannot read {os.path.basename(path)}: {e.strerror}') from e
    key = (path, st.st_size, int(st.st_mtime))
    with _info_lock:
        if key in _info_cache:
            return _info_cache[key]
    cmd = ['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=True).stdout
        data = json.loads(out or '{}')
    except subprocess.CalledProcessError as e:
        raise FFmpegError(f'ffprobe failed for {os.path.basename(path)}', (e.stderr or '')[-2000:]) from e
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        raise FFmpegError(f'ffprobe failed for {os.path.basename(path)}: {e}') from e
    info = MediaInfo()
    streams = data.get('streams', [])
    video = next((s for s in streams if s.get('codec_type') == 'video'
                  and not (s.get('disposition') or {}).get('attached_pic')), None)
    if video:
        info.width = int(video.get('width') or 0)
        info.height = int(video.get('height') or 0)
        info.video_codec = (video.get('codec_name') or '').lower()
        info.fps = _parse_rate(video.get('avg_frame_rate')) or _parse_rate(video.get('r_frame_rate'))
    audio = [s for s in streams if s.get('codec_type') == 'audio']
    for n, s in enumerate(audio):
        tags = s.get('tags') or {}
        info.audio.append(AudioStream(
            index=n,
            language=(tags.get('language') or '').lower(),
            codec=(s.get('codec_name') or '').lower(),
            channels=s.get('channels'),
            title=tags.get('title') or '',
        ))
    try:
        info.duration = float((data.get('format') or {}).get('duration') or 0)
    except ValueError:
        info.duration = 0.0
    with _info_lock:
        _info_cache[key] = info
    return info


def default_audio_index(info: MediaInfo, language: str) -> int:
    want = {language.lower(), LANG_3.get(language.lower(), language.lower())}
    if language.lower() == 'de':
        want.add('deu')
    if language.lower() == 'fr':
        want.add('fra')
    for s in info.audio:
        if s.language in want:
            return s.index
    return 0


def even(n: float) -> int:
    n = int(n)
    return max(2, n - (n % 2))


def scaled_size(info: MediaInfo, scale: float) -> tuple[int, int]:
    return even(info.width * scale), even(info.height * scale)


# ---------------------------------------------------------------------------
# Command building (pure: easy to unit test)
# ---------------------------------------------------------------------------

@dataclass
class ClipOptions:
    format: str = 'mp4'
    scale: float = 1.0
    audio_index: int = 0
    crf: int = 23
    preset: str = 'veryfast'
    silent: bool = False
    burn_subs: bool = False


def _escape_filter_path(path: str) -> str:
    # Escaping for a path inside a filtergraph option value.
    return path.replace('\\', '\\\\').replace(':', '\\:').replace("'", "\\'").replace(',', '\\,')


def build_clip_command(source: str, output: str, start: float, duration: float, info: MediaInfo,
                       opts: ClipOptions, subtitle_file: str | None = None, gif_fps: int = 15) -> list[str]:
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-err_detect', 'ignore_err',
           '-probesize', '100M', '-analyzeduration', '100M', '-ss', f'{start:.3f}', '-i', source,
           '-t', f'{duration:.3f}', '-map_metadata', '-1', '-map_chapters', '-1', '-sn']
    fmt = opts.format
    audio_index = min(max(opts.audio_index, 0), max(len(info.audio) - 1, 0))

    if fmt in AUDIO_FORMATS:
        cmd += ['-vn', '-map', f'0:a:{audio_index}']
        if fmt == 'mp3':
            cmd += ['-c:a', 'libmp3lame', '-b:a', '192k', '-ac', '2']
        else:
            cmd += ['-c:a', 'pcm_s16le', '-ac', '2']
        return cmd + [output]

    filters = []
    if opts.scale < 1.0 and info.has_video:
        w, h = scaled_size(info, opts.scale)
        filters.append(f'scale={w}:{h}:flags=lanczos')
    if opts.burn_subs and subtitle_file:
        filters.append(f'subtitles=filename={_escape_filter_path(subtitle_file)}')

    if fmt == 'gif':
        chain = [f'fps={gif_fps}'] + filters
        graph = ','.join(chain) + ',split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle'
        return cmd + ['-map', '0:v:0', '-an', '-vf', graph, '-loop', '0', output]

    # mp4
    filters.append('format=yuv420p')
    cmd += ['-map', '0:v:0']
    if opts.silent or not info.audio:
        cmd += ['-an']
    else:
        cmd += ['-map', f'0:a:{audio_index}', '-c:a', 'aac', '-b:a', '192k', '-ac', '2']
    cmd += ['-vf', ','.join(filters), '-c:v', 'libx264', '-crf', str(opts.crf), '-preset', opts.preset,
            '-movflags', '+faststart']
    return cmd + [output]


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

_TIME_RE = re.compile(r'out_time_(?:us|ms)=(\d+)')


class FFmpegProcess:
    """Runs one ffmpeg command, reports progress (0..1) and supports cancellation."""

    def __init__(self, cmd: list[str], duration: float, on_progress=None, log_lines: bool = False):
        self.cmd = cmd
        self.duration = duration
        self.on_progress = on_progress
        self.log_lines = log_lines
        self.proc: subprocess.Popen | None = None
        self.cancelled = False
        self.stderr_tail: deque[str] = deque(maxlen=400)
        self._lock = threading.Lock()

    def cancel(self):
        with self._lock:
            self.cancelled = True
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()

    def run(self) -> None:
        cmd = self.cmd[:-1] + ['-progress', 'pipe:1', '-nostats', self.cmd[-1]]
        log.debug('ffmpeg: %s', ' '.join(cmd))
        with self._lock:
            if self.cancelled:
                raise Cancelled()
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, text=True, errors='replace', bufsize=1)
        proc = self.proc
        assert proc.stdout is not None and proc.stderr is not None

        def drain():
            for line in proc.stderr:
                line = line.rstrip()
                self.stderr_tail.append(line)
                if self.log_lines:
                    log.info('ffmpeg: %s', line)

        t = threading.Thread(target=drain, daemon=True)
        t.start()
        for line in proc.stdout:
            m = _TIME_RE.search(line)
            if m and self.duration > 0 and self.on_progress:
                # ffmpeg reports out_time_ms in microseconds as well (historical quirk).
                secs = int(m.group(1)) / 1_000_000
                self.on_progress(min(1.0, max(0.0, secs / self.duration)))
        rc = proc.wait()
        t.join(timeout=5)
        if self.cancelled:
            raise Cancelled()
        if rc != 0:
            tail = '\n'.join(self.stderr_tail)
            last = next((l for l in reversed(self.stderr_tail) if l.strip()), f'exit code {rc}')
            raise FFmpegError(f'FFmpeg failed: {last}', tail)
        if self.on_progress:
            self.on_progress(1.0)

    @property
    def log_text(self) -> str:
        return '$ ' + ' '.join(self.cmd) + '\n\n' + '\n'.join(self.stderr_tail)


def make_thumbnail(source: str, dest: str, at: float = 0.0, width: int = 320) -> None:
    tmp = dest + '.tmp.jpg'
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-ss', f'{max(0.0, at):.3f}', '-i', source,
           '-frames:v', '1', '-vf', f'scale={width}:-2', '-q:v', '5', tmp]
    subprocess.run(cmd, capture_output=True, timeout=60, check=True)
    os.replace(tmp, dest)


def make_poster(source: str, dest: str, audio: bool = False, at: float = 0.0, width: int = 1280) -> None:
    """Large preview image for link cards: a video frame, or a waveform for audio clips."""
    tmp = dest + '.tmp.jpg'
    if audio:
        cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-i', source, '-filter_complex',
               'aformat=channel_layouts=mono,showwavespic=s=1200x630:colors=#3b82f6,'
               'pad=1200:630:0:0:color=#111827,format=yuvj420p', '-frames:v', '1', '-q:v', '3', tmp]
    else:
        cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-ss', f'{max(0.0, at):.3f}', '-i', source,
               '-frames:v', '1', '-vf', f"scale='min({width},iw)':-2", '-q:v', '3', tmp]
    subprocess.run(cmd, capture_output=True, timeout=120, check=True)
    os.replace(tmp, dest)


def detect_nvenc() -> bool:
    if not os.path.exists('/dev/nvidia0'):
        return False
    try:
        out = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True, timeout=30).stdout
        return 'h264_nvenc' in out
    except Exception:
        return False
