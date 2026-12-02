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
# The same speed/quality choices for NVENC (p1 = fastest ... p7 = best).
NVENC_PRESETS = {'ultrafast': 'p1', 'superfast': 'p2', 'veryfast': 'p3', 'faster': 'p4', 'fast': 'p4',
                 'medium': 'p5', 'slow': 'p6', 'slower': 'p7', 'veryslow': 'p7'}


# ----- H.264 encoders (shared by editor previews and clips) ---------------------------------
# Both try the GPU (NVENC) first when there is one and fall back to the CPU (libx264) if it fails.
# Filters always run on the CPU, so colour handling and burned-in text don't depend on the encoder.

# NVENC's -cq needs a higher number than x264's CRF for the same picture quality: measured on a
# 1080p SDR and a tone-mapped 4K HDR source (SSIM against a near-lossless encode), CRF 23 matched
# CQ 26-28. With the offset, the editor's quality setting means the same thing on either encoder.
NVENC_CQ_OFFSET = 4


def video_encoders(nvenc: bool) -> list[str]:
    """Encoders to try, in order."""
    return ['gpu', 'cpu'] if nvenc else ['cpu']


def decode_args(encoder: str) -> list[str]:
    """Input options (before -i): CUDA decoding for GPU encodes."""
    return ['-hwaccel', 'cuda'] if encoder == 'gpu' else []


def h264_args(encoder: str, crf: int, preset: str, kbps: int = 0) -> list[str]:
    """Codec, speed and rate control: constant quality (CRF scale), or an average bitrate (kbps)."""
    if encoder == 'gpu':
        args = ['-c:v', 'h264_nvenc', '-preset', NVENC_PRESETS.get(preset, 'p4'), '-profile:v', 'high', '-rc', 'vbr']
        if kbps:
            return args + ['-multipass', 'fullres', '-b:v', f'{kbps}k', '-maxrate', f'{int(kbps * 1.25)}k',
                           '-bufsize', f'{kbps * 2}k']
        return args + ['-cq', str(min(51, crf + NVENC_CQ_OFFSET)), '-b:v', '0']
    args = ['-c:v', 'libx264', '-preset', preset]
    if kbps:
        return args + ['-b:v', f'{kbps}k', '-maxrate', f'{int(kbps * 1.25)}k', '-bufsize', f'{kbps * 2}k']
    return args + ['-crf', str(crf)]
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


HDR_TRANSFERS = ('smpte2084', 'arib-std-b67')
SD_MATRICES = ('smpte170m', 'bt470bg', 'bt601')

