import subprocess

from conftest import needs_ffmpeg, wait_for
from jclipper import media as ff
from jclipper import supercut as sc
from test_subtitles import movie, post


def test_segment_command_letterboxes_and_adds_silence():
    info = ff.MediaInfo(duration=100, width=1920, height=800, fps=24)
    cmd = sc.segment_command('/m.mkv', '/o.mp4', 10, 3.5, info, 1280, 720, None, '/t.ass')
    assert cmd.index('-t') < cmd.index('-i')  # input-limited
    assert cmd[cmd.index('-frames:v') + 1] == '105'  # 3.5s at 30fps, a whole number of frames
    assert 'apad,atrim=end=3.500000' in cmd[cmd.index('-af') + 1]  # audio exactly as long as the video
    assert 'anullsrc=channel_layout=stereo:sample_rate=48000' in cmd and '1:a:0' in cmd
    vf = cmd[cmd.index('-vf') + 1]
    assert 'force_original_aspect_ratio=decrease' in vf and 'pad=1280:720' in vf and 'fps=30' in vf
    assert 'subtitles=filename=/t.ass' in vf and vf.endswith('format=yuv420p,' + ff.BT709_PARAMS)
    with_audio = sc.segment_command('/m.mkv', '/o.mp4', 10, 3.5, info, 1280, 720, 1, None)
    assert '0:a:1' in with_audio and 'anullsrc' not in ' '.join(with_audio) and 'subtitles' not in ' '.join(with_audio)


def test_concat_command_joins_by_filter():
    cmd = sc.concat_command(['/w/a.mkv', "/w/it's.mkv", '/w/c.mkv'], '/w/out.mp4')
    assert cmd.count('-i') == 3 and "/w/it's.mkv" in cmd
    graph = cmd[cmd.index('-filter_complex') + 1]
    assert graph == ('[0:v:0][0:a:0][1:v:0][1:a:0][2:v:0][2:a:0]concat=n=3:v=1:a=1[cv][ca];'
                     '[cv]setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[v];'
                     '[ca]asetpts=N/SR/TB[a]')
    assert cmd[-1] == '/w/out.mp4' and '+faststart' in cmd


def _wait(client, jid):
    return wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed', 'cancelled') else None)(
        client.get(f'/api/jobs/{jid}').get_json()), timeout=180)


@needs_ffmpeg
def test_supercut_end_to_end(client, svc):
    a, b = movie(svc, 'Test Movie'), movie(svc, 'Direct Play')
    items = [dict(media_id=a.id, start='00:00:01,000', end='00:00:02,000'),
             dict(media_id=b.id, start='00:00:02,500', end='00:00:03,500'),
             dict(media_id=a.id, start='00:00:03,000', end='00:00:04,000')]
    r = post(client, '/api/supercut', dict(query="it's a test", items=items, pad=0.2, height=480, subs=True, labels=True))
    assert r.status_code == 201, r.get_json()
    job = _wait(client, r.get_json()['id'])
    assert job['state'] == 'done' and not job['error'], job
    name = job['clip']
    assert name.startswith("Supercut_it's_a_test_3_lines_854x480") and name.endswith('.mp4')
    clip = svc.clips.get(name)
    assert clip.title == 'Supercut: “it\'s a test”' and clip.flags == ('supercut',)
    assert [line['media_id'] for line in clip.supercut['lines']] == [a.id, b.id, a.id]
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,width,height:format=duration',
                          '-of', 'compact=p=0:nk=1', clip.path], capture_output=True, text=True).stdout.split()
    assert 'video|854|480' in out and 'audio' in out
    duration = float(out[-1])
    assert 4.0 < duration < 4.6  # three 1s lines + 0.2s each side
    tags = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v', '-show_entries',
                           'stream=color_space,color_transfer,color_primaries,color_range', '-of', 'compact=p=0:nk=1',
                           clip.path], capture_output=True, text=True).stdout.strip()
    assert tags == 'tv|bt709|bt709|bt709'
    # Continuous timestamps: a constant 30 fps all the way through the joins.
    pts = sorted(float(x) for x in subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v', '-show_entries',
                 'packet=pts_time', '-of', 'csv=p=0', clip.path], capture_output=True, text=True).stdout.split())
    assert all(abs((b - a) - 1 / 30) < 0.004 for a, b in zip(pts, pts[1:]))
    apts = sorted(float(x.strip(',')) for x in subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a',
                  '-show_entries', 'packet=pts_time', '-of', 'csv=p=0', clip.path], capture_output=True, text=True).stdout.split())
    assert all(abs((b - a) - 1024 / 48000) < 0.001 for a, b in zip(apts, apts[1:]))  # audio continuous too
    page = client.get(f'/clips/{name}').get_data(as_text=True)
    assert '3 lines in this supercut' in page and 'Supercut</span>' in page
    assert f'/media/{b.id}/clip?start=' in page
    svc.clips.delete(name)


