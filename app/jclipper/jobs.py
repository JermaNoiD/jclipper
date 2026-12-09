"""Background clip encoding jobs, tracked by ID (no browser-session coupling)."""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

import srt

from . import media as ff
from .captions import build_ass, needs_ass
from .library import Media, clean_cue_text, read_text
from .names import build_clip_basename, slug

log = logging.getLogger('jclipper.jobs')

QUEUED, RUNNING, DONE, FAILED, CANCELLED = 'queued', 'running', 'done', 'failed', 'cancelled'
FINISHED = (DONE, FAILED, CANCELLED)


@dataclass
class Job:
    id: str
    media: Media
    start: float
    end: float
    opts: ff.ClipOptions
    state: str = QUEUED
    progress: float = 0.0
    error: str = ''
    log: str = ''
    clip_name: str = ''
    encoder: str = ''  # 'gpu' | 'cpu' while/after encoding (MP4)
    created: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0
    _proc: ff.FFmpegProcess | None = None
    _cancel: bool = False
    # Supercuts only:
    segments: list | None = None
    title: str = ''
    query: str = ''  # the search that picked the lines (to link back to it)
    stem: str = ''
    sc_opts: object = None
    # Uploads only: {'path', 'filename', 'info', 'convert', 'title', 'tags', 'favorite', 'lines', 'after'}
    upload: dict | None = None

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def eta(self) -> float | None:
        if self.state != RUNNING or self.progress < 0.03 or not self.started:
            return None
        elapsed = time.time() - self.started
        return max(0.0, elapsed / self.progress - elapsed)

    @property
    def label(self) -> str:
        """What the job makes, for lists: the supercut title or the source's title."""
        return self.title or (self.media.title if self.media else '')

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'title': self.label,
            'kind': 'upload' if self.upload else 'supercut' if self.segments else 'clip',
            'format': self.opts.format,
            'length': round(self.duration, 2),
            'created': self.created,
            'started': self.started or None,
            'encoder': self.encoder or None,
            'state': self.state,
            'progress': round(self.progress * 100, 1),
            'eta': round(self.eta) if self.eta is not None else None,
            'error': self.error,
            'clip': self.clip_name or None,
            'log': self.log if self.state == FAILED else '',
            # What it was made with, so the editor can show it again (clips only).
            'settings': None if (self.segments or self.upload) else {
                k: getattr(self.opts, k) for k in ('format', 'scale', 'audio_index', 'crf', 'preset', 'silent',
                                                   'burn_subs', 'sub_offset', 'sub_style', 'sub_position',
                                                   'top_text', 'bottom_text', 'target_mb')},
        }


MAX_LINES_CHARS = 600


def spoken_lines(cues, start: float, end: float) -> str:
    """The subtitle lines said between start and end (subtitle time), as one line of text."""
    said = [' '.join(c.text.split()) for c in cues if c.end > start + 0.05 and c.start < end - 0.05]
    text = ' / '.join(t for t in said if t)
    return text if len(text) <= MAX_LINES_CHARS else text[:MAX_LINES_CHARS - 1].rstrip() + '…'


def backfill_lines(clips, library) -> int:
    """Record the spoken lines of clips made before they were saved (runs after each library scan)."""
    done = 0
    for clip in clips.list():
        if clip.supercut or clip.start is None or not clip.media_id or 'lines' in clips.read_meta(clip.name):
            continue
        media = library.get(clip.media_id)
        if not media or not media.srt:
            continue  # e.g. subtitles not extracted yet: try again after the next scan
        shift = (clip.options or {}).get('sub_offset') or 0.0
        clips.update_meta(clip.name, lines=spoken_lines(library.cues(media), clip.start - shift, clip.end - shift))
        done += 1
    if done:
        log.info('Recorded the spoken lines of %d older clip(s)', done)
    return done


