"""Quick sync: line the subtitles up with the audio around the current selection, for this clip only.

Nothing is saved. JClipper reads ~10 minutes of audio around the selection (seeking, so only that
part of the file is read), detects where people are speaking (WebRTC voice activity detection,
the same detector ffsubsync uses), and finds the shift that best lines the subtitle lines up with
the speech (cross-correlation of the two on/off signals, searched within ±MAX_OFFSET).

Short windows can produce confident-looking nonsense (long music or action scenes, subtitles for
another edition), so the result is only trusted when both halves of the window independently
agree on it. Otherwise the editor shows it as a best guess the user can apply or ignore.

Subtitles often drift over a movie (a different cut or frame rate), so one offset for the whole
file is wrong somewhere; this is why quick sync looks only around the clip. To fix the real
file, use Bazarr (Sync file / Re-fetch subtitles), see bazarr.py.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time

from .subtitles import Task

log = logging.getLogger('jclipper.sync')

RATE = 100  # analysis frames per second (10 ms, WebRTC VAD's frame size at 16 kHz)
WINDOW = 300.0  # seconds of audio on each side of the selection
MAX_OFFSET = 20.0  # largest shift considered; bigger mismatches need Bazarr
AGREE = 0.5  # both halves must land within this many seconds of the overall answer
MIN_LINES = 6
TIMEOUT = 5 * 60


class SyncError(Exception):
    pass


def deps_available() -> bool:
    try:
        import numpy  # noqa: F401
        import webrtcvad  # noqa: F401
        return True
    except ImportError:
        return False


def speech_frames(pcm: bytes, aggressiveness: int = 2):
    """16 kHz mono s16le PCM -> numpy array of 0/1 per 10 ms frame (1 = someone is speaking)."""
    import numpy as np
    import webrtcvad
    vad = webrtcvad.Vad(aggressiveness)
    step = 320  # 10 ms * 16000 Hz * 2 bytes
    n = len(pcm) // step
    return np.fromiter((vad.is_speech(pcm[i * step:(i + 1) * step], 16000) for i in range(n)), dtype=np.float32, count=n)


def cue_frames(cues, lo: float, n: int):
    """0/1 per frame for `n` frames starting at time `lo`: 1 while a subtitle line is shown."""
    import numpy as np
    s = np.zeros(n, dtype=np.float32)
    for c in cues:
        a, b = int((c.start - lo) * RATE), int((c.end - lo) * RATE)
        if b > 0 and a < n:
            s[max(a, 0):min(b, n)] = 1
    return s


def best_offset(speech, cues, lo: float, max_offset: float = MAX_OFFSET) -> float:
    """Seconds to add to the subtitle times so they best match `speech` (frames from time `lo`)."""
    import numpy as np
    n, m = len(speech), int(max_offset * RATE)
    subs = 2 * cue_frames(cues, lo - max_offset, n + 2 * m) - 1  # extended: shifting never runs off the edge
    talk = 2 * speech - 1
    size = 1 << int(np.ceil(np.log2(n + len(subs))))
    # corr[k] = sum_i talk[i] * subs[i + k]; shifting the subtitles by +d seconds is k = m - d*RATE.
    corr = np.fft.irfft(np.fft.rfft(subs, size) * np.conj(np.fft.rfft(talk, size)), size)[:2 * m + 1]
    return (m - int(np.argmax(corr))) / RATE


def align(speech, cues, lo: float, max_offset: float = MAX_OFFSET) -> dict:
    """Offset for the whole window plus a check that each half agrees with it."""
    overall = best_offset(speech, cues, lo, max_offset)
    h = len(speech) // 2
    first = best_offset(speech[:h], cues, lo, max_offset)
    second = best_offset(speech[h:], cues, lo + h / RATE, max_offset)
    confident = (abs(first - overall) <= AGREE and abs(second - overall) <= AGREE
                 and abs(overall) < max_offset - AGREE)  # an answer at the search edge is a non-answer
    return {'offset': round(overall, 2), 'confident': confident, 'halves': [round(first, 2), round(second, 2)]}


class QuickSync:
    def __init__(self, config, library):
        self.config = config
        self.library = library
        self._lock = threading.Lock()
        self.tasks: dict[str, Task] = {}

    @property
    def available(self) -> bool:
        return deps_available()

    def task(self, media) -> Task | None:
        with self._lock:
            return self.tasks.get(media.id)

    def start(self, media, start: float, end: float, audio_index: int, duration: float) -> Task:
        if not self.available:
            raise SyncError('Quick sync is not available in this installation.')
        lo, hi = max(0.0, start - WINDOW), min(duration or end + WINDOW, end + WINDOW)
        if len([c for c in self.library.cues(media) if c.end > lo and c.start < hi]) < MIN_LINES:
            raise SyncError('There are too few subtitle lines around the selection to sync against.')
        with self._lock:
            current = self.tasks.get(media.id)
            if current and current.state == 'running':
                return current
            task = Task('quicksync')
            task.state, task.message = 'running', 'Listening to the audio around your selection…'
            self.tasks[media.id] = task
        threading.Thread(target=self._run, args=(media, task, lo, hi, audio_index), name='quick-sync',
                         daemon=True).start()
        return task

    def _run(self, media, task: Task, lo: float, hi: float, audio_index: int) -> None:
        t0 = time.time()
        try:
            proc = subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error', '-ss', f'{lo:.3f}',
                                   '-i', media.path, '-t', f'{hi - lo:.3f}', '-map', f'0:a:{audio_index}', '-vn',
                                   '-ac', '1', '-ar', '16000', '-f', 's16le', '-'],
                                  capture_output=True, timeout=TIMEOUT)
            if proc.returncode != 0 or not proc.stdout:
                raise SyncError('Could not read the audio: ' + proc.stderr.decode('utf-8', 'replace').strip()[-200:])
            speech = speech_frames(proc.stdout)
            if speech.mean() < 0.02:
                raise SyncError('No speech was found in the audio around your selection.')
            result = align(speech, self.library.cues(media), lo)
            off = result['offset'] if abs(result['offset']) >= 0.05 else 0.0
            result['offset'] = off
            task.result = result
            if not result['confident']:
                task.message = (f'No clear match around your selection (best guess {off:+.2f}s). Check it with '
                                'Show subtitles before using it; if lines are missing or wrong, re-fetch the subtitles.')
            elif not off:
                task.message = 'The lines around your selection already match the audio.'
            else:
                task.message = (f'The subtitles here were {abs(off):.2f}s {"early" if off > 0 else "late"}; '
                                f'shifted them {off:+.2f}s for this clip.')
            task.state, task.progress = 'done', 1.0
            log.info('Quick sync for %s: %+.2fs (halves %s, %s) in %.1fs', media.title, off, result['halves'],
                     'confident' if result['confident'] else 'not confident', time.time() - t0)
        except subprocess.TimeoutExpired:
            task.state, task.error = 'error', 'Quick sync took too long and was stopped.'
        except SyncError as e:
            task.state, task.error = 'error', str(e)
        except Exception as e:  # report every failure to the UI
            log.exception('Quick sync crashed for %s', media.path)
            task.state, task.error = 'error', f'Unexpected error: {e}'
        finally:
            task.finished = time.time()
