"""End-to-end tests against a generated media library (requires ffmpeg)."""
import json
import os

import pytest

from conftest import needs_ffmpeg, wait_for

pytestmark = needs_ffmpeg


def by_title(svc, title):
    return next(m for m in list(svc.library.movies) + [e for s in svc.library.shows for se in s.seasons for e in se.episodes]
                if m.title == title or m.title.startswith(title))


def post(client, url, body=None):
    return client.post(url, data=json.dumps(body or {}), content_type='application/json')


# ----- library ------------------------------------------------------------------

def test_library_scan(svc):
    lib = svc.library
    titles = sorted(m.title for m in lib.movies)
    assert titles == ['Direct Play (2021)', 'Embedded Subs (2018)', 'No Subs (1999)', 'Test Movie (2020)']
    movie = by_title(svc, 'Test Movie')
    assert movie.group == 'main' and movie.has_srt and movie.clip_title == 'Test Movie (2020)'
    assert not by_title(svc, 'No Subs').has_srt
    show = lib.shows[0]
    assert show.name == 'Some Show' and show.episode_count == 2
    ep1, ep2 = show.seasons[0].episodes
    assert ep1.title == 'Some Show - S01E01 - Pilot'
    assert ep1.clip_title == 'Some Show - S01E01'
    # An episode without its own SRT must not borrow a sibling's subtitles.
    assert ep1.has_srt and not ep2.has_srt


def test_cues_are_cleaned(svc):
    cues = svc.library.cues(by_title(svc, 'Test Movie'))
    assert [c.text for c in cues] == ['Hello there.', 'General Kenobi!\nYou are a bold one.', 'Kill him.']
    assert cues[1].start == pytest.approx(2.0)


def test_rescan_endpoint(client, svc):
    before = svc.library.scanned_at
    assert post(client, '/api/library/rescan').status_code == 202
    wait_for(lambda: svc.library.scanned_at != before and not svc.library.scanning, timeout=30)


# ----- pages --------------------------------------------------------------------

def test_pages_render(client, svc):
    movie = by_title(svc, 'Test Movie')
    show = svc.library.shows[0]
    season = show.seasons[0]
    for url in ['/', '/movies', '/tv', f'/tv/{show.id}', f'/tv/{show.id}/{season.id}', f'/search?kind=tv&show={show.id}',
                f'/media/{movie.id}', f'/media/{movie.id}/clip?start=00:00:00,500&end=00:00:03,200', '/clips', '/healthz']:
        r = client.get(url)
        assert r.status_code == 200, url
    page = client.get(f'/media/{movie.id}').get_data(as_text=True)
    assert 'General Kenobi' in page and '<i>' not in page.split('cue-data')[1][:500]


def test_bad_inputs_are_rejected(client, svc):
    movie = by_title(svc, 'Test Movie')
    assert client.get('/media/doesnotexist').status_code == 404
    assert client.get(f'/media/{movie.id}/clip?start=bogus&end=1').status_code == 400
    assert client.get(f'/media/{movie.id}/clip?start=5&end=1').status_code == 400
    assert client.get('/tv/nope').status_code == 404


def test_file_routes_reject_traversal(client):
    for url in ['/files/..%2f..%2fetc%2fpasswd', '/files/../app.py', '/files/.hidden.mp4', '/files/x.txt',
                '/thumbs/..%2fsecret.jpg', '/previews/notahash.mp4']:
        assert client.get(url).status_code == 404, url


def test_back_param_cannot_redirect_offsite(client, svc):
    movie = by_title(svc, 'Test Movie')
    page = client.get(f'/media/{movie.id}?back=https://evil.example/').get_data(as_text=True)
    assert 'evil.example' not in page
    page = client.get(f'/media/{movie.id}?back=//evil.example/').get_data(as_text=True)
    assert 'evil.example' not in page


def test_stream_only_for_playable_library_mp4(client, svc):
    assert client.get(f'/media/{by_title(svc, "Direct Play").id}/stream').status_code == 200
    assert client.get(f'/media/{by_title(svc, "Test Movie").id}/stream').status_code == 404


# ----- API ----------------------------------------------------------------------

def test_api_requires_json_for_writes(client, svc):
    r = client.post('/api/jobs', data={'media_id': 'x'})
    assert r.status_code == 415


