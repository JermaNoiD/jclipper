"""Embedded subtitle tracks, the year filter and the Bazarr integration."""
import json
import os

import pytest

from conftest import needs_ffmpeg, wait_for
from jclipper import media as ff
from jclipper.names import extract_year


def post(client, url, body=None):
    return client.post(url, data=json.dumps(body or {}), content_type='application/json')


def movie(svc, prefix):
    return next(m for m in svc.library.movies if m.title.startswith(prefix))


# ----- pure helpers -------------------------------------------------------------

@pytest.mark.parametrize('name, year', [
    ('Heat (1995)', 1995),
    ('Blade Runner 2049 (2017)', 2017),
    ('Heat.1995.1080p.BluRay', 1995),
    ('2012.2009.1080p', 2009),
    ('1917 (2019)', 2019),
    ('1917', None),
    ('No Year Here', None),
    ('Movie.2160p.x265', None),
])
def test_extract_year(name, year):
    assert extract_year(name) == year


def T(index, codec='subrip', language='eng', **kw):
    return ff.SubtitleTrack(index=index, codec=codec, language=language, **kw)


def test_pick_track_prefers_full_regular_text_track():
    tracks = [T(0, forced=True, lines=5), T(1, hearing_impaired=True, lines=900), T(2, lines=850), T(3, language='fre')]
    state, track = ff.pick_subtitle_track(tracks, 'en')
    assert state == 'embedded' and track.index == 2  # not forced, not SDH


def test_pick_track_uses_sdh_when_its_the_only_one():
    state, track = ff.pick_subtitle_track([T(0, hearing_impaired=True)], 'en')
    assert state == 'embedded' and track.index == 0


def test_pick_track_image_only_and_none():
    assert ff.pick_subtitle_track([T(0, codec='hdmv_pgs_subtitle')], 'en') == ('image', None)
    assert ff.pick_subtitle_track([T(0, language='ger')], 'en') == ('none', None)
    assert ff.pick_subtitle_track([T(0, forced=True)], 'en') == ('none', None)  # forced = signs only
    assert ff.pick_subtitle_track([], 'en') == ('none', None)


def test_pick_track_falls_back_to_single_untagged_text_track():
    assert ff.pick_subtitle_track([T(0, language='und')], 'en')[0] == 'embedded'
    assert ff.pick_subtitle_track([T(0, language=''), T(1, language='')], 'en')[0] == 'none'


# ----- embedded extraction (real ffmpeg) -------------------------------------------

@needs_ffmpeg
def test_background_check_classifies_movies(svc):
    wait_for(lambda: not svc.subtitles.probing)
    states = {m.title: ('ready' if m.has_srt else m.sub_state) for m in svc.library.movies}
    assert states['Test Movie (2020)'] == 'ready'
    assert states['Embedded Subs (2018)'] == 'embedded'
    assert states['No Subs (1999)'] == 'none'
    m = movie(svc, 'Embedded Subs')
    assert m.track['index'] == 1 and m.year == 2018 and m.bare_title == 'Embedded Subs'
    # Results are cached on disk, so a rescan doesn't probe again.
    assert os.path.exists(os.path.join(svc.config.meta_dir, 'subtitle_tracks.json'))
    svc.library.scan()
    assert movie(svc, 'Embedded Subs').sub_state == 'embedded' and svc.subtitles.probe_total == 0


@needs_ffmpeg
def test_extract_on_demand_then_clip_with_burned_subs(client, svc):
    wait_for(lambda: not svc.subtitles.probing)
    m = movie(svc, 'Embedded Subs')
    page = client.get(f'/media/{m.id}').get_data(as_text=True)
    assert 'Reading subtitles from the video' in page and 'id="cue-data"' not in page
    r = post(client, f'/api/media/{m.id}/subtitles/extract')
    assert r.status_code == 202
    status = wait_for(lambda: (lambda s: s if s['task']['state'] in ('done', 'error') else None)(
        client.get(f'/api/media/{m.id}/subtitles').get_json()))
    assert status['task']['state'] == 'done' and status['ready'], status
    assert m.srt.startswith(os.path.join(svc.config.meta_dir, 'subs'))
    # The full track was extracted (3 lines), not the forced one (1 line).
    assert [c.text for c in svc.library.cues(m)][1].startswith('General Kenobi')
    assert 'id="cue-data"' in client.get(f'/media/{m.id}').get_data(as_text=True)
    # The extracted copy survives a rescan.
    svc.library.scan()
    assert movie(svc, 'Embedded Subs').has_srt
    # Burn-in uses the extracted subtitles like an external .srt.
    r = post(client, '/api/jobs', dict(media_id=m.id, start='0.5', end='2.5', format='mp4', burn_subs=True))
    assert r.status_code == 201, r.get_json()
    job_id = r.get_json()['id']
    job = wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed') else None)(client.get(f'/api/jobs/{job_id}').get_json()))
    assert job['state'] == 'done' and '_subs' in job['clip'], job


