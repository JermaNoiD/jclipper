import os

import pytest

from conftest import needs_ffmpeg, wait_for
from jclipper.search import normalize, score_match


@pytest.mark.parametrize('raw, expected', [
    ("You’re a BOLD one!", 'you are a bold one'),
    ("I can't, won't, ain't", 'i can not will not is not'),
    ("It's gonna be fine", 'it is going to be fine'),
    ('Café crème', 'cafe creme'),
    ('youre a bold one, dont', 'you are a bold one do not'),
])
def test_normalize(raw, expected):
    assert normalize(raw) == expected


def test_score_match_is_forgiving_but_not_random():
    line = normalize('General Kenobi! You are a bold one.')
    assert score_match(normalize('you are a bold one'), line) == 1.0
    assert score_match(normalize("you're a bold one"), line) == 1.0  # contractions
    assert score_match(normalize('you are a bald one'), line) >= 0.8  # typo
    assert score_match(normalize('kenobi bold'), line) >= 0.6  # missing words
    assert score_match(normalize('where is the money'), line) < 0.6
    # Scattered words are not a match: the right words far apart score well below the real line.
    loose = score_match(normalize('thats what she said'), normalize("Yeah, that's what I told her. She said no."))
    assert loose < 0.85 and score_match(normalize('thats what she said'), normalize("That's what she said.")) == 1.0
    assert score_match(normalize('ill be back'), normalize("I'll be back.")) == 1.0


def _index_ready(svc):
    wait_for(lambda: not svc.subtitles.probing)
    wait_for(lambda: not svc.search.building and svc.search.status('movies')['videos'] >= 2)


@needs_ffmpeg
def test_search_movies_across_library(client, svc):
    _index_ready(svc)
    data = client.get('/api/search?kind=movies&q=youre+a+bold+one').get_json()
    titles = {r['title'] for r in data['results']}
    assert {'Test Movie', 'Direct Play'} <= titles
    hit = data['results'][0]
    assert hit['start'] == 2.0 and hit['end'] == 3.2 and 'bold one' in hit['text']
    assert hit['year'] in (2020, 2021) and hit['score'] == 1.0
    # TV is a separate search.
    tv = client.get('/api/search?kind=tv&q=youre+a+bold+one').get_json()
    assert [r['title'] for r in tv['results']] and all(r['group'] == 'Some Show' for r in tv['results'])
    assert all(r['id'] not in {m.id for m in svc.library.movies} for r in tv['results'])


@needs_ffmpeg
def test_search_fuzzy_and_split_lines(client, svc):
    _index_ready(svc)
    # Typo + missing word.
    assert client.get('/api/search?kind=movies&q=genral+kenobi+bold').get_json()['results']
    # A quote spanning two subtitle lines ("Hello there." + "General Kenobi!").
    r = client.get('/api/search?kind=movies&q=hello+there+general+kenobi').get_json()['results'][0]
    assert r['start'] == 0.5 and r['end'] == 3.2 and 'Hello there' in r['text'] and 'Kenobi' in r['text']
    # Nonsense finds nothing, empty finds nothing.
    assert client.get('/api/search?kind=movies&q=zzqx+flurb').get_json()['results'] == []
    assert client.get('/api/search?kind=movies&q=').get_json()['results'] == []
    assert client.get('/api/search?kind=books&q=x').status_code == 400


@needs_ffmpeg
def test_extracted_subtitles_become_searchable(client, svc):
    _index_ready(svc)
    m = next(x for x in svc.library.movies if x.title.startswith('Embedded Subs'))
    def ids():
        return {r['id'] for r in client.get('/api/search?kind=movies&q=kill+him').get_json()['results']}
    assert m.id not in ids()
    assert client.get('/api/search?kind=movies&q=x').get_json()['index']['not_searchable'] >= 1
    r = client.post(f'/api/media/{m.id}/subtitles/extract', json={})
    assert r.status_code == 202, r.get_json()
    wait_for(lambda: m.id in ids(), timeout=60)


@needs_ffmpeg
def test_index_is_incremental_and_persistent(svc, config):
    _index_ready(svc)
    assert os.path.exists(os.path.join(config.data_dir, 'search-index.db'))
    wal = os.path.join(config.data_dir, 'search-index.db-wal')
    assert not os.path.exists(wal) or os.path.getsize(wal) == 0  # checkpointed after the build
    svc.library.scan()  # nothing changed: nothing re-read
    wait_for(lambda: not svc.search.building)
    assert svc.search.total == 0


def test_data_dir_fallback_when_not_writable(config, tmp_path):
    from dataclasses import replace
    from jclipper.library import Library
    from jclipper.search import SearchIndex
    ro = tmp_path / 'ro'
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        cfg = replace(config, data_dir=str(ro / 'data'))
        ix = SearchIndex(cfg, Library(cfg))
        assert ix.path.startswith(cfg.temp_dir)
    finally:
        os.chmod(ro, 0o700)


@needs_ffmpeg
def test_search_page_and_home(client, svc):
    _index_ready(svc)
    page = client.get('/search?kind=tv&q=hello').get_data(as_text=True)
    assert 'Search quotes' in page and 'value="hello"' in page and 'TV episode' in page
    home = client.get('/').get_data(as_text=True)
    assert 'Find a quote' in home and 'Jump back in' not in home  # no clips yet
    assert 'Search quotes in all movies' in client.get('/movies').get_data(as_text=True)
    assert 'Search quotes in all TV' in client.get('/tv').get_data(as_text=True)


@needs_ffmpeg
def test_reindexing_replaces_lines_and_old_layout_is_rebuilt(client, svc, config):
    import sqlite3
    from jclipper.search import SearchIndex
    _index_ready(svc)
    m = next(x for x in svc.library.movies if x.title.startswith('Test Movie'))
    def hits():
        return [r for r in client.get('/api/search?kind=movies&q=kill+him').get_json()['results'] if r['id'] == m.id]
    assert len(hits()) == 1
    svc.search.index_one(m)
    svc.search.index_one(m)
    assert len(hits()) == 1  # replaced, not duplicated
    # An index file from an older layout is dropped and rebuilt on start.
    db = sqlite3.connect(svc.search.path)
    db.execute('PRAGMA user_version = 1')
    db.close()
    ix = SearchIndex(config, svc.library)
    assert ix._db.execute('SELECT count(*) FROM docs').fetchone()[0] == 0
    ix.after_scan()
    wait_for(lambda: not ix.building)
    assert any(r['media_id'] == m.id for r in ix.search('movies', 'kill him'))