# Output colour: everything we encode is SDR BT.709 and says so (untagged files make players guess).
BT709_TAGS = ['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
# The encoder takes colour properties from the frames, so stamp them there too (the CLI flags alone leave
# transfer/primaries 'unknown' after filters like concat).
BT709_PARAMS = 'setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv'


# Stretched-pixel ("anamorphic") video, e.g. PAL DVD rips stored at 720x576 but shown at 16:9: resample to
# square pixels first. GIFs and JPEGs can't carry a pixel aspect ratio, so without this they come out squeezed.
SQUARE_PIXELS = 'scale=trunc(iw*sar/2)*2:ih:flags=lanczos,setsar=1'


def video_filters(info: 'MediaInfo', width: int | None = None, height: int | None = None,
                  fit: bool = False) -> list[str]:
    """Scale (if a size is given) and convert to SDR BT.709 limited range.

    HDR (PQ/HLG) is tone-mapped: converting it straight to 8-bit gives grey, washed-out colour. SD sources
    (BT.601 matrix, or untagged at SD size) are converted to the BT.709 matrix the output is tagged with.
    fit: scale to fit inside width x height keeping the aspect (the caller pads), instead of exactly.
    """
    out = [SQUARE_PIXELS] if info.anamorphic else []
    if width and height:
        # fit: even dimensions, because 4:2:0 video (and zscale's HDR conversion) can't have odd ones
        size = f'{width}:{height}' + (':force_original_aspect_ratio=decrease:force_divisible_by=2' if fit else '')
    else:
        size = ''
    if info.hdr_transfer:
        if size:
            out.append(f'scale={size}:flags=lanczos')
        if size or info.anamorphic:
            out.append('setsar=1')
        prim = info.color_primaries if info.color_primaries in ('bt2020', 'bt709') else 'bt2020'
        matrix = 'bt2020nc' if info.color_space in ('', 'bt2020nc', 'bt2020_ncl') else info.color_space
        out += [f'zscale=tin={info.hdr_transfer}:min={matrix}:pin={prim}:rin=tv:t=linear:npl=100',
                'format=gbrpf32le', 'zscale=p=bt709', 'tonemap=tonemap=hable:desat=0',
                'zscale=t=bt709:m=bt709:r=tv', 'format=yuv420p']
        return out
    sd = info.color_space in SD_MATRICES or (not info.color_space and info.height and info.height <= 576)
    full = info.color_range in ('pc', 'jpeg')
    if size or sd or full:
        conv = f'scale={size or "iw:ih"}:flags=lanczos'
        if sd:
            conv += ':in_color_matrix=bt601:out_color_matrix=bt709'
        if full:
            conv += ':in_range=full:out_range=limited'
        out.append(conv)
    # Rounding to even sizes makes ffmpeg mark pixels very slightly non-square (e.g. 503:502); keep them square.
    if size or info.anamorphic:
        out.append('setsar=1')
    return out


@dataclass
class MediaInfo:
    width: int = 0  # as displayed: stretched-pixel video reports its square-pixel width (see SQUARE_PIXELS)
    height: int = 0
    sar: float = 1.0  # sample (pixel) aspect ratio; != 1 for stretched-pixel video
    coded_width: int = 0  # width as stored in the file
    duration: float = 0.0
    fps: float = 0.0
    video_codec: str = ''
    audio: list[AudioStream] = field(default_factory=list)
    # Colour (ffprobe names; '' when the file doesn't say)
    color_transfer: str = ''
    color_primaries: str = ''
    color_space: str = ''
    color_range: str = ''

    @property
    def hdr_transfer(self) -> str:
        """'smpte2084' (HDR10/PQ) or 'arib-std-b67' (HLG) for HDR video, else ''."""
        return self.color_transfer if self.color_transfer in HDR_TRANSFERS else ''

    @property
    def anamorphic(self) -> bool:
        return abs(self.sar - 1.0) > 0.01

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
        info.width = info.coded_width = int(video.get('width') or 0)
        info.height = int(video.get('height') or 0)
        num, _, den = str(video.get('sample_aspect_ratio') or '1:1').partition(':')
        try:
            sar = int(num) / int(den)
        except (ValueError, ZeroDivisionError):
            sar = 1.0  # '0:1' / 'N/A': unknown, treat as square
        if sar > 0 and abs(sar - 1.0) > 0.01 and info.width:
            info.sar = sar
            info.width = int(info.width * sar / 2) * 2  # same rounding as SQUARE_PIXELS
        info.video_codec = (video.get('codec_name') or '').lower()
        info.fps = _parse_rate(video.get('avg_frame_rate')) or _parse_rate(video.get('r_frame_rate'))
        info.color_transfer = (video.get('color_transfer') or '').lower()
        info.color_primaries = (video.get('color_primaries') or '').lower()
        info.color_space = (video.get('color_space') or '').lower()
        info.color_range = (video.get('color_range') or '').lower()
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


def lang_codes(language: str) -> set[str]:
    """All tags a stream in `language` may carry: 'en' -> {'en', 'eng'}; 'de' -> {'de', 'ger', 'deu'}."""
    lang = language.lower()
    codes = {lang, LANG_3.get(lang, lang)}
    codes |= {'de': {'deu'}, 'fr': {'fra'}, 'zh': {'zho'}, 'nl': {'nld'}}.get(lang, set())
    return codes


def default_audio_index(info: MediaInfo, language: str) -> int:
    want = lang_codes(language)
    for s in info.audio:
        if s.language in want:
            return s.index
    return 0


# ---------------------------------------------------------------------------
# Embedded subtitle tracks
# ---------------------------------------------------------------------------

TEXT_SUBTITLE_CODECS = ('subrip', 'srt', 'ass', 'ssa', 'mov_text', 'webvtt', 'text')
_HI_TITLE_RE = re.compile(r'\b(sdh|hi|cc|hearing)\b', re.IGNORECASE)


@dataclass
class SubtitleTrack:
    index: int  # n-th subtitle stream (for -map 0:s:N)
    codec: str
    language: str = ''
    title: str = ''
    forced: bool = False
    hearing_impaired: bool = False
    lines: int = 0  # cue count from MKV statistics tags, 0 if unknown

    @property
    def is_text(self) -> bool:
        return self.codec in TEXT_SUBTITLE_CODECS

    @property
    def label(self) -> str:
        bits = [self.language.upper() or 'Unknown language']
        if self.title:
            bits.append(self.title)
        if self.hearing_impaired:
            bits.append('SDH')
        return ' · '.join(dict.fromkeys(bits))

    def to_dict(self) -> dict:
        return {'index': self.index, 'codec': self.codec, 'language': self.language, 'title': self.title,
                'forced': self.forced, 'hearing_impaired': self.hearing_impaired, 'lines': self.lines}


def probe_subtitle_tracks(path: str) -> list[SubtitleTrack]:
    """Subtitle streams in a container (reads the header only). Raises FFmpegError."""
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 's', '-show_entries',
           'stream=index,codec_name:stream_tags:stream_disposition=forced,hearing_impaired', '-of', 'json', path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=True).stdout
        streams = json.loads(out or '{}').get('streams', [])
    except subprocess.CalledProcessError as e:
        raise FFmpegError(f'ffprobe failed for {os.path.basename(path)}', (e.stderr or '')[-2000:]) from e
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        raise FFmpegError(f'ffprobe failed for {os.path.basename(path)}: {e}') from e
    tracks = []
    for n, s in enumerate(streams):
        tags = {k.upper(): v for k, v in (s.get('tags') or {}).items()}
        disp = s.get('disposition') or {}
        title = tags.get('TITLE', '')
        frames = next((v for k, v in tags.items() if k.startswith('NUMBER_OF_FRAMES')), '0')
        tracks.append(SubtitleTrack(
            index=n, codec=(s.get('codec_name') or '').lower(), language=(tags.get('LANGUAGE') or '').lower(),
            title=title, forced=bool(disp.get('forced')) or 'forced' in title.lower(),
            hearing_impaired=bool(disp.get('hearing_impaired')) or bool(_HI_TITLE_RE.search(title)),
            lines=int(frames) if str(frames).isdigit() else 0,
        ))
    return tracks


