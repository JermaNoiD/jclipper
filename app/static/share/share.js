/* JClipper share page loader. Uploaded to <bucket>/_share/share.js and kept in sync by JClipper.
 * Each clip.html carries its details as JSON (#jc-clip) plus a plain media element. This script
 * fetches the shared layout (share.html) and builds the full page around that media element.
 * If anything fails, the page is left as-is: just the video. */
(function () {
  'use strict';
  var dataEl = document.getElementById('jc-clip');
  var mediaEl = document.getElementById('jc-media');
  if (!dataEl || !mediaEl || !window.fetch || !document.createElement('template').content) return;
  var clip;
  try { clip = JSON.parse(dataEl.textContent); } catch (e) { return; }
  var base = (document.currentScript && document.currentScript.src) || '';
  var layoutUrl = base.replace(/share\.js(\?.*)?$/, 'share.html');
  if (!layoutUrl || layoutUrl === base) return;

  function fmtDate(ms) {
    try { return new Date(ms).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }); } catch (e) { return ''; }
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { return true; }, function () { return legacyCopy(text); });
    }
    return Promise.resolve(legacyCopy(text));
  }
  function legacyCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text; ta.setAttribute('readonly', ''); ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    ta.remove();
    return ok;
  }

  function phoneCanSaveFiles() {
    if (!navigator.canShare || !window.matchMedia || !window.matchMedia('(pointer: coarse)').matches) return false;
    try { return navigator.canShare({ files: [new File([''], 'x.mp4', { type: 'video/mp4' })] }); } catch (e) { return false; }
  }

  function setupPhoneSave(btn) {
    var file = null, busy = false;
    var label = btn.lastChild;  // the "Download" text after the icon
    var saveLabel = clip.kind === 'audio' ? 'Save audio' : clip.kind === 'gif' ? 'Save GIF' : 'Save video';
    function setLabel(t) { if (label && label.nodeType === 3) label.textContent = ' ' + t + ' '; }
    function getFile() {
      if (file) return Promise.resolve(file);
      return fetch(clip.file).then(function (r) {
        if (!r.ok) throw new Error('download ' + r.status);
        return r.blob();
      }).then(function (blob) {
        file = new File([blob], clip.downloadName || 'clip', { type: blob.type || 'application/octet-stream' });
        return file;
      });
    }
    function saveByLink(f) {  // last resort: a blob link (Safari shows its download prompt for these)
      var a = document.createElement('a');
      a.href = URL.createObjectURL(f);
      a.download = f.name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 60000);
    }
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      if (busy) return;
      busy = true;
      var ready = !!file;
      if (!ready) { setLabel('Preparing\u2026'); btn.setAttribute('aria-busy', 'true'); }
      getFile().then(function (f) {
        if (!navigator.canShare({ files: [f] })) { saveByLink(f); setLabel('Download'); return; }
        return navigator.share({ files: [f], title: clip.title }).then(function () {
          setLabel('Download');
        }, function (err) {
          if (err && err.name === 'AbortError') { setLabel('Download'); return; }  // closed the sheet
          // The tap's permission ran out while the file downloaded: the next tap shares right away.
          if (err && err.name === 'NotAllowedError' && !ready) { setLabel(saveLabel); return; }
          saveByLink(f);
          setLabel('Download');
        });
      }).catch(function () {
        setLabel('Download');
        window.location.href = clip.file;  // couldn't fetch it here: open it the old way
      }).then(function () {
        busy = false;
        btn.removeAttribute('aria-busy');
      });
    });
  }

  fetch(layoutUrl, { cache: 'no-cache' })
    .then(function (r) { if (!r.ok) throw new Error('layout ' + r.status); return r.text(); })
    .then(function (html) {
      var tpl = document.createElement('template');
      tpl.innerHTML = html;
      var root = tpl.content;
      var q = function (sel) { return root.querySelector(sel); };

      var text = {
        title: clip.title || '',
        format: clip.format || '',
        range: clip.range || '',
        duration: clip.duration || '',
        resolution: clip.resolution || '',
        size: clip.size || '',
        expiry: clip.expires ? 'Link expires ' + fmtDate(clip.expires) : ''
      };
      Array.prototype.forEach.call(root.querySelectorAll('[data-jc]'), function (el) {
        var key = el.getAttribute('data-jc');
        if (key in text) el.textContent = text[key];
      });

      var slot = q('[data-jc-media]');
      if (!slot) throw new Error('layout has no [data-jc-media] slot');
      mediaEl.classList.add('jc-media');
      if (clip.kind === 'audio') mediaEl.classList.add('jc-audio');
      slot.replaceWith(mediaEl);

      var dl = q('[data-jc-download]');
      if (dl) {
        dl.setAttribute('href', clip.file);
        dl.setAttribute('download', clip.downloadName || clip.file);
        // iPhone/iPad Safari ignores `download` for media and opens its own player with no way to save.
        // On touch devices that can share files, hand the file to the share sheet instead
        // (Save Video / Save Image / Save to Files). Computers keep the plain download link.
        if (phoneCanSaveFiles()) setupPhoneSave(dl);
      }

      var toastEl = q('[data-jc-toast]');
      var toastTimer;
      function toast(msg) {
        if (!toastEl) return;
        toastEl.textContent = msg;
        toastEl.classList.add('jc-show');
        clearTimeout(toastTimer);
        toastTimer = setTimeout(function () { toastEl.classList.remove('jc-show'); }, 2200);
      }
      var copyBtn = q('[data-jc-copy]');
      if (copyBtn) {
        copyBtn.addEventListener('click', function () {
          copyText(clip.url).then(function (ok) { if (ok) toast('Link copied to clipboard'); else window.prompt('Copy this link:', clip.url); });
        });
      }
      var shareBtn = q('[data-jc-share]');
      if (shareBtn && navigator.share) {
        shareBtn.classList.remove('jc-hidden');
        shareBtn.addEventListener('click', function () { navigator.share({ title: clip.title, url: clip.url }).catch(function () {}); });
      }

      if (clip.expires && Date.now() >= clip.expires) {
        mediaEl.classList.add('jc-hidden');
        var actions = q('[data-jc-actions]');
        if (actions) actions.classList.add('jc-hidden');
        var expired = q('[data-jc-expired]');
        if (expired) expired.classList.remove('jc-hidden');
      }

      document.body.textContent = '';
      document.body.appendChild(root);
      document.body.className = 'jc-enhanced';
    })
    .catch(function (e) {
      if (window.console) console.warn('JClipper share layout unavailable, showing the clip only:', e);
    });
})();
