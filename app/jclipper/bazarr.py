"""Optional Bazarr integration: fetch subtitles for videos that have none.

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

from .subtitles import Task

log = logging.getLogger('jclipper.bazarr')

INDEX_TTL = 900
LIST_TIMEOUT = 60
SEARCH_TIMEOUT = 300  # providers are queried live when listing candidates
WAIT_LIMIT = 2 * 3600  # Whisper transcriptions of a full movie can take a long time
POLL_SECONDS = 5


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

    def fetch(self, media) -> Task:
        """Ask Bazarr to download subtitles for a video, in the background."""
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

            last_job = max((j.get('job_id') or 0 for j in self._jobs()), default=0)
            self._request('POST', f'providers/{kind}', dict(
                ids, hi='False', forced='False', original_format='False', provider=provider, subtitle=pick['subtitle']))
            task.message = ('Whisper is transcribing the audio' if provider == 'whisperai'
                            else f'Downloading from {provider}')

            deadline = time.time() + WAIT_LIMIT
            while time.time() < deadline:
                if self.library.refresh_external(media):
                    task.state, task.progress = 'done', 1.0
                    log.info('Bazarr saved subtitles for %s (%s)', media.title, provider)
                    return
                ours = [j for j in self._jobs() if (j.get('job_id') or 0) > last_job
                        and str(j.get('job_name', '')).startswith('Manually downloading')]
                job = max(ours, key=lambda j: j.get('job_id') or 0) if ours else None
                if job and job.get('status') in ('completed', 'failed'):
                    time.sleep(2)  # the file can land a moment after the job is marked done
                    if self.library.refresh_external(media):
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
