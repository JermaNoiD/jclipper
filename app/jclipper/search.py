"""Quote search across the whole library (movies and TV kept separate).

Every subtitle line is stored in an SQLite FTS5 index under DATA_DIR (local disk; SQLite is not
safe on NFS/SMB, and each container needs its own copy). The index is kept in sync incrementally:
after each scan only new/changed subtitle files are (re)read, and videos that gain subtitles later
(embedded extraction, Bazarr) are indexed as soon as that happens.

Matching is forgiving: text is normalised (case, punctuation, accents, contractions like
"you're" -> "you are"), candidates come from an exact-phrase, an all-words and an any-word FTS
query, and are then re-ranked in Python by how much of the quote they contain in order. A quote
that spans two consecutive subtitle lines still matches.
"""
from __future__ import annotations

import difflib
import functools
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata

from .library import parse_cues

log = logging.getLogger('jclipper.search')

KINDS = {'movies': 'movie', 'tv': 'episode'}
COMMIT_EVERY = 200
MIN_SCORE = 0.6
CANDIDATES = 1000

_CONTRACTION_PATTERNS = [
    (r"\bcan't\b", 'can not'), (r"\bcannot\b", 'can not'), (r"\bwon't\b", 'will not'), (r"\bain't\b", 'is not'),
    (r"\bshan't\b", 'shall not'), (r"n't\b", ' not'), (r"'re\b", ' are'), (r"'m\b", ' am'), (r"'ll\b", ' will'),
    (r"'ve\b", ' have'), (r"'d\b", ' would'),
    (r"\b(it|that|what|there|here|he|she|who|where|how|let)'s\b", r'\1 is'),
    (r"\bgonna\b", 'going to'), (r"\bwanna\b", 'want to'), (r"\bgotta\b", 'got to'), (r"\b'em\b", 'them'),
    (r"\by'all\b", 'you all'), (r"\bc'mon\b", 'come on'),
]
_CONTRACTIONS = [(re.compile(p), r) for p, r in _CONTRACTION_PATTERNS]
_STOPWORDS = frozenset('a an the and or of to in on at is it i you he she we they me my your be was are am this that '
                       'for with as do not no so but if just oh'.split())
# The same contractions typed without the apostrophe (not ambiguous ones like "were", "its", "well").
# "ill" is included: in a quote search it almost always means "I'll".
_BARE = dict((
    ('dont', 'do not'), ('cant', 'can not'), ('wont', 'will not'), ('didnt', 'did not'), ('doesnt', 'does not'),
    ('isnt', 'is not'), ('arent', 'are not'), ('wasnt', 'was not'), ('werent', 'were not'), ('havent', 'have not'),
    ('hasnt', 'has not'), ('hadnt', 'had not'), ('wouldnt', 'would not'), ('couldnt', 'could not'),
    ('shouldnt', 'should not'), ('aint', 'is not'), ('youre', 'you are'), ('theyre', 'they are'), ('im', 'i am'),
    ('ive', 'i have'), ('ill', 'i will'), ('youve', 'you have'), ('weve', 'we have'), ('theyve', 'they have'), ('youll', 'you will'),
    ('theyll', 'they will'), ('youd', 'you would'), ('thats', 'that is'), ('whats', 'what is'),
    ('theres', 'there is'), ('heres', 'here is'), ('wheres', 'where is'), ('hows', 'how is'), ('whos', 'who is'),
))


def normalize(text: str) -> str:
    """'You’re a BOLD one!' -> 'you are a bold one'."""
    text = unicodedata.normalize('NFKD', text.replace('\u2019', "'").replace('\u2018', "'"))
    text = ''.join(c for c in text if not unicodedata.combining(c)).lower()
    for pattern, repl in _CONTRACTIONS:
        text = pattern.sub(repl, text)
    text = text.replace("'", '')
    return ' '.join(_BARE.get(w, w) for w in re.sub(r'[^a-z0-9]+', ' ', text).split())


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '') + '"'


SCHEMA_VERSION = 2


@functools.lru_cache(maxsize=65536)
def _word_sim(q: str, w: str) -> float:
    """How alike a query word and a line word are: 1 equal, ~0.85 same stem ("doin"/"doing"), 0.75+ typo."""
    if q == w:
        return 1.0
    if len(q) < 4 or len(w) < 3:
        return 0.0
    if (w.startswith(q) or q.startswith(w)) and abs(len(q) - len(w)) <= 3:
        return 0.85
    r = difflib.SequenceMatcher(None, q, w).ratio()
    return r if r >= 0.75 else 0.0


