import os
import shutil
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

from jclipper import create_app  # noqa: E402
from jclipper.config import Config  # noqa: E402

HAS_FFMPEG = shutil.which('ffmpeg') is not None and shutil.which('ffprobe') is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason='ffmpeg not installed')

SRT = """1
00:00:00,500 --> 00:00:01,500
<i>Hello there.</i>

2
00:00:02,000 --> 00:00:03,200
General Kenobi!
You are a bold one.

3
00:00:03,500 --> 00:00:04,500
{\\an8}Kill him.
"""


def make_video(path, seconds=5, vcodec='libx264', acodec='aac', size='320x180', audio_tracks=1):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
           '-f', 'lavfi', '-i', f'testsrc=duration={seconds}:size={size}:rate=25']
    for n in range(audio_tracks):
        cmd += ['-f', 'lavfi', '-i', f'sine=frequency={440 + 220 * n}:duration={seconds}']
    cmd += ['-map', '0:v']
    for n in range(audio_tracks):
        cmd += ['-map', f'{n + 1}:a']
    for n, lang in zip(range(audio_tracks), ['eng', 'fre', 'ger']):
        cmd += [f'-metadata:s:a:{n}', f'language={lang}']
    cmd += ['-c:v', vcodec, '-pix_fmt', 'yuv420p', '-c:a', acodec, '-shortest', path]
    subprocess.run(cmd, check=True)


@pytest.fixture(scope='session')
def media_root(tmp_path_factory):
    root = tmp_path_factory.mktemp('media')
    movies = root / 'movies'
    tv = root / 'tv'
    if HAS_FFMPEG:
        m1 = movies / 'main' / 'Test Movie (2020)'
        make_video(str(m1 / 'Test Movie (2020).mkv'), audio_tracks=2)
        (m1 / 'Test Movie (2020).en.srt').write_text(SRT, encoding='utf-8')
        m2 = movies / 'kids' / 'Direct Play (2021)'
        make_video(str(m2 / 'Direct Play (2021).mp4'))
        (m2 / 'Direct Play (2021).srt').write_text(SRT, encoding='utf-8')
        m3 = movies / 'main' / 'No Subs (1999)'
        make_video(str(m3 / 'No Subs (1999).mkv'), seconds=2)
        # Subtitles only inside the file: a forced track first (must be skipped), then the full one.
        m4 = movies / 'main' / 'Embedded Subs (2018)'
        m4.mkdir(parents=True)
        plain = root / 'plain.mkv'
        make_video(str(plain))
        (root / 'full.srt').write_text(SRT, encoding='utf-8')
        (root / 'forced.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nSign\n', encoding='utf-8')
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(plain),
                        '-i', str(root / 'forced.srt'), '-i', str(root / 'full.srt'),
                        '-map', '0', '-map', '1', '-map', '2', '-c', 'copy', '-c:s', 'srt',
                        '-metadata:s:s:0', 'language=eng', '-disposition:s:0', 'forced',
                        '-metadata:s:s:1', 'language=eng',
                        str(m4 / 'Embedded Subs (2018).mkv')], check=True)
        s1 = tv / 'Some Show' / 'Season 1'
        make_video(str(s1 / 'Some.Show.S01E01.Pilot.1080p.WEB-DL.mkv'))
        (s1 / 'Some.Show.S01E01.Pilot.1080p.WEB-DL.en.srt').write_text(SRT, encoding='utf-8')
        make_video(str(s1 / 'Some.Show.S01E02.Second.Episode.720p.mkv'), seconds=2)
        (movies / 'main' / '@eaDir').mkdir(parents=True)
    else:
        movies.mkdir()
        tv.mkdir()
    return root


@pytest.fixture()
def config(media_root, tmp_path):
    return Config(
        movies_dir=str(media_root / 'movies'),
        tv_dirs=[str(media_root / 'tv')],
        output_dir=str(tmp_path / 'output'),
        data_dir=str(tmp_path / 'data'),
        temp_dir=str(tmp_path / 'temp'),
        preview_cache_dir=str(tmp_path / 'previews'),
        excluded_folders=frozenset({'@eadir'}),
        secret_key='test',
        preview_pad_seconds=1,
    )


@pytest.fixture()
def app(config):
    app = create_app(config)
    app.config['TESTING'] = True
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def svc(app):
    return app.extensions['jclipper']


def wait_for(fn, timeout=60, interval=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError('timed out waiting for condition')