@needs_ffmpeg
def test_extract_rejects_videos_without_embedded_text(client, svc):
    wait_for(lambda: not svc.subtitles.probing)
    m = movie(svc, 'No Subs')
    assert post(client, f'/api/media/{m.id}/subtitles/extract').status_code == 409
    page = client.get(f'/media/{m.id}').get_data(as_text=True)
    assert 'No subtitles for this video' in page and 'BAZARR_URL' in page  # explains how to fix it


@needs_ffmpeg
def test_editor_redirects_until_subtitles_are_ready(client, svc):
    wait_for(lambda: not svc.subtitles.probing)
    m = movie(svc, 'Embedded Subs')
    r = client.get(f'/media/{m.id}/clip?start=0.5&end=2')
    assert r.status_code == 302 and f'/media/{m.id}' in r.headers['Location']


@needs_ffmpeg
def test_movies_page_filters_and_states(client, svc):
    wait_for(lambda: not svc.subtitles.probing)
    html = client.get('/movies').get_data(as_text=True)
    assert 'id="f-year"' in html and 'value="y2018"' in html and 'value="d2010"' in html
    assert 'id="f-subs"' in html
    assert 'data-state="embedded"' in html and 'data-state="none"' in html and 'data-state="ready"' in html
    assert 'data-find data-media-id' not in html  # no Bazarr configured
    data = client.get('/api/library/subtitles').get_json()
    assert data['states'][movie(svc, 'No Subs').id]['state'] == 'none'
    assert movie(svc, 'Test Movie').id not in data['states']  # external .srt: nothing to report


@needs_ffmpeg
def test_bulk_extract_and_status(client, svc):
    wait_for(lambda: not svc.subtitles.probing)
    m, none = movie(svc, 'Embedded Subs'), movie(svc, 'No Subs')
    ids = [m.id, none.id]
    assert post(client, '/api/subtitles/extract', {'ids': ids}).get_json()['queued'] == 1
    s = wait_for(lambda: (lambda s: s if not s['pending'] else None)(post(client, '/api/subtitles/status', {'ids': ids}).get_json()))
    assert s == {'ready': 1, 'failed': 1, 'pending': 0}


# ----- Bazarr ----------------------------------------------------------------------

class FakeBazarr:
    """Stands in for Bazarr's HTTP API; PATCH writes an .srt next to the video like Bazarr does."""

    def __init__(self, svc, movies_remote='/data/movies', find=True):
        self.svc, self.remote, self.find, self.calls = svc, movies_remote, find, []
        self.written = []

    def __call__(self, method, path, params=None, timeout=None):
        self.calls.append((method, path, dict(params or {})))
        local_root = self.svc.config.movies_dir
        if method == 'GET' and path == 'movies':
            return {'data': [{'radarrId': i + 1, 'path': m.path.replace(local_root, self.remote)}
                             for i, m in enumerate(self.svc.library.movies)], 'total': 0}
        if method == 'PATCH' and path == 'movies/subtitles':
            target = self.svc.library.movies[params['radarrid'] - 1]
            if self.find:
                dest = os.path.splitext(target.path)[0] + '.en.srt'
                with open(dest, 'w', encoding='utf-8') as f:
                    f.write('1\n00:00:00,500 --> 00:00:01,500\nFrom Bazarr\n')
                self.written.append(dest)
            return None
        raise AssertionError(f'unexpected Bazarr call {method} {path}')


@pytest.fixture()
def bazarr_svc(svc):
    svc.config.bazarr_url = 'http://bazarr.test'
    svc.config.bazarr_api_key = 'k'
    svc.config.bazarr_path_map = [('/data/movies', svc.config.movies_dir)]
    return svc


