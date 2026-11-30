"""Optional Bazarr integration: fetch, replace and re-time subtitle files.

JClipper never writes to the library; Bazarr owns the subtitle files next to the videos:
- fetch:  download subtitles (missing ones, or replacing a bad file, e.g. a wrong edition);
- sync:   have Bazarr re-time the real .srt against the video's audio (its own ffsubsync).

Bazarr identifies media by Radarr/Sonarr IDs, so JClipper matches its own file paths against the
paths Bazarr reports (translated with BAZARR_PATH_MAP when the containers mount the library at
different paths). Downloads run in the background; Bazarr saves the .srt next to the video,
which JClipper then picks up like any external subtitle file.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .library import parse_cues
from .subtitles import Task

log = logging.getLogger('jclipper.bazarr')

INDEX_TTL = 900
LIST_TIMEOUT = 60
SEARCH_TIMEOUT = 300  # providers are queried live when listing candidates
WAIT_LIMIT = 2 * 3600  # Whisper transcriptions of a full movie can take a long time
POLL_SECONDS = 5
SYNC_WAIT_LIMIT = 3600


def timing_shift(old: list, new: list) -> float | None:
    """Median start-time change between two versions of the same subtitles (None if they don't line up)."""
    if not old or len(old) != len(new):
        return None
    deltas = sorted(n[0] - o[0] for o, n in zip(old, new))
    return round(deltas[len(deltas) // 2], 2)


class BazarrError(RuntimeError):
    pass


class BazarrTimeout(BazarrError):
    pass


class Bazarr:
    def __init__(self, config, library, subtitles):
        self.config = config
        self.library = library
        self.subtitles = subtitles
        self._lock = threading.Lock()
        self._movies: dict[str, int] = {}
        self._movies_at = 0.0
        self._series: dict[str, int] = {}
        self._series_at = 0.0
        self._episodes: dict[int, tuple[float, dict[str, int]]] = {}
        self._profiles: dict[tuple[str, int], int | None] = {}  # Bazarr language profile per movie/series
        self._sync_tasks: dict[str, Task] = {}

    @property
    def enabled(self) -> bool:
        return self.config.bazarr_enabled

    # ----- HTTP -------------------------------------------------------------------

    def _request(self, method: str, path: str, params=None, timeout: float = LIST_TIMEOUT):
        url = f'{self.config.bazarr_url}/api/{path}'
        if params:
            url += '?' + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(url, method=method, headers={
            'X-API-KEY': self.config.bazarr_api_key, 'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode('utf-8', 'replace').strip().strip('"')[:200]
            if e.code == 401:
                raise BazarrError('Bazarr rejected the API key (BAZARR_API_KEY).') from e
            raise BazarrError(f'Bazarr returned {e.code}' + (f': {detail}' if detail else '')) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, 'reason', e)
            if isinstance(e, TimeoutError) or isinstance(reason, TimeoutError) or 'timed out' in str(reason):
                raise BazarrTimeout(f'Bazarr did not answer within {int(timeout)}s') from e
            raise BazarrError(f'Could not reach Bazarr at {self.config.bazarr_url}: {reason}') from e
        if not body:
            return None
        try:
            return json.loads(body)
        except ValueError as e:
            raise BazarrError('Bazarr sent an unexpected response.') from e

    # ----- path matching ------------------------------------------------------------

    def remote_path(self, local: str) -> str:
        """The inverse of local_path: how Bazarr sees one of our paths."""
        for prefix, mapped in self.config.bazarr_path_map:
            if local == mapped or local.startswith(mapped + '/'):
                return prefix + local[len(mapped):]
        return local

    def local_path(self, remote: str) -> str:
        remote = remote or ''
        for prefix, local in self.config.bazarr_path_map:
            if remote == prefix or remote.startswith(prefix + '/'):
                return local + remote[len(prefix):]
        return remote

    @staticmethod
    def _key(path: str) -> str:
        return os.path.normcase(os.path.normpath(path))

    def _movie_index(self, refresh: bool = False) -> dict[str, int]:
        with self._lock:
            if self._movies and not refresh and time.time() - self._movies_at < INDEX_TTL:
                return self._movies
        data = self._request('GET', 'movies', {'start': 0, 'length': -1}) or {}
        rows = [m for m in data.get('data', []) if m.get('path') and m.get('radarrId')]
        index = {self._key(self.local_path(m['path'])): m['radarrId'] for m in rows}
        with self._lock:
            self._movies, self._movies_at = index, time.time()
            self._profiles.update({('movie', m['radarrId']): m.get('profileId') for m in rows})
        return index

    def _series_index(self, refresh: bool = False) -> dict[str, int]:
        with self._lock:
            if self._series and not refresh and time.time() - self._series_at < INDEX_TTL:
                return self._series
        data = self._request('GET', 'series', {'start': 0, 'length': -1}) or {}
        rows = [s for s in data.get('data', []) if s.get('path') and s.get('sonarrSeriesId')]
        index = {self._key(self.local_path(s['path'])): s['sonarrSeriesId'] for s in rows}
        with self._lock:
            self._series, self._series_at = index, time.time()
            self._profiles.update({('series', s['sonarrSeriesId']): s.get('profileId') for s in rows})
        return index

    def _episode_index(self, series_id: int, refresh: bool = False) -> dict[str, int]:
        with self._lock:
            cached = self._episodes.get(series_id)
            if cached and not refresh and time.time() - cached[0] < INDEX_TTL:
                return cached[1]
        data = self._request('GET', 'episodes', {'seriesid[]': series_id}) or {}
        index = {self._key(self.local_path(e.get('path', ''))): e['sonarrEpisodeId']
                 for e in data.get('data', []) if e.get('path') and e.get('sonarrEpisodeId')}
        with self._lock:
            self._episodes[series_id] = (time.time(), index)
        return index

    def lookup(self, media) -> dict:
        """Bazarr IDs for a video. Raises BazarrError if Bazarr doesn't manage it."""
        key = self._key(media.path)
        if media.kind == 'movie':
            for refresh in (False, True):
                radarr_id = self._movie_index(refresh).get(key)
                if radarr_id:
                    return {'radarrid': radarr_id}
            raise BazarrError("Bazarr doesn't manage this movie (it isn't in Radarr, or the paths differ: see BAZARR_PATH_MAP).")
        show = self.library.show(media.show_id)
        show_key = self._key(show.path) if show else ''
        for refresh in (False, True):
            series_id = self._series_index(refresh).get(show_key)
            if series_id:
                episode_id = self._episode_index(series_id, refresh).get(key)
                if episode_id:
                    return {'seriesid': series_id, 'episodeid': episode_id}
        raise BazarrError("Bazarr doesn't manage this episode (it isn't in Sonarr, or the paths differ: see BAZARR_PATH_MAP).")

    # ----- downloads ------------------------------------------------------------------
    #
    # Bazarr's automatic search ("PATCH .../subtitles") only keeps candidates above its minimum
    # score, and treats WhisperAI as a fallback that is off by default. A Whisper transcription
    # typically scores ~33%, so it never wins there. Instead we do what Bazarr's "Manual search"
    # dialog does: list every provider's candidates, pick one (BAZARR_PROVIDER, e.g. whisperai,
    # or the best-scoring one), and download exactly that. Both calls only queue a Bazarr job, so
    # we then follow the job and watch for the .srt to appear next to the video.

    def pick_candidate(self, candidates: list[dict]) -> dict | None:
        lang = self.config.default_language
        usable = [c for c in candidates
                  if (c.get('language') or '').split(':')[0] == lang and str(c.get('forced')) != 'True' and c.get('subtitle')]
        preferred = self.config.bazarr_provider
        if preferred:
            usable = [c for c in usable if c.get('provider') == preferred]
        # Prefer non-HI, then the score Bazarr gave it.
        usable.sort(key=lambda c: (str(c.get('hearing_impaired')) == 'True', -(c.get('score') or 0)))
        return usable[0] if usable else None

    def _jobs(self) -> list[dict]:
        try:
            data = self._request('GET', 'system/jobs')
        except BazarrError:
            return []
        jobs = data.get('data', data) if isinstance(data, dict) else data
        return jobs if isinstance(jobs, list) else []

    @staticmethod
    def _srt_state(media) -> tuple | None:
        """Identity of the video's external subtitle file (path + mtime), to notice when it's replaced."""
        if media.sub_state != 'external' or not media.srt:
            return None
        try:
            return media.srt, os.stat(media.srt).st_mtime_ns
        except OSError:
            return None

    def _new_srt(self, media, before) -> bool:
        """True once a different (or rewritten) external .srt is in place."""
        found = self.library.refresh_external(media)
        if not found or self._srt_state(media) == before:
            return False
        self.library.subtitles_changed(media)  # same path rewritten: refresh_external doesn't notice
        return True

    def fetch(self, media) -> Task:
        """Ask Bazarr to download subtitles for a video (new, or replacing the current file), in the background."""
        with self.subtitles._lock:
            current = self.subtitles.tasks.get(media.id)
            if current and current.kind == 'bazarr' and current.state in ('queued', 'running'):
                return current
            task = Task('bazarr')
            self.subtitles.tasks[media.id] = task
        threading.Thread(target=self._run, args=(media, task), name=f'bazarr-{media.id[:8]}', daemon=True).start()
        return task

    def _run(self, media, task: Task) -> None:
        task.state = 'running'
        lang = self.config.default_language.upper()
        try:
            ids = self.lookup(media)
            kind = 'movies' if media.kind == 'movie' else 'episodes'
            owner = ('movie', ids['radarrid']) if kind == 'movies' else ('series', ids['seriesid'])
            if self._profiles.get(owner, 0) is None:
                # Bazarr's manual search crashes (HTTP 500) without a language profile.
                what = 'movie' if kind == 'movies' else 'show'
                raise BazarrError(f"This {what} has no language profile in Bazarr, so Bazarr won't search for it. "
                                  f"Assign one in Bazarr ({'Movies' if kind == 'movies' else 'Series'} → Edit → "
                                  "Languages Profile), then try again.")
            task.message = 'Asking Bazarr for candidates…'
            search = {'radarrid': ids['radarrid']} if kind == 'movies' else {'episodeid': ids['episodeid']}
            found = self._request('GET', f'providers/{kind}', search, timeout=SEARCH_TIMEOUT) or {}
            candidates = found.get('data', []) if isinstance(found, dict) else found
            pick = self.pick_candidate(candidates or [])
            if not pick:
                which = f' from {self.config.bazarr_provider}' if self.config.bazarr_provider else ''
                raise BazarrError(f"Bazarr's providers offered no {lang} subtitles{which} for this video.")
            provider = pick['provider']
            log.info('Bazarr: downloading %s subtitles for %s from %s (score %s)', lang, media.title, provider, pick.get('score'))

            before = self._srt_state(media)
            last_job = max((j.get('job_id') or 0 for j in self._jobs()), default=0)
            self._request('POST', f'providers/{kind}', dict(
                ids, hi='False', forced='False', original_format='False', provider=provider, subtitle=pick['subtitle']))
            task.message = ('Whisper is transcribing the audio' if provider == 'whisperai'
                            else f'Downloading from {provider}')

            deadline = time.time() + WAIT_LIMIT
            while time.time() < deadline:
                if self._new_srt(media, before):
                    task.state, task.progress = 'done', 1.0
                    log.info('Bazarr saved subtitles for %s (%s)', media.title, provider)
                    return
                ours = [j for j in self._jobs() if (j.get('job_id') or 0) > last_job
                        and str(j.get('job_name', '')).startswith('Manually downloading')]
                job = max(ours, key=lambda j: j.get('job_id') or 0) if ours else None
                if job and job.get('status') in ('completed', 'failed'):
                    time.sleep(2)  # the file can land a moment after the job is marked done
                    if self._new_srt(media, before):
                        continue
                    raise BazarrError(f'{provider} finished without saving {lang} subtitles. Check Bazarr\'s logs.')
                if job and job.get('status') == 'pending':
                    task.message = 'Waiting in Bazarr\'s queue'
                elif job:
                    task.message = ('Whisper is transcribing the audio' if provider == 'whisperai'
                                    else f'Downloading from {provider}')
                time.sleep(POLL_SECONDS)
            raise BazarrError('Bazarr is still working on it. The subtitles will appear here once Bazarr saves them.')
        except BazarrTimeout as e:
            task.state, task.error = 'error', f'Bazarr took too long to answer ({e}).'
            log.warning('Bazarr fetch timed out for %s: %s', media.title, e)
        except BazarrError as e:
            task.state, task.error = 'error', str(e)
            log.warning('Bazarr fetch failed for %s: %s', media.title, e)
        except Exception as e:
            task.state, task.error = 'error', f'Unexpected error: {e}'
            log.exception('Bazarr fetch crashed for %s', media.title)
        finally:
            task.finished = time.time()


    # ----- re-timing the real file (Bazarr's sync) ------------------------------------------------

    def sync_task(self, media) -> Task | None:
        with self._lock:
            return self._sync_tasks.get(media.id)

    def sync(self, media, audio_index: int = 0) -> Task:
        """Ask Bazarr to re-time the video's .srt against its audio track, in the background."""
        if self._srt_state(media) is None:
            raise BazarrError('Only subtitle files next to the video can be re-timed by Bazarr.')
        with self._lock:
            current = self._sync_tasks.get(media.id)
            if current and current.state in ('queued', 'running'):
                return current
            task = Task('bazarr-sync')
            task.state, task.message = 'running', 'Asking Bazarr to re-time the subtitle file…'
            self._sync_tasks[media.id] = task
        threading.Thread(target=self._run_sync, args=(media, task, audio_index), name=f'bazarr-sync-{media.id[:8]}',
                         daemon=True).start()
        return task

    def _run_sync(self, media, task: Task, audio_index: int) -> None:
        try:
            ids = self.lookup(media)
            before = self._srt_state(media)
            old_times = [(c.start, c.end) for c in parse_cues(media.srt)]
            remote = self.remote_path(media.srt)
            name = os.path.basename(media.srt).lower()
            hi = any(f'.{tag}.' in name for tag in ('hi', 'sdh', 'cc'))
            last_job = max((j.get('job_id') or 0 for j in self._jobs()), default=0)
            self._request('PATCH', 'subtitles', {
                'action': 'sync', 'language': self.config.default_language, 'path': remote,
                'type': 'movie' if media.kind == 'movie' else 'episode',
                'id': ids['radarrid'] if media.kind == 'movie' else ids['episodeid'],
                'reference': f'a:{audio_index}', 'forced': 'False', 'hi': str(hi)})
            task.message = 'Bazarr is matching the subtitles to the audio (it reads the whole video)'
            log.info('Bazarr: syncing %s', remote)
            deadline = time.time() + SYNC_WAIT_LIMIT
            while time.time() < deadline:
                ours = [j for j in self._jobs() if (j.get('job_id') or 0) > last_job
                        and remote in str(j.get('job_name', ''))]
                job = max(ours, key=lambda j: j.get('job_id') or 0) if ours else None
                if job and job.get('status') == 'pending':
                    task.message = "Waiting in Bazarr's queue"
                elif job and job.get('status') in ('completed', 'failed'):
                    time.sleep(1)
                    # Bazarr rewrites the file even when its quality checks reject the sync, so compare
                    # the actual timings rather than the file's modification time.
                    shift = timing_shift(old_times, [(c.start, c.end) for c in parse_cues(media.srt)])
                    if self._srt_state(media) != before:
                        self.library.subtitles_changed(media)
                    if shift is None or abs(shift) >= 0.05:
                        task.state, task.progress = 'done', 1.0
                        task.message = ('Bazarr re-timed the subtitle file.' if shift is None else
                                        f'Bazarr re-timed the subtitle file (lines moved {shift:+.2f}s on average).')
                        log.info('Bazarr synced %s (median shift %s)', remote, shift)
                        return
                    raise BazarrError("Bazarr ran its sync but the timing didn't change: either the file already "
                                      "matched, or Bazarr's quality checks rejected the result. Subtitles that drift "
                                      "or miss lines are usually for a different edition; re-fetch them instead.")
                elif job:
                    task.message = 'Bazarr is matching the subtitles to the audio (it reads the whole video)'
                time.sleep(POLL_SECONDS)
            raise BazarrError('Bazarr is still syncing. The new timing will be used once it finishes.')
        except BazarrTimeout as e:
            task.state, task.error = 'error', f'Bazarr took too long to answer ({e}).'
        except BazarrError as e:
            task.state, task.error = 'error', str(e)
            log.warning('Bazarr sync failed for %s: %s', media.title, e)
        except Exception as e:
            task.state, task.error = 'error', f'Unexpected error: {e}'
            log.exception('Bazarr sync crashed for %s', media.title)
        finally:
            task.finished = time.time()
