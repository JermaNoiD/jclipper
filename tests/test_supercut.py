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
