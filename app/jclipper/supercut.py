"""Supercuts: many lines from search results stitched into one MP4.

Every line is encoded on its own to the same frame size, frame rate and audio layout (black bars keep
each source's shape), at high quality, then the pieces are joined with the concat *filter* into the final
encode. Joining with the concat demuxer and stream copy left held frames and audio timestamp gaps at the
joins (AAC encoder padding makes each piece's audio a few ms off), so the join re-encodes; at 720p that is
quick. Each piece's audio is exactly as long as its video, so sync can't drift across many joins.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import media as ff

SIZES = {480: (854, 480), 720: (1280, 720), 1080: (1920, 1080)}
MAX_LINES = 60
MAX_LINE_SECONDS = 30.0
MAX_PAD = 2.0
FPS = 30


@dataclass
class Segment:
    media: object  # library.Media
    start: float  # already padded
    end: float
    label: str = ''

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class SupercutOptions:
    height: int = 720
    subs: bool = True  # burn in the lines
    labels: bool = True  # title of each source in the corner

    @property
    def size(self) -> tuple[int, int]:
        return SIZES.get(self.height, SIZES[720])


def segment_command(source: str, output: str, start: float, duration: float, info: ff.MediaInfo,
                    width: int, height: int, audio_index: int | None, text_file: str | None) -> list[str]:
    """Encode one piece. audio_index None: the source has no audio, so add silence (every piece needs audio).

    Each piece is a whole number of frames, and its audio is padded/trimmed to exactly that length. Otherwise
    the audio runs a few ms past the video, the concat demuxer starts the next piece after the longer stream,
    and every join gets a held frame (and the file reads as variable frame rate).
    """
    from .captions import FONTS_DIR
    frames = max(1, round(duration * FPS))
    exact = frames / FPS
    read = f'{exact + 0.25:.3f}'  # a little extra so the last frame exists; -frames:v / atrim cut it exactly
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-err_detect', 'ignore_err',
           '-probesize', '100M', '-analyzeduration', '100M',
           '-ss', f'{start:.3f}', '-t', read, '-i', source]
    if audio_index is None:
        cmd += ['-f', 'lavfi', '-t', read, '-i', 'anullsrc=channel_layout=stereo:sample_rate=48000']
    vf = ff.video_filters(info, width, height, fit=True) + [
        f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black', 'setsar=1', f'fps={FPS}']
    if text_file:
        vf.append(f'subtitles=filename={ff._escape_filter_path(text_file)}:fontsdir={ff._escape_filter_path(FONTS_DIR)}')
    vf += ['format=yuv420p', ff.BT709_PARAMS]
    cmd += ['-map', '0:v:0', '-map', '1:a:0' if audio_index is None else f'0:a:{audio_index}',
            '-map_metadata', '-1', '-map_chapters', '-1', '-sn',
            '-vf', ','.join(vf),
            '-af', f'aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=end={exact:.6f}',
            '-frames:v', str(frames),
            # Intermediate: near-lossless video and PCM audio (no AAC padding), re-encoded once by the join.
            '-c:v', 'libx264', '-crf', '14', '-preset', 'veryfast', *ff.BT709_TAGS,
            '-c:a', 'pcm_s16le', '-ar', '48000', '-ac', '2', output]
    return cmd


def concat_command(pieces: list[str], output: str) -> list[str]:
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y']
    for p in pieces:
        cmd += ['-i', p]
    streams = ''.join(f'[{i}:v:0][{i}:a:0]' for i in range(len(pieces)))
    # The pieces are mkv (1 ms timestamps), so re-time the joined audio from its sample count.
    cmd += ['-filter_complex', f'{streams}concat=n={len(pieces)}:v=1:a=1[cv][ca];'
            f'[cv]{ff.BT709_PARAMS}[v];[ca]asetpts=N/SR/TB[a]',
            '-map', '[v]', '-map', '[a]',
            '-c:v', 'libx264', '-crf', '21', '-preset', 'veryfast', '-pix_fmt', 'yuv420p', '-r', str(FPS), *ff.BT709_TAGS,
            '-c:a', 'aac', '-b:a', '160k', '-movflags', '+faststart', output]
    return cmd
