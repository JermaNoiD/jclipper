// Clip editor: preview + trim timeline, output settings and encode job progress.
(function () {
  'use strict';
  const cfg = window.JC_EDITOR;
  const info = cfg.info;
  const cues = JSON.parse(document.getElementById('editor-cues').textContent);
  const $ = (id) => document.getElementById(id);

  const MIN_LEN = 0.2;
  const mediaDuration = info.duration || Infinity;
  const frame = info.fps > 0 ? 1 / info.fps : 0.04;

  let start = cfg.start;
  let end = Math.min(cfg.end, mediaDuration);
  let pad = Number($('sel-pad').value) || cfg.pad;

  // ===== preview ==========================================================
  const video = $('video');
  const overlay = $('preview-overlay');
  let offset = 0;          // absolute time of video t=0
  let covered = null;      // {lo, hi} absolute range the loaded preview can show
  let direct = false;      // true when streaming the original file (whole movie available)
  let previewToken = 0;
  let pollTimer = null;

  function showOverlay(text, { error = false, pct = null } = {}) {
    overlay.classList.remove('hidden');
    $('preview-text').textContent = text;
    $('preview-icon').className = error ? 'fas fa-triangle-exclamation text-2xl text-amber-400' : 'fas fa-spinner fa-spin text-2xl';
    $('preview-retry').classList.toggle('hidden', !error);
    const bar = $('preview-bar');
    bar.parentElement.classList.toggle('hidden', error);
    bar.parentElement.classList.toggle('progress-indeterminate', pct == null);
    bar.style.width = pct == null ? '' : pct + '%';
  }

  // The preview plays the audio track chosen under Audio track (so mislabelled languages show up here).
  const previewAudio = () => ($('sel-audio') ? Number($('sel-audio').value) : (cfg.defaultAudio || 0));
  let previewedAudio = null;  // the track the loaded/loading preview was asked for
  function previewQuery(retry) {
    return '?start=' + encodeURIComponent(JC.formatTime(start)) + '&end=' + encodeURIComponent(JC.formatTime(end)) +
      '&pad=' + pad + '&audio=' + (previewedAudio = previewAudio()) + (retry ? '&retry=1' : '');
  }

  async function loadPreview(retry) {
    const token = ++previewToken;
    clearTimeout(pollTimer);
    try {
      const d = await JC.api(cfg.previewUrl + previewQuery(retry));
      if (token !== previewToken) return;
      if (d.status === 'ready') {
        direct = d.offset === 0 && d.url.indexOf('/stream') !== -1;
        const wantOffset = d.offset || 0;
        if (video.dataset.src !== d.url) {
          offset = wantOffset;
          video.dataset.src = d.url;
          video.src = d.url;
          showOverlay('Loading video…');
        } else {
          // Same preview as before (e.g. range moved back inside it): just restore coverage.
          overlay.classList.add('hidden');
          if (!direct && video.duration) covered = { lo: offset, hi: offset + video.duration };
          render();
        }
        if (direct) { covered = { lo: 0, hi: mediaDuration }; render(); }
        return;
      }
      const label = d.encoder === 'gpu' ? 'Rendering preview (GPU)…' : d.encoder === 'cpu' ? 'Rendering preview (CPU)…' : 'Preparing preview…';
      showOverlay(label + (d.progress ? ' ' + d.progress + '%' : ''), { pct: d.progress || null });
      pollTimer = setTimeout(() => loadPreview(false), 800);
    } catch (e) {
      if (token !== previewToken) return;
      if (e.network) {
        showOverlay('Connection lost. Retrying…');
        pollTimer = setTimeout(() => loadPreview(false), 3000);
      } else {
        showOverlay('Preview unavailable: ' + e.message, { error: true });
      }
    }
  }
  $('preview-retry').addEventListener('click', () => loadPreview(true));

  video.addEventListener('loadedmetadata', () => {
    if (!direct) covered = { lo: offset, hi: offset + video.duration };
    overlay.classList.add('hidden');
    clampToCoverage();
    render();
    // Jump to the selection only once there is video data: iOS Safari can drop (or never finish)
    // a seek made right at loadedmetadata, and then plays the whole preview from the top.
    const begin = () => { seekTo(start); playSelection(true); };
    if (video.readyState >= 3) begin();
    else video.addEventListener('canplay', begin, { once: true });
  });
  video.addEventListener('error', () => {
    if (video.getAttribute('src')) showOverlay('This browser could not play the preview.', { error: true });
  });

  // ===== view window ==========================================================
  function view() {
    let lo = Math.max(0, start - pad);
    let hi = Math.min(mediaDuration, end + pad);
    if (covered) {
      lo = Math.max(lo, covered.lo);
      hi = Math.min(hi, covered.hi);
      if (!direct) { lo = covered.lo; hi = covered.hi; }
    }
    if (hi - lo < MIN_LEN) hi = lo + MIN_LEN;
    return { lo, hi };
  }

  function clampToCoverage() {
    if (!covered) return;
    start = Math.max(covered.lo, Math.min(start, covered.hi - MIN_LEN));
    end = Math.max(start + MIN_LEN, Math.min(end, covered.hi));
  }

  // ===== rendering ============================================================
  const tl = $('timeline');
  const pct = (t, v) => ((t - v.lo) / (v.hi - v.lo)) * 100;
  let cueKey = '';

  let shift = 0;  // unsaved subtitle timing change being previewed (seconds)
  function renderCues(v) {
    const key = v.lo.toFixed(2) + ':' + v.hi.toFixed(2) + ':' + shift;
    if (key === cueKey) return;
    cueKey = key;
    $('tl-cues').innerHTML = cues.filter((c) => c[1] + shift > v.lo && c[0] + shift < v.hi).map((c) => {
      const l = Math.max(0, pct(c[0] + shift, v));
      const w = Math.min(100, pct(c[1] + shift, v)) - l;
      return '<div class="timeline-cue" style="left:' + l + '%;width:' + w + '%" title="' + JC.escapeHtml(c[2]) + '"></div>';
    }).join('');
  }

  function render() {
    const v = view();
    const l = pct(start, v);
    const r = pct(end, v);
    $('tl-sel').style.left = l + '%';
    $('tl-sel').style.width = Math.max(0, r - l) + '%';
    $('tl-start').style.left = l + '%';
    $('tl-end').style.left = r + '%';
    $('tl-lo').textContent = JC.formatTime(v.lo, false);
    $('tl-hi').textContent = JC.formatTime(v.hi, false);
    renderCues(v);
    if (document.activeElement !== $('in-start')) $('in-start').value = JC.formatTime(start);
    if (document.activeElement !== $('in-end')) $('in-end').value = JC.formatTime(end);
    const len = end - start;
    $('out-duration').textContent = JC.formatDuration(len);
    $('out-duration').className = 'badge px-3 py-2 font-mono text-sm ' + (len > cfg.maxClip ? 'badge-red' : 'badge-blue');
    updateSummary();
    updatePlayhead();
  }

  function updatePlayhead() {
    if (!covered) return;
    const v = view();
    const t = video.currentTime + offset;
    $('tl-playhead').style.left = Math.max(0, Math.min(100, pct(t, v))) + '%';
    updateOverlay(t);
  }

  // Current subtitle line drawn over the preview (with any unsaved timing shift applied).
  const subOverlay = $('sub-overlay');
  const overlayChk = $('chk-overlay');
  let overlayText = null;
  function updateOverlay(t) {
    if (!subOverlay) return;
    const on = overlayChk && overlayChk.checked && covered;
    let text = '';
    if (on) {
      for (let i = 0; i < cues.length; i++) {
        if (cues[i][0] + shift > t) break;
        if (cues[i][1] + shift > t) text = text ? text + '\n' + cues[i][2] : cues[i][2];
      }
    }
    if (text === overlayText) return;
    overlayText = text;
    subOverlay.textContent = '';
    if (text) {
      const span = document.createElement('span');  // inline, so the boxed style hugs each line
      span.textContent = text;
      subOverlay.appendChild(span);
    }
    subOverlay.classList.toggle('hidden', !text);
  }

  // ===== range edits ==========================================================
  let rerenderTimer = null;

  function setRange(ns, ne, { from } = {}) {
    ns = Math.max(0, ns);
    ne = Math.min(mediaDuration, ne);
    if (from === 'start') ns = Math.min(ns, ne - MIN_LEN);
    else if (from === 'end') ne = Math.max(ne, ns + MIN_LEN);
    if (ne - ns < MIN_LEN) ne = ns + MIN_LEN;
    start = ns;
    end = ne;
    // Rendered previews only cover start-pad..end+pad: re-render when we leave that window.
    if (covered && !direct && (start < covered.lo - 0.01 || end > covered.hi + 0.01)) {
      clearTimeout(rerenderTimer);
      rerenderTimer = setTimeout(() => { covered = null; loadPreview(false); }, 600);
      showOverlay('Range moved outside the preview, re-rendering…');
    }
    render();
  }

  let ownSeekAt = 0;  // when the editor itself last seeked (vs. the user scrubbing the native controls)
  let seekTarget = null;  // pending seek (video time), re-issued if the browser stalls on it
  function seekTo(t) {
    if (!covered) return;
    const vt = t - offset;
    if (!isFinite(vt)) return;
    ownSeekAt = performance.now();
    seekTarget = Math.max(0, Math.min(vt, (video.duration || vt) - 0.01));
    video.currentTime = seekTarget;
  }
  video.addEventListener('seeked', () => { seekTarget = null; });
  // iOS Safari sometimes starts a seek and never finishes it (no 'seeked'); try it again.
  setInterval(() => {
    if (seekTarget != null && video.seeking && performance.now() - ownSeekAt > 1000) {
      ownSeekAt = performance.now();
      video.currentTime = seekTarget + 0.001;
    }
  }, 250);

  function commitInput(which) {
    const el = $(which === 'start' ? 'in-start' : 'in-end');
    const t = JC.parseTime(el.value);
    if (!isFinite(t)) {
      el.classList.add('border-red-500');
      JC.toast('Use HH:MM:SS,mmm (e.g. 00:12:34,500)', 'error');
      return;
    }
    el.classList.remove('border-red-500');
    if (which === 'start') setRange(t, Math.max(end, t + MIN_LEN), { from: 'start' });
    else setRange(start, t, { from: 'end' });
    seekTo(which === 'start' ? start : Math.max(start, end - 1));
  }
  ['start', 'end'].forEach((w) => {
    const el = $(w === 'start' ? 'in-start' : 'in-end');
    el.addEventListener('change', () => commitInput(w));
    el.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); el.blur(); commitInput(w); } });
    el.addEventListener('blur', () => render());
  });

  document.querySelectorAll('[data-nudge]').forEach((b) => b.addEventListener('click', () => {
    const by = Number(b.dataset.by);
    if (b.dataset.nudge === 'start') { setRange(start + by, end, { from: 'start' }); seekTo(start); }
    else { setRange(start, end + by, { from: 'end' }); seekTo(Math.max(start, end - 1)); }
  }));

  function markAtPlayhead(which) {
    if (!covered) return;
    const t = video.currentTime + offset;
    if (which === 'start') setRange(t, Math.max(end, t + MIN_LEN), { from: 'start' });
    else setRange(Math.min(start, t - MIN_LEN), t, { from: 'end' });
  }
  document.querySelectorAll('[data-mark]').forEach((b) => b.addEventListener('click', () => markAtPlayhead(b.dataset.mark)));

  // ----- timeline pointer interaction -----
  let drag = null;
  function timeAt(clientX) {
    const rect = tl.getBoundingClientRect();
    const v = view();
    const f = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    return v.lo + f * (v.hi - v.lo);
  }
  tl.addEventListener('pointerdown', (e) => {
    if (!covered) return;
    e.preventDefault();
    const h = e.target.closest('.timeline-handle');
    drag = h ? (h.id === 'tl-start' ? 'start' : 'end') : 'seek';
    try { tl.setPointerCapture(e.pointerId); } catch (err) { /* iOS can refuse; moves still reach the timeline */ }
    onDrag(e);
  });
  tl.addEventListener('pointermove', (e) => { if (drag) onDrag(e); });
  const endDrag = () => {
    if (drag === 'start') seekTo(start);
    else if (drag === 'end') seekTo(Math.max(start, end - 1));
    drag = null;
  };
  tl.addEventListener('pointerup', endDrag);
  tl.addEventListener('pointercancel', endDrag);
  function onDrag(e) {
    const t = timeAt(e.clientX);
    if (drag === 'start') { setRange(Math.min(t, end - MIN_LEN), end, { from: 'start' }); seekTo(start); }
    else if (drag === 'end') { setRange(start, Math.max(t, start + MIN_LEN), { from: 'end' }); seekTo(end); }
    else { looping = false; seekTo(t); updatePlayhead(); }
  }
  // Keyboard on handles: arrows move by 0.1s (Shift: 1s).
  [['tl-start', 'start'], ['tl-end', 'end']].forEach(([id, which]) => {
    $(id).addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      e.stopPropagation();
      const by = (e.key === 'ArrowLeft' ? -1 : 1) * (e.shiftKey ? 1 : 0.1);
      if (which === 'start') { setRange(start + by, end, { from: 'start' }); seekTo(start); }
      else { setRange(start, end + by, { from: 'end' }); seekTo(end); }
    });
  });

  // ----- playback -----
  let looping = false;
  const playBtn = $('btn-play');
  function playSelection(auto) {
    if (!covered) return;
    looping = true;
    seekTo(start);
    if (!auto) video.muted = false;
    const p = video.play();
    if (p && p.catch) p.catch(() => { /* autoplay blocked: user can press play */ });
  }
  function togglePlay() {
    if (video.paused) playSelection(false);
    else video.pause();
  }
  playBtn.addEventListener('click', togglePlay);
  // Playhead + selection loop. iOS Safari fires `timeupdate` rarely (or not at all) while playing,
  // so the loop also runs on every video frame (requestVideoFrameCallback, else requestAnimationFrame).
  function checkLoop() {
    updatePlayhead();
    if (video.seeking) return;  // the jump back to the start is still in progress
    const t = video.currentTime + offset;
    if (looping && t >= end) {
      if ($('chk-loop').checked) seekTo(start);
      else { video.pause(); seekTo(end); }
    }
  }
  let ticking = false;
  function tick() {
    if (video.paused || video.ended) { ticking = false; return; }
    checkLoop();
    if (video.requestVideoFrameCallback) video.requestVideoFrameCallback(tick);
    else requestAnimationFrame(tick);
  }
  function startTicking() {
    if (ticking) return;
    ticking = true;
    tick();
  }
  video.addEventListener('timeupdate', checkLoop);
  setInterval(() => { if (!video.paused && !document.hidden) checkLoop(); }, 50);
  video.addEventListener('playing', startTicking);
  video.addEventListener('play', () => {
    startTicking();
    playBtn.innerHTML = '<i class="fas fa-pause"></i> <span>Pause</span>';
  });
  video.addEventListener('seeked', updatePlayhead);
  video.addEventListener('pause', () => { playBtn.innerHTML = '<i class="fas fa-play"></i> <span>Play selection</span>'; });
  video.addEventListener('seeking', () => {
    // The user scrubbing outside the selection (native controls) stops the selection loop. Our own
    // seeks don't count: iOS Safari can land a frame or two before the requested time.
    if (performance.now() - ownSeekAt < 500) return;
    const t = video.currentTime + offset;
    if (t < start - 0.25 || t > end + 0.25) looping = false;
  });

  $('sel-pad').addEventListener('change', () => {
    pad = Number($('sel-pad').value);
    if (direct) { render(); return; }
    covered = null;
    loadPreview(false);
  });

  document.addEventListener('keydown', (e) => {
    const tag = e.target.tagName;
    if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.target.closest('.timeline-handle')) return;
    if (e.key === ' ' && e.target.tagName !== 'BUTTON' && e.target !== video) { e.preventDefault(); togglePlay(); }
    else if (e.key === 'i' || e.key === 'I') markAtPlayhead('start');
    else if (e.key === 'o' || e.key === 'O') markAtPlayhead('end');
    else if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && e.target !== video) {
      e.preventDefault();
      video.pause();
      const by = (e.key === 'ArrowLeft' ? -1 : 1) * (e.shiftKey ? 1 : Math.max(frame, 0.1));
      seekTo(video.currentTime + offset + by);
    }
  });

  // ===== subtitle timing ======================================================
  // `shift` is a temporary timing change for this clip only: it moves the overlay, the cue markers
  // and the selection, and is sent with the clip so burned-in subtitles match. Nothing is saved;
  // fixing the real subtitle file is Bazarr's job (Sync file / Re-fetch below).
  const fmtShift = (x) => (Math.abs(x) < 0.005 ? '±0.00' : (x > 0 ? '+' : '−') + Math.abs(x).toFixed(2)) + 's';
  if (overlayChk) {
    try { overlayChk.checked = localStorage.getItem('jc:sub-overlay') === '1'; } catch (e) { overlayChk.checked = false; }
    overlayChk.addEventListener('change', () => {
      try { localStorage.setItem('jc:sub-overlay', overlayChk.checked ? '1' : '0'); } catch (e) { /* ignore */ }
      overlayText = null;
      updatePlayhead();
    });
  }

  function renderShift() {
    if (!$('grp-timing')) return;
    $('sync-offset').textContent = fmtShift(shift);
    $('sync-offset').classList.toggle('badge-amber', shift !== 0);
    $('btn-shift-reset').classList.toggle('hidden', shift === 0);
    $('sync-badge').classList.toggle('hidden', shift === 0);
    $('sync-badge').textContent = 'Shifted ' + fmtShift(shift);
  }

  function setShift(next) {
    next = Math.round(next * 100) / 100;
    const d = next - shift;
    if (!d) return;
    shift = next;
    // The selection was made from the subtitle times, so it moves with the subtitles.
    setRange(start + d, end + d);
    seekTo(start);
    overlayText = null;
    if (overlayChk && !overlayChk.checked) overlayChk.checked = true;
    render();
    renderShift();
  }
  document.querySelectorAll('[data-shift]').forEach((b) => b.addEventListener('click', () => {
    setShift(shift + Number(b.dataset.shift));
    $('sync-status').textContent = '';
  }));
  if ($('btn-shift-reset')) $('btn-shift-reset').addEventListener('click', () => {
    setShift(0);
    $('sync-status').textContent = '';
  });

  // Poll a background task until it finishes. `onDone(task)` / `onError(task)`.
  function follow(url, statusEl, onDone, onError) {
    let timer = null;
    const poll = async () => {
      try {
        const t = await JC.api(url);
        if (t && t.state === 'running') {
          statusEl.innerHTML = '<i class="fas fa-spinner fa-spin mr-1"></i>' + JC.escapeHtml(t.message || 'Working…') + ' · ' + JC.formatDuration(t.elapsed);
          timer = setTimeout(poll, 1500);
        } else if (t && t.state === 'done') {
          onDone(t);
        } else if (t && t.state === 'error') {
          onError(t);
        }
      } catch (e) {
        timer = setTimeout(poll, 4000);
      }
    };
    poll();
    return () => clearTimeout(timer);
  }

  const audioIndex = () => ($('sel-audio') ? Number($('sel-audio').value) : cfg.defaultAudio);

  if ($('btn-quicksync')) $('btn-quicksync').addEventListener('click', async () => {
    const btn = $('btn-quicksync');
    btn.disabled = true;
    // Sync against the original timing around the lines that were picked.
    const lo = start - shift, hi = end - shift;
    try {
      await JC.api(cfg.quickSyncUrl, { method: 'POST', json: { start: JC.formatTime(lo), end: JC.formatTime(hi), audio_index: audioIndex() } });
      follow(cfg.quickSyncUrl, $('sync-status'), (t) => {
        btn.disabled = false;
        const r = t.result || { offset: 0, confident: false };
        if (r.confident) {
          setShift(r.offset);
          $('sync-status').textContent = t.message;
          return;
        }
        // Not sure: show the best guess and let the user try it (and check it with the overlay).
        $('sync-status').innerHTML = JC.escapeHtml(t.message) + (r.offset
          ? ' <button type="button" class="btn btn-secondary btn-sm ml-1" id="btn-apply-guess">Apply ' + fmtShift(r.offset) + ' anyway</button>' : '');
        const apply = $('btn-apply-guess');
        if (apply) apply.addEventListener('click', () => { setShift(r.offset); apply.remove(); });
      }, (t) => {
        btn.disabled = false;
        $('sync-status').textContent = t.error;
      });
    } catch (e) {
      btn.disabled = false;
      $('sync-status').textContent = e.message;
    }
  });

  // Bazarr changed the real subtitle file: reload so lines, markers and selection use it.
  function reloadAfterBazarr(message) {
    try { sessionStorage.setItem('jc:toast', message); } catch (e) { /* ignore */ }
    const url = new URL(location.href);
    url.searchParams.set('start', JC.formatTime(start - shift));
    url.searchParams.set('end', JC.formatTime(end - shift));
    location.replace(url);
  }
  if ($('btn-bazarr-sync')) $('btn-bazarr-sync').addEventListener('click', async () => {
    const ok = await JC.confirm('Bazarr will re-time the subtitle file next to the video, matching it to the audio. This changes the file for everything that uses it (Plex, Jellyfin, …).', { title: 'Sync the subtitle file?', confirmLabel: 'Sync file' });
    if (!ok) return;
    const btns = [$('btn-bazarr-sync'), $('btn-bazarr-refetch')];
    btns.forEach((b) => { if (b) b.disabled = true; });
    try {
      await JC.api(cfg.bazarrSyncUrl, { method: 'POST', json: { audio_index: audioIndex() } });
      follow(cfg.bazarrSyncUrl, $('bazarr-status'), (t) => reloadAfterBazarr(t.message), (t) => {
        btns.forEach((b) => { if (b) b.disabled = false; });
        $('bazarr-status').textContent = t.error;
      });
    } catch (e) {
      btns.forEach((b) => { if (b) b.disabled = false; });
      $('bazarr-status').textContent = e.message;
    }
  });
  if ($('btn-bazarr-refetch')) $('btn-bazarr-refetch').addEventListener('click', async () => {
    const ok = await JC.confirm('Bazarr will download new subtitles and replace the current file next to the video. Whisper transcriptions can take a while; you can leave this page.', { title: 'Re-fetch subtitles?', confirmLabel: 'Re-fetch' });
    if (!ok) return;
    const btns = [$('btn-bazarr-sync'), $('btn-bazarr-refetch')];
    btns.forEach((b) => { if (b) b.disabled = true; });
    try {
      await JC.api(cfg.bazarrFetchUrl, { method: 'POST', json: { replace: true } });
      const taskUrl = cfg.subtitlesUrl;
      const statusOf = async () => (await JC.api(taskUrl)).task;
      const poll = async () => {
        try {
          const t = await statusOf();
          if (t && t.state === 'running') {
            $('bazarr-status').innerHTML = '<i class="fas fa-spinner fa-spin mr-1"></i>' + JC.escapeHtml(t.message || 'Working…') + ' · ' + JC.formatDuration(t.elapsed);
            setTimeout(poll, 3000);
          } else if (t && t.state === 'done') {
            reloadAfterBazarr('Bazarr replaced the subtitles.');
          } else if (t && t.state === 'error') {
            btns.forEach((b) => { if (b) b.disabled = false; });
            $('bazarr-status').textContent = t.error;
          } else {
            setTimeout(poll, 3000);
          }
        } catch (e) { setTimeout(poll, 5000); }
      };
      poll();
    } catch (e) {
      btns.forEach((b) => { if (b) b.disabled = false; });
      $('bazarr-status').textContent = e.message;
    }
  });

  renderShift();
  (() => {
    let msg = null;
    try { msg = sessionStorage.getItem('jc:toast'); sessionStorage.removeItem('jc:toast'); } catch (e) { /* ignore */ }
    if (msg) JC.toast(msg, 'success');
  })();

  // ===== output settings ======================================================
  const STORE = 'jc:clip-settings';
  const saved = (() => { try { return JSON.parse(localStorage.getItem(STORE)) || {}; } catch (e) { return {}; } })();
  let format = ['mp4', 'gif', 'mp3', 'wav'].includes(saved.format) ? saved.format : 'mp4';
  const segBtns = document.querySelectorAll('#seg-format [data-format]');
  const sizeSel = $('sel-size');
  const silentChk = $('chk-silent');
  const subsChk = $('chk-subs');
  const crf = $('rng-crf');
  const preset = $('sel-preset');
  const audioSel = $('sel-audio');
  // Hearing the chosen track needs a preview rendered with it (track languages are sometimes mislabelled).
  function previewChosenAudio() {
    if (!audioSel || previewedAudio === null || previewAudio() === previewedAudio) return;
    covered = null;
    showOverlay('Switching the preview to this audio track…');
    loadPreview(false);
  }
  if (audioSel) audioSel.addEventListener('change', previewChosenAudio);

  // Size choices by output width, never upscaling. Value = scale factor.
  const even = (n) => Math.max(2, Math.floor(n) - (Math.floor(n) % 2));
  const sizes = [{ scale: 1, label: 'Original · ' + info.width + '×' + info.height }];
  [1920, 1280, 854, 640, 480, 320].forEach((w) => {
    if (w < info.width - 8) {
      const s = w / info.width;
      sizes.push({ scale: s, label: even(info.width * s) + '×' + even(info.height * s) });
    }
  });
  sizeSel.innerHTML = sizes.map((s, i) => '<option value="' + i + '">' + s.label + '</option>').join('');
  function defaultSizeFor(fmt) {
    if (fmt === 'gif') {
      // GIFs get huge fast: default to ~480px wide.
      const want = saved.gifSize != null ? saved.gifSize : sizes.findIndex((s) => Math.round(info.width * s.scale) <= 480);
      return want >= 0 && want < sizes.length ? want : sizes.length - 1;
    }
    return saved.videoSize != null && saved.videoSize < sizes.length ? saved.videoSize : 0;
  }

  if (saved.crf) crf.value = saved.crf;
  if (saved.preset && [...preset.options].some((o) => o.value === saved.preset)) preset.value = saved.preset;
  if (silentChk) silentChk.checked = !!saved.silent;
  if (subsChk) subsChk.checked = !!saved.burnSubs;
  $('crf-val').textContent = crf.value;
  crf.addEventListener('input', () => { $('crf-val').textContent = crf.value; persist(); });

  const HINTS = {
    mp4: 'Video with audio (H.264/AAC). Plays everywhere.',
    gif: 'Silent looping animation. Best kept short and small.',
    mp3: 'Audio only, 192 kbps.',
    wav: 'Audio only, uncompressed.',
  };

  function setFormat(f, fromUser) {
    format = f;
    segBtns.forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.format === f)));
    const isVideo = f === 'mp4' || f === 'gif';
    $('grp-size').classList.toggle('hidden', !isVideo);
    $('format-hint').textContent = HINTS[f];
    $('opt-silent').classList.toggle('hidden', f !== 'mp4');
    if ($('opt-subs')) $('opt-subs').classList.toggle('hidden', !isVideo);
    $('grp-options').classList.toggle('hidden', !isVideo);
    $('grp-advanced').classList.toggle('hidden', f !== 'mp4');
    if ($('grp-audio')) $('grp-audio').classList.toggle('hidden', f === 'gif' || (f === 'mp4' && silentChk.checked));
    if (isVideo) sizeSel.value = String(defaultSizeFor(f));
    if (fromUser) persist();
    renderText();
    updateSummary();
  }
  segBtns.forEach((b) => b.addEventListener('click', () => setFormat(b.dataset.format, true)));
  sizeSel.addEventListener('change', () => {
    if (format === 'gif') saved.gifSize = Number(sizeSel.value);
    else saved.videoSize = Number(sizeSel.value);
    persist();
    updateSummary();
  });
  if (silentChk) silentChk.addEventListener('change', () => { setFormat(format, true); });
  // ----- burned-in text: style, position, captions; size target -----
  const styleSel = $('sel-substyle');
  const topIn = $('in-top-text'), bottomIn = $('in-bottom-text');
  const targetChk = $('chk-target'), targetSel = $('sel-target');
  let subPos = saved.subPosition === 'top' ? 'top' : 'bottom';
  if (styleSel && ['classic', 'clean', 'boxed', 'meme'].includes(saved.subStyle)) styleSel.value = saved.subStyle;
  if (targetChk) targetChk.checked = !!saved.targetMb;
  if (targetSel && [10, 50, 500].includes(saved.targetMb)) targetSel.value = String(saved.targetMb);

  function renderText() {
    const video = format === 'mp4' || format === 'gif';
    const burn = video && subsChk && subsChk.checked;
    if ($('grp-substyle')) {
      $('grp-substyle').classList.toggle('hidden', !burn);
      $('grp-substyle').classList.toggle('flex', !!burn);
    }
    document.querySelectorAll('[data-subpos]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.subpos === subPos)));
    const style = burn && styleSel ? styleSel.value : 'classic';
    if (subOverlay) {
      subOverlay.dataset.style = style;
      subOverlay.dataset.position = subPos;
      subOverlay.classList.toggle('above-caption', subPos === 'bottom' && video && !!bottomIn.value.trim());
    }
    [['cap-top', topIn], ['cap-bottom', bottomIn]].forEach(([id, input]) => {
      const t = video ? input.value.trim() : '';
      $(id).textContent = t;
      $(id).classList.toggle('hidden', !t);
    });
    $('grp-captions').classList.toggle('hidden', !video);
    $('opt-target').classList.toggle('hidden', !video);
    const fit = video && targetChk.checked;
    targetSel.disabled = !fit;
    $('target-hint').classList.toggle('hidden', !fit);
    crf.disabled = fit;
    overlayText = null;
    updatePlayhead();
  }
  if (subsChk) subsChk.addEventListener('change', () => { persist(); renderText(); });
  if (styleSel) styleSel.addEventListener('change', () => { persist(); renderText(); });
  document.querySelectorAll('[data-subpos]').forEach((b) => b.addEventListener('click', () => { subPos = b.dataset.subpos; persist(); renderText(); }));
  [topIn, bottomIn].forEach((el) => el.addEventListener('input', renderText));
  targetChk.addEventListener('change', () => { persist(); renderText(); updateSummary(); });
  targetSel.addEventListener('change', () => { persist(); updateSummary(); });
  preset.addEventListener('change', persist);

  function persist() {
    saved.format = format;
    saved.crf = Number(crf.value);
    saved.preset = preset.value;
    saved.silent = silentChk ? silentChk.checked : false;
    saved.burnSubs = subsChk ? subsChk.checked : false;
    if (styleSel) saved.subStyle = styleSel.value;
    saved.subPosition = typeof subPos === 'string' ? subPos : 'bottom';
    if (targetChk) saved.targetMb = targetChk.checked ? Number(targetSel.value) : 0;
    try { localStorage.setItem(STORE, JSON.stringify(saved)); } catch (e) { /* private mode */ }
  }

  function updateSummary() {
    const bits = [format.toUpperCase(), JC.formatDuration(end - start)];
    if (format === 'mp4' || format === 'gif') bits.push(sizes[Number(sizeSel.value)] ? sizes[Number(sizeSel.value)].label.replace('Original · ', '') : '');
    if ((format === 'mp4' || format === 'gif') && targetChk && targetChk.checked) bits.push('≤ ' + targetSel.value + ' MB');
    $('summary').textContent = bits.filter(Boolean).join(' · ');
  }

  // ===== jobs =================================================================
  const JOB_KEY = 'jc:job:' + cfg.mediaId;
  let jobId = null;
  let jobTimer = null;

  function showState(which) {
    ['idle', 'busy', 'error'].forEach((s) => $('state-' + s).classList.toggle('hidden', s !== which));
  }

  async function createClip() {
    const len = end - start;
    if (len > cfg.maxClip) {
      JC.toast('Clips are limited to ' + cfg.maxClip + ' seconds.', 'error');
      return;
    }
    const body = {
      media_id: cfg.mediaId,
      start: JC.formatTime(start),
      end: JC.formatTime(end),
      format,
      scale: format === 'mp4' || format === 'gif' ? (sizes[Number(sizeSel.value)] || sizes[0]).scale : 1,
      audio_index: audioSel ? Number(audioSel.value) : cfg.defaultAudio,
      crf: Number(crf.value),
      preset: preset.value,
      silent: format === 'mp4' && !!(silentChk && silentChk.checked),
      burn_subs: (format === 'mp4' || format === 'gif') && !!(subsChk && subsChk.checked),
      sub_offset: shift,
      sub_style: styleSel ? styleSel.value : 'classic',
      sub_position: subPos,
      top_text: topIn.value.trim(),
      bottom_text: bottomIn.value.trim(),
      target_mb: (format === 'mp4' || format === 'gif') && targetChk.checked ? Number(targetSel.value) : 0,
    };
    $('btn-create').disabled = true;
    try {
      const job = await JC.api('/api/jobs', { method: 'POST', json: body });
      video.pause();
      startTracking(job);
    } catch (e) {
      JC.toast(e.message, 'error');
    } finally {
      $('btn-create').disabled = false;
    }
  }
  $('btn-create').addEventListener('click', createClip);

  function startTracking(job) {
    jobId = job.id;
    try { sessionStorage.setItem(JOB_KEY, jobId); } catch (e) { /* ignore */ }
    showState('busy');
    updateJob(job);
    poll();
  }

  async function poll() {
    clearTimeout(jobTimer);
    if (!jobId) return;
    try {
      const job = await JC.api('/api/jobs/' + jobId);
      if (updateJob(job)) jobTimer = setTimeout(poll, 1000);
    } catch (e) {
      if (e.network) { $('busy-meta').textContent = 'Reconnecting…'; jobTimer = setTimeout(poll, 3000); return; }
      finishJob();
      showError(e.message);
    }
  }

  // Returns true while the job is still in progress.
  function updateJob(job) {
    if (job.state === 'queued') {
      $('busy-text').textContent = 'Waiting for another clip to finish…';
      $('busy-progress').classList.add('progress-indeterminate');
      $('busy-meta').textContent = '';
      return true;
    }
    if (job.state === 'running') {
      $('busy-text').textContent = 'Creating ' + format.toUpperCase() + ' clip…';
      $('busy-progress').classList.toggle('progress-indeterminate', job.progress < 1);
      $('busy-bar').style.width = job.progress >= 1 ? job.progress + '%' : '';
      $('busy-meta').textContent = job.progress < 1
        // ffmpeg reports nothing while it seeks; files with a damaged index take minutes to seek.
        ? 'Finding the start in the video…' + (job.started && Date.now() / 1000 - job.started > 20 ? ' (slow for this file)' : '')
        : Math.floor(job.progress) + '%' + (job.eta != null ? ' · about ' + JC.formatDuration(job.eta) + ' left' : '');
      return true;
    }
    finishJob();
    if (job.state === 'done') {
      $('busy-progress').classList.remove('progress-indeterminate');
      $('busy-bar').style.width = '100%';
      $('busy-text').textContent = 'Done!';
      window.location.href = job.clip_url;
    } else if (job.state === 'failed') {
      showError(job.error, job.log);
    } else {
      showState('idle');
      JC.toast('Clip cancelled', 'info');
    }
    return false;
  }

  function finishJob() {
    clearTimeout(jobTimer);
    jobId = null;
    try { sessionStorage.removeItem(JOB_KEY); } catch (e) { /* ignore */ }
  }

  function showError(msg, log) {
    showState('error');
    $('error-text').textContent = msg || 'Unknown error';
    $('error-log-wrap').classList.toggle('hidden', !log);
    $('error-log').textContent = log || '';
  }
  $('btn-retry').addEventListener('click', () => showState('idle'));

  $('btn-cancel').addEventListener('click', async () => {
    if (!jobId) return;
    const ok = await JC.confirm('Stop creating this clip?', { title: 'Cancel clip?', confirmLabel: 'Stop', danger: true });
    if (!ok || !jobId) return;
    try {
      const job = await JC.api('/api/jobs/' + jobId + '/cancel', { method: 'POST' });
      updateJob(job);
    } catch (e) {
      JC.toast(e.message, 'error');
    }
  });

  // ===== init =================================================================
  setFormat(format, false);
  render();
  loadPreview(false);
  // Resume tracking a job: opened from its Clips-page card (?job=), or started here before a reload.
  const fromCard = new URLSearchParams(location.search).get('job');
  const resume = fromCard || (() => { try { return sessionStorage.getItem(JOB_KEY); } catch (e) { return null; } })();
  if (cfg.settings && !fromCard) showSettings(cfg.settings);  // 'Edit a copy' of a clip
  if (fromCard) {
    // Drop ?job= so a reload after it finishes doesn't point at an old job.
    const url = new URL(location.href);
    url.searchParams.delete('job');
    history.replaceState(null, '', url);
  }
  if (resume) {
    jobId = resume;
    showState('busy');
    JC.api('/api/jobs/' + resume).then((job) => {
      if (job.settings && fromCard) showSettings(job.settings);
      if (updateJob(job)) { try { sessionStorage.setItem(JOB_KEY, job.id); } catch (e) { /* ignore */ } poll(); }
    }).catch((e) => { finishJob(); showState('idle'); if (fromCard) JC.toast(e.message, 'error'); });
  }

  // Show the settings a job was made with (without saving them as the defaults).
  function showSettings(s) {
    crf.value = s.crf; $('crf-val').textContent = crf.value;
    if ([...preset.options].some((o) => o.value === s.preset)) preset.value = s.preset;
    if (audioSel && [...audioSel.options].some((o) => Number(o.value) === s.audio_index)) audioSel.value = String(s.audio_index);
    previewChosenAudio();  // a clip made with another track previews with that track
    if (silentChk) silentChk.checked = !!s.silent;
    if (subsChk) subsChk.checked = !!s.burn_subs;
    if (styleSel && [...styleSel.options].some((o) => o.value === s.sub_style)) styleSel.value = s.sub_style;
    subPos = s.sub_position === 'top' ? 'top' : 'bottom';
    topIn.value = s.top_text || '';
    bottomIn.value = s.bottom_text || '';
    if (targetChk) targetChk.checked = !!s.target_mb;
    if (targetSel && s.target_mb) targetSel.value = String(s.target_mb);
    setFormat(['mp4', 'gif', 'mp3', 'wav'].includes(s.format) ? s.format : format, false);
    if (s.format === 'mp4' || s.format === 'gif') {  // after setFormat, which picks the default size
      let best = 0;
      sizes.forEach((z, i) => { if (Math.abs(z.scale - s.scale) < Math.abs(sizes[best].scale - s.scale)) best = i; });
      sizeSel.value = String(best);
    }
    if (s.sub_offset) setShift(s.sub_offset);
    renderText();
    updateSummary();
  }
})();
