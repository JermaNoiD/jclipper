"""Embedded subtitles: find text tracks inside videos and extract them on demand.

Videos without an external .srt are checked once in the background after each scan (ffprobe
reads only the container header). Results are cached in OUTPUT_DIR/.jclipper/subtitle_tracks.json
keyed by path + size + mtime, so rescans are instant.

Extraction happens only when a video is opened (or explicitly requested): ffmpeg has to read the
whole file because subtitle packets are spread across it. The extracted .srt is cached in
OUTPUT_DIR/.jclipper/subs/ and then simply becomes the video's subtitle file (media.srt), so
search, selection, the editor and burn-in all work unchanged. The library itself is never written to.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any

from . import media as ff

log = logging.getLogger('jclipper.subtitles')

SAVE_EVERY = 50


def _signature(path: str) -> str | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f'{st.st_size}:{int(st.st_mtime)}'


class Task:
    """Progress of one extraction or Bazarr download, polled by the UI."""

    def __init__(self, kind: str):
        self.kind = kind  # 'extract' | 'bazarr' | 'bazarr-sync' | 'quicksync'
        self.state = 'queued'  # queued | running | done | error
        self.progress: float | None = None
        self.error = ''
        self.message = ''
        self.result: dict | None = None
        self.started = time.time()
        self.finished: float | None = None

    def to_dict(self) -> dict:
        return {'kind': self.kind, 'state': self.state, 'progress': self.progress, 'error': self.error,
                'message': self.message, 'result': self.result, 'elapsed': round((self.finished or time.time()) - self.started, 1)}


class SubtitleService:
    def __init__(self, config, library):
        self.config = config
        self.library = library
        self.cache_dir = os.path.join(config.meta_dir, 'subs')
        self._tracks_path = os.path.join(config.meta_dir, 'subtitle_tracks.json')
        self._lock = threading.RLock()
        self._tracks: dict[str, dict] = self._load_tracks()
        self._dirty = 0
        self.tasks: dict[str, Task] = {}
        self._queue: OrderedDict[str, Any] = OrderedDict()
        self._queue_cv = threading.Condition(self._lock)
        self._worker: threading.Thread | None = None
        self._probe_thread: threading.Thread | None = None
        self._probe_rerun = False
        self.probe_total = 0
        self.probe_done = 0
        os.makedirs(self.cache_dir, exist_ok=True)
        library.on_scanned.append(self.after_scan)

    # ----- track cache ------------------------------------------------------------

    def _load_tracks(self) -> dict:
        try:
            with open(self._tracks_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_tracks(self) -> None:
        with self._lock:
            data = dict(self._tracks)
            self._dirty = 0
        tmp = self._tracks_path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f)
            os.replace(tmp, self._tracks_path)
        except OSError as e:
            log.warning('Could not save subtitle track cache: %s', e)

    def _cached_tracks(self, media) -> list[ff.SubtitleTrack] | None:
        sig = _signature(media.path)
        with self._lock:
            entry = self._tracks.get(media.path)
        if not entry or entry.get('sig') != sig:
            return None
        return [ff.SubtitleTrack(**t) for t in entry.get('tracks', [])]

    def extracted_path(self, media, track: dict | None = None) -> str | None:
        track = track or media.track
        sig = _signature(media.path)
        if track is None or sig is None:
            return None
        key = hashlib.sha1(f'{sig}:{track["index"]}:{self.config.default_language}'.encode()).hexdigest()[:10]
        return os.path.join(self.cache_dir, f'{media.id}-{key}.srt')

    def _apply(self, media, tracks: list[ff.SubtitleTrack]) -> None:
        """Set a video's subtitle state from its embedded tracks (external .srt always wins)."""
        if media.sub_state == 'external' and media.srt:
            return
        state, track = ff.pick_subtitle_track(tracks, self.config.default_language)
        media.sub_state = state
        media.track = track.to_dict() if track else None
        path = self.extracted_path(media) if track else None
        media.srt = path if path and os.path.exists(path) else None

    def check(self, media) -> str:
        """Make sure one video's subtitle state is known (probes synchronously if needed)."""
        if media.sub_state != 'unknown':
            return media.sub_state
        tracks = self._cached_tracks(media)
        if tracks is None:
            try:
                tracks = ff.probe_subtitle_tracks(media.path)
            except ff.FFmpegError as e:
                log.warning('Subtitle probe failed for %s: %s', media.path, e)
                tracks = []
            self._remember(media, tracks)
        had = media.srt
        self._apply(media, tracks)
        if media.srt and media.srt != had:
            self.library.subtitles_changed(media)  # an earlier extraction is usable again
        return media.sub_state

    def _remember(self, media, tracks: list[ff.SubtitleTrack]) -> None:
        with self._lock:
            self._tracks[media.path] = {'sig': _signature(media.path), 'tracks': [t.to_dict() for t in tracks]}
            self._dirty += 1
            save = self._dirty >= SAVE_EVERY
        if save:
            self._save_tracks()

    # ----- after each scan: apply the cache, then check the rest in the background ----------

    def after_scan(self, library=None) -> None:
        pending = []
        for m in self.library.all_media():
            if m.sub_state == 'external':
                continue
            tracks = self._cached_tracks(m)
            if tracks is None:
                pending.append(m)
            else:
                self._apply(m, tracks)
        self.start_probe(pending)

    def start_probe(self, pending) -> None:
        with self._lock:
            self.probe_total, self.probe_done = len(pending), 0
            if not pending:
                return
            if self._probe_thread and self._probe_thread.is_alive():
                self._probe_rerun = True  # a scan finished mid-probe: pick up the new objects afterwards
                return

        def run():
            t0 = time.time()
            for m in pending:
                if m.sub_state == 'unknown':
                    self.check(m)
                with self._lock:
                    self.probe_done += 1
            self._save_tracks()
            log.info('Checked %d videos for embedded subtitles in %.0fs', len(pending), time.time() - t0)
            with self._lock:
                rerun, self._probe_rerun = self._probe_rerun, False
            if rerun:
                self.after_scan()

        self._probe_thread = threading.Thread(target=run, name='subtitle-probe', daemon=True)
        self._probe_thread.start()

    @property
    def probing(self) -> bool:
        return bool(self._probe_thread and self._probe_thread.is_alive())

    # ----- extraction queue -------------------------------------------------------------

    def task(self, media) -> Task | None:
        with self._lock:
            return self.tasks.get(media.id)

    def extract(self, media) -> Task:
        """Queue extraction of a video's embedded track (no-op if already extracted/queued)."""
        with self._lock:
            current = self.tasks.get(media.id)
            if current and current.state in ('queued', 'running'):
                return current
            task = Task('extract')
            if media.has_srt:
                task.state, task.progress, task.finished = 'done', 1.0, time.time()
                self.tasks[media.id] = task
                return task
            self.tasks[media.id] = task
            self._queue[media.id] = media
            self._ensure_worker()
            self._queue_cv.notify()
            return task

    def queue_position(self, media) -> int:
        with self._lock:
            ids = list(self._queue)
            return ids.index(media.id) + 1 if media.id in ids else 0

    def _ensure_worker(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._work, name='subtitle-extract', daemon=True)
        self._worker.start()

    def _work(self) -> None:
        while True:
            with self._queue_cv:
                while not self._queue:
                    self._queue_cv.wait()
                media_id, media = self._queue.popitem(last=False)
                task = self.tasks.get(media_id)
            if task is None:
                continue
            task.state = 'running'
            try:
                self._extract(media, task)
                task.state, task.progress = 'done', 1.0
            except Exception as e:  # report every failure to the UI rather than dying
                task.state = 'error'
                task.error = str(e) if isinstance(e, ff.FFmpegError) else f'Unexpected error: {e}'
                log.warning('Subtitle extraction failed for %s: %s', media.path, e)
            finally:
                task.finished = time.time()

    def _extract(self, media, task: Task) -> None:
        if self.check(media) != 'embedded' or not media.track:
            raise ff.FFmpegError('This video has no embedded text subtitles in your language.')
        dest = self.extracted_path(media)
        if dest is None:
            raise ff.FFmpegError('The video file is no longer readable.')
        tmp = dest + '.tmp'
        try:
            duration = ff.probe(media.path).duration
        except ff.FFmpegError:
            duration = 0
        task.progress = 0.0 if duration else None

        def on_progress(p):
            task.progress = p

        t0 = time.time()
        proc = ff.FFmpegProcess(ff.extract_subtitle_command(media.path, media.track['index'], tmp),
                                duration, on_progress=on_progress)
        try:
            proc.run()
            if not os.path.exists(tmp) or os.path.getsize(tmp) < 10:
                raise ff.FFmpegError('The embedded subtitle track is empty.')
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        # Drop older extractions of this video (file replaced or different track chosen).
        for name in os.listdir(self.cache_dir):
            if name.startswith(media.id + '-') and os.path.join(self.cache_dir, name) != dest:
                try:
                    os.remove(os.path.join(self.cache_dir, name))
                except OSError:
                    pass
        media.srt = dest
        if not self.library.cues(media):
            media.srt = None
            os.remove(dest)
            raise ff.FFmpegError('The embedded subtitle track has no readable lines.')
        log.info('Extracted subtitles for %s (track %s) in %.0fs', media.title, media.track['index'], time.time() - t0)
        self.library.subtitles_changed(media)

    # ----- reporting -------------------------------------------------------------------

    def status(self, media, bazarr_enabled: bool = False) -> dict:
        task = self.task(media)
        data = {
            'id': media.id, 'state': media.sub_state, 'ready': media.has_srt, 'available': media.available,
            'track': ff.SubtitleTrack(**media.track).label if media.track else None,
            'task': task.to_dict() if task else None,
            'queue_position': self.queue_position(media),
            'bazarr': bazarr_enabled and not media.available,
        }
        return data
