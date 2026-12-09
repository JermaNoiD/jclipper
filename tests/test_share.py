"""S3 share links, tested against an in-memory fake S3 client."""
import json
import time
from datetime import datetime, timezone

import pytest

from conftest import needs_ffmpeg, wait_for

pytestmark = needs_ffmpeg


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.fail_deletes = False

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        with open(path, 'rb') as f:
            self.objects[key] = {'body': f.read(), **(ExtraArgs or {})}

    def put_object(self, Bucket, Key, Body, **kw):
        self.objects[Key] = {'body': Body, **kw}
        self.puts = getattr(self, 'puts', 0) + 1

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise KeyError(Key)
        # Title-cased like RustFS returns them.
        return {'Metadata': {k.title(): v for k, v in self.objects[Key].get('Metadata', {}).items()}}

    def delete_objects(self, Bucket, Delete):
        if self.fail_deletes:
            raise ConnectionError('S3 down')
        for o in Delete['Objects']:
            self.objects.pop(o['Key'], None)
        return {}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        return f"https://s3.test/{Params['Bucket']}/{Params['Key']}?X-Amz-Expires={ExpiresIn}"

    def list_objects_v2(self, Bucket, Prefix='', ContinuationToken=None, page=2):
        # Tiny pages so pagination is exercised.
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        chunk = keys[start:start + page]
        resp = {'Contents': [{'Key': k, 'Size': len(self.objects[k]['body']),
                              'LastModified': datetime.now(timezone.utc)} for k in chunk],
                'IsTruncated': start + page < len(keys)}
        if resp['IsTruncated']:
            resp['NextContinuationToken'] = str(start + page)
        return resp


@pytest.fixture()
def s3_config(config):
    config.s3_endpoint = 'https://s3.example.com'
    config.s3_region = 'us-east-1'
    config.s3_bucket = 'clips'
    config.s3_key = 'k'
    config.s3_secret = 's'
    config.s3_link_format = 'basic'
    return config


@pytest.fixture()
def s3app(s3_config):
    from jclipper import create_app
    app = create_app(s3_config, scan=False)  # no background sweeper in tests
    app.config['TESTING'] = True
    fake = FakeS3()
    app.extensions['jclipper'].s3._client = fake
    app.extensions['jclipper'].library.scan()
    return app, fake


def post(client, url, body=None):
    return client.post(url, data=json.dumps(body or {}), content_type='application/json')


def make_clip(client, svc, fmt='mp4'):
    movie = next(m for m in svc.library.movies if m.title.startswith('Test Movie'))
    r = post(client, '/api/jobs', dict(media_id=movie.id, start='0.5', end='3.2', format=fmt))
    job_id = r.get_json()['id']
    job = wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed') else None)(client.get(f'/api/jobs/{job_id}').get_json()))
    assert job['state'] == 'done', job
    return job['clip']


@pytest.mark.parametrize('fmt', ['mp4', 'gif', 'mp3'])
def test_share_uploads_folder_with_page(s3app, fmt):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, fmt)
    r = post(client, f'/api/clips/{name}/share', {'expires_days': 7})
    assert r.status_code == 200, r.get_json()
    data = r.get_json()
    stem = name.rsplit('.', 1)[0]
    folder = 'Test_Movie_2020_' + stem.split('(2020)_')[1]
    assert sorted(fake.objects) == sorted([f'{folder}/clip.{fmt}', f'{folder}/clip.jpg', f'{folder}/clip.html',
                                           '_share/share.css', '_share/share.html', '_share/share.js'])
    assert data['url'] == f'https://s3.example.com/clips/{folder}/clip.html'
    stem = folder
    assert data['expires'] == pytest.approx(time.time() + 7 * 86400, abs=60)
    page = fake.objects[f'{stem}/clip.html']
    assert page['ContentType'] == 'text/html; charset=utf-8'
    html = page['body'].decode()
    media_url = data['url'].replace('clip.html', f'clip.{fmt}')
    assert 'Test Movie (2020)' in html
    assert 'href="https://s3.example.com/clips/_share/share.css"' in html
    assert 'src="https://s3.example.com/clips/_share/share.js"' in html
    assert f'id="jc-media"' in html and f'src="clip.{fmt}"' in html
    assert fake.objects['_share/share.js']['ContentType'].startswith('text/javascript')
    assert fake.objects['_share/share.css']['CacheControl'] == 'public, max-age=300'
    if fmt == 'mp4':
        assert f'<meta property="og:video" content="{media_url}">' in html
        assert 'og:image" content="' + data['url'].replace('clip.html', 'clip.jpg') in html
    elif fmt == 'gif':
        assert f'<meta property="og:image" content="{media_url}">' in html
    else:
        assert f'<meta property="og:audio" content="{media_url}">' in html
    assert fake.objects[f'{stem}/clip.{fmt}']['ContentType'] == svc.clips.get(name).mime


