"""Browser-playable preview renders for sources the browser can't play directly (MKV, HEVC...)."""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading

from . import media as ff

log = logging.getLogger('jclipper.previews')


class PreviewManager:
    def __init__(self, config, nvenc: bool):
        self.config = config
        self.nvenc = nvenc
        self.cache_dir = config.preview_cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._status: dict[str, dict] = {}  # key -> {'state', 'progress', 'encoder', 'error'}
        self._render_ids: dict[str, str] = {}  # key -> id of the current render (see render_id)
        for f in os.listdir(self.cache_dir):
            if f.endswith('.tmp.mp4'):
                try:
                    os.remove(os.path.join(self.cache_dir, f))
                except OSError:
                    pass

    def path(self, key: str) -> str:
        return os.path.join(self.cache_dir, key + '.mp4')

    def render_id(self, key: str) -> str:
        """Identifies one render of a preview: new for every render and after a restart, the same otherwise
        (the file's mtime can't be used: request() touches it to keep the cache's LRU order)."""
        with self._lock:
            if key not in self._render_ids:
                self._render_ids[key] = secrets.token_hex(4)
            return self._render_ids[key]

    # Bump when preview rendering changes, so cached renders from older code aren't reused.
    RENDER_VERSION = 2  # 2: stretched-pixel sources are squared

    @classmethod
    def key(cls, source: str, start: float, duration: float, audio_index: int = 0) -> str:
        st = os.stat(source)
        raw = f'{source}|{st.st_size}|{int(st.st_mtime)}|{start:.3f}|{duration:.3f}|r{cls.RENDER_VERSION}'
        if audio_index:  # track 0 keeps its old key (and cached renders)
            raw += f'|a{audio_index}'
        return hashlib.md5(raw.encode('utf-8', 'surrogateescape')).hexdigest()

    def request(self, source: str, start: float, duration: float, retry: bool = False, audio_index: int = 0) -> dict:
        """Return the render status for a range (with the given audio track), starting a render if needed."""
        key = self.key(source, start, duration, audio_index)
        with self._lock:
            if os.path.exists(self.path(key)):
                os.utime(self.path(key))
                return {'status': 'ready', 'key': key}
            st = self._status.get(key)
            if st and st['state'] == 'generating':
                return {'status': 'generating', 'progress': st.get('progress', 0), 'encoder': st.get('encoder')}
            if st and st['state'] == 'error' and not retry:
                return {'status': 'error', 'message': st.get('error', 'Preview failed')}
            self._status[key] = {'state': 'generating', 'progress': 0, 'encoder': None}
        threading.Thread(target=self._render, args=(source, key, start, duration, audio_index), daemon=True).start()
        return {'status': 'generating', 'progress': 0, 'encoder': None}

    def _candidates(self, source: str, start: float, duration: float, audio_index: int = 0):
        info = ff.probe(source)
        base = ['ffmpeg', '-hide_banner', '-nostdin', '-y']
        inp = ['-ss', f'{start:.3f}', '-i', source, '-t', f'{duration:.3f}', '-map', '0:v:0', '-map', f'0:a:{audio_index}?', '-sn']
        mp4 = ['-f', 'mp4', '-movflags', '+faststart']
        # A keyframe every ~0.5s: the editor seeks constantly (selection loop, handles, nudges), and
        # iOS Safari stalls on seeks that have to decode seconds of video from a distant keyframe.
        gop = ['-g', str(max(1, round((info.fps or 24) / 2))), '-bf', '0']
        aac = ['-c:a', 'aac', '-b:a', '128k', '-ac', '2']
        color = ['-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709']
        # Same colour handling as real clips (HDR tone-mapped), so the preview looks like the result.
        scale = ','.join(ff.video_filters(info, -2, self.config.preview_height) + ['format=yuv420p'])
        # Always re-encode (never stream-copy): a copied stream starts at the previous
        # keyframe, which would shift the preview against the real clip timeline.
        if not info.has_video:
            raise ff.FFmpegError('The source has no video stream.')
        for encoder in ff.video_encoders(self.nvenc):
            yield encoder, (base + ff.decode_args(encoder) + inp + ['-vf', scale]
                            + ff.h264_args(encoder, crf=30, preset='ultrafast') + gop + color + aac + mp4)

    def _render(self, source: str, key: str, start: float, duration: float, audio_index: int = 0) -> None:
        dest = self.path(key)
        tmp = os.path.join(self.cache_dir, key + '.tmp.mp4')
        last_err = None
        try:
            for encoder, cmd in self._candidates(source, start, duration, audio_index):
                def on_progress(p, enc=encoder):
                    with self._lock:
                        self._status[key] = {'state': 'generating', 'progress': int(p * 100), 'encoder': enc}
                on_progress(0)
                try:
                    ff.FFmpegProcess(cmd + [tmp], duration, on_progress, log_lines=self.config.ffmpeg_log).run()
                    os.replace(tmp, dest)
                    with self._lock:
                        self._status[key] = {'state': 'ready'}
                        self._render_ids[key] = secrets.token_hex(4)
                    log.info('Preview ready (%s): %s', encoder, os.path.basename(source))
                    self._trim_cache()
                    return
                except ff.FFmpegError as e:
                    last_err = e
                    log.warning('Preview render (%s) failed for %s: %s', encoder, os.path.basename(source), e)
        except Exception as e:
            last_err = e
            log.exception('Preview render crashed for %s', source)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        with self._lock:
            self._status[key] = {'state': 'error', 'error': str(last_err) if last_err else 'Preview failed'}

    def _trim_cache(self) -> None:
        try:
            files = [os.path.join(self.cache_dir, f) for f in os.listdir(self.cache_dir)
                     if f.endswith('.mp4') and not f.endswith('.tmp.mp4')]
            files.sort(key=os.path.getmtime, reverse=True)
            for p in files[self.config.preview_max_cache:]:
                os.remove(p)
            with self._lock:
                self._status = {k: v for k, v in self._status.items()
                                if v['state'] != 'ready' or os.path.exists(self.path(k))}
        except OSError as e:
            log.error('Preview cache cleanup failed: %s', e)
