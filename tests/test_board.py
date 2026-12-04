import json
import re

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
    assert 'data-filter-bar data-target="#clip-grid"' in page and 'data-add-fav' in page
    assert '<option value="reactions">reactions (2)</option>' in page and 'data-tag-link="kenobi"' in page
    # Tags are a type-to-find box like titles (a long list in a dropdown is hard to use).
    tag_box = page[page.index('aria-label="Filter by tag"') - 400:page.index('reactions (2)')]
    assert 'data-combo' in tag_box and '<select data-add="tag" data-icon="fas fa-tag" hidden>' in tag_box
    assert f'data-fav="1" data-tags="kenobi|reactions"' in page

    clip_page = client.get(f'/clips/{a}').get_data(as_text=True)
    assert 'id="tag-editor"' in clip_page and '<option value="reactions">' in clip_page
    assert 'aria-pressed="true" title="Remove from favourites"' in clip_page

    # The condensed view (the old reaction board): tiles, and a Tap Action choice that starts at Open clip.
    board = client.get('/clips?view=condensed').get_data(as_text=True)
    assert 'class="board-tile group"' in board and 'data-view="condensed"' in board and 'class="board-tile group"' not in page
    assert 'id="board-action"' in board and '<option value="download">' in board and 'id="board-action"' not in page
    assert re.search(r'id="board-action"[^>]*>\s*<option value="open">Open clip</option>', board)
    assert 'id="board-expiry"' not in board  # no S3 in this app: no link options
    # Play on the board: the whole clip, or only its sound (GIFs have none).
    assert '<option value="play">Play here</option>' in board and '<option value="sound">Play sound only</option>' in board
    assert 'data-format="mp4" data-sound="1"' in board and 'data-format="gif" data-sound="0"' in board
    # Clip type is a filter pill too (on the Board and the Clips page).
    assert '<option value="gif" data-label="GIF">GIF (1)</option>' in board and 'data-add="format"' in page
    assert 'data-filter-bar data-target="#clip-grid">' in board  # same filters as the cards, no favourites default
    assert 'data-title="Test Movie (2020)" data-year="2020"' in board
    # Un-starring is stored too.
    assert patch(client, url, {'favorite': False}).get_json()['favorite'] is False
    for name in (a, b):
        svc.clips.delete(name)


def test_board_empty(client, svc):
    page = client.get('/clips?view=condensed').get_data(as_text=True)
    assert 'No clips yet' in page
    assert 'href="/board"' not in client.get('/').get_data(as_text=True)  # no separate menu item any more


def test_clips_view_is_remembered_and_board_redirects(client, svc):
    r = client.get('/clips?view=condensed')
    assert 'jc_clips_view=condensed' in r.headers.get('Set-Cookie', '')
    assert 'data-view="condensed"' in client.get('/clips').get_data(as_text=True)  # the cookie picks the view
    assert 'data-view="cards"' in client.get('/clips?view=cards').get_data(as_text=True)
    assert 'data-view="cards"' in client.get('/clips').get_data(as_text=True)
    assert 'data-view="cards"' in client.get('/clips?view=bogus').get_data(as_text=True)
    # Old Board links (bookmarks, home-screen icons) open the condensed view with their filters.
    r = client.get('/board?tag=funny&tag=sad&fav=1')
    assert r.status_code == 302
    loc = r.headers['Location']
    assert loc.startswith('/clips?') and 'view=condensed' in loc and 'tag=funny' in loc and 'tag=sad' in loc and 'fav=1' in loc


@needs_ffmpeg
def test_editor_output_controls(client, svc):
    m = movie(svc, 'Test Movie')
    page = client.get(f'/media/{m.id}/clip?start=00:00:00,500&end=00:00:03,200').get_data(as_text=True)
    for marker in ('id="sel-substyle"', 'data-subpos="top"', 'id="in-top-text"', 'id="chk-target"',
                   '<option value="50">50 MB (Nitro Basic)</option>', 'id="cap-top"'):
        assert marker in page, marker


@needs_ffmpeg
def test_clip_page_links_edit_a_copy_and_movie_filters(client, svc):
    from urllib.parse import parse_qs, urlparse
    import html as htmlmod
    m = movie(svc, 'Test Movie')
    r = post(client, '/api/jobs', dict(media_id=m.id, start='2', end='3', format='gif', scale=0.5, crf=30,
                                       burn_subs=True, sub_offset=0.5, sub_position='top', top_text='TOP', bottom_text=''))
    jid = r.get_json()['id']
    job = wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed') else None)(
        client.get(f'/api/jobs/{jid}').get_json()), timeout=120)
    name = job['clip']
    try:
        page = client.get(f'/clips/{name}').get_data(as_text=True)
        assert 'Edit as new clip' not in page and 'More from this movie' not in page
        edit = htmlmod.unescape(re.search(r'href="([^"]+)"[^>]*>\s*<i class="fas fa-pen"></i> Edit a copy', page).group(1))
        q = parse_qs(urlparse(edit).query)
        assert urlparse(edit).path == f'/media/{m.id}/clip' and q['from'] == [name]
        assert (q['start'], q['end']) == (['1.500'], ['2.500'])  # subtitle time; the editor re-applies the shift
        assert 'New clip from this movie</a>' in page and f'href="/media/{m.id}"' in page
        more = htmlmod.unescape(re.search(r'href="([^"]+)"[^>]*><i class="fas fa-film"></i> More clips from this movie', page).group(1))
        assert parse_qs(urlparse(more).query) == {'title': ['Test Movie (2020)']}
        # The editor opens with the clip's settings.
        editor = client.get(edit).get_data(as_text=True)
        settings = json.loads(re.search(r'settings: (\{.*?\}),', editor).group(1))
        assert (settings['format'], settings['scale'], settings['crf'], settings['burn_subs'], settings['sub_offset'],
                settings['sub_position'], settings['top_text']) == ('gif', 0.5, 30, True, 0.5, 'top', 'TOP')
        assert 'settings: null' in client.get(f'/media/{m.id}/clip?start=1&end=2').get_data(as_text=True)
        # Clips page: movie and year filters, and the data they match on.
        clips = client.get('/clips').get_data(as_text=True)
        assert '<option value="Test Movie (2020)">Test Movie (2020) (' in clips and 'data-combo' in clips and 'data-add-text="year"' in clips
        assert 'data-title="Test Movie (2020)" data-year="2020"' in clips
    finally:
        svc.clips.delete(name)



