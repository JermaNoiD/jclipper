"""Uploading a file as a clip (Upload on the Clips page)."""
import io
import json
import subprocess

import pytest

from conftest import make_video, needs_ffmpeg, wait_for
from test_share import FakeS3  # noqa: F401  (the s3app fixture's fake)
from test_share import s3_config, s3app  # noqa: F401  (fixtures)

pytestmark = needs_ffmpeg
HEADERS = {'X-JClipper-Upload': '1'}


def upload(client, path, name=None, headers=HEADERS, **form):
    with open(path, 'rb') as f:
        data = {'file': (io.BytesIO(f.read()), name or path.name), **form}
    return client.post('/api/clips/upload', data=data, headers=headers, content_type='multipart/form-data')


def finished(client, job_id):
    return wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed', 'cancelled') else None)(
        client.get(f'/api/jobs/{job_id}').get_json()))


def probe(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def test_an_upload_becomes_a_clip(client, svc, tmp_path):
    src = tmp_path / 'my_cat.mp4'
    make_video(str(src), seconds=2)
    # Even an H.264 MP4 goes through the clip encoder: this one has its index at the end (no faststart).
    assert subprocess.run(['ffprobe', '-v', 'trace', str(src)], capture_output=True, text=True).stderr.index("type:'moov'") > \
        subprocess.run(['ffprobe', '-v', 'trace', str(src)], capture_output=True, text=True).stderr.index("type:'mdat'")
    r = upload(client, src, title='  My   cat ', tags='Pets, funny', favorite='1', description='He  meows.')
    assert r.status_code == 201, r.get_json()
    job = r.get_json()
    assert job['kind'] == 'upload' and job['title'] == 'My cat' and job['source_url'] == ''
    job = finished(client, job['id'])
    assert job['state'] == 'done', job
    clip = svc.clips.get(job['clip'])
    assert clip.name == 'My_cat.mp4' and clip.is_upload and clip.format == 'mp4'
    assert clip.tags == ('pets', 'funny') and clip.favorite and clip.lines == 'He meows.'
    assert clip.media_id == '' and 1.9 < clip.duration < 2.2 and clip.resolution == '320x180'
    trace = subprocess.run(['ffprobe', '-v', 'trace', clip.path], capture_output=True, text=True).stderr
    assert trace.index("type:'moov'") < trace.index("type:'mdat'")  # the index first, like every clip
    assert svc.clips.read_meta(clip.name)['uploaded'] == {'filename': 'my_cat.mp4', 'converted': True}
    # Listed and shown like any clip, as an upload.
    assert 'Uploaded' in client.get('/clips').get_data(as_text=True)
    page = client.get(f'/clips/{clip.name}').get_data(as_text=True)
    assert 'Uploaded' in page and 'More clips from this' not in page and 'Edit a copy' not in page


def test_other_videos_go_through_the_clip_encoder(client, svc, tmp_path):
    # e.g. a phone's .mov (here MPEG-4 Part 2 + MP3), with a location tag that must not survive.
    src = tmp_path / 'IMG_0001.MOV'
    make_video(str(tmp_path / 'raw.mov'), seconds=2, vcodec='mpeg4', acodec='libmp3lame')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(tmp_path / 'raw.mov'), '-c', 'copy',
                    '-metadata', 'location=+40.6892-074.0445/', str(src)], check=True)
    assert 'location' in probe(src)['format'].get('tags', {})
    job = finished(client, upload(client, src).get_json()['id'])
    assert job['state'] == 'done', job
    clip = svc.clips.get(job['clip'])
    assert clip.name == 'IMG_0001.mp4' and clip.title == 'IMG 0001'
    info = probe(clip.path)
    codecs = {s['codec_type']: s['codec_name'] for s in info['streams']}
    assert codecs == {'video': 'h264', 'audio': 'aac'}
    assert 'location' not in info['format'].get('tags', {})
    assert svc.clips.read_meta(clip.name)['uploaded']['converted'] is True
    assert svc.clips.read_meta(clip.name)['options']['encoder'] == 'cpu'


def test_gif_and_sounds(client, svc, tmp_path):
    gif = tmp_path / 'wave.gif'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=duration=1:size=160x90:rate=10',
                    str(gif)], check=True)
    job = finished(client, upload(client, gif).get_json()['id'])
    assert svc.clips.get(job['clip']).format == 'gif'
    m4a = tmp_path / 'voice.m4a'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'sine=duration=1', '-c:a', 'aac',
                    str(m4a)], check=True)
    job = finished(client, upload(client, m4a, title='Voice note').get_json()['id'])
    clip = svc.clips.get(job['clip'])
    assert clip.name == 'Voice_note.mp3' and clip.is_audio and clip.resolution == ''