def match_quality(query: str, line: str) -> tuple[float, int]:
    """(score, extra words) for how well `line` contains `query` (both normalised).

    Word-based: the score is how many of the query's words appear in the line, in order (typos
    count partly), scaled down when they're spread out among other words. 1.0 = the exact phrase.
    `extra` is how many other words the line has, used to rank the lines that are mostly the quote first.
    """
    q, words = query.split(), line.split()
    if not q or not words:
        return 0.0, 0
    extra = max(0, len(words) - len(q))
    if f' {query} ' in f' {line} ':
        return 1.0, extra
    hits = [(j, i, s) for j, w in enumerate(words) for i, t in enumerate(q) if (s := _word_sim(t, w))]
    if not hits:
        return 0.0, extra
    # Best in-order chain (query and line positions both increasing): most weight, then tightest span.
    best = []  # per hit: (weight, count, first_j)
    for n, (j, i, s) in enumerate(hits):
        chain = (s, 1, j)
        for m in range(n):
            pj, pi, _ = hits[m]
            if pj < j and pi < i:
                w, c, f = best[m]
                cand = (w + s, c + 1, f)
                if (cand[0], cand[2]) > (chain[0], chain[2]):
                    chain = cand
        best.append(chain)
    weight, count, span = max(((w, c, hits[n][0] - f + 1) for n, (w, c, f) in enumerate(best)),
                              key=lambda x: (x[0], -x[2]))
    recall = weight / len(q)
    tight = count / span
    return recall * (0.5 + 0.5 * tight), extra


def score_match(query: str, line: str) -> float:
    return match_quality(query, line)[0]


