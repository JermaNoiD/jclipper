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

  JC.getLink = (clip) => JC.api('/api/clips/' + encodeURIComponent(clip.name) + '/link', { method: 'POST' }).then((d) => d.url);

  JC.copyLink = function (clip, btn) {
    return withBusy(btn, async () => {
      try {
        const url = await JC.getLink(clip);
        if (await JC.copyText(url)) JC.toast('Link copied to clipboard', 'success');
        else window.prompt('Copy this link:', url);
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
      const rows = Array.from(list.querySelectorAll('[data-name]'));
      const run = () => {
        const terms = input.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
        const group = list.dataset.group || '';
        let shown = 0;
        rows.forEach((row) => {
          const name = row.dataset.name;
          const ok = terms.every((t) => name.includes(t)) && (!group || row.dataset.group === group);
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