def test_uploads_that_are_refused(client, svc, tmp_path):
    src = tmp_path / 'a.mp4'
    make_video(str(src), seconds=2)
    # Without the header (what a cross-site form would send).
    assert upload(client, src, headers={}).status_code == 415
    assert client.post('/api/clips/upload', data={}, headers=HEADERS,
                       content_type='multipart/form-data').get_json()['error'] == 'Choose a file to upload.'
    junk = tmp_path / 'notes.txt'
    junk.write_text('hello')
    assert 'can read' in upload(client, junk).get_json()['error']
    png = tmp_path / 'pic.png'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=red:size=32x32', '-frames:v', '1',
                    str(png)], check=True)
    assert 'Pictures' in upload(client, png).get_json()['error']
    svc.config.max_clip_seconds = 1
    assert 'at most' in upload(client, src).get_json()['error']
    svc.config.max_clip_seconds = 600
    assert upload(client, src, share='1').get_json()['error'].startswith('Share links are off')
    assert svc.clips.list() == []
    assert not any(p.name.startswith('upload-') for p in (tmp_path / 'temp').iterdir())


def test_upload_and_share(s3app, tmp_path):  # noqa: F811
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    src = tmp_path / 'share_me.mp4'
    make_video(str(src), seconds=2)
    assert upload(client, src, share='1', expires_days='abc').status_code == 400
    job = finished(client, upload(client, src, share='1', expires_days='30').get_json()['id'])
    assert job['state'] == 'done' and not job['error'], job
    clip = svc.clips.get(job['clip'])
    info = svc.s3.share_info(clip)
    assert info and 29.9 < (info['expires'] - clip.created) / 86400 < 30.1
    page = fake.objects[f"{info['prefix']}/clip.html"]['body'].decode()
    assert 'og:video' in page and '→' not in page  # no 00:00:00 → range for uploads
    assert f"{info['prefix']}/clip.mp4" in fake.objects and f"{info['prefix']}/clip.html" in fake.objects
    # The dialog's follow-up call returns the same link and keeps the expiry.
    r = client.post(f'/api/clips/{clip.name}/link', data='{}', content_type='application/json').get_json()
    assert r['url'] == info['url'] and r['expires'] == info['expires']


def test_every_clip_has_a_source_tag(client, svc, tmp_path):
    from jclipper.clips import Clip
    src = tmp_path / 'mine.mp4'
    make_video(str(src), seconds=2)
    up = finished(client, upload(client, src).get_json()['id'])['clip']
    movie = next(m for m in svc.library.movies if m.title.startswith('Test Movie'))
    episode = next(e for s in svc.library.shows for se in s.seasons for e in se.episodes)
    made = {}
    for key, m in (('movie', movie), ('tv', episode)):
        r = client.post('/api/jobs', data=json.dumps(dict(media_id=m.id, start='0.5', end='1.5', format='mp3')),
                        content_type='application/json')
        made[key] = finished(client, r.get_json()['id'])['clip']
    assert svc.clips.get(up).source == 'upload'
    assert svc.clips.get(made['movie']).source == 'movie' and svc.clips.read_meta(made['movie'])['kind'] == 'movie'
    assert svc.clips.get(made['tv']).source == 'tv' and svc.clips.read_meta(made['tv'])['kind'] == 'tv'
    # Clips from before it was recorded: an episode code in the title means TV.
    assert Clip(name='x.mp4', path='', format='mp4', size=0, created=0, title='Some Show - S01E02').source == 'tv'
    assert Clip(name='x.mp4', path='', format='mp4', size=0, created=0, title='Heat (1995)').source == 'movie'
    page = client.get('/clips').get_data(as_text=True)
    assert 'data-add="source"' in page and '<option value="upload" data-label="Upload">Upload (1)</option>' in page
    assert 'data-source-link="tv"' in page and 'data-source="movie"' in page
    clip_page = client.get(f'/clips/{up}').get_data(as_text=True)
    assert 'href="/clips?source=upload" class="tag tag-source"' in clip_page
    # With S3 off, the upload dialog says how to get links instead of offering one.
    assert 'Share links are off' in page and 'name="share"' not in page