@needs_ffmpeg
def test_board_includes_audio_clips(client, svc):
    a = _make_clip(client, svc, '0.5', '1.5', 'mp3')
    try:
        board = client.get('/clips?view=condensed').get_data(as_text=True)
        assert f'{a}' in board and 'data-format="mp3" data-sound="1"' in board and 'fa-music' in board
    finally:
        svc.clips.delete(a)


@needs_ffmpeg
def test_choose_the_thumbnail_frame(client, svc):
    import hashlib
    a = _make_clip(client, svc, '0.5', '3.5')
    g = _make_clip(client, svc, '0.5', '2.5', 'gif')
    s = _make_clip(client, svc, '0.5', '1.5', 'mp3')
    try:
        thumb = lambda n: hashlib.md5(client.get(f'/thumbs/{n}.jpg').get_data()).hexdigest()
        before = thumb(a)
        assert svc.clips.get(a).thumb_time == 1.5  # default: the middle
        page = client.get(f'/clips/{a}').get_data(as_text=True)
        assert 'id="thumb-panel"' in page and 'Use the current frame' in page
        r = post(client, f'/api/clips/{a}/thumbnail', {'at': 0.2})
        assert r.status_code == 200, r.get_json()
        d = r.get_json()
        assert d['at'] == 0.2 and d['thumb_url'] == f'/thumbs/{a}.jpg?v=200' and d['warning'] is None
        assert thumb(a) != before  # a different frame
        assert svc.clips.read_meta(a)['thumb_at'] == 0.2
        assert f'/thumbs/{a}.jpg?v=200' in client.get('/clips').get_data(as_text=True)  # cache-busted everywhere
        # GIFs pick a time with a slider.
        assert 'id="thumb-range"' in client.get(f'/clips/{g}').get_data(as_text=True)
        assert post(client, f'/api/clips/{g}/thumbnail', {'at': 1.0}).get_json()['at'] == 1.0
        # Bad input.
        assert post(client, f'/api/clips/{a}/thumbnail', {'at': 9}).status_code == 400
        assert post(client, f'/api/clips/{a}/thumbnail', {'at': 'x'}).status_code == 400
        assert post(client, f'/api/clips/{s}/thumbnail', {'at': 0.1}).status_code == 400  # audio
        assert client.post(f'/api/clips/{a}/thumbnail', data='at=1').status_code == 415
        assert 'id="thumb-panel"' not in client.get(f'/clips/{s}').get_data(as_text=True)
    finally:
        for n in (a, g, s):
            svc.clips.delete(n)


@needs_ffmpeg
def test_clips_remember_what_is_said(client, svc):
    from jclipper.jobs import backfill_lines, spoken_lines
    a = _make_clip(client, svc, '1.8', '4.6')  # "General Kenobi! You are a bold one." and "Kill him."
    try:
        assert svc.clips.get(a).lines == 'General Kenobi! You are a bold one. / Kill him.'
        clips = client.get('/clips').get_data(as_text=True)
        assert '<span class="clip-lines-preview">General Kenobi! You are a bold one. / Kill him.</span>' in clips  # folds open
        assert '“General Kenobi! You are a bold one. / Kill him.”' in client.get(f'/clips/{a}').get_data(as_text=True)
        assert 'general kenobi! you are a bold one. / kill him.' in clips  # in the searchable data-name
        assert 'class="board-lines">“General Kenobi!' in client.get('/clips?view=condensed').get_data(as_text=True)
        # Older clips (no 'lines' saved) get them from the subtitles after a scan.
        meta = svc.clips.read_meta(a)
        meta.pop('lines')
        svc.clips.write_meta(a, meta)
        assert backfill_lines(svc.clips, svc.library) == 1 and svc.clips.get(a).lines.startswith('General Kenobi!')
        assert backfill_lines(svc.clips, svc.library) == 0  # only once
        # Lines touching the range by less than 0.05s don't count; long text is cut.
        cues = svc.library.cues(svc.library.get(svc.clips.get(a).media_id))
        assert spoken_lines(cues, 1.46, 1.99) == ''
        assert spoken_lines(cues, 0, 5) == 'Hello there. / General Kenobi! You are a bold one. / Kill him.'
    finally:
        svc.clips.delete(a)
