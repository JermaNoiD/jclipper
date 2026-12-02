// Shared front-end helpers: theme, toasts, dialogs, API calls, sharing, time formatting.
(function () {
  'use strict';

  const JC = (window.JC = window.JC || {});

  // ----- time -------------------------------------------------------------
  JC.parseTime = function (str) {
    if (str == null || str === '') return NaN;
    if (typeof str === 'number') return str;
    const s = String(str).trim().replace(',', '.');
    if (/^\d+(\.\d+)?$/.test(s)) return parseFloat(s);
    const parts = s.split(':');
    if (parts.length < 2 || parts.length > 3) return NaN;
    const nums = parts.map(Number);
    if (nums.some((n) => !isFinite(n) || n < 0)) return NaN;
    return nums.length === 3 ? nums[0] * 3600 + nums[1] * 60 + nums[2] : nums[0] * 60 + nums[1];
  };

  JC.formatTime = function (sec, withMs = true) {
    sec = Math.max(0, sec || 0);
    let ms = Math.round(sec * 1000);
    const h = Math.floor(ms / 3600000); ms -= h * 3600000;
    const m = Math.floor(ms / 60000); ms -= m * 60000;
    const s = Math.floor(ms / 1000); ms -= s * 1000;
    const base = String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0');
    return withMs ? base + ',' + String(ms).padStart(3, '0') : base;
  };

  JC.formatDuration = function (sec) {
    sec = Math.max(0, sec || 0);
    if (sec < 60) return sec.toFixed(1) + 's';
    const m = Math.floor(sec / 60);
    const s = Math.round(sec % 60);
    return m + 'm ' + String(s).padStart(2, '0') + 's';
  };

  JC.debounce = function (fn, ms) {
    let t;
    return function (...args) {
      clearTimeout(t);
      t = setTimeout(() => fn.apply(this, args), ms);
    };
  };

  JC.escapeHtml = function (value) {
    return String(value).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  };

  // Normalise text for searching: lower case, any whitespace (incl. newlines) -> one space.
  JC.norm = (text) => String(text).toLowerCase().replace(/\s+/g, ' ').trim();

  // Highlight all case-insensitive occurrences of `term` in `text`, safely escaped.
  // Spaces in the term also match line breaks in the text.
  JC.highlight = function (text, term) {
    term = JC.norm(term || '');
    if (!term) return JC.escapeHtml(text);
    const pattern = term.split(' ').map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('\\s+');
    const re = new RegExp(pattern, 'gi');
    let out = '';
    let i = 0;
    let m;
    while ((m = re.exec(text)) !== null) {
      if (!m[0].length) { re.lastIndex++; continue; }
      out += JC.escapeHtml(text.slice(i, m.index)) + '<mark class="mark">' + JC.escapeHtml(m[0]) + '</mark>';
      i = m.index + m[0].length;
    }
    return out + JC.escapeHtml(text.slice(i));
  };

  // ----- API ----------------------------------------------------------------
  JC.api = async function (url, { method = 'GET', json, signal, keepalive } = {}) {
    const opts = { method, headers: { Accept: 'application/json' }, signal, keepalive };
    if (method !== 'GET') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(json || {});
    }
    let res;
    try {
      res = await fetch(url, opts);
    } catch (e) {
      if (e.name === 'AbortError') throw e;
      const err = new Error('Network error: could not reach the server.');
      err.network = true;
      throw err;
    }
    let data = null;
    try { data = await res.json(); } catch (e) { /* non-JSON response */ }
    if (!res.ok) {
      const err = new Error((data && (data.error || data.message)) || 'Request failed (' + res.status + ')');
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  };

  // ----- toasts -------------------------------------------------------------
  const ICONS = { success: 'fa-circle-check text-green-500', error: 'fa-circle-exclamation text-red-500', info: 'fa-circle-info text-blue-500' };
  JC.toast = function (message, type = 'info', timeout = 4000) {
    const host = document.getElementById('toasts');
    if (!host) return;
    const el = document.createElement('div');
    el.className = 'toast';
    el.setAttribute('role', type === 'error' ? 'alert' : 'status');
    el.innerHTML = '<i class="fas ' + (ICONS[type] || ICONS.info) + ' mt-0.5"></i><div class="flex-1"></div>' +
      '<button type="button" class="text-gray-400 hover:text-gray-600 dark:hover:text-gray-200" aria-label="Dismiss"><i class="fas fa-xmark"></i></button>';
    el.querySelector('div').textContent = message;
    const close = () => el.remove();
    el.querySelector('button').addEventListener('click', close);
    host.appendChild(el);
    if (timeout) setTimeout(close, type === 'error' ? Math.max(timeout, 7000) : timeout);
  };

  // ----- confirm dialog -----------------------------------------------------
  JC.confirm = function (message, { title = 'Are you sure?', confirmLabel = 'Confirm', danger = false } = {}) {
    const dlg = document.getElementById('confirm-dialog');
    if (!dlg || !dlg.showModal) return Promise.resolve(window.confirm(message));
    dlg.querySelector('[data-title]').textContent = title;
    dlg.querySelector('[data-message]').textContent = message;
    const ok = dlg.querySelector('[data-ok]');
    ok.textContent = confirmLabel;
    ok.className = 'btn ' + (danger ? 'btn-danger' : 'btn-primary');
    return new Promise((resolve) => {
      const onClose = () => {
        dlg.removeEventListener('close', onClose);
        resolve(dlg.returnValue === 'ok');
      };
      dlg.addEventListener('close', onClose);
      dlg.returnValue = '';
      dlg.showModal();
      ok.focus();
    });
  };

  // ----- clipboard & sharing ----------------------------------------------
  JC.copyText = async function (text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (e) {
      // Fallback for non-secure contexts (plain http on a LAN IP).
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      let ok = false;
      try { ok = document.execCommand('copy'); } catch (e2) { ok = false; }
      ta.remove();
      return ok;
    }
  };

  JC.canShareFiles = function () {
    if (!navigator.canShare) return false;
    try { return navigator.canShare({ files: [new File([''], 'x.mp4', { type: 'video/mp4' })] }); } catch (e) { return false; }
  };

  function withBusy(btn, fn) {
    if (btn) { btn.disabled = true; btn.dataset.label = btn.innerHTML; btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i>' + (btn.dataset.busyText ? ' ' + btn.dataset.busyText : ''); }
    return Promise.resolve().then(fn).finally(() => {
      if (btn) { btn.disabled = false; btn.innerHTML = btn.dataset.label; }
    });
  }

  // Share (if needed) and resolve with the share info ({url, expires, ...}). expiresDays: optional minimum lifetime.
  JC.getShare = (clip, expiresDays) => JC.api('/api/clips/' + encodeURIComponent(clip.name) + '/link',
    { method: 'POST', json: expiresDays == null ? {} : { expires_days: expiresDays } });
  JC.getLink = (clip, expiresDays) => JC.getShare(clip, expiresDays).then((d) => d.url);

  // Copy a link that may still need to be created. Safari (and Chrome) accept a *promise* in a
  // ClipboardItem, so the clipboard write starts inside the tap itself and survives the network wait;
  // a plain writeText after an await is rejected on iOS. Resolves with the URL.
  JC.copyPendingText = async function (textPromise) {
    if (window.ClipboardItem && navigator.clipboard && navigator.clipboard.write && window.isSecureContext) {
      const blob = textPromise.then((t) => new Blob([t], { type: 'text/plain' }));
      try {
        await navigator.clipboard.write([new ClipboardItem({ 'text/plain': blob })]);
        return { text: await textPromise, copied: true };
      } catch (e) {
        if (e && e.name !== 'NotAllowedError' && e.name !== 'DataError' && e.name !== 'TypeError') throw e;
      }
    }
    const text = await textPromise;
    return { text, copied: await JC.copyText(text) };
  };

  JC.copyLink = function (clip, btn) {
    const pending = JC.getLink(clip);
    return withBusy(btn, async () => {
      try {
        const { text, copied } = await JC.copyPendingText(pending);
        if (copied) JC.toast('Link copied to clipboard', 'success');
        else window.prompt('Copy this link:', text);
      } catch (e) {
        JC.toast(e.message, 'error');
      }
    });
  };

  JC.shareClip = function (clip, btn) {
    return withBusy(btn, async () => {
      try {
        if (JC.canShareFiles()) {
          const res = await fetch(clip.fileUrl);
          if (!res.ok) throw new Error('Could not load the clip file');
          const blob = await res.blob();
          const file = new File([blob], clip.name, { type: clip.mime || blob.type });
          if (navigator.canShare({ files: [file] })) {
            await navigator.share({ files: [file], title: clip.title });
            return;
          }
        }
        if (clip.s3) {
          const url = await JC.getLink(clip);
          if (navigator.share) await navigator.share({ title: clip.title, url });
          else if (await JC.copyText(url)) JC.toast('Link copied to clipboard', 'success');
          return;
        }
        JC.toast('Sharing is not supported on this device. Use Download instead.', 'info');
      } catch (e) {
        if (e.name !== 'AbortError') JC.toast(e.message || 'Share failed', 'error');
      }
    });
  };

  // Star / un-star a clip. Updates every star button for it and the holder's data-fav (for filters).
  JC.toggleFavorite = async function (clip, btn, holder) {
    const next = !(holder && holder.dataset.fav === '1');
    try {
      const res = await JC.api('/api/clips/' + encodeURIComponent(clip.name), { method: 'PATCH', json: { favorite: next } });
      JC.setFavoriteUI(clip.name, res.favorite);
    } catch (e) {
      JC.toast(e.message, 'error');
    }
  };
  JC.setFavoriteUI = function (name, on) {
    document.querySelectorAll('[data-clip]').forEach((el) => {
      let c;
      try { c = JSON.parse(el.dataset.clip); } catch (e) { return; }
      if (c.name !== name) return;
      el.dataset.fav = on ? '1' : '0';
      el.querySelectorAll('[data-clip-action="favorite"]').forEach((b) => {
        b.setAttribute('aria-pressed', String(on));
        b.title = on ? 'Remove from favourites' : 'Add to favourites';
        const i = b.querySelector('i');
        if (i) i.className = (on ? 'fas' : 'far') + ' fa-star';
      });
      const list = el.parentElement;
      if (list) list.dispatchEvent(new Event('jc:filter'));
    });
  };

  JC.deleteClip = async function (clip) {
    const msg = '"' + clip.title + '" will be permanently deleted' + (clip.shared ? ', and its shared link will stop working.' : '.');
    const ok = await JC.confirm(msg, { title: 'Delete clip?', confirmLabel: 'Delete', danger: true });
    if (!ok) return false;
    try {
      const res = await JC.api('/api/clips/' + encodeURIComponent(clip.name), { method: 'DELETE' });
      JC.toast(res.warning || 'Clip deleted', res.warning ? 'info' : 'success');
      return true;
    } catch (e) {
      JC.toast(e.message, 'error');
      return false;
    }
  };

  // Clip descriptors are embedded as data-clip='{"name":..}' on buttons/rows.
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-clip-action]');
    if (!btn) return;
    const holder = btn.closest('[data-clip]');
    if (!holder) return;
    e.preventDefault();
    const clip = JSON.parse(holder.dataset.clip);
    const action = btn.dataset.clipAction;
    if (action === 'share') JC.shareClip(clip, btn);
    else if (action === 'link') JC.copyLink(clip, btn);
    else if (action === 'favorite') JC.toggleFavorite(clip, btn, holder);
    else if (action === 'delete') {
      JC.deleteClip(clip).then((ok) => {
        if (!ok) return;
        if (btn.dataset.redirect) window.location.href = btn.dataset.redirect;
        else holder.remove();
        document.dispatchEvent(new CustomEvent('jc:clip-deleted', { detail: clip }));
      });
    }
  });

  // ----- theme ----------------------------------------------------------------
  function applyTheme(dark) {
    document.documentElement.classList.toggle('dark', dark);
    const meta = document.getElementById('theme-color');
    if (meta) meta.setAttribute('content', dark ? '#111827' : '#f3f4f6');
    const icon = document.querySelector('#theme-toggle i');
    if (icon) icon.className = 'fas ' + (dark ? 'fa-sun' : 'fa-moon');
  }
  document.addEventListener('DOMContentLoaded', () => {
    applyTheme(document.documentElement.classList.contains('dark'));
    const toggle = document.getElementById('theme-toggle');
    if (toggle) {
      toggle.addEventListener('click', () => {
        const dark = !document.documentElement.classList.contains('dark');
        localStorage.setItem('theme', dark ? 'dark' : 'light');
        applyTheme(dark);
      });
    }
    // Hide share-file buttons where they can't do anything useful.
    if (!JC.canShareFiles()) {
      document.querySelectorAll('[data-requires-share]').forEach((el) => el.classList.add('hidden'));
    }
    // "/" focuses the page search box.
    const search = document.querySelector('[data-search]');
    if (search) {
      document.addEventListener('keydown', (e) => {
        if (e.key === '/' && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) {
          e.preventDefault();
          search.focus();
          search.select();
        }
      });
    }
  });

  // ----- simple list filtering (movies, shows, seasons, episodes) -----------
  // <input data-search data-target="#list"> filters [data-name] children of #list.
  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-search][data-target]').forEach((input) => {
      const list = document.querySelector(input.dataset.target);
      if (!list) return;
      const counter = document.querySelector(input.dataset.counter || '#nothing');
      const empty = document.querySelector(input.dataset.empty || '#nothing');
      const run = () => {
        const rows = Array.from(list.querySelectorAll('[data-name]'));  // live: cards can be added later
        const terms = input.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
        const group = list.dataset.group || '';
        const favOnly = list.dataset.fav === '1';
        const tag = list.dataset.tag || '';
        // Filter bar (JC.filterBar): {title: [], year: [], tag: [], fav: bool}; any of each kind, all kinds.
        let f = {};
        try { f = JSON.parse(list.dataset.filters || '{}'); } catch (e) { f = {}; }
        const anyOf = (vals, v) => !vals || !vals.length || vals.includes(v);
        let shown = 0;
        rows.forEach((row) => {
          const name = row.dataset.name;
          const ok = terms.every((t) => name.includes(t)) && (!group || row.dataset.group === group) &&
            (!favOnly || row.dataset.fav === '1') && (!tag || (row.dataset.tags || '').split('|').includes(tag)) &&
            anyOf(f.title, row.dataset.title) && anyOf(f.year, row.dataset.year) && (!f.fav || row.dataset.fav === '1') &&
            anyOf(f.format, row.dataset.format) &&
            (!f.tag || !f.tag.length || (row.dataset.tags || '').split('|').some((t) => f.tag.includes(t)));
          row.classList.toggle('hidden', !ok);
          if (ok) shown++;
        });
        if (counter) counter.textContent = shown === rows.length ? rows.length + ' total' : shown + ' of ' + rows.length;
        if (empty) empty.classList.toggle('hidden', shown > 0);
      };
      input.addEventListener('input', JC.debounce(run, 80));
      list.addEventListener('jc:filter', run);
      run();
    });
  });

  // ----- filter bar: dropdowns add removable pills ------------------------------
  // Markup: [data-filter-bar] holding <select data-add="<kind>" data-icon="fas fa-…"> (first option = prompt;
  // option text is the pill label, minus a trailing "(count)"), an optional [data-add-fav] toggle, and a
  // [data-active] row for the pills. Several pills of one kind mean "any of"; kinds combine with "and".
  //   JC.filterBar(bar)               clip lists (filter_bar macro): filters [data-name] rows of
  //                                   bar.dataset.target and keeps the state in the URL (?title=&tag=&fav=1)
  //   JC.filterBar(bar, {state, onChange})  pages with their own matching/persistence (Movies)
  JC.filterBar = function (bar, opts = {}) {
    const active = bar.querySelector('[data-active]');
    const favBtn = bar.querySelector('[data-add-fav]');
    const selects = Array.from(bar.querySelectorAll('select[data-add]'));
    const KINDS = selects.map((s) => s.dataset.add);
    const sel = (k) => selects.find((s) => s.dataset.add === k);
    const option = (k, v) => [...sel(k).options].find((o) => o.value === v && v);
    const label = (k, v) => { const o = option(k, v); return o ? (o.dataset.label || o.textContent.replace(/\s*\(\d+\)$/, '')) : v; };
    const state = { fav: false };
    KINDS.forEach((k) => { state[k] = []; });
    const list = bar.dataset.target ? document.querySelector(bar.dataset.target) : null;
    const urlMode = !opts.onChange;
    if (urlMode) {
      const params = new URLSearchParams(location.search);
      const fromUrl = KINDS.some((k) => params.has(k)) || params.has('fav');
      KINDS.forEach((k) => { state[k] = params.getAll(k).filter((v) => option(k, v)); });
      state.fav = fromUrl ? params.get('fav') === '1' : bar.hasAttribute('data-default-fav');
    } else if (opts.state) {
      KINDS.forEach((k) => { state[k] = (opts.state[k] || []).filter((v) => option(k, v)); });
      state.fav = !!opts.state.fav;
    }

    function pill(text, icon, onRemove) {
      const el = document.createElement('span');
      el.className = 'filter-pill';
      if (icon) { const i = document.createElement('i'); i.className = icon + ' mr-1'; el.appendChild(i); }
      const t = document.createElement('span');
      t.textContent = text;
      el.appendChild(t);
      const x = document.createElement('button');
      x.type = 'button';
      x.setAttribute('aria-label', 'Remove filter: ' + text);
      x.innerHTML = '<i class="fas fa-xmark text-[10px]"></i>';
      x.addEventListener('click', onRemove);
      el.appendChild(x);
      return el;
    }
    function count() { return KINDS.reduce((n, k) => n + state[k].length, 0) + (state.fav ? 1 : 0); }
    function apply() {
      active.textContent = '';
      KINDS.forEach((k) => state[k].forEach((v) => active.appendChild(
        pill(label(k, v), sel(k).dataset.icon, () => { state[k] = state[k].filter((x) => x !== v); apply(); }))));
      if (state.fav) active.appendChild(pill('Favourites', 'fas fa-star text-amber-500', () => { state.fav = false; apply(); }));
      if (count() > 1) {
        const clear = document.createElement('button');
        clear.type = 'button';
        clear.className = 'ml-1 text-xs text-blue-600 hover:underline dark:text-blue-400';
        clear.textContent = 'Clear all';
        clear.addEventListener('click', api.clear);
        active.appendChild(clear);
      }
      active.classList.toggle('hidden', !count());
      active.classList.toggle('flex', !!count());
      if (favBtn) favBtn.setAttribute('aria-pressed', String(state.fav));
      KINDS.forEach((k) => [...sel(k).options].forEach((o) => { o.disabled = !!o.value && state[k].includes(o.value); }));
      if (urlMode) {
        list.dataset.filters = JSON.stringify(state);
        const url = new URL(location.href);
        KINDS.concat('fav').forEach((k) => url.searchParams.delete(k));
        KINDS.forEach((k) => state[k].forEach((v) => url.searchParams.append(k, v)));
        if (state.fav) url.searchParams.set('fav', '1');
        else if (bar.hasAttribute('data-default-fav')) url.searchParams.set('fav', '0');  // keep "show everything"
        history.replaceState(null, '', url);
        list.dispatchEvent(new Event('jc:filter'));
      } else {
        opts.onChange(state);
      }
    }
    const api = {
      state,
      count,
      add(kind, value) {
        if (!value || !state[kind] || state[kind].includes(value)) return;
        state[kind].push(value);
        apply();
      },
      clear() { KINDS.forEach((k) => { state[k] = []; }); state.fav = false; apply(); },
    };
    selects.forEach((s) => s.addEventListener('change', () => { api.add(s.dataset.add, s.value); s.value = ''; }));
    if (favBtn) favBtn.addEventListener('click', () => { state.fav = !state.fav; apply(); });
    if (list) list.addEventListener('click', (e) => {  // tags on cards add a tag filter
      const t = e.target.closest('[data-tag-link]');
      if (!t || !state.tag) return;
      e.preventDefault();
      api.add('tag', t.dataset.tagLink);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
    apply();
    return api;
  };
  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-filter-bar][data-target]').forEach((bar) => JC.filterBar(bar));
  });

  // ----- subtitles (embedded extraction / Bazarr) -----------------------------
  // Badge markup for a video's subtitle state; mirrors the sub_badge() Jinja macro.
  JC.subBadge = function (state) {
    const b = {
      unknown: ['', 'fa-spinner fa-spin', 'Checking', 'Checking the video for embedded subtitles'],
      embedded: ['badge-blue', 'fa-closed-captioning', 'Embedded', 'Subtitles are inside the video file; they are read the first time you open it'],
      image: ['badge-amber', 'fa-image', 'Image subtitles', 'Only picture-based subtitles (PGS/VobSub), which cannot be searched'],
      none: ['badge-red', 'fa-ban', 'No subtitles', 'No .srt next to the video and no usable embedded track'],
    }[state];
    if (!b) return '';
    return '<span class="badge ' + b[0] + '" title="' + b[3] + '"><i class="fas ' + b[1] + '"></i> ' + b[2] + '</span>';
  };

  // POST an action ('extract' | 'bazarr'), then poll until the task finishes. Resolves with the
  // final status; rejects with the task's error. onUpdate(status) runs on every poll.
  JC.subtitleTask = async function (mediaId, action, onUpdate) {
    const base = '/api/media/' + encodeURIComponent(mediaId) + '/subtitles';
    let status = await JC.api(base + '/' + action, { method: 'POST' });
    if (onUpdate) onUpdate(status);
    while (status.task && (status.task.state === 'queued' || status.task.state === 'running')) {
      await new Promise((r) => setTimeout(r, 1200));
      status = await JC.api(base);
      if (onUpdate) onUpdate(status);
    }
    if (status.task && status.task.state === 'error') {
      const err = new Error(status.task.error || 'Failed');
      err.status = status;
      throw err;
    }
    return status;
  };

  // "Find subtitles" (Bazarr) buttons in movie/episode lists: <button data-find data-media-id>.
  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-find]');
    if (!btn) return;
    e.preventDefault();
    const row = btn.closest('[data-state]');
    const html = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Searching…';
    try {
      await JC.subtitleTask(btn.dataset.mediaId, 'bazarr');
      JC.toast('Bazarr found subtitles', 'success');
      if (row) row.dispatchEvent(new CustomEvent('jc:sub-state', { bubbles: true, detail: { state: 'ready', available: true } }));
      btn.remove();
    } catch (err) {
      JC.toast(err.message, 'error');
      btn.disabled = false;
      btn.innerHTML = html;
    }
  });

  // Update one media row ([data-state]) to a new subtitle state.
  JC.applySubState = function (row, s) {
    const state = s.ready ? 'ready' : s.state;
    if (row.dataset.state === state) return;
    row.dataset.state = state;
    const badges = row.querySelectorAll('[data-badge]');
    badges.forEach((b) => { b.innerHTML = JC.subBadge(state); });
    const title = row.querySelector('[data-title]');
    if (title) title.classList.toggle('text-gray-500', !(s.available || state === 'unknown'));
    const find = row.querySelector('[data-find]');
    const wantFind = document.body.dataset.bazarr === '1' && (state === 'image' || state === 'none');
    if (find && !wantFind) find.remove();
    const slot = row.querySelector('[data-find-slot]');  // fixed column (Movies), else right after the badges
    const anchor = slot || row.querySelector('[data-find-anchor]');
    if (!find && wantFind && anchor) {
      anchor.insertAdjacentHTML(slot ? 'beforeend' : 'afterend', '<button type="button" class="btn btn-secondary btn-sm relative z-10 shrink-0" data-find data-media-id="' +
        row.dataset.id + '" title="Ask Bazarr to download subtitles" aria-label="Find subtitles with Bazarr"><i class="fas fa-magnifying-glass"></i><span class="hidden sm:inline"> Find</span></button>');
    }
  };

  // While the post-scan check runs, poll and update rows in `list`. onChange() runs after each update.
  JC.watchSubtitleStates = function (list, onChange, onProgress) {
    if (!list || !list.querySelector('[data-state="unknown"]')) return;
    const tick = async () => {
      let data;
      try { data = await JC.api('/api/library/subtitles'); } catch (e) { setTimeout(tick, 5000); return; }
      list.querySelectorAll('[data-state]').forEach((row) => {
        const s = data.states[row.dataset.id];
        if (s) JC.applySubState(row, s);
      });
      if (onProgress) onProgress(data);
      if (onChange) onChange();
      if (data.probing || list.querySelector('[data-state="unknown"]')) setTimeout(tick, 2500);
    };
    tick();
  };
  document.addEventListener('jc:sub-state', (e) => {
    const row = e.target.closest('[data-state]');
    if (row) JC.applySubState(row, e.detail);
  });

  // ----- service worker -------------------------------------------------------
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.getRegistrations().then((regs) => {
        // Remove the old worker that was registered under /static/js/.
        regs.filter((r) => r.scope.indexOf('/static/') !== -1).forEach((r) => r.unregister());
      }).catch(() => {});
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
    });
  }
})();