@pytest.mark.parametrize('body,msg', [
    ({'start': '0', 'end': '1'}, 'no longer in the library'),
    ({'start': 'x', 'end': '1'}, 'Invalid time'),
    ({'start': '3', 'end': '1'}, 'after the start'),
    ({'start': '0', 'end': '1', 'format': 'avif'}, 'Unsupported format'),
    ({'start': '0', 'end': '1', 'scale': 3}, 'Scale'),
    ({'start': '0', 'end': '1', 'preset': 'turbo'}, 'preset'),
    ({'start': '0', 'end': '1', 'audio_index': 7}, 'audio stream'),
    ({'start': '0', 'end': '9999'}, 'limited'),
    ({'start': '100', 'end': '101'}, 'past the end'),
])
def test_job_validation(client, svc, body, msg):
    if 'no longer' not in msg:
        body['media_id'] = by_title(svc, 'Test Movie').id
    r = post(client, '/api/jobs', body)
    assert r.status_code in (400, 404)
    assert msg.lower() in r.get_json()['error'].lower()


def run_job(client, body):
    r = post(client, '/api/jobs', body)
    assert r.status_code == 201, r.get_json()
    job_id = r.get_json()['id']
    job = wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed', 'cancelled') else None)(
        client.get(f'/api/jobs/{job_id}').get_json()), timeout=90)
    return job


@pytest.mark.parametrize('fmt,extra', [
    ('mp4', {'audio_index': 1}),
    ('mp4', {'silent': True, 'burn_subs': True, 'scale': 0.5}),
    ('gif', {'scale': 0.5}),
    ('mp3', {}),
    ('wav', {}),
])
def test_create_clip_end_to_end(client, svc, fmt, extra):
    movie = by_title(svc, 'Test Movie')
    job = run_job(client, dict(media_id=movie.id, start='00:00:00,500', end='00:00:03,200', format=fmt, **extra))
    assert job['state'] == 'done', job
    assert job['clip_url'].startswith('/clips/')
    clip = svc.clips.get(job['clip'])
    assert clip.format == fmt and clip.title == 'Test Movie (2020)'
    assert clip.start == pytest.approx(0.5) and clip.end == pytest.approx(3.2)
    assert clip.media_id == movie.id
    assert job['clip'].startswith('Test_Movie_(2020)_00-00-00.500_to_00-00-03.200')
    if extra.get('silent'):
        assert job['clip'].endswith('_160x90_silent_subs.mp4')
    from jclipper import media as ff
    info = ff.probe(clip.path)
    assert abs(info.duration - 2.7) < 0.35
    if fmt == 'mp4':
        assert bool(info.audio) != bool(extra.get('silent'))
    assert client.get(job['clip_url']).status_code == 200
    r = client.get(f"/files/{job['clip']}?download=1")
    assert r.status_code == 200 and 'attachment' in r.headers['Content-Disposition']
    if fmt in ('mp4', 'gif'):
        assert client.get(f"/thumbs/{job['clip']}.jpg").status_code == 200
    # Nothing left behind in the temp dir; no partial files in the output dir.
    assert os.listdir(svc.config.temp_dir) == []
    assert not [f for f in os.listdir(svc.config.output_dir) if f.endswith('.partial')]


def test_same_range_twice_does_not_overwrite(client, svc):
    movie = by_title(svc, 'Test Movie')
    body = dict(media_id=movie.id, start='1', end='2', format='mp3')
    a = run_job(client, body)['clip']
    b = run_job(client, body)['clip']
    assert a != b and b.endswith('_2.mp3')
    assert len(svc.clips.list()) == 2


def test_episode_clip_name(client, svc):
    ep = svc.library.shows[0].seasons[0].episodes[0]
    job = run_job(client, dict(media_id=ep.id, start='0.5', end='1.5', format='mp3'))
    assert job['state'] == 'done'
    assert job['clip'].startswith('Some_Show_-_S01E01_00-00-00.500_to_00-00-01.500')


def test_cancel_job(client, svc):
    movie = by_title(svc, 'Test Movie')
    r = post(client, '/api/jobs', dict(media_id=movie.id, start='0', end='4.9', format='mp4', preset='veryslow', crf=14))
    job_id = r.get_json()['id']
    post(client, f'/api/jobs/{job_id}/cancel')
    job = wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed', 'cancelled') else None)(
        client.get(f'/api/jobs/{job_id}').get_json()), timeout=60)
    # The tiny test clip may finish before the cancel lands; either way nothing is stuck.
    assert job['state'] in ('cancelled', 'done')
    if job['state'] == 'cancelled':
        assert svc.clips.list() == []