class JobManager:
    def __init__(self, config, clips, nvenc: bool = False, library=None):
        self.config = config
        self.clips = clips
        self.library = library  # for the clip's spoken lines
        self.nvenc = nvenc  # MP4 clips encode like editor previews: GPU first when there is one, then CPU
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(config.max_concurrent_jobs)
        os.makedirs(config.temp_dir, exist_ok=True)
        self._clean_temp()

    def _clean_temp(self) -> None:
        for item in os.listdir(self.config.temp_dir):
            path = os.path.join(self.config.temp_dir, item)
            try:
                shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
            except OSError as e:
                log.warning('Could not clear %s: %s', path, e)

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def active(self) -> list[Job]:
        with self._lock:
            return [j for j in self._jobs.values() if j.state not in FINISHED]

    def recent(self, seconds: float = 600) -> list[Job]:
        """Running and queued jobs, plus those that finished in the last `seconds`, newest first."""
        cutoff = time.time() - seconds
        with self._lock:
            jobs = [j for j in self._jobs.values() if j.state not in FINISHED or j.finished >= cutoff]
        return sorted(jobs, key=lambda j: j.created, reverse=True)

    def submit(self, media: Media, start: float, end: float, opts: ff.ClipOptions) -> Job:
        job = Job(id=uuid.uuid4().hex, media=media, start=start, end=end, opts=opts)
        with self._lock:
            self._prune()
            self._jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), name=f'job-{job.id[:8]}', daemon=True).start()
        log.info('Job %s queued: %s %s-%s %s', job.id[:8], media.title, start, end, opts.format)
        return job

    def submit_supercut(self, segments: list, title: str, stem: str, opts) -> Job:
        """One MP4 of `segments` (supercut.Segment) in order."""
        total = sum(seg.duration for seg in segments)
        job = Job(id=uuid.uuid4().hex, media=segments[0].media, start=0.0, end=total,
                  opts=ff.ClipOptions(format='mp4'), segments=segments, title=title, stem=stem, sc_opts=opts)
        with self._lock:
            self._prune()
            self._jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), name=f'job-{job.id[:8]}', daemon=True).start()
        log.info('Job %s queued: supercut of %d lines (%.1fs) %s', job.id[:8], len(segments), total, title)
        return job

    def submit_upload(self, upload: dict, fmt: str) -> Job:
        """An uploaded file becoming a clip. It's a source like a library video: files that need converting go
        through the same encode as any clip of the whole file (`_encode`); the rest are kept as they are."""
        info = upload['info']
        source = Media(id='', kind='upload', path=upload['path'], srt=None, title=upload['title'],
                       clip_title=upload['title'])
        job = Job(id=uuid.uuid4().hex, media=source, start=0.0, end=info.duration or 0.0,
                  opts=ff.ClipOptions(format=fmt), upload=upload)
        with self._lock:
            self._prune()
            self._jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), name=f'job-{job.id[:8]}', daemon=True).start()
        log.info('Job %s queued: upload %s -> %s%s', job.id[:8], upload['filename'], fmt,
                 ' (converting)' if upload['convert'] else '')
        return job

    def cancel(self, job_id: str) -> Job | None:
        job = self.get(job_id)
        if not job or job.state in FINISHED:
            return job
        job._cancel = True
        if job._proc:
            job._proc.cancel()
        if job.state == QUEUED:
            job.state = CANCELLED
            job.finished = time.time()
        return job

    def _prune(self) -> None:
        cutoff = time.time() - 6 * 3600
        for jid in [j.id for j in self._jobs.values() if j.state in FINISHED and j.finished < cutoff]:
            del self._jobs[jid]

    # ----- worker -------------------------------------------------------

    def _run(self, job: Job) -> None:
        with self._slots:
            if job._cancel:
                job.state, job.finished = CANCELLED, time.time()
                return
            job.state, job.started = RUNNING, time.time()
            work_dir = os.path.join(self.config.temp_dir, job.id)
            os.makedirs(work_dir, exist_ok=True)
            try:
                if job.segments:
                    run = self._encode_supercut
                elif job.upload and not job.upload['convert']:
                    run = self._keep_upload
                else:
                    run = self._encode
                run(job, work_dir)
                job.state = DONE
                log.info('Job %s done -> %s (%.1fs)', job.id[:8], job.clip_name, time.time() - job.started)
            except ff.Cancelled:
                job.state = CANCELLED
                log.info('Job %s cancelled', job.id[:8])
            except ff.FFmpegError as e:
                job.state, job.error = FAILED, str(e)
                job.log = job.log or e.log_tail
                log.error('Job %s failed: %s', job.id[:8], e)
            except Exception as e:  # never leave a job stuck in "running"
                job.state, job.error = FAILED, f'Unexpected error: {e}'
                log.exception('Job %s crashed', job.id[:8])
            finally:
                job.finished = time.time()
                job._proc = None
                shutil.rmtree(work_dir, ignore_errors=True)
                if job.upload:  # the uploaded file's own temp folder
                    shutil.rmtree(os.path.dirname(job.upload['path']), ignore_errors=True)

    def _encode(self, job: Job, work_dir: str) -> None:
        media, opts = job.media, job.opts
        info = ff.probe(media.path)
        if opts.format in ff.VIDEO_FORMATS and not info.has_video:
            raise ff.FFmpegError('The source has no video stream.')
        if opts.format in ff.AUDIO_FORMATS and not info.audio:
            raise ff.FFmpegError('The source has no audio stream.')

        video = opts.format in ff.VIDEO_FORMATS
        burn = bool(opts.burn_subs and video and media.srt)
        captions = bool(video and (opts.top_text or opts.bottom_text))
        flags = []
        if opts.silent and opts.format == 'mp4':
            flags.append('silent')
        if burn:
            flags.append('subs')
        if captions:
            flags.append('captions')
        tmp_out = os.path.join(work_dir, f'out.{opts.format}')
        target = int(opts.target_mb * 1_000_000 * TARGET_MARGIN) if opts.target_mb and video else 0
        if target:
            try:
                opts = plan_for_target(opts, info, job.duration, target, opts.gif_fps or self.config.gif_fps)
            except ValueError as e:
                raise ff.FFmpegError(str(e))

        def on_progress(p):
            job.progress = p

        encoders = ff.video_encoders(self.nvenc) if opts.format == 'mp4' else ['cpu']
        attempt = 0
        while True:
            attempt += 1
            width = height = None
            if video:
                width, height = ff.scaled_size(info, opts.scale) if opts.scale < 1.0 else (info.width, info.height)
            subtitle_file = self._text_track(media, job, opts, work_dir, width, height, burn, captions)
            # Same as editor previews: try each encoder in turn (GPU first), keep the first that works.
            for encoder in list(encoders):
                cmd = ff.build_clip_command(media.path, tmp_out, job.start, job.duration, info, opts,
                                            subtitle_file=subtitle_file, gif_fps=self.config.gif_fps, encoder=encoder)
                proc = ff.FFmpegProcess(cmd, job.duration, on_progress, log_lines=self.config.ffmpeg_log)
                job._proc = proc
                job.encoder = encoder
                if job._cancel:
                    raise ff.Cancelled()
                try:
                    proc.run()
                    break
                except ff.FFmpegError as e:
                    if encoder == encoders[-1]:
                        raise
                    log.warning('Clip render (%s) failed for job %s: %s', encoder, job.id[:8], e)
                    encoders.remove(encoder)  # e.g. all NVENC sessions busy: later size passes skip it too
                    job.progress = 0.0
                finally:
                    job.log = proc.log_text
            if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
                raise ff.FFmpegError('FFmpeg finished but produced an empty file.', job.log)
            size = os.path.getsize(tmp_out)
            if not target or size <= target:
                break
            if attempt >= MAX_SIZE_ATTEMPTS:
                raise ff.FFmpegError(f'Could not get the clip under {opts.target_mb} MB '
                                     f'({size / 1e6:.1f} MB after {attempt} tries). Shorten it or pick a bigger limit.')
            log.info('Job %s: %.1f MB is over the %d MB target, re-encoding smaller', job.id[:8], size / 1e6, opts.target_mb)
            opts = shrink_for_target(opts, info, job.duration, target, size, self.config.gif_fps)
            job.progress = 0.0
        if opts.format == 'mp4' and not opts.silent and info.audio:
            out_info = ff.probe(tmp_out)
            if not out_info.audio:
                raise ff.FFmpegError('Encoded clip is missing its audio track.', job.log)
        if job.upload:
            self._save_upload(job, tmp_out, flags)
            return
        stem = build_clip_basename(media.clip_title, job.start, job.end, width, height, flags)

        name = self.clips.unique_name(stem, opts.format)
        lines = ''
        if self.library is not None:
            shift = opts.sub_offset or 0.0
            lines = spoken_lines(self.library.cues(media), job.start - shift, job.end - shift)
        meta = {
            'lines': lines,
            'kind': 'tv' if media.kind == 'episode' else 'movie',
            'title': media.title,
            'media_id': media.id,
            'source': media.path,
            'start': job.start,
            'end': job.end,
            'format': opts.format,
            'resolution': f'{width}x{height}' if width else '',
            'flags': flags,
            'options': {
                'scale': opts.scale, 'audio_index': opts.audio_index, 'crf': opts.crf,
                'preset': opts.preset, 'silent': opts.silent, 'burn_subs': burn,
                'sub_style': opts.sub_style if burn else None, 'captions': captions,
                'target_mb': opts.target_mb or None,
                # Enough to reopen it in the editor exactly as it was ('Edit a copy').
                'sub_offset': opts.sub_offset or 0.0, 'sub_position': opts.sub_position if burn else None,
                'top_text': opts.top_text if captions else '', 'bottom_text': opts.bottom_text if captions else '',
                'encoder': job.encoder if opts.format == 'mp4' else None,
            },
        }
        self.clips.add(tmp_out, name, meta, log_text=job.log)
        job.clip_name = name
        job.progress = 1.0


    def _keep_upload(self, job: Job, work_dir: str) -> None:
        """An upload that already plays everywhere (H.264 MP4, GIF, MP3, WAV): stored as it is."""
        tmp_out = os.path.join(work_dir, f'out.{job.opts.format}')
        shutil.move(job.upload['path'], tmp_out)
        self._save_upload(job, tmp_out, [])

    def _save_upload(self, job: Job, tmp_out: str, flags: list) -> None:
        up, fmt = job.upload, job.opts.format
        out = ff.probe(tmp_out)
        name = self.clips.unique_name(slug(up['title'])[:80].rstrip('_') or 'upload', fmt)
        meta = {
            'title': up['title'],
            'media_id': '',
            'source': '',
            'start': 0.0,
            'end': round(out.duration or up['info'].duration or 0.0, 3),
            'format': fmt,
            'resolution': f'{out.width}x{out.height}' if out.has_video else '',
            'flags': ['upload', *flags],
            'tags': up['tags'],
            'favorite': up['favorite'],
            'lines': up['lines'],
            'uploaded': {'filename': up['filename'], 'converted': up['convert']},
            'options': {'encoder': job.encoder or None},
        }
        self.clips.add(tmp_out, name, meta, log_text=job.log)
        job.clip_name = name
        job.progress = 1.0
        if up.get('after'):  # e.g. share it, the same as the Share link panel does
            try:
                up['after'](self.clips.get(name))
            except Exception as e:  # the clip is saved either way; say what didn't happen
                log.warning('Job %s: after-upload step failed: %s', job.id[:8], e)
                job.error = f'Uploaded, but the share link could not be made: {e}'

    def _encode_supercut(self, job: Job, work_dir: str) -> None:
        from . import supercut as sc
        opts = job.sc_opts
        width, height = opts.size
        total = job.duration or 1.0
        done = 0.0
        pieces, skipped, logs = [], [], []
        reasons: dict[str, str] = {}  # title -> why its line(s) were left out
        for i, seg in enumerate(job.segments):
            if job._cancel:
                raise ff.Cancelled()
            out = os.path.join(work_dir, f'part{i:03d}.mkv')  # mkv: holds the PCM intermediate audio
            try:
                info = ff.probe(seg.media.path)
                if not info.has_video:
                    raise ff.FFmpegError('no video stream')
                if info.duration and seg.start >= info.duration - 0.1:
                    # The subtitle file doesn't match this video (another edition/cut): nothing to encode.
                    raise PastEnd(f'the line is at {seg.start:.0f}s but the video ends at {info.duration:.0f}s '
                                  '(its subtitles are for a different version)')
                audio = ff.default_audio_index(info, self.config.default_language) if info.audio else None
                text = self._supercut_text(seg, opts, work_dir, i, width, height)
                cmd = sc.segment_command(seg.media.path, out, seg.start, seg.duration, info, width, height, audio, text)
                base = done
                proc = ff.FFmpegProcess(cmd, seg.duration, lambda p, b=base, d=seg.duration: setattr(job, 'progress', min(0.99, PIECES_SHARE * (b + p * d) / total)),
                                        log_lines=self.config.ffmpeg_log)
                job._proc = proc
                try:
                    proc.run()
                finally:
                    logs.append(f'--- {i + 1}. {seg.media.title} {seg.start:.2f}-{seg.end:.2f}\n{proc.log_text}')
                _check_piece(out)
                pieces.append(out)
            except ff.Cancelled:
                raise
            except (ff.FFmpegError, OSError) as e:
                log.warning('Supercut %s: skipping %s %.1f-%.1f: %s', job.id[:8], seg.media.title, seg.start, seg.end, e)
                skipped.append(seg.media.title)
                reasons[seg.media.title] = ('its subtitles are for a different version of the video'
                                            if isinstance(e, PastEnd) else 'the video could not be read')
                if os.path.exists(out):
                    os.remove(out)
            done += seg.duration
            job.progress = min(0.99, PIECES_SHARE * done / total)
        job.log = '\n'.join(logs)[-200_000:]
        if not pieces:
            raise ff.FFmpegError('None of the lines could be encoded.', job.log)
        if job._cancel:
            raise ff.Cancelled()
        tmp_out = os.path.join(work_dir, 'out.mp4')
        proc = ff.FFmpegProcess(sc.concat_command(pieces, tmp_out), total,
                                lambda p: setattr(job, 'progress', min(0.99, PIECES_SHARE + (1 - PIECES_SHARE) * p)),
                                log_lines=self.config.ffmpeg_log)
        job._proc = proc
        try:
            proc.run()
        finally:
            job.log = (job.log + '\n--- join\n' + proc.log_text)[-200_000:]
        if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
            raise ff.FFmpegError('Joining the lines failed.', proc.log_text)
        length = ff.probe(tmp_out).duration or total
        name = self.clips.unique_name(f'{job.stem}_{width}x{height}', 'mp4')
        meta = {
            'title': job.title,
            'media_id': '',
            'source': '',
            'start': 0.0,
            'end': round(length, 3),
            'format': 'mp4',
            'resolution': f'{width}x{height}',
            'flags': ['supercut'],
            'supercut': {
                'lines': [{'media_id': seg.media.id, 'title': seg.media.title, 'start': seg.start, 'end': seg.end}
                          for seg in job.segments],
                'skipped': skipped,
            },
            'options': {'subs': opts.subs, 'labels': opts.labels},
        }
        self.clips.add(tmp_out, name, meta, log_text=job.log)
        job.clip_name = name
        job.progress = 1.0
        if skipped:
            n = len(skipped)
            job.error = (f'Skipped {n} line{"s" if n != 1 else ""}: '
                         + '; '.join(f'{t} ({reasons[t]})' for t in sorted(set(skipped))) + '.')

    def _supercut_text(self, seg, opts, work_dir, i, width, height) -> str | None:
        """The .ass for one supercut piece: its subtitle lines and/or the source's title."""
        cues = []
        if opts.subs and seg.media.srt:
            shifted = os.path.join(work_dir, f'part{i:03d}.srt')
            write_shifted_srt(seg.media.srt, -seg.start, shifted)
            cues = [(c.start.total_seconds(), c.end.total_seconds(), clean_cue_text(c.content))
                    for c in srt.parse(read_text(shifted), ignore_errors=True)]
        label = seg.label if opts.labels else ''
        if not cues and not label:
            return None
        path = os.path.join(work_dir, f'part{i:03d}.ass')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(build_ass(cues, width, height, seg.duration, 'clean', 'bottom', label=label))
        return path

    def _text_track(self, media, job, opts, work_dir, width, height, burn, captions) -> str | None:
        """The subtitle file for the burn-in filter: the plain .srt (classic look) or a styled .ass."""
        if not burn and not captions:
            return None
        srt_file = os.path.join(work_dir, 'subs.srt')
        if burn:
            write_shifted_srt(media.srt, opts.sub_offset - job.start, srt_file)
        if not needs_ass(opts.sub_style, opts.top_text, opts.bottom_text):
            return srt_file
        cues = []
        if burn:
            cues = [(s.start.total_seconds(), s.end.total_seconds(), clean_cue_text(s.content))
                    for s in srt.parse(read_text(srt_file), ignore_errors=True)]
        ass_file = os.path.join(work_dir, 'text.ass')
        with open(ass_file, 'w', encoding='utf-8') as f:
            f.write(build_ass(cues, width, height, job.duration, opts.sub_style, opts.sub_position,
                              opts.top_text, opts.bottom_text))
        return ass_file