@needs_ffmpeg
def test_bazarr_fetch_maps_paths_and_picks_up_the_srt(client, bazarr_svc):
    svc = bazarr_svc
    wait_for(lambda: not svc.subtitles.probing)
    fake = FakeBazarr(svc)
    svc.bazarr._request = fake
    m = movie(svc, 'No Subs')
    assert 'data-find data-media-id' in client.get('/movies').get_data(as_text=True)
    try:
        assert post(client, f'/api/media/{m.id}/subtitles/bazarr').status_code == 202
        status = wait_for(lambda: (lambda s: s if s['task']['state'] in ('done', 'error') else None)(
            client.get(f'/api/media/{m.id}/subtitles').get_json()))
        assert status['task']['state'] == 'done' and status['ready'], status
        patch = next(c for c in fake.calls if c[0] == 'PATCH')
        assert patch[2] == {'radarrid': svc.library.movies.index(m) + 1, 'language': 'en', 'forced': 'False', 'hi': 'False'}
        assert m.sub_state == 'external' and svc.library.cues(m)[0].text == 'From Bazarr'
    finally:
        for p in fake.written:
            os.remove(p)  # the media fixture is shared across tests


@needs_ffmpeg
def test_bazarr_reports_nothing_found_and_unmanaged(client, bazarr_svc):
    svc = bazarr_svc
    wait_for(lambda: not svc.subtitles.probing)
    m = movie(svc, 'No Subs')

    svc.bazarr._request = FakeBazarr(svc, find=False)
    post(client, f'/api/media/{m.id}/subtitles/bazarr')
    s = wait_for(lambda: (lambda s: s if s['task']['state'] in ('done', 'error') else None)(
        client.get(f'/api/media/{m.id}/subtitles').get_json()))
    assert s['task']['state'] == 'error' and "couldn't find EN subtitles" in s['task']['error']

    svc.bazarr._movies = {}  # drop the cached index
    svc.bazarr._request = FakeBazarr(svc, movies_remote='/elsewhere')  # paths don't line up
    post(client, f'/api/media/{m.id}/subtitles/bazarr')
    s = wait_for(lambda: (lambda s: s if s['task']['state'] in ('done', 'error') else None)(
        client.get(f'/api/media/{m.id}/subtitles').get_json()))
    assert s['task']['state'] == 'error' and "doesn't manage this movie" in s['task']['error']


@needs_ffmpeg
def test_bazarr_slow_transcription_is_reported_and_picked_up_later(client, bazarr_svc):
    from jclipper.bazarr import BazarrTimeout
    svc = bazarr_svc
    wait_for(lambda: not svc.subtitles.probing)
    m = movie(svc, 'No Subs')
    fake = FakeBazarr(svc)

    def slow(method, path, params=None, timeout=None):
        if method == 'PATCH':
            raise BazarrTimeout('timed out')
        return fake(method, path, params, timeout)
    svc.bazarr._request = slow
    post(client, f'/api/media/{m.id}/subtitles/bazarr')
    s = wait_for(lambda: (lambda s: s if s['task']['state'] in ('done', 'error') else None)(
        client.get(f'/api/media/{m.id}/subtitles').get_json()))
    assert 'still working' in s['task']['error']
    # Bazarr finishes later and saves the file; opening the movie picks it up without a rescan.
    dest = os.path.splitext(m.path)[0] + '.en.srt'
    with open(dest, 'w', encoding='utf-8') as f:
        f.write('1\n00:00:00,500 --> 00:00:01,500\nLate\n')
    try:
        assert 'id="cue-data"' in client.get(f'/media/{m.id}').get_data(as_text=True)
    finally:
        os.remove(dest)


def test_bazarr_endpoints_hidden_when_not_configured(client, svc):
    m = svc.library.movies[0]
    assert post(client, f'/api/media/{m.id}/subtitles/bazarr').status_code == 404


def test_bazarr_path_map_config(monkeypatch):
    from jclipper.config import Config
    monkeypatch.setenv('BAZARR_PATH_MAP', '/data/movies=/movies, /data/tv/=/tv ,broken')
    assert Config.from_env().bazarr_path_map == [('/data/movies', '/movies'), ('/data/tv', '/tv')]