def test_unknown_job(client):
    assert client.get('/api/jobs/nope').status_code == 404


def test_delete_and_clear(client, svc):
    movie = by_title(svc, 'Test Movie')
    names = [run_job(client, dict(media_id=movie.id, start=str(s), end=str(s + 1), format='mp3'))['clip'] for s in (0, 1, 2)]
    r = client.delete(f'/api/clips/{names[0]}', content_type='application/json', data='{}')
    assert r.status_code == 200
    assert client.delete(f'/api/clips/{names[0]}', content_type='application/json', data='{}').status_code == 404
    assert not os.path.exists(svc.clips._meta_path(names[0]))
    r = post(client, '/api/clips/clear')
    assert r.get_json()['deleted'] == 2
    assert svc.clips.list() == []


def test_legacy_clip_without_metadata_is_listed(client, svc):
    legacy = 'Old_Movie_(1980)_00-01-00.000_to_00-01-05.500_1920x1080.mp3'
    with open(os.path.join(svc.config.output_dir, legacy), 'wb') as f:
        f.write(b'ID3')
    clips = svc.clips.list()
    assert [c.name for c in clips] == [legacy]
    assert clips[0].title == 'Old Movie (1980)' and clips[0].duration == pytest.approx(5.5)
    assert client.get(f'/clips/{legacy}').status_code == 200
    assert 'Old Movie (1980)' in client.get('/clips').get_data(as_text=True)


def test_share_link_without_s3(client, svc):
    movie = by_title(svc, 'Test Movie')
    name = run_job(client, dict(media_id=movie.id, start='0', end='1', format='mp3'))['clip']
    r = post(client, f'/api/clips/{name}/link')
    assert r.status_code == 502 and 'not configured' in r.get_json()['error']


def test_legacy_s3_key_matches_old_layout():
    from jclipper.s3 import legacy_object_key, share_prefix
    a = 'T_(1)_00-00-01.000_to_00-00-02.000_640x360.mp4'
    b = 'T_(1)_00-00-01.000_to_00-00-02.000_640x360_2.mp4'
    assert legacy_object_key(a, 'mp4') == 'T_1/video_00-00-01.000_to_00-00-02.000_640x360.mp4'
    assert legacy_object_key(a, 'mp4') != legacy_object_key(b, 'mp4')
    assert share_prefix(a) == 'T_1_00-00-01.000_to_00-00-02.000_640x360'


def test_preview_render_for_mkv(client, svc):
    movie = by_title(svc, 'Test Movie')
    url = f'/api/media/{movie.id}/preview?start=00:00:01,000&end=00:00:02,000&pad=1'
    data = wait_for(lambda: (lambda d: d if d['status'] != 'generating' else None)(client.get(url).get_json()), timeout=60)
    assert data['status'] == 'ready', data
    assert data['offset'] == pytest.approx(0.0)
    assert client.get(data['url']).status_code == 200
    # The URL names this render: stable while it's cached, new when the range is rendered again
    # (so the browser can't mix cached byte ranges of the old file with the new one).
    assert '?v=' in data['url'] and client.get(url).get_json()['url'] == data['url']
    key = data['url'].split('/previews/')[1].split('.mp4')[0]
    os.remove(svc.previews.path(key))
    again = wait_for(lambda: (lambda d: d if d['status'] != 'generating' else None)(client.get(url).get_json()), timeout=60)
    assert again['status'] == 'ready' and again['url'] != data['url'] and again['url'].startswith(data['url'].split('?')[0])


def test_preview_direct_for_mp4(client, svc):
    movie = by_title(svc, 'Direct Play')
    d = client.get(f'/api/media/{movie.id}/preview?start=1&end=2').get_json()
    assert d['status'] == 'ready' and d['url'].endswith('/stream') and d['offset'] == 0


LINKS = ['https://github.com/JermaNoiD/jclipper', 'https://hub.docker.com/r/jermanoid/jclipper',
         'https://buymeacoffee.com/jermanoid', 'https://ko-fi.com/jermanoid']


def test_footer_has_copyright_version_and_links(client, svc):
    from jclipper import __version__
    for url in ['/', '/clips', '/media/doesnotexist']:  # including error pages
        page = client.get(url).get_data(as_text=True)
        footer = page.split('<footer', 1)[1].split('</footer>', 1)[0]
        assert '&copy; 2026 <a href="https://jermanoid.com"' in footer and '>JermaNoiD</a>' in footer and f'v{__version__}' in footer, url
        assert all(f'href="{link}" target="_blank" rel="noopener"' in footer for link in LINKS), url