PIECES_SHARE = 0.8  # of a supercut's progress bar: encoding the pieces; the rest is the join


class PastEnd(ff.FFmpegError):
    """A supercut line that starts after its video ends (subtitles from another cut of the film)."""


def _check_piece(path: str) -> None:
    """A supercut piece must hold real video and audio. ffmpeg can exit 0 after writing only a header (no frames
    reached the encoder), and one such file makes the whole join fail with 'End of file'."""
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise ff.FFmpegError('empty output')
    try:
        info = ff.probe(path)
    except ff.FFmpegError as e:
        raise ff.FFmpegError(f'unreadable piece: {e}') from e
    if not info.has_video or not info.audio or not info.duration or info.duration < 0.02:
        raise ff.FFmpegError('no frames were encoded')


# ----- size targets (Discord upload limits) -----------------------------------------------------

TARGET_MARGIN = 0.95  # aim 5% under the limit: container overhead, and Discord counts MB loosely
MAX_SIZE_ATTEMPTS = 4
MIN_BPP = 0.045  # below this many bits per pixel per frame H.264 turns to mush: lower the resolution instead
GIF_BYTES_PER_PIXEL = 0.3
HEIGHTS = (2160, 1440, 1080, 720, 540, 480, 360, 270, 240)


def plan_for_target(opts: ff.ClipOptions, info: ff.MediaInfo, duration: float, target_bytes: int,
                    default_gif_fps: int = 15) -> ff.ClipOptions:
    """First-attempt settings to fit `target_bytes`: MP4 bitrate (and resolution), or GIF as chosen."""
    from dataclasses import replace
    duration = max(duration, 0.5)
    if opts.format == 'gif':
        # Rough GIF size: ~0.25-0.3 bytes per pixel per frame (measured on film, bayer dither). Start a bit under
        # it; shrink_for_target corrects from the real size if it's still over.
        w, h = ff.scaled_size(info, opts.scale) if opts.scale < 1.0 else (info.width, info.height)
        estimate = GIF_BYTES_PER_PIXEL * (w or 0) * (h or 0) * default_gif_fps * duration
        if estimate > target_bytes:
            return replace(opts, scale=opts.scale * (target_bytes * 0.85 / estimate) ** 0.5)
        return opts
    if opts.format != 'mp4':
        return opts
    has_audio = bool(info.audio) and not opts.silent
    total_kbps = target_bytes * 8 / duration / 1000 * 0.97
    audio = 0
    if has_audio:
        audio = 128 if total_kbps > 600 else 96 if total_kbps > 250 else 64
    video_kbps = int(total_kbps - audio)
    if video_kbps < 60:
        raise ValueError(f'{duration:.0f}s is too long to fit in {opts.target_mb} MB. '
                         f'Shorten the clip or pick a bigger limit.')
    fps = info.fps or 24
    scale = opts.scale
    w, h = ff.scaled_size(info, scale) if scale < 1.0 else (info.width, info.height)
    if w and h and video_kbps * 1000 / (w * h * fps) < MIN_BPP:
        for target_h in HEIGHTS:
            if target_h >= h:
                continue
            tw = target_h * w / h
            if video_kbps * 1000 / (tw * target_h * fps) >= MIN_BPP or target_h == HEIGHTS[-1]:
                scale = min(scale, target_h / info.height)
                break
    return replace(opts, video_kbps=video_kbps, audio_kbps=audio or opts.audio_kbps, scale=scale)


