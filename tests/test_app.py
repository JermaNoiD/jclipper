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