@needs_ffmpeg
def test_supercut_validation(client, svc):
    a = movie(svc, 'Test Movie')
    line = dict(media_id=a.id, start='1', end='2')
    bad = lambda **kw: post(client, '/api/supercut', dict(dict(query='x', items=[line, line]), **kw))  # noqa: E731
    assert bad(items=[line]).status_code == 400
    assert bad(items=[line] * (sc.MAX_LINES + 1)).status_code == 400
    assert bad(height=999).status_code == 400
    assert bad(items=[line, dict(line, media_id='nope')]).status_code == 404
    assert bad(items=[line, dict(line, end='0')]).status_code == 400
    assert bad(items=[line, dict(line, start='0', end='45')]).status_code == 400  # one line too long
    r = bad(items=[dict(media_id=a.id, start='0', end='29')] * 25)  # 25 x 29s > MAX_CLIP_SECONDS
    assert r.status_code == 400 and 'MAX_CLIP_SECONDS' in r.get_json()['error']


@needs_ffmpeg
def test_search_page_has_supercut(client, svc):
    page = client.get('/search?kind=movies').get_data(as_text=True)
    assert 'id="sc-toggle"' in page and 'id="sc-panel"' in page and 'value="oldest"' in page
    tv = client.get('/search?kind=tv').get_data(as_text=True)
    assert 'value="oldest"' not in tv  # no years for episodes


def test_fit_scaling_keeps_even_dimensions():
    hdr = ff.MediaInfo(width=3840, height=1606, color_transfer='smpte2084', color_primaries='bt2020', color_space='bt2020nc')
    sdr = ff.MediaInfo(width=1920, height=803)
    for info in (hdr, sdr):
        assert 'force_original_aspect_ratio=decrease:force_divisible_by=2' in ff.video_filters(info, 854, 480, fit=True)[0]


@needs_ffmpeg
def test_hdr_source_with_an_odd_fitted_height_encodes(tmp_path):
    """zscale (HDR tone mapping) refuses odd frame sizes: 1920x806 fitted into 854x480 is 854x359."""
    src = str(tmp_path / 'hdr.mkv')
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=1920x806:rate=24', '-f', 'lavfi', '-i',
                    'sine', '-t', '2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-x264-params',
                    'colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc', '-c:a', 'aac', src], check=True)
    info = ff.probe(src)
    assert info.hdr_transfer == 'smpte2084'
    out = str(tmp_path / 'piece.mkv')
    proc = subprocess.run(sc.segment_command(src, out, 0.5, 1.0, info, 854, 480, 0, None), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-800:]
    from jclipper.jobs import _check_piece
    _check_piece(out)


@needs_ffmpeg
def test_a_piece_with_no_frames_is_rejected(tmp_path):
    """Starting past the end of the video: ffmpeg exits 0 but writes only a header, which broke the join."""
    from jclipper.jobs import _check_piece
    src = str(tmp_path / 'short.mkv')
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=24', '-f', 'lavfi', '-i',
                    'sine', '-t', '2', '-c:v', 'libx264', '-c:a', 'aac', src], check=True)
    out = str(tmp_path / 'piece.mkv')
    subprocess.run(sc.segment_command(src, out, 30.0, 1.0, ff.probe(src), 854, 480, 0, None), capture_output=True)
    import pytest
    with pytest.raises(ff.FFmpegError):
        _check_piece(out)