def shrink_for_target(opts: ff.ClipOptions, info: ff.MediaInfo, duration: float, target_bytes: int,
                      actual_bytes: int, default_gif_fps: int) -> ff.ClipOptions:
    """Settings for another attempt after a file came out `actual_bytes` (over `target_bytes`)."""
    from dataclasses import replace
    ratio = target_bytes / actual_bytes
    if opts.format == 'mp4':
        return replace(opts, video_kbps=max(50, int(opts.video_kbps * ratio * 0.92)))
    # GIF: size scales roughly with pixels x frames. Trim the frame rate a little, the rest from the size.
    fps = opts.gif_fps or default_gif_fps
    new_fps = max(8, int(fps * 0.85)) if ratio < 0.8 else fps
    area = ratio * 0.9 * fps / new_fps
    scale = opts.scale * max(0.3, min(0.95, area ** 0.5))
    if info.width and info.width * scale < 120:
        raise ff.FFmpegError(f'Could not get the GIF under {opts.target_mb} MB without making it tiny. '
                             'Shorten it, or use MP4.')
    return replace(opts, scale=scale, gif_fps=new_fps)


def write_shifted_srt(src_path: str, shift_sec: float, dest_path: str) -> None:
    """Copy an SRT with all timestamps shifted (clip output starts at 0 after the input seek)."""
    subs = list(srt.parse(read_text(src_path), ignore_errors=True))
    delta = timedelta(seconds=shift_sec)
    zero = timedelta(0)
    kept = []
    for sub in subs:
        sub.start = max(zero, sub.start + delta)
        sub.end = max(zero, sub.end + delta)
        if sub.end > zero:
            kept.append(sub)
    with open(dest_path, 'w', encoding='utf-8') as f:
        f.write(srt.compose(kept))