def test_share_layout_has_the_footer_without_a_version():
    import os
    from jclipper import __version__
    path = os.path.join(os.path.dirname(__file__), '..', 'app', 'static', 'share', 'share.html')
    footer = open(path).read().split('<footer', 1)[1].split('</footer>', 1)[0]
    assert '&copy; 2026 <a href="https://jermanoid.com"' in footer and '>JermaNoiD</a>' in footer and __version__ not in footer
    assert all(f'href="{link}"' in footer for link in LINKS)


def test_preview_plays_the_chosen_audio_track(client, svc):
    """The editor's Audio track choice is heard in the preview (tracks can be mislabelled)."""
    import subprocess
    import numpy as np
    movie = by_title(svc, 'Test Movie')  # track 0: English 440 Hz, track 1: French 660 Hz

    def pitch(audio):
        url = f'/api/media/{movie.id}/preview?start=00:00:01,000&end=00:00:02,000&pad=1&audio={audio}'
        d = wait_for(lambda: (lambda d: d if d['status'] != 'generating' else None)(client.get(url).get_json()), timeout=60)
        assert d['status'] == 'ready', d
        path = svc.previews.path(d['url'].split('/previews/')[1].split('.mp4')[0])
        raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', path, '-map', '0:a:0', '-ac', '1', '-ar', '8000', '-f', 's16le', '-'],
                             capture_output=True, check=True).stdout
        x = np.frombuffer(raw, dtype=np.int16).astype(float)
        return d['url'], float(np.argmax(np.abs(np.fft.rfft(x))) * 8000 / len(x))

    url0, f0 = pitch(0)
    url1, f1 = pitch(1)
    assert abs(f0 - 440) < 15 and abs(f1 - 660) < 15, (f0, f1)
    assert url0 != url1
    assert client.get(f'/api/media/{movie.id}/preview?start=1&end=2&audio=7').status_code == 400


# ----- settings page / settings.json ---------------------------------------------------------------------

def test_settings_file_is_seeded_from_the_environment_then_wins(tmp_path, monkeypatch):
    import json
    from jclipper.config import Config
    from jclipper import settings
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.delenv('SETTINGS_FILE', raising=False)
    monkeypatch.setenv('DEFAULT_LANGUAGE', 'FR')
    monkeypatch.setenv('S3_KEY', 'abc')
    monkeypatch.setenv('GIF_FPS', '12')
    c = Config.from_env()
    path = tmp_path / 'settings.json'
    stored = json.loads(path.read_text())
    assert stored['DEFAULT_LANGUAGE'] == 'FR' and stored['S3_KEY'] == 'abc' and stored['GIF_FPS'] == '12'
    assert stored['PREVIEW_HEIGHT'] == '360' and list(stored) == [s.env for s in settings.SETTINGS]  # complete
    assert (path.stat().st_mode & 0o777) == 0o600  # holds keys
    assert (c.default_language, c.s3_key, c.gif_fps) == ('fr', 'abc', 12)
    # After that the file wins over the environment...
    monkeypatch.setenv('GIF_FPS', '30')
    monkeypatch.delenv('S3_KEY')
    c = Config.from_env()
    assert (c.gif_fps, c.s3_key) == (12, 'abc')
    # ...and a setting missing from the file (added by a newer version) is filled in from the environment.
    del stored['MAX_CLIP_SECONDS']
    path.write_text(json.dumps(stored))
    monkeypatch.setenv('MAX_CLIP_SECONDS', '99')
    assert Config.from_env().max_clip_seconds == 99 and json.loads(path.read_text())['MAX_CLIP_SECONDS'] == '99'
    # SETTINGS_FILE points elsewhere (e.g. a throwaway file for a test instance).
    monkeypatch.setenv('SETTINGS_FILE', str(tmp_path / 'other.json'))
    assert Config.from_env().gif_fps == 30 and (tmp_path / 'other.json').exists()


