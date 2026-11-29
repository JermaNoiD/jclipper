// Subtitle picker: choose a start/end range from subtitle lines (and the gaps between them).
(function () {
  'use strict';
  const cfg = window.JC_SUBS;
  const cues = JSON.parse(document.getElementById('cue-data').textContent);
  const listEl = document.getElementById('cue-list');
  const searchEl = document.getElementById('cue-search');
  const countEl = document.getElementById('match-count');
  const summaryEl = document.getElementById('sel-summary');
  const clearBtn = document.getElementById('sel-clear');
  const continueBtn = document.getElementById('sel-continue');

  // Rows are cues plus the silent gaps between them (selectable, like the old picker).
  const rows = [];
  cues.forEach((c, i) => {
    rows.push({ s: c[0], e: c[1], text: c[2], lower: JC.norm(c[2]) });
    const next = cues[i + 1];
    if (next && next[0] - c[1] > 0.05) rows.push({ s: c[1], e: next[0], text: null });
  });

  // ----- render once ---------------------------------------------------------
  const html = rows.map((r, i) => {
    if (r.text === null) {
      return '<div class="cue-gap" data-i="' + i + '" role="option" title="Gap ' + JC.formatDuration(r.e - r.s) + '"></div>';
    }
    return '<div class="cue" data-i="' + i + '" role="option" aria-selected="false">' +
      '<div class="cue-time">' + JC.formatTime(r.s) + '<br>' + JC.formatTime(r.e) + '</div>' +
      '<div class="cue-text">' + JC.escapeHtml(r.text) + '</div></div>';
  }).join('');
  listEl.innerHTML = html;
  const els = Array.from(listEl.children);

  // ----- selection -----------------------------------------------------------
  let anchor = -1;
  let focus = -1;
  let complete = false; // true once a second line was chosen; the next click starts over
  let painted = [];

  function range() {
    if (anchor < 0) return null;
    const lo = Math.min(anchor, focus);
    const hi = Math.max(anchor, focus);
    return { lo, hi, start: rows[lo].s, end: rows[hi].e };
  }

  function paint() {
    painted.forEach((i) => {
      els[i].classList.remove('in-range', 'is-start', 'is-end');
      els[i].setAttribute('aria-selected', 'false');
      const tag = els[i].querySelector('.cue-tag');
      if (tag) tag.remove();
    });
    painted = [];
    const r = range();
    if (r) {
      for (let i = r.lo; i <= r.hi; i++) {
        els[i].classList.add('in-range');
        els[i].setAttribute('aria-selected', 'true');
        painted.push(i);
      }
      els[r.lo].classList.add('is-start');
      els[r.hi].classList.add('is-end');
      addTag(r.lo, r.lo === r.hi ? 'Start · End' : 'Start', 'text-green-600 dark:text-green-400');
      if (r.hi !== r.lo) addTag(r.hi, 'End', 'text-red-600 dark:text-red-400');
    }
    clearBtn.disabled = !r;
    continueBtn.disabled = !r;
    if (!r) {
      summaryEl.textContent = 'Select a line to begin.';
    } else {
      summaryEl.innerHTML = '<span class="font-mono tabular-nums">' + JC.formatTime(r.start) + ' → ' + JC.formatTime(r.end) +
        '</span> <span class="badge ml-1">' + JC.formatDuration(r.end - r.start) + '</span>' +
        (complete ? '' : '<span class="hint ml-2 hidden sm:inline">Click another line to extend</span>');
    }
  }

  function addTag(i, label, color) {
    if (rows[i].text === null) return;
    const tag = document.createElement('span');
    tag.className = 'cue-tag ' + color;
    tag.textContent = label;
    els[i].appendChild(tag);
  }

  function select(i, extend) {
    if (anchor < 0 || (complete && !extend)) {
      anchor = focus = i;
      complete = false;
    } else {
      focus = i;
      complete = i !== anchor || complete;
    }
    paint();
  }

  // Scroll the list (not the page) so a row sits in the middle of it.
  function scrollToRow(el) {
    listEl.scrollTop = el.offsetTop - listEl.clientHeight / 2 + el.offsetHeight / 2;
  }

  function clear() {
    anchor = focus = -1;
    complete = false;
    paint();
  }

  listEl.addEventListener('click', (e) => {
    const el = e.target.closest('[data-i]');
    if (!el) return;
    select(Number(el.dataset.i), e.shiftKey);
  });
  clearBtn.addEventListener('click', clear);

  function go() {
    const r = range();
    if (!r) return;
    const start = JC.formatTime(r.start);
    const end = JC.formatTime(r.end);
    const q = '?start=' + encodeURIComponent(start) + '&end=' + encodeURIComponent(end);
    // Kick off the preview render now so it's (nearly) ready when the editor opens.
    fetch(cfg.previewUrl + q, { keepalive: true }).catch(() => {});
    window.location.href = cfg.editorUrl + q;
  }
  continueBtn.addEventListener('click', go);

  // ----- search --------------------------------------------------------------
  let matches = [];
  let current = -1;
  let marked = [];
  let term = '';

  function runSearch(jump) {
    term = searchEl.value.trim();
    const t = JC.norm(term);
    marked.forEach((i) => {
      els[i].querySelector('.cue-text').textContent = rows[i].text;
      els[i].classList.remove('is-current');
    });
    marked = [];
    matches = [];
    current = -1;
    if (t) {
      rows.forEach((r, i) => {
        if (r.text !== null && r.lower.includes(t)) {
          matches.push(i);
          els[i].querySelector('.cue-text').innerHTML = JC.highlight(r.text, term);
          marked.push(i);
        }
      });
    }
    countEl.textContent = t ? (matches.length ? '' : 'No matches') : '';
    if (matches.length && jump) step(0, true);
    else updateCount();
  }

  function updateCount() {
    if (!term) { countEl.textContent = ''; return; }
    countEl.textContent = matches.length ? (current + 1) + ' / ' + matches.length : 'No matches';
  }

  function step(dir, absolute) {
    if (!matches.length) return;
    if (current >= 0) els[matches[current]].classList.remove('is-current');
    current = absolute ? dir : (current + dir + matches.length) % matches.length;
    const el = els[matches[current]];
    el.classList.add('is-current');
    scrollToRow(el);
    updateCount();
  }

  searchEl.addEventListener('input', JC.debounce(() => runSearch(true), 150));
  searchEl.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      step(e.shiftKey ? -1 : 1);
    } else if (e.key === 'ArrowDown') {
      e.preventDefault(); step(1);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault(); step(-1);
    }
  });
  document.getElementById('match-next').addEventListener('click', () => step(1));
  document.getElementById('match-prev').addEventListener('click', () => step(-1));

  document.addEventListener('keydown', (e) => {
    if (e.target.tagName === 'INPUT') {
      if (e.key === 'Escape' && searchEl.value) { searchEl.value = ''; runSearch(false); }
      return;
    }
    if (e.key === 'Escape') clear();
    else if (e.key === 'Enter' && range() && (e.target === document.body || listEl.contains(e.target))) go();
  });

  // ----- initial state -------------------------------------------------------
  const preStart = JC.parseTime(cfg.selStart);
  const preEnd = JC.parseTime(cfg.selEnd);
  if (isFinite(preStart) && isFinite(preEnd)) {
    // Coming back from the editor: restore the lines covering the previous range.
    let lo = rows.findIndex((r) => r.e > preStart + 0.001);
    let hi = -1;
    for (let i = rows.length - 1; i >= 0; i--) { if (rows[i].s < preEnd - 0.001) { hi = i; break; } }
    if (lo >= 0 && hi >= lo) {
      anchor = lo; focus = hi; complete = hi !== lo;
      paint();
      scrollToRow(els[lo]);
    }
  }
  if (searchEl.value.trim()) runSearch(anchor < 0);
  paint();
})();