def pick_subtitle_track(tracks: list[SubtitleTrack], language: str) -> tuple[str, SubtitleTrack | None]:
    """Best usable embedded track for `language`.

    Returns ('embedded', track), ('image', None) when the language is only available as
    picture-based subtitles (PGS/VobSub), or ('none', None).
    """
    want = lang_codes(language)
    in_lang = [t for t in tracks if t.language in want and not t.forced]
    text = [t for t in in_lang if t.is_text]
    if not text:  # untagged text track as a last resort, only when it's the only one
        untagged = [t for t in tracks if t.is_text and t.language in ('', 'und') and not t.forced]
        text = untagged if len(untagged) == 1 else []
    if text:
        # Prefer regular over SDH (no "[door slams]" lines), then the most complete track.
        return 'embedded', sorted(text, key=lambda t: (t.hearing_impaired, -t.lines, t.index))[0]
    return ('image' if in_lang else 'none'), None


def extract_subtitle_command(source: str, track_index: int, output: str) -> list[str]:
    return ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-i', source, '-map', f'0:s:{track_index}',
            '-c:s', 'srt', '-f', 'srt', output]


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
    sub_offset: float = 0.0  # temporary timing shift for burned-in subtitles (quick sync / nudges)
    sub_style: str = 'classic'  # look of burned-in subtitle lines (captions.SUB_STYLES)
    sub_position: str = 'bottom'
    top_text: str = ''  # meme-style captions over the whole clip
    bottom_text: str = ''
    target_mb: int = 0  # fit the file under this many MB (Discord), 0 = off
    # Set by the size-target encoder, not by users:
    video_kbps: int = 0
    audio_kbps: int = 192
    gif_fps: int = 0