def test_update_expiry_does_not_reupload(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share', {'expires_days': 1})
    stem = svc.clips.get(name).s3['prefix']
    fake.objects[f'{stem}/clip.mp3']['marker'] = True
    r = post(client, f'/api/clips/{name}/share', {'expires_days': 0})
    assert r.get_json()['expires'] is None
    assert fake.objects[f'{stem}/clip.mp3'].get('marker') is True  # media not uploaded again
    assert '"expires": null' in fake.objects[f'{stem}/clip.html']['body'].decode()


def test_link_endpoint_reuses_share(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    a = post(client, f'/api/clips/{name}/link').get_json()['url']
    b = post(client, f'/api/clips/{name}/link').get_json()['url']
    assert a == b and a.endswith('/clip.html')


def test_link_with_expiry_sets_it(s3app):
    """Board taps set the share's expiry to the chosen lifetime from now (longer or shorter), same link."""
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    day = 86400
    r = post(client, f'/api/clips/{name}/link', {'expires_days': 30}).get_json()
    assert 29.9 * day < r['expires'] - time.time() <= 30 * day
    url = r['url']
    stem = svc.clips.get(name).s3['prefix']
    fake.objects[f'{stem}/clip.mp3']['marker'] = True
    # Shorter: updated, not just kept.
    r = post(client, f'/api/clips/{name}/link', {'expires_days': 1}).get_json()
    assert 0.9 * day < r['expires'] - time.time() <= day and r['url'] == url
    assert fake.objects[f'{stem}/clip.mp3'].get('marker') is True  # the clip itself isn't uploaded again
    # Never, then back to 7 days.
    assert post(client, f'/api/clips/{name}/link', {'expires_days': 0}).get_json()['expires'] is None
    r = post(client, f'/api/clips/{name}/link', {'expires_days': 7}).get_json()
    assert 6.9 * day < r['expires'] - time.time() <= 7 * day and r['url'] == url
    # Without a choice (Copy link on the clip pages) the current expiry stays.
    assert post(client, f'/api/clips/{name}/link').get_json()['expires'] == r['expires']
    assert post(client, f'/api/clips/{name}/link', {'expires_days': -3}).status_code == 400


def test_unshare_and_delete_remove_objects(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    a = make_clip(client, svc, 'mp3')
    b = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{a}/share')
    post(client, f'/api/clips/{b}/share')
    clip_keys = lambda: sorted(k for k in fake.objects if not k.startswith('_share/'))  # noqa: E731
    assert len(clip_keys()) == 6
    r = client.delete(f'/api/clips/{a}/share', content_type='application/json', data='{}')
    assert r.get_json()['removed'] is True
    assert len(clip_keys()) == 3 and svc.clips.get(a).s3 == {}
    r = client.delete(f'/api/clips/{b}', content_type='application/json', data='{}')
    assert r.get_json()['warning'] is None
    assert clip_keys() == []
    assert len(fake.objects) == 3  # shared _share/ assets stay


def test_delete_all_removes_shares_and_legacy_keys(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    a = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{a}/share')
    from jclipper.s3 import legacy_object_key
    legacy = legacy_object_key(a, 'mp3')
    fake.objects[legacy] = {'body': b'old'}  # uploaded by a previous version, no metadata
    r = post(client, '/api/clips/clear')
    assert r.get_json()['deleted'] == 1
    assert sorted(fake.objects) == ['_share/share.css', '_share/share.html', '_share/share.js']


def test_expired_shares_are_swept(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share', {'expires_days': 1})
    meta = svc.clips.read_meta(name)
    meta['s3']['expires'] = time.time() - 5
    svc.clips.write_meta(name, meta)
    assert svc.s3.sweep() == 1
    assert not [k for k in fake.objects if not k.startswith('_share/')] and svc.clips.get(name).s3 == {}
    assert svc.clips.get(name) is not None  # the local clip stays


def test_failed_s3_delete_is_retried(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share')
    fake.fail_deletes = True
    r = client.delete(f'/api/clips/{name}', content_type='application/json', data='{}')
    assert r.status_code == 200 and 'retry' in r.get_json()['warning']
    assert svc.clips.get(name) is None and len(fake.objects) == 6
    fake.fail_deletes = False
    svc.s3.sweep()
    assert sorted(fake.objects) == ['_share/share.css', '_share/share.html', '_share/share.js']


def test_presigned_mode_shares_media_only(s3app):
    app, fake = s3app
    svc = app.extensions['jclipper']
    svc.config.s3_link_format = 'presigned'
    client = app.test_client()
    name = make_clip(client, svc, 'mp3')
    data = post(client, f'/api/clips/{name}/share', {'expires_days': 1}).get_json()
    assert int(data['url'].split('X-Amz-Expires=')[1]) in range(86390, 86401) and '/clip.mp3' in data['url']
    assert not any(k.endswith('.html') for k in fake.objects)


def test_share_validation(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    assert post(client, f'/api/clips/{name}/share', {'expires_days': -1}).status_code == 400
    assert post(client, f'/api/clips/{name}/share', {'expires_days': 'x'}).status_code == 400
    assert post(client, '/api/clips/nope.mp4/share').status_code == 404


def test_clip_page_shows_share_panel(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share', {'expires_days': 30})
    html = client.get(f'/clips/{name}').get_data(as_text=True)
    assert 'share-panel' in html and '"shared": true' in html
    assert 'Expires in 4 weeks' in client.get('/clips').get_data(as_text=True)


def test_assets_sync_only_when_changed(s3app):
    app, fake = s3app
    svc = app.extensions['jclipper']
    svc.s3.ensure_assets(force=True)
    first = fake.puts
    assert first == 3
    svc.s3.ensure_assets(force=True)
    assert fake.puts == first  # unchanged: nothing re-uploaded
    fake.objects['_share/share.css']['Metadata'] = {'jclipper-sha256': 'stale'}
    svc.s3.ensure_assets(force=True)
    assert fake.puts == first + 1


def test_existing_share_keeps_folder_and_old_pages_refresh(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share')
    meta = svc.clips.read_meta(name)
    # Simulate a share made by the earlier layout: different folder, old page version.
    old_prefix = 'Old_(Folder)'
    for kind in ('media_key', 'poster_key', 'page_key'):
        key = meta['s3'][kind]
        new_key = key.replace(meta['s3']['prefix'], old_prefix)
        fake.objects[new_key] = fake.objects.pop(key)
        meta['s3'][kind] = new_key
    meta['s3']['prefix'] = old_prefix
    meta['s3'].pop('page_version')
    svc.clips.write_meta(name, meta)
    from flask import render_template
    with app.app_context():
        assert svc.s3.refresh_pages(lambda **ctx: render_template('share_page.html', **ctx)) == 1
    info = svc.clips.get(name).s3
    assert info['prefix'] == old_prefix and info['page_version'] == 2
    assert info['url'].endswith('/Old_%28Folder%29/clip.html')
    assert '_share/share.js' in fake.objects[f'{old_prefix}/clip.html']['body'].decode()


# ----- Shares page (bucket inventory) ---------------------------------------------

def delete(client, url, body=None):
    return client.delete(url, data=json.dumps(body or {}), content_type='application/json')


def by_prefix(client):
    data = client.get('/api/shares').get_json()
    return data, {e['prefix'] or e.get('key'): e for e in data['entries']}


def test_inventory_classifies_bucket_contents(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    live = make_clip(client, svc, 'mp3')
    soon = make_clip(client, svc, 'mp3')
    gone = make_clip(client, svc, 'mp3')
    broken = make_clip(client, svc, 'mp3')
    for name, days in ((live, 30), (soon, 1), (gone, 0), (broken, 0)):
        post(client, f'/api/clips/{name}/share', {'expires_days': days})
    p = {n: svc.clips.get(n).s3['prefix'] for n in (live, soon, gone, broken)}
    for k in [k for k in fake.objects if k.startswith(p[gone] + '/')]:
        del fake.objects[k]  # whole folder cleaned out behind JClipper's back
    del fake.objects[f'{p[broken]}/clip.mp3']  # one file missing
    fake.objects['Stray_Folder/clip.mp4'] = {'body': b'x' * 10}
    fake.objects['Old_Title/video_00-00-01.000_to_00-00-02.000.mp4'] = {'body': b'old'}
    fake.objects['loose.txt'] = {'body': b'hi'}

    data, e = by_prefix(client)
    assert e[p[live]]['status'] == 'active' and e[p[live]]['clip']['name'] == live
    assert {'clip.mp3', 'clip.html'} <= {f['name'] for f in e[p[live]]['files']}
    assert e[p[soon]]['status'] == 'expiring'
    assert e[p[gone]]['status'] == 'missing' and e[p[gone]]['files'] == []
    assert e[p[broken]]['status'] == 'incomplete' and e[p[broken]]['missing'] == ['clip.mp3']
    assert e['Stray_Folder']['status'] == 'orphan' and e['Stray_Folder']['clip'] is None
    assert e['Old_Title']['status'] == 'legacy'
    assert e['loose.txt']['status'] == 'orphan'
    assert '_share' not in e and data['assets']['missing'] == []
    assert data['problems'] == 4  # missing, incomplete, 2 orphans
    assert data['objects'] == len(fake.objects)


def test_expired_share_shows_until_swept(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share', {'expires_days': 1})
    meta = svc.clips.read_meta(name)
    meta['s3']['expires'] = time.time() - 5
    svc.clips.write_meta(name, meta)
    _, e = by_prefix(client)
    assert e[meta['s3']['prefix']]['status'] == 'expired'
    r = post(client, '/api/shares/sweep').get_json()
    assert r['removed'] == 1
    data, e = by_prefix(client)
    assert data['entries'] == [] and data['last_sweep']


def test_repair_reuploads_missing_files_and_keeps_expiry(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp4')
    first = post(client, f'/api/clips/{name}/share', {'expires_days': 7}).get_json()
    prefix = svc.clips.get(name).s3['prefix']
    for k in [k for k in fake.objects if k.startswith(prefix + '/')]:
        del fake.objects[k]
    r = post(client, f'/api/clips/{name}/share')  # no expires_days: keep the current expiry
    assert r.status_code == 200
    assert r.get_json()['expires'] == pytest.approx(first['expires'])
    assert {f'{prefix}/clip.mp4', f'{prefix}/clip.jpg', f'{prefix}/clip.html'} <= set(fake.objects)
    _, e = by_prefix(client)
    assert e[prefix]['status'] == 'active'


def test_delete_folder_from_shares_page(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share')
    prefix = svc.clips.get(name).s3['prefix']
    fake.objects['Stray/a.mp4'] = {'body': b'1'}
    fake.objects['Stray/b.jpg'] = {'body': b'2'}
    fake.objects['loose.txt'] = {'body': b'3'}

    r = delete(client, '/api/shares', {'prefix': prefix}).get_json()
    assert r['ok'] and r['clips'] == [name] and r['warning'] is None
    assert not any(k.startswith(prefix + '/') for k in fake.objects)
    assert svc.clips.get(name).s3 == {} and svc.clips.get(name) is not None  # clip stays, unshared

    assert delete(client, '/api/shares', {'prefix': 'Stray'}).get_json()['deleted'] == 2
    assert delete(client, '/api/shares', {'key': 'loose.txt'}).get_json()['ok']
    assert sorted(fake.objects) == ['_share/share.css', '_share/share.html', '_share/share.js']


def test_forget_missing_share(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share')
    prefix = svc.clips.get(name).s3['prefix']
    for k in [k for k in fake.objects if k.startswith(prefix + '/')]:
        del fake.objects[k]
    r = delete(client, '/api/shares', {'prefix': prefix}).get_json()
    assert r['clips'] == [name] and svc.clips.get(name).s3 == {}


@pytest.mark.parametrize('body', [{'prefix': '_share'}, {'prefix': ''}, {'prefix': 'a/b'}, {'prefix': '..'}, {'key': 'a/b'}])
def test_shares_delete_rejects_bad_targets(s3app, body):
    app, fake = s3app
    svc = app.extensions['jclipper']
    svc.s3.ensure_assets(force=True)
    r = delete(app.test_client(), '/api/shares', body)
    assert r.status_code == 400
    assert len(fake.objects) == 3


def test_assets_resync_restores_missing_files(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    svc.s3.ensure_assets(force=True)
    del fake.objects['_share/share.js']
    data, _ = by_prefix(client)
    assert data['assets']['missing'] == ['share.js']
    assert post(client, '/api/shares/assets').status_code == 200
    assert '_share/share.js' in fake.objects


def test_shares_page_renders_and_reports_s3_errors(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share')
    html = client.get('/shares').get_data(as_text=True)
    assert 'id="shares-data"' in html and name in html
    assert 'href="/shares"' in client.get('/clips').get_data(as_text=True)  # nav link

    def boom(**kw):
        raise ConnectionError('RustFS is down')
    fake.list_objects_v2 = boom
    r = client.get('/shares')
    assert r.status_code == 200 and 'RustFS is down' in r.get_data(as_text=True)
    assert client.get('/api/shares').status_code == 502


def test_shares_page_hidden_without_s3(app):
    client = app.test_client()
    assert client.get('/shares').status_code == 404
    assert client.get('/api/shares').status_code == 404
    assert 'href="/shares"' not in client.get('/clips').get_data(as_text=True)


def test_new_thumbnail_frame_updates_the_share_poster(s3app):
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc)
    url = post(client, f'/api/clips/{name}/share', {'expires_days': 7}).get_json()['url']
    folder = url.split('/clips/', 1)[1].rsplit('/', 1)[0]
    poster_before = fake.objects[f'{folder}/clip.jpg']['body']
    r = post(client, f'/api/clips/{name}/thumbnail', {'at': 0.1})
    assert r.status_code == 200 and r.get_json()['warning'] is None
    assert fake.objects[f'{folder}/clip.jpg']['body'] != poster_before
    page = fake.objects[f'{folder}/clip.html']['body'].decode()
    assert f'content="{url.replace("clip.html", "clip.jpg")}?v=100"' in page  # link apps re-fetch the image
    svc.clips.delete(name)


def test_shares_page_thumbnail_follows_a_new_frame(s3app):
    """Thumbnails are cached a day, so the Shares page links them with the chosen frame's version."""
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp4')
    post(client, f'/api/clips/{name}/share', {'expires_days': 7})
    prefix = svc.clips.get(name).s3['prefix']
    poster = fake.objects[f'{prefix}/clip.jpg']['body']
    assert by_prefix(client)[1][prefix]['clip']['thumb_version'] is None
    r = post(client, f'/api/clips/{name}/thumbnail', {'at': 2.0}).get_json()
    assert r['warning'] is None and r['thumb_url'].endswith('?v=2000')
    assert by_prefix(client)[1][prefix]['clip']['thumb_version'] == 2000
    assert fake.objects[f'{prefix}/clip.jpg']['body'] != poster  # the S3 poster was replaced too
    assert "'.jpg' + (e.clip.thumb_version ? '?v='" in client.get('/shares').get_data(as_text=True)


def test_share_page_tracking_script(s3app):
    from flask import render_template
    app, fake = s3app
    client, svc = app.test_client(), app.extensions['jclipper']
    name = make_clip(client, svc, 'mp3')
    post(client, f'/api/clips/{name}/share', {'expires_days': 7})
    prefix = svc.clips.get(name).s3['prefix']
    assert 'data-site-id' not in fake.objects[f'{prefix}/clip.html']['body'].decode()
    assert svc.clips.get(name).s3['page_version'] == 2  # no script: existing pages are left alone
    # A script (as pasted in Settings) goes into every share page's head, as entered...
    snippet = '<script src="https://stats.example.com/script.js" data-site-id="7" defer></script>'
    svc.config.share_page_head = snippet
    render = lambda **ctx: render_template('share_page.html', **ctx)  # noqa: E731
    with app.app_context():
        assert svc.s3.refresh_pages(render) == 1  # ...including pages shared before it was set
        assert svc.s3.refresh_pages(render) == 0
    html = fake.objects[f'{prefix}/clip.html']['body'].decode()
    assert snippet in html and html.index(snippet) < html.index('</head>')
    # Changing it re-renders again; JClipper's own pages never carry it.
    svc.config.share_page_head = snippet.replace('"7"', '"8"')
    with app.app_context():
        assert svc.s3.refresh_pages(render) == 1
    assert 'data-site-id="8"' in fake.objects[f'{prefix}/clip.html']['body'].decode()
    for page in ('/', '/clips', f'/clips/{name}', '/shares'):
        assert 'stats.example.com' not in client.get(page).get_data(as_text=True), page
    # The Settings page shows it in a text box (escaped), and checks what's saved.
    from jclipper import settings
    s = settings.BY_ENV['SHARE_PAGE_HEAD']
    assert settings.validate(s, '  ' + snippet + '\n') == snippet
    with pytest.raises(ValueError):
        settings.validate(s, 'https://stats.example.com/script.js')
    with pytest.raises(ValueError):
        settings.validate(s, '<script>' + 'x' * 5000)
    assert settings.validate(s, '') == ''