def test_settings_page_saves_and_applies(client, svc, tmp_path, monkeypatch):
    import json
    monkeypatch.setenv('SETTINGS_FILE', str(tmp_path / 'settings.json'))
    page = client.get('/settings').get_data(as_text=True)
    assert 'data-setting="DEFAULT_LANGUAGE"' in page and 'data-setting="S3_KEY"' not in page  # secrets aren't editable
    assert 'Change it in the settings file' in page and 'href="/settings"' in client.get('/').get_data(as_text=True)
    old_fps, old_jobs = svc.config.gif_fps, svc.config.max_concurrent_jobs
    try:
        r = client.post('/api/settings', json={'values': {'GIF_FPS': '10', 'EXCLUDED_FOLDERS': ' @eaDir, Extras ',
                                                          'MAX_CONCURRENT_JOBS': '3'}}).get_json()
        assert r['changed'] and r['rescan'] is True and r['restart'] == ['Clips made at once']
        assert svc.config.gif_fps == 10 and svc.config.excluded_folders == frozenset({'@eadir', 'extras'})  # live
        assert svc.config.max_concurrent_jobs == old_jobs  # only after a restart
        stored = json.loads((tmp_path / 'settings.json').read_text())
        assert stored['GIF_FPS'] == '10' and stored['EXCLUDED_FOLDERS'] == '@eaDir,Extras' and stored['MAX_CONCURRENT_JOBS'] == '3'
        assert 'Restart JClipper to apply' in client.get('/settings').get_data(as_text=True)
        assert client.get('/api/settings/status').get_json()['pending'] == ['Clips made at once']
        # Validation, and secrets can't be set from the page.
        for bad in ({'GIF_FPS': '0'}, {'DEFAULT_LANGUAGE': 'english'}, {'S3_LINK_FORMAT': 'zip'},
                    {'BAZARR_PATH_MAP': '/a'}, {'S3_KEY': 'x'}, {'NOPE': '1'}, {'S3_ENDPOINT': 'ftp://x'}):
            assert client.post('/api/settings', json={'values': bad}).status_code == 400, bad
        # Not under gunicorn (the test client): restart is refused with a message.
        r = client.post('/api/settings/restart', json={})
        assert r.status_code == 409 and 'gunicorn' in r.get_json()['error']
    finally:
        svc.config.gif_fps = old_fps
        svc.config.excluded_folders = frozenset()


def test_service_switches(tmp_path, monkeypatch, client, svc):
    import json
    from jclipper.config import Config
    # Seeding: a fully configured service starts switched on, a partly configured one off.
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.delenv('SETTINGS_FILE', raising=False)
    for k, v in {'S3_ENDPOINT': 'https://s3.example.com', 'S3_REGION': 'r', 'S3_BUCKET': 'b', 'S3_KEY': 'k',
                 'S3_SECRET': 's', 'BAZARR_URL': 'http://bazarr:6767'}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv('BAZARR_API_KEY', raising=False)
    c = Config.from_env()
    stored = json.loads((tmp_path / 'settings.json').read_text())
    assert (stored['S3_ENABLED'], stored['BAZARR_ENABLED']) == ('true', 'false')
    assert c.s3_enabled and not c.bazarr_enabled
    # The switch decides: off = disabled even with everything filled in.
    stored['S3_ENABLED'] = 'false'
    (tmp_path / 'settings.json').write_text(json.dumps(stored))
    c = Config.from_env()
    assert not c.s3_enabled and c.s3_bucket == 'b'
    # The page: switches in the section heads, the fields folded while off, a Test button per section.
    monkeypatch.setenv('SETTINGS_FILE', str(tmp_path / 'page.json'))
    page = client.get('/settings').get_data(as_text=True)
    assert 'data-setting="S3_ENABLED" data-toggle' in page and 'data-setting="BAZARR_ENABLED" data-toggle' in page
    assert 'data-fold="BAZARR_ENABLED" hidden' in page  # the test app has no Bazarr
    assert 'data-test="s3"' in page and 'data-test="bazarr"' in page
    # Test buttons report what's missing without contacting anything.
    r = client.post('/api/settings/test/s3', json={'values': {'S3_ENDPOINT': ''}}).get_json()
    assert r['ok'] is False and r['message'].startswith('Missing:')
    r = client.post('/api/settings/test/bazarr', json={'values': {'BAZARR_URL': ''}}).get_json()
    assert r['ok'] is False and 'URL' in r['message']
    assert client.post('/api/settings/test/nope', json={}).status_code == 404
    assert client.post('/api/settings/test/s3', json={'values': {'S3_LINK_FORMAT': 'zip'}}).status_code == 400