def chunked(client, path, chunk, **fields):
    """The Clips page's way: start, PUT the pieces, finish."""
    body = path.read_bytes()
    r = client.post('/api/clips/upload/start', json={'filename': path.name, 'size': len(body)})
    assert r.status_code == 201, r.get_json()
    uid = r.get_json()['id']
    for off in range(0, len(body), chunk):
        r = client.put(f'/api/clips/upload/{uid}?offset={off}', data=body[off:off + chunk], headers=HEADERS,
                       content_type='application/octet-stream')
        assert r.status_code == 200 and r.get_json()['received'] == min(off + chunk, len(body))
    return uid, client.post(f'/api/clips/upload/{uid}/finish', json=fields)


def test_chunked_upload_becomes_a_clip(client, svc, tmp_path):
    # Big files go up in pieces, because a reverse proxy cuts one long request off (Traefik: 60 s).
    src = tmp_path / 'screen_recording.mov'
    make_video(str(src), seconds=2)
    uid, r = chunked(client, src, 7000, title='Screen', tags='phone', favorite='1')
    assert r.status_code == 201, r.get_json()
    job = finished(client, r.get_json()['id'])
    assert job['state'] == 'done', job
    clip = svc.clips.get(job['clip'])
    assert clip.title == 'Screen' and clip.tags == ('phone',) and clip.favorite and clip.format == 'mp4'
    assert svc.clips.read_meta(clip.name)['uploaded']['filename'] == 'screen_recording.mov'
    # Finished uploads are gone: no more pieces, no second finish.
    assert client.put(f'/api/clips/upload/{uid}?offset=0', data=b'x', headers=HEADERS).status_code == 404
    assert client.post(f'/api/clips/upload/{uid}/finish', json={}).status_code == 404


def test_chunked_upload_retries_gaps_and_refusals(client, svc, tmp_path):
    src = tmp_path / 'clip.mp4'
    make_video(str(src), seconds=1)
    body = src.read_bytes()
    start = lambda **kw: client.post('/api/clips/upload/start', json={'filename': 'clip.mp4', 'size': len(body), **kw})
    assert client.post('/api/clips/upload/start', json={'filename': 'a.png', 'size': 10}).status_code == 400
    assert client.post('/api/clips/upload/start', json={'filename': 'a.mp4', 'size': 9 * 1024 ** 3}).status_code == 413
    assert client.post('/api/clips/upload/start', json={'filename': 'a.mp4'}).status_code == 400
    uid = start().get_json()['id']
    put = lambda off, data, headers=HEADERS: client.put(f'/api/clips/upload/{uid}?offset={off}', data=data,
                                                       headers=headers, content_type='application/octet-stream')
    assert put(0, body[:100], headers={}).status_code == 415  # the CSRF header, like the one-shot upload
    assert put(0, body[:100]).get_json()['received'] == 100
    gap = put(500, body[500:600])
    assert gap.status_code == 409 and gap.get_json()['received'] == 100  # tells the page where to carry on
    assert put(50, body[50:200]).get_json()['received'] == 200  # a piece sent again overwrites its part
    assert client.post(f'/api/clips/upload/{uid}/finish', json={}).status_code == 409  # not all there yet
    assert put(200, body[200:] + b'extra').status_code == 413  # past the announced size
    assert put(200, body[200:]).get_json()['received'] == len(body)
    assert (tmp_path / 'temp' / f'upload-{uid}' / 'source.mp4').read_bytes() == body
    # Cancelling throws the part away.
    other = start().get_json()['id']
    assert client.delete(f'/api/clips/upload/{other}', json={}).get_json() == {'cancelled': True}
    assert not (tmp_path / 'temp' / f'upload-{other}').exists()
    assert client.put('/api/clips/upload/../x?offset=0', data=b'x', headers=HEADERS).status_code == 404
    # A file that's too long is refused when finished, and its folder removed.
    svc.config.max_clip_seconds = 0.5
    try:
        r = client.post(f'/api/clips/upload/{uid}/finish', json={})
        assert r.status_code == 400 and 'at most' in r.get_json()['error']
    finally:
        svc.config.max_clip_seconds = 600
    assert not (tmp_path / 'temp' / f'upload-{uid}').exists()


def test_stale_chunked_uploads_are_swept(client, svc, tmp_path):
    import os
    import time
    uid = client.post('/api/clips/upload/start', json={'filename': 'a.mp4', 'size': 10}).get_json()['id']
    folder = tmp_path / 'temp' / f'upload-{uid}'
    old = time.time() - 2 * 3600
    for f in folder.iterdir():
        os.utime(f, (old, old))
    client.post('/api/clips/upload/start', json={'filename': 'b.mp4', 'size': 10})
    assert not folder.exists()
