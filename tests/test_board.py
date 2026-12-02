import json

from conftest import needs_ffmpeg, wait_for
from jclipper.clips import clean_tags
from test_subtitles import movie, post


def patch(client, url, body):
    return client.patch(url, data=json.dumps(body), content_type='application/json')


def test_clean_tags():
    assert clean_tags(' Reactions, #LOL,lol , ,  work   stuff ') == ['reactions', 'lol', 'work stuff']
    assert clean_tags(['A', 'b', 'a']) == ['a', 'b']
    assert len(clean_tags([str(i) for i in range(50)])) == 12
    assert clean_tags('x' * 99) == ['x' * 32]


def _make_clip(client, svc, start='0.5', end='1.5', fmt='mp4'):
    m = movie(svc, 'Test Movie')
    r = post(client, '/api/jobs', dict(media_id=m.id, start=start, end=end, format=fmt))
    jid = r.get_json()['id']
    job = wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed') else None)(
        client.get(f'/api/jobs/{jid}').get_json()), timeout=120)
    assert job['state'] == 'done', job
    return job['clip']


@needs_ffmpeg
def test_favorites_tags_and_filters(client, svc):
    a = _make_clip(client, svc, '0.5', '1.5')
    b = _make_clip(client, svc, '2.0', '3.0', 'gif')
    url = f'/api/clips/{a}'
    assert client.patch(url, data='favorite=1').status_code == 415  # JSON only (CSRF guard)
    assert patch(client, url, {}).status_code == 400
    r = patch(client, url, {'favorite': True, 'tags': 'Kenobi, reactions'}).get_json()
    assert r == {'name': a, 'favorite': True, 'tags': ['kenobi', 'reactions']}
    patch(client, f'/api/clips/{b}', {'tags': ['reactions']})
    assert client.get('/api/clips/tags').get_json()['tags'] == [{'tag': 'reactions', 'count': 2}, {'tag': 'kenobi', 'count': 1}]
    clip = svc.clips.get(a)
    assert clip.favorite and clip.tags == ('kenobi', 'reactions')
    assert patch(client, '/api/clips/nope.mp4', {'favorite': True}).status_code == 404

    page = client.get('/clips').get_data(as_text=True)
    assert '#kenobi' not in page and '#reactions' not in page  # tags are shown without a hash
    assert 'data-fav-filter' in page and 'data-tag="reactions"' in page and 'data-tag-link="kenobi"' in page
    assert f'data-fav="1" data-tags="kenobi|reactions"' in page

    clip_page = client.get(f'/clips/{a}').get_data(as_text=True)
    assert 'id="tag-editor"' in clip_page and '<option value="reactions">' in clip_page
    assert 'aria-pressed="true" title="Remove from favourites"' in clip_page

    board = client.get('/board').get_data(as_text=True)
    assert 'Reaction board' in board and 'data-board-tap' in board and 'id="board" class="grid' in board
    assert 'id="board-action"' in board and '<option value="download">' in board
    assert 'id="board-expiry"' not in board  # no S3 in this app: no link options
    # Play on the board: the whole clip, or only its sound (GIFs have none).
    assert '<option value="play">Play here</option>' in board and '<option value="sound">Play sound only</option>' in board
    assert 'data-format="mp4" data-sound="1"' in board and 'data-format="gif" data-sound="0"' in board
    assert 'data-fav="1"' in board  # favourites view by default once something is starred
    # Un-starring is stored too.
    assert patch(client, url, {'favorite': False}).get_json()['favorite'] is False
    for name in (a, b):
        svc.clips.delete(name)


def test_board_empty(client, svc):
    page = client.get('/board').get_data(as_text=True)
    assert 'Reaction board' in page and 'No clips yet' in page
    assert 'href="/board"' in client.get('/').get_data(as_text=True)  # in the menu


@needs_ffmpeg
def test_editor_output_controls(client, svc):
    m = movie(svc, 'Test Movie')
    page = client.get(f'/media/{m.id}/clip?start=00:00:00,500&end=00:00:03,200').get_data(as_text=True)
    for marker in ('id="sel-substyle"', 'data-subpos="top"', 'id="in-top-text"', 'id="chk-target"',
                   '<option value="50">50 MB (Nitro Basic)</option>', 'id="cap-top"'):
        assert marker in page, marker
