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
from .library import Media, read_text
from .names import build_clip_basename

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
    created: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0
    _proc: ff.FFmpegProcess | None = None
    _cancel: bool = False

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def eta(self) -> float | None:
        if self.state != RUNNING or self.progress < 0.03 or not self.started:
            return None
        elapsed = time.time() - self.started
        return max(0.0, elapsed / self.progress - elapsed)

    def to_dict(self) -> dict:
        return {
            'id': self.id,
            'state': self.state,
            'progress': round(self.progress * 100, 1),
            'eta': round(self.eta) if self.eta is not None else None,
            'error': self.error,
            'clip': self.clip_name or None,
            'log': self.log if self.state == FAILED else '',
        }


class JobManager:
    def __init__(self, config, clips):
        self.config = config
        self.clips = clips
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

    def submit(self, media: Media, start: float, end: float, opts: ff.ClipOptions) -> Job:
        job = Job(id=uuid.uuid4().hex, media=media, start=start, end=end, opts=opts)
        with self._lock:
            self._prune()
            self._jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), name=f'job-{job.id[:8]}', daemon=True).start()
        log.info('Job %s queued: %s %s-%s %s', job.id[:8], media.title, start, end, opts.format)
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
                self._encode(job, work_dir)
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

    def _encode(self, job: Job, work_dir: str) -> None:
        media, opts = job.media, job.opts
        info = ff.probe(media.path)
        if opts.format in ff.VIDEO_FORMATS and not info.has_video:
            raise ff.FFmpegError('The source has no video stream.')
        if opts.format in ff.AUDIO_FORMATS and not info.audio:
            raise ff.FFmpegError('The source has no audio stream.')

        subtitle_file = None
        if opts.burn_subs and opts.format in ff.VIDEO_FORMATS and media.srt:
            subtitle_file = os.path.join(work_dir, 'subs.srt')
            write_shifted_srt(media.srt, opts.sub_offset - job.start, subtitle_file)

        width = height = None
        if opts.format in ff.VIDEO_FORMATS:
            width, height = ff.scaled_size(info, opts.scale) if opts.scale < 1.0 else (info.width, info.height)
        flags = []
        if opts.silent and opts.format == 'mp4':
            flags.append('silent')
        if subtitle_file:
            flags.append('subs')
        stem = build_clip_basename(media.clip_title, job.start, job.end, width, height, flags)
        tmp_out = os.path.join(work_dir, f'out.{opts.format}')
        cmd = ff.build_clip_command(media.path, tmp_out, job.start, job.duration, info, opts,
                                    subtitle_file=subtitle_file, gif_fps=self.config.gif_fps)

        def on_progress(p):
            job.progress = p

        proc = ff.FFmpegProcess(cmd, job.duration, on_progress, log_lines=self.config.ffmpeg_log)
        job._proc = proc
        if job._cancel:
            raise ff.Cancelled()
        try:
            proc.run()
        finally:
            job.log = proc.log_text
        if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
            raise ff.FFmpegError('FFmpeg finished but produced an empty file.', job.log)
        if opts.format == 'mp4' and not opts.silent and info.audio:
            out_info = ff.probe(tmp_out)
            if not out_info.audio:
                raise ff.FFmpegError('Encoded clip is missing its audio track.', job.log)

        name = self.clips.unique_name(stem, opts.format)
        meta = {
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
                'preset': opts.preset, 'silent': opts.silent, 'burn_subs': bool(subtitle_file),
            },
        }
        self.clips.add(tmp_out, name, meta, log_text=job.log)
        job.clip_name = name
        job.progress = 1.0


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
