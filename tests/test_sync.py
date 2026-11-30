import os

import pytest

from conftest import needs_ffmpeg, wait_for
from jclipper import sync as sync_mod
from jclipper.library import Cue
from test_subtitles import FakeBazarr, movie, post


np = pytest.importorskip('numpy')
RATE = sync_mod.RATE


def _dialogue(seed=1, minutes=10):
    """Random but realistic subtitle lines: 1-4s lines with 0.3-3s gaps."""
    rng = np.random.default_rng(seed)
    cues, t = [], 0.0
    while t < minutes * 60:
        t += rng.uniform(0.3, 3.0)
        d = rng.uniform(1.0, 4.0)
        cues.append(Cue(t, t + d, 'line'))
        t += d
    return cues


def _speech_for(cues, true_offset, lo, seconds, noise=0.15, seed=2):
    """What the VAD would hear if the lines were really spoken `true_offset` seconds later, plus noise."""
    rng = np.random.default_rng(seed)
    shifted = [Cue(c.start + true_offset, c.end + true_offset, c.text) for c in cues]
    s = sync_mod.cue_frames(shifted, lo, int(seconds * RATE))
    flip = rng.random(len(s)) < noise
    s[flip] = 1 - s[flip]
    return s


@pytest.mark.parametrize('true_offset', [-4.67, -0.5, 0.0, 2.3, 12.0])
def test_align_recovers_the_offset(true_offset):
    cues = _dialogue()
    r = sync_mod.align(_speech_for(cues, true_offset, 0, 600), cues, 0)
    assert r['confident'] and r['offset'] == pytest.approx(true_offset, abs=0.05), r


def test_align_is_not_confident_without_a_real_match():
    cues = _dialogue()
    other = _dialogue(seed=99)  # speech from somewhere else entirely
    results = [sync_mod.align(_speech_for(other, 0, 0, 600, seed=s), cues, 0) for s in range(5)]
    assert not any(r['confident'] for r in results), results
    # An answer stuck at the edge of the search range is never trusted.
    r = sync_mod.align(_speech_for(cues, 25.0, 0, 600), cues, 0)
    assert not r['confident']


def _wait_task(client, url):
    return wait_for(lambda: (lambda t: t if t and t['state'] != 'running' else None)(client.get(url).get_json()))


@needs_ffmpeg
def test_quick_sync_endpoint_reads_only_the_window_and_saves_nothing(client, svc, monkeypatch):
    m = movie(svc, 'Test Movie')
    url = f'/api/media/{m.id}/subtitles/quicksync'
    # The fixture has 3 lines; by default that's too few to sync against.
    r = post(client, url, {'start': '00:00:00,500', 'end': '00:00:03,200'})
    assert r.status_code == 409 and 'too few' in r.get_json()['error']

    monkeypatch.setattr(sync_mod, 'MIN_LINES', 1)
    cues = _dialogue(minutes=2)
    monkeypatch.setattr(svc.library, 'cues', lambda media: cues)
    seen = []

    def fake_speech(pcm):
        seen.append(len(pcm))  # the real audio was cut (the fixture's test tone)
        return _speech_for(cues, -0.7, 0, 120)

    monkeypatch.setattr(sync_mod, 'speech_frames', fake_speech)
    subs_dir = os.path.join(svc.config.meta_dir, 'subs')
    before = sorted(os.listdir(subs_dir))
    assert post(client, url, {'start': '00:00:00,500', 'end': '00:00:03,200'}).status_code == 202
    t = _wait_task(client, url)
    assert t['state'] == 'done' and t['result']['confident'], t
    assert t['result']['offset'] == pytest.approx(-0.7, abs=0.05) and 'late' in t['message']
    assert seen and seen[0] > 16000  # some real PCM came from ffmpeg (5s fixture, 16 kHz s16le)
    # Nothing saved.
    assert sorted(os.listdir(subs_dir)) == before and m.srt.endswith('.en.srt')


@needs_ffmpeg
def test_burn_in_uses_the_temporary_offset(client, svc, monkeypatch):
    import jclipper.jobs as jobs
    calls = []
    real = jobs.write_shifted_srt
    monkeypatch.setattr(jobs, 'write_shifted_srt', lambda src, shift, dest: (calls.append(shift), real(src, shift, dest)))
    m = movie(svc, 'Test Movie')
    r = post(client, '/api/jobs', dict(media_id=m.id, start='1', end='2', format='mp4', burn_subs=True, sub_offset=-0.4))
    assert r.status_code == 201, r.get_json()
    wait_for(lambda: client.get(f'/api/jobs/{r.get_json()["id"]}').get_json()['state'] in ('done', 'failed'))
    assert calls == [pytest.approx(-1.4)]
    bad = post(client, '/api/jobs', dict(media_id=m.id, start='1', end='2', format='mp4', sub_offset=9999))
    assert bad.status_code == 400