@needs_ffmpeg
def test_supercut_skips_lines_past_the_end_of_the_video(client, svc):
    a = movie(svc, 'Test Movie')
    duration = ff.probe(a.path).duration
    items = [dict(media_id=a.id, start='1', end='2'),
             dict(media_id=a.id, start=str(duration + 60), end=str(duration + 61)),  # subtitles from another cut
             dict(media_id=a.id, start='3', end='4')]
    r = post(client, '/api/supercut', dict(query='skip test', items=items, pad=0, height=480, subs=False, labels=False))
    assert r.status_code == 201, r.get_json()
    job = _wait(client, r.get_json()['id'])
    assert job['state'] == 'done', job
    assert job['error'] == 'Skipped 1 line: Test Movie (2020) (its subtitles are for a different version of the video).'
    clip = svc.clips.get(job['clip'])
    assert 1.9 < clip.duration < 2.2  # only the two good lines
    assert clip.supercut['skipped'] == ['Test Movie (2020)']
    svc.clips.delete(job['clip'])


@needs_ffmpeg
def test_clips_page_shows_jobs_in_progress(client, svc):
    a = movie(svc, 'Test Movie')
    r = post(client, '/api/supercut', dict(query='progress', items=[dict(media_id=a.id, start='1', end='2')] * 2,
                                           pad=0, height=480, subs=False, labels=False))
    jid = r.get_json()['id']
    listed = [j for j in client.get('/api/jobs').get_json()['jobs'] if j['id'] == jid]
    assert listed and listed[0]['title'] == 'Supercut: “progress”' and listed[0]['kind'] == 'supercut'
    assert listed[0]['format'] == 'mp4' and listed[0]['state'] in ('queued', 'running', 'done')
    page = client.get('/clips').get_data(as_text=True)
    assert 'id="job-card"' in page and 'data-jobs=' in page
    job = _wait(client, jid)
    assert job['state'] == 'done'
    # Finished jobs stay listed for a while, so an open Clips page can swap in the real card.
    assert any(j['id'] == jid and j['clip'] == job['clip'] for j in client.get('/api/jobs').get_json()['jobs'])
    card = client.get(f"/clips/{job['clip']}/card")
    assert card.status_code == 200
    html = card.get_data(as_text=True)
    assert html.lstrip().startswith('<article') and 'data-clip=' in html and 'data-name="supercut' in html
    assert client.get('/clips/nope.mp4/card').status_code == 404
    svc.clips.delete(job['clip'])


@needs_ffmpeg
def test_job_cards_link_back_to_where_they_were_made(client, svc):
    from urllib.parse import parse_qs, urlparse
    a = movie(svc, 'Test Movie')
    r = post(client, '/api/jobs', dict(media_id=a.id, start='2', end='3.5', format='gif', scale=0.5, crf=30,
                                       burn_subs=True, sub_offset=0.5, top_text='TOP', target_mb=10))
    job = r.get_json()
    url = urlparse(job['source_url'])
    q = parse_qs(url.query)
    assert url.path == f'/media/{a.id}/clip' and q['job'] == [job['id']]
    assert (q['start'], q['end']) == (['1.500'], ['3.000'])  # subtitle time; the editor re-applies the shift
    assert client.get(job['source_url']).status_code == 200
    s = job['settings']
    assert (s['format'], s['scale'], s['crf'], s['burn_subs'], s['sub_offset'], s['top_text'], s['target_mb']) == \
        ('gif', 0.5, 30, True, 0.5, 'TOP', 10)
    assert any(j['id'] == job['id'] and j['source_url'] for j in client.get('/api/jobs').get_json()['jobs'])
    done = _wait(client, job['id'])
    svc.clips.delete(done['clip'])
    sc_job = post(client, '/api/supercut', dict(query='good evening', items=[dict(media_id=a.id, start='1', end='2')] * 2,
                                                pad=0, height=480, subs=False, labels=False)).get_json()
    assert sc_job['source_url'] == '/search?q=good+evening&kind=movies' and sc_job['settings'] is None
    svc.clips.delete(_wait(client, sc_job['id'])['clip'])
