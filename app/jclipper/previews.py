"""Browser-playable preview renders for sources the browser can't play directly (MKV, HEVC...)."""
from __future__ import annotations

import hashlib
import logging
import os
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
        for f in os.listdir(self.cache_dir):
            if f.endswith('.tmp.mp4'):
                try:
                    os.remove(os.path.join(self.cache_dir, f))
                except OSError:
                    pass

    def path(self, key: str) -> str:
        return os.path.join(self.cache_dir, key + '.mp4')

    @staticmethod
    def key(source: str, start: float, duration: float) -> str:
        st = os.stat(source)
        raw = f'{source}|{st.st_size}|{int(st.st_mtime)}|{start:.3f}|{duration:.3f}'
        return hashlib.md5(raw.encode('utf-8', 'surrogateescape')).hexdigest()

    def request(self, source: str, start: float, duration: float, retry: bool = False) -> dict:
        """Return the render status for a range, starting a render if needed."""
        key = self.key(source, start, duration)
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
        threading.Thread(target=self._render, args=(source, key, start, duration), daemon=True).start()
        return {'status': 'generating', 'progress': 0, 'encoder': None}

    def _candidates(self, source: str, start: float, duration: float):
        info = ff.probe(source)
        base = ['ffmpeg', '-hide_banner', '-nostdin', '-y']
        inp = ['-ss', f'{start:.3f}', '-i', source, '-t', f'{duration:.3f}', '-map', '0:v:0', '-map', '0:a:0?', '-sn']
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
        if self.nvenc:
            yield 'gpu', base + ['-hwaccel', 'cuda'] + inp + ['-vf', scale, '-c:v', 'h264_nvenc', '-preset', 'p1',
                                                                '-cq', '30'] + gop + color + aac + mp4
        yield 'cpu', base + inp + ['-vf', scale, '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '30'] + gop + color + aac + mp4

    def _render(self, source: str, key: str, start: float, duration: float) -> None:
        dest = self.path(key)
        tmp = os.path.join(self.cache_dir, key + '.tmp.mp4')
        last_err = None
        try:
            for encoder, cmd in self._candidates(source, start, duration):
                def on_progress(p, enc=encoder):
                    with self._lock:
                        self._status[key] = {'state': 'generating', 'progress': int(p * 100), 'encoder': enc}
                on_progress(0)
                try:
                    ff.FFmpegProcess(cmd + [tmp], duration, on_progress, log_lines=self.config.ffmpeg_log).run()
                    os.replace(tmp, dest)
                    with self._lock:
                        self._status[key] = {'state': 'ready'}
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
