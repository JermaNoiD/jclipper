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
DOWNLOAD_TIMEOUT = 600  # Bazarr searches every provider before answering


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
        index = {self._key(self.local_path(m.get('path', ''))): m['radarrId']
                 for m in data.get('data', []) if m.get('path') and m.get('radarrId')}
        with self._lock:
            self._movies, self._movies_at = index, time.time()
        return index

    def _series_index(self, refresh: bool = False) -> dict[str, int]:
        with self._lock:
            if self._series and not refresh and time.time() - self._series_at < INDEX_TTL:
                return self._series
        data = self._request('GET', 'series', {'start': 0, 'length': -1}) or {}
        index = {self._key(self.local_path(s.get('path', ''))): s['sonarrSeriesId']
                 for s in data.get('data', []) if s.get('path') and s.get('sonarrSeriesId')}
        with self._lock:
            self._series, self._series_at = index, time.time()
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

    def fetch(self, media) -> Task:
        """Ask Bazarr to download subtitles for a video, in the background."""
        with self.subtitles._lock:
            current = self.subtitles.tasks.get(media.id)
            if current and current.state in ('queued', 'running'):
                return current
            task = Task('bazarr')
            self.subtitles.tasks[media.id] = task
        threading.Thread(target=self._run, args=(media, task), name=f'bazarr-{media.id[:8]}', daemon=True).start()
        return task

    def _run(self, media, task: Task) -> None:
        task.state = 'running'
        try:
            ids = self.lookup(media)
            params = dict(ids, language=self.config.default_language, forced='False', hi='False')
            endpoint = 'movies/subtitles' if media.kind == 'movie' else 'episodes/subtitles'
            log.info('Asking Bazarr for %s subtitles: %s', self.config.default_language, media.title)
            try:
                self._request('PATCH', endpoint, params, timeout=DOWNLOAD_TIMEOUT)
            except BazarrTimeout as e:
                # Bazarr keeps going after we stop waiting (WhisperAI transcriptions can take a long time);
                # opening the video later re-checks its folder and picks the .srt up.
                raise BazarrError('Bazarr is still working on it (transcription providers like WhisperAI can take a '
                                  'long time). The subtitles will appear here once Bazarr saves them.') from e
            if not self.library.refresh_external(media):
                raise BazarrError(f"Bazarr couldn't find {self.config.default_language.upper()} subtitles for this video. "
                                  'Check its providers and language profile, or try again later.')
            task.state, task.progress = 'done', 1.0
            log.info('Bazarr downloaded subtitles for %s', media.title)
        except BazarrError as e:
            task.state, task.error = 'error', str(e)
            log.warning('Bazarr fetch failed for %s: %s', media.title, e)
        except Exception as e:
            task.state, task.error = 'error', f'Unexpected error: {e}'
            log.exception('Bazarr fetch crashed for %s', media.title)
        finally:
            task.finished = time.time()