def _escape_filter_path(path: str) -> str:
    # Escaping for a path inside a filtergraph option value.
    return path.replace('\\', '\\\\').replace(':', '\\:').replace("'", "\\'").replace(',', '\\,')


def build_clip_command(source: str, output: str, start: float, duration: float, info: MediaInfo,
                       opts: ClipOptions, subtitle_file: str | None = None, gif_fps: int = 15,
                       encoder: str = 'cpu') -> list[str]:
    """encoder: 'cpu' or 'gpu' (see video_encoders); only MP4 video uses it."""
    fmt = opts.format
    if fmt != 'mp4' or not info.has_video:
        encoder = 'cpu'
    # GIF: -t must limit the *input*. palettegen only emits its palette when its input ends, so with an
    # output -t nothing is ever written, the limit is never reached and ffmpeg reads (and buffers) the rest
    # of the movie.
    limit = ['-t', f'{duration:.3f}']
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-err_detect', 'ignore_err',
           '-probesize', '100M', '-analyzeduration', '100M', *decode_args(encoder), '-ss', f'{start:.3f}',
           *(limit if fmt == 'gif' else []), '-i', source, *([] if fmt == 'gif' else limit),
           '-map_metadata', '-1', '-map_chapters', '-1', '-sn']
    audio_index = min(max(opts.audio_index, 0), max(len(info.audio) - 1, 0))

    if fmt in AUDIO_FORMATS:
        cmd += ['-vn', '-map', f'0:a:{audio_index}']
        if fmt == 'mp3':
            cmd += ['-c:a', 'libmp3lame', '-b:a', '192k', '-ac', '2']
        else:
            cmd += ['-c:a', 'pcm_s16le', '-ac', '2']
        return cmd + [output]

    filters = []
    if info.has_video:
        w, h = scaled_size(info, opts.scale) if opts.scale < 1.0 else (None, None)
        filters += video_filters(info, w, h)
    if subtitle_file:
        from .captions import FONTS_DIR
        filters.append(f'subtitles=filename={_escape_filter_path(subtitle_file)}:fontsdir={_escape_filter_path(FONTS_DIR)}')

    if fmt == 'gif':
        chain = [f'fps={opts.gif_fps or gif_fps}'] + filters
        graph = ','.join(chain) + ',split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle'
        return cmd + ['-map', '0:v:0', '-an', '-vf', graph, '-loop', '0', output]

    # mp4
    filters += ['format=yuv420p', BT709_PARAMS]
    cmd += ['-map', '0:v:0']
    if opts.silent or not info.audio:
        cmd += ['-an']
    else:
        cmd += ['-map', f'0:a:{audio_index}', '-c:a', 'aac', '-b:a', f'{opts.audio_kbps}k', '-ac', '2']
    # Size target: constrained average bitrate instead of constant quality.
    cmd += ['-vf', ','.join(filters), *h264_args(encoder, opts.crf, opts.preset, opts.video_kbps),
            *BT709_TAGS, '-movflags', '+faststart']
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
           '-frames:v', '1', '-vf', f'{SQUARE_PIXELS},scale={width}:-2', '-q:v', '5', tmp]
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
               '-frames:v', '1', '-vf', f"{SQUARE_PIXELS},scale='min({width},iw)':-2", '-q:v', '3', tmp]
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