class SearchIndex:
    def __init__(self, config, library):
        self.config = config
        self.library = library
        self.path = self._db_path()
        self._lock = threading.RLock()
        self._db = self._connect()
        self._thread: threading.Thread | None = None
        self._rerun = False
        self.indexed = 0
        self.total = 0
        library.on_scanned.append(self.after_scan)
        library.on_subtitles_changed.append(self.index_one)

    # ----- storage --------------------------------------------------------------------
    #
    # docs:          one row per video (integer id, media id, kind, file signature, line rowid range)
    # lines_<kind>:  the lines themselves (text, times, doc), rowids consecutive per video
    # fts_<kind>:    contentless FTS5 index over the normalised text (same rowids); the normalised
    #                text isn't stored, it's recomputed from `text` when scoring candidates.

    def _db_path(self) -> str:
        data_dir = self.config.data_dir
        try:
            os.makedirs(data_dir, exist_ok=True)
            probe = os.path.join(data_dir, '.write-test')
            with open(probe, 'w') as f:
                f.write('ok')
            os.remove(probe)
            return os.path.join(data_dir, 'search-index.db')
        except OSError:
            fallback = os.path.join(self.config.temp_dir, 'search')
            os.makedirs(fallback, exist_ok=True)
            log.warning('DATA_DIR %s is not writable; keeping the search index in %s, which is rebuilt after '
                        'each redeploy. Mount a local folder at %s to keep it.', data_dir, fallback, data_dir)
            return os.path.join(fallback, 'search-index.db')

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=NORMAL')
        db.execute('PRAGMA journal_size_limit=67108864')  # don't leave a huge -wal file after a bulk build
        if db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
            # Older layout (or new file): start over; the next sync rebuilds it.
            for t in ['docs'] + [f'{p}_{k}' for p in ('lines', 'fts') for k in KINDS.values()]:
                db.execute(f'DROP TABLE IF EXISTS {t}')  # FTS tables take their shadow tables with them
            db.execute('VACUUM')
            db.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        db.execute('CREATE TABLE IF NOT EXISTS docs (doc INTEGER PRIMARY KEY, media_id TEXT UNIQUE NOT NULL, '
                   'kind TEXT NOT NULL, sig TEXT NOT NULL, first INTEGER, last INTEGER)')
        for kind in KINDS.values():
            db.execute(f'CREATE TABLE IF NOT EXISTS lines_{kind} (id INTEGER PRIMARY KEY, doc INTEGER NOT NULL, '
                       f'start REAL, end REAL, text TEXT)')
            db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS fts_{kind} USING fts5(norm, content='', "
                       f"contentless_delete=1, tokenize='unicode61 remove_diacritics 2')")
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')  # fold in anything left from the last run
        return db

    @staticmethod
    def _signature(media) -> str | None:
        try:
            st = os.stat(media.srt)
        except (OSError, TypeError):
            return None
        return f'{media.srt}:{st.st_size}:{int(st.st_mtime)}'

    def _remove(self, media_id: str) -> None:
        row = self._db.execute('SELECT kind, first, last FROM docs WHERE media_id = ?', (media_id,)).fetchone()
        if row:
            kind, first, last = row
            if first is not None:
                self._db.execute(f'DELETE FROM fts_{kind} WHERE rowid BETWEEN ? AND ?', (first, last))
                self._db.execute(f'DELETE FROM lines_{kind} WHERE id BETWEEN ? AND ?', (first, last))
            self._db.execute('DELETE FROM docs WHERE media_id = ?', (media_id,))

    def _write(self, media, sig: str, cues) -> None:
        """Replace one video's lines (caller holds the lock and a transaction)."""
        kind = media.kind
        self._remove(media.id)
        first = last = None
        doc = self._db.execute('INSERT INTO docs(media_id, kind, sig) VALUES (?, ?, ?)',
                               (media.id, kind, sig)).lastrowid
        if cues:
            base = (self._db.execute(f'SELECT max(id) FROM lines_{kind}').fetchone()[0] or 0) + 1
            self._db.executemany(f'INSERT INTO lines_{kind}(id, doc, start, end, text) VALUES (?, ?, ?, ?, ?)',
                                 [(base + i, doc, round(c.start, 3), round(c.end, 3), c.text)
                                  for i, c in enumerate(cues)])
            self._db.executemany(f'INSERT INTO fts_{kind}(rowid, norm) VALUES (?, ?)',
                                 [(base + i, normalize(c.text)) for i, c in enumerate(cues)])
            first, last = base, base + len(cues) - 1
            self._db.execute('UPDATE docs SET first = ?, last = ? WHERE doc = ?', (first, last, doc))

    def _write_batch(self, batch: list[tuple]) -> None:
        """Write [(media, sig, cues), ...] in one transaction. Files are read before taking the lock."""
        with self._lock:
            self._db.execute('BEGIN')
            try:
                for media, sig, cues in batch:
                    self._write(media, sig, cues)
                self._db.execute('COMMIT')
            except Exception:
                self._db.execute('ROLLBACK')
                raise

    def index_one(self, media) -> None:
        """(Re)index one video now, e.g. right after its subtitles were extracted or downloaded."""
        sig = self._signature(media)
        if not sig:
            return
        try:
            self._write_batch([(media, sig, parse_cues(media.srt))])
        except sqlite3.Error as e:
            log.warning('Search index update failed for %s: %s', media.title, e)

    # ----- keeping it in sync ---------------------------------------------------------------

    def after_scan(self, library=None) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                self._rerun = True
                return
            self._thread = threading.Thread(target=self._sync, name='search-index', daemon=True)
            self._thread.start()

    def _sync(self) -> None:
        t0 = time.time()
        try:
            media = [m for m in self.library.all_media() if m.has_srt]
            with self._lock:
                known = dict(self._db.execute('SELECT media_id, sig FROM docs').fetchall())
            wanted = {m.id for m in media}
            todo = []
            for m in media:
                sig = self._signature(m)
                if sig and known.get(m.id) != sig:
                    todo.append((m, sig))
            self.total, self.indexed = len(todo), 0
            stale = [mid for mid in known if mid not in wanted]
            if stale:
                with self._lock:
                    self._db.execute('BEGIN')
                    for mid in stale:
                        self._remove(mid)
                    self._db.execute('COMMIT')
            for i in range(0, len(todo), COMMIT_EVERY):
                batch = [(m, sig, parse_cues(m.srt)) for m, sig in todo[i:i + COMMIT_EVERY]]
                try:
                    self._write_batch(batch)
                except sqlite3.Error as e:
                    log.warning('Search index: batch failed (%s); retrying one by one', e)
                    for item in batch:
                        try:
                            self._write_batch([item])
                        except sqlite3.Error as e2:
                            log.warning('Search index: skipping %s: %s', item[0].title, e2)
                self.indexed = min(len(todo), i + COMMIT_EVERY)
            if todo or stale:
                with self._lock:
                    self._db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                log.info('Search index: indexed %d videos, removed %d in %.0fs', len(todo), len(stale), time.time() - t0)
        except Exception:
            log.exception('Search index sync failed')
        finally:
            with self._lock:
                rerun, self._rerun = self._rerun, False
            if rerun:
                self._sync()

    @property
    def building(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def status(self, kind: str) -> dict:
        kind = KINDS.get(kind, kind)
        with self._lock:
            docs = self._db.execute('SELECT count(*) FROM docs WHERE kind = ? AND first IS NOT NULL', (kind,)).fetchone()[0]
        pending_embedded = sum(1 for m in self.library.all_media()
                               if m.kind == kind and not m.has_srt and m.sub_state == 'embedded')
        return {'building': self.building, 'indexed': self.indexed, 'total': self.total, 'videos': docs,
                'not_searchable': pending_embedded}

    # ----- searching ----------------------------------------------------------------------

    def _lines(self, kind: str, ids) -> dict[int, tuple]:
        """{id: (id, norm, text, start, end, media_id)} for the given line ids."""
        out, ids = {}, list(ids)
        for i in range(0, len(ids), 900):
            chunk = ids[i:i + 900]
            for lid, text, start, end, media_id in self._db.execute(
                    f'SELECT l.id, l.text, l.start, l.end, d.media_id FROM lines_{kind} l JOIN docs d ON d.doc = l.doc '
                    f'WHERE l.id IN ({",".join("?" * len(chunk))})', chunk):
                out[lid] = (lid, normalize(text), text, start, end, media_id)
        return out

    def _scope(self, kind: str, media_ids) -> tuple[str, list]:
        """SQL condition + params limiting FTS rowids to the lines of `media_ids` (merged rowid ranges)."""
        ids = list(media_ids)
        ranges = []
        for i in range(0, len(ids), 900):
            chunk = ids[i:i + 900]
            ranges += self._db.execute(f'SELECT first, last FROM docs WHERE first IS NOT NULL AND media_id IN '
                                       f'({",".join("?" * len(chunk))})', chunk).fetchall()
        merged = []
        for first, last in sorted(ranges):
            if merged and first <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], last)
            else:
                merged.append([first, last])
        if not merged:
            return ' AND 0', []
        if len(merged) > 400:  # too many for one expression (SQLite depth limit): filter by doc instead
            docs = [d for (d,) in self._db.execute(
                f'SELECT doc FROM docs WHERE media_id IN ({",".join("?" * len(ids[:900]))})', ids[:900])]
            return f' AND rowid IN (SELECT id FROM lines_{kind} WHERE doc IN ({",".join("?" * len(docs))}))', docs
        return ' AND (' + ' OR '.join(['rowid BETWEEN ? AND ?'] * len(merged)) + ')', [v for r in merged for v in r]

    def search(self, kind: str, query: str, limit: int = 60, media_ids=None) -> list[dict]:
        """Best-matching lines, one result per (video, spot). kind: 'movies' | 'tv'.
        media_ids: only search these videos (one show, one season)."""
        kind = KINDS.get(kind, kind)
        if kind not in KINDS.values():
            raise ValueError('kind must be movies or tv')
        q = normalize(query)
        tokens = q.split()
        if not tokens:
            return []
        fts = f'fts_{kind}'
        exprs = [' '.join(_fts_quote(t) for t in tokens)]  # all words, any order
        if len(tokens) > 1:
            exprs.insert(0, '"' + q + '"')  # exact phrase first
        content = [t for t in tokens if t not in _STOPWORDS and len(t) > 1] or tokens
        loose = [_fts_quote(t) for t in content] + [_fts_quote(t[:-2]) + '*' for t in content if len(t) >= 5]
        exprs.append(' OR '.join(dict.fromkeys(loose)))  # any distinctive word, with typo-tolerant prefixes

        ids: dict[int, None] = {}
        with self._lock:
            where, params = self._scope(kind, media_ids) if media_ids is not None else ('', [])
            for expr in exprs:
                if len(ids) >= CANDIDATES:
                    break
                try:
                    found = self._db.execute(f'SELECT rowid FROM {fts} WHERE {fts} MATCH ?{where} ORDER BY rank LIMIT ?',
                                             (expr, *params, CANDIDATES - len(ids))).fetchall()
                except sqlite3.OperationalError as e:
                    log.debug('FTS query %r failed: %s', expr, e)
                    continue
                ids.update(dict.fromkeys(r[0] for r in found))
            # Plus neighbouring lines, so a quote split across two subtitle lines still matches.
            everything = self._lines(kind, set(ids) | {n for rid in ids for n in (rid - 1, rid + 1)})
        rows = {rid: everything[rid] for rid in ids if rid in everything}

        hits = []
        for rid, (_, norm, text, start, end, media_id) in rows.items():
            score, extra = match_quality(q, norm)
            best = (score, extra, rid, rid)
            if score < 1.0:
                for a, b in ((rid - 1, rid), (rid, rid + 1)):
                    ra, rb = everything.get(a), everything.get(b)
                    if ra and rb and ra[5] == rb[5] == media_id:
                        s, x = match_quality(q, ra[1] + ' ' + rb[1])
                        if s > best[0] + 0.05:
                            best = (s, x, a, b)
            if best[0] >= MIN_SCORE:
                hits.append(best)
        # Best score first; among equals, lines that are mostly the quote ("How you doin'?") before
        # long lines that merely contain it, then single lines before two-line matches.
        hits.sort(key=lambda h: (-round(h[0], 2), h[1], h[3] - h[2], h[2]))

        results, used = [], set()
        for score, _, a, b in hits:
            if a in used or b in used:
                continue
            used.update(range(a, b + 1))
            first, last = everything[a], everything[b]
            results.append({
                'media_id': first[5], 'start': first[3], 'end': last[4],
                'text': first[2] if a == b else first[2] + '\n' + last[2], 'score': round(score, 3),
            })
            if len(results) >= limit:
                break
        return results