class SyncingBazarr(FakeBazarr):
    """FakeBazarr that also handles PATCH subtitles?action=sync by re-timing the file."""

    def __init__(self, svc, change=True, **kw):
        super().__init__(svc, **kw)
        self.change = change
        self.syncing = None

    def __call__(self, method, path, params=None, timeout=None):
        if method == 'PATCH' and path == 'subtitles':
            self.calls.append((method, path, dict(params)))
            job = {'job_id': 20, 'job_name': f'Syncing {params["path"]}', 'status': 'running'}
            self.jobs.append(job)
            self.syncing = (job, params['path'])
            return None
        if method == 'GET' and path == 'system/jobs' and self.syncing:
            job, remote = self.syncing
            local = remote.replace(self.remote, self.svc.config.movies_dir)
            with open(local, encoding='utf-8') as f:
                text = f.read()
            if self.change:  # shift every line by +0.4s
                text = (text.replace('00:00:00,500', '00:00:00,900').replace('00:00:01,500', '00:00:01,900')
                        .replace('00:00:02,000', '00:00:02,400').replace('00:00:03,200', '00:00:03,600')
                        .replace('00:00:03,500', '00:00:03,900').replace('00:00:04,500', '00:00:04,900'))
            with open(local, 'w', encoding='utf-8') as f:  # Bazarr rewrites the file either way
                f.write(text)
            job['status'], job['job_name'] = 'completed', f'Synced {remote}'
            self.syncing = None
        return super().__call__(method, path, params, timeout)


@pytest.fixture()
def bazarr_svc(svc, monkeypatch):
    import jclipper.bazarr as bz
    monkeypatch.setattr(bz, 'POLL_SECONDS', 0.05)
    svc.config.bazarr_url = 'http://bazarr.test'
    svc.config.bazarr_api_key = 'k'
    svc.config.bazarr_path_map = [('/data/movies', svc.config.movies_dir)]
    return svc


@pytest.fixture()
def keep_srt(svc):
    """Restore Test Movie's .srt afterwards (the media fixture is shared across tests)."""
    m = movie(svc, 'Test Movie')
    with open(m.srt, encoding='utf-8') as f:
        text = f.read()
    yield m
    with open(m.srt, 'w', encoding='utf-8') as f:
        f.write(text)


@needs_ffmpeg
def test_bazarr_sync_retimes_the_real_file(client, bazarr_svc, keep_srt):
    svc, m = bazarr_svc, keep_srt
    fake = SyncingBazarr(svc)
    svc.bazarr._request = fake
    url = f'/api/media/{m.id}/subtitles/bazarr/sync'
    assert post(client, url, {'audio_index': 1}).status_code == 202
    t = _wait_task(client, url)
    assert t['state'] == 'done' and 'lines moved +0.40s' in t['message'], t
    patch = next(c for c in fake.calls if c[0] == 'PATCH')[2]
    assert patch['action'] == 'sync' and patch['type'] == 'movie' and patch['reference'] == 'a:1'
    assert patch['path'].startswith('/data/movies/') and patch['path'].endswith('.en.srt') and patch['language'] == 'en'
    assert svc.library.cues(m)[0].start == 0.9  # new timing picked up (same path, rewritten)
    # Bazarr finishing without touching the file is reported, not silently "done".
    svc.bazarr._request = SyncingBazarr(svc, change=False)
    post(client, url, {})
    t = _wait_task(client, url)
    assert t['state'] == 'error' and "timing didn't change" in t['error']


@needs_ffmpeg
def test_bazarr_sync_needs_a_file_next_to_the_video(client, bazarr_svc):
    wait_for(lambda: not bazarr_svc.subtitles.probing)
    m = movie(bazarr_svc, 'No Subs')
    r = post(client, f'/api/media/{m.id}/subtitles/bazarr/sync', {})
    assert r.status_code == 409 and 'next to the video' in r.get_json()['error']


@needs_ffmpeg
def test_bazarr_refetch_replaces_existing_subtitles(client, bazarr_svc, keep_srt):
    svc, m = bazarr_svc, keep_srt
    svc.config.bazarr_provider = 'whisperai'
    svc.bazarr._request = FakeBazarr(svc)
    # Without replace it still refuses (the Find button is only for missing subtitles).
    assert post(client, f'/api/media/{m.id}/subtitles/bazarr').status_code == 409
    assert post(client, f'/api/media/{m.id}/subtitles/bazarr', {'replace': True}).status_code == 202
    s = wait_for(lambda: (lambda s: s if s['task']['state'] in ('done', 'error') else None)(
        client.get(f'/api/media/{m.id}/subtitles').get_json()))
    assert s['task']['state'] == 'done', s
    assert svc.library.cues(m)[0].text == 'From Bazarr'  # same path, overwritten by Bazarr


@needs_ffmpeg
def test_editor_timing_panel(client, svc):
    m = movie(svc, 'Test Movie')
    page = client.get(f'/media/{m.id}/clip?start=00:00:00,500&end=00:00:03,200').get_data(as_text=True)
    assert 'Subtitle timing' in page and 'id="chk-overlay"' in page
    assert 'Re-fetch subtitles' not in page  # Bazarr not configured
