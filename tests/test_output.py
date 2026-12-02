import os

import pytest

from conftest import needs_ffmpeg, wait_for
from jclipper import captions
from jclipper import media as ff
from jclipper.jobs import TARGET_MARGIN, plan_for_target, shrink_for_target
from test_subtitles import movie, post


# ----- caption rendering -----------------------------------------------------------------

def test_classic_without_captions_keeps_the_plain_srt():
    assert not captions.needs_ass('classic', '', '')
    assert captions.needs_ass('clean', '', '') and captions.needs_ass('classic', 'TOP', '')


def test_build_ass_styles_and_captions():
    cues = [(0.5, 1.5, 'Hello there.'), (2.0, 3.0, 'General Kenobi!\nYou are a bold one.'), (-3, -1, 'before')]
    doc = captions.build_ass(cues, 480, 270, 4.0, style='meme', position='bottom',
                             top_text='when the code works', bottom_text='first try {really}')
    assert 'PlayResX: 480' in doc and 'PlayResY: 270' in doc
    assert 'Style: Sub,Anton,30,' in doc  # 11% of 270
    assert 'Dialogue: 1,0:00:00.00,0:00:05.00,Top,,0,0,0,,WHEN THE CODE WORKS' in doc
    assert ',Bottom,,0,0,0,,FIRST TRY (REALLY)' in doc  # braces can't start ASS overrides
    assert 'GENERAL KENOBI!\\NYOU ARE A BOLD ONE.' in doc and 'before' not in doc.lower().split('[events]')[1]
    # Bottom caption present: subtitle lines move up out of its way.
    sub = next(line for line in doc.splitlines() if line.startswith('Style: Sub,'))
    assert int(sub.split(',')[-2]) > round(270 * 0.05)


def test_build_ass_boxed_top():
    doc = captions.build_ass([(0, 1, 'Hi')], 1920, 1080, 1, style='boxed', position='top')
    sub = next(line for line in doc.splitlines() if line.startswith('Style: Sub,'))
    fields = sub.split(',')
    assert fields[1] == 'DejaVu Sans' and fields[15] == '3' and fields[18] == '8'  # opaque box, top centre
    assert 'Dialogue: 0,0:00:00.00,0:00:01.00,Sub,,0,0,0,,Hi' in doc


def test_gif_limits_the_input_duration():
    """Regression: with an output -t, palettegen never sees the end of input and ffmpeg reads the whole movie."""
    info = ff.MediaInfo(duration=6000, width=1920, height=1080, fps=24)
    gif = ff.build_clip_command('/m.mkv', '/o.gif', 60, 5, info, ff.ClipOptions(format='gif'))
    assert gif.index('-t') < gif.index('-i')
    mp4 = ff.build_clip_command('/m.mkv', '/o.mp4', 60, 5, info, ff.ClipOptions(format='mp4'))
    assert mp4.index('-t') > mp4.index('-i')


def test_caption_text_is_cleaned():
    assert captions.clean_caption('  a\n b\tc ') == 'a b c'
    assert len(captions.clean_caption('x' * 500)) == captions.MAX_CAPTION
    assert os.path.exists(os.path.join(captions.FONTS_DIR, 'Anton-Regular.ttf'))


# ----- size targets ----------------------------------------------------------------------------

def _info(width=1920, height=1080, fps=24, audio=True):
    info = ff.MediaInfo(duration=6000, width=width, height=height, fps=fps)
    if audio:
        info.audio = [ff.AudioStream(index=0, codec='aac', channels=2, language='eng', title='')]
    return info


def test_plan_for_target_bitrate_and_resolution():
    target = int(10 * 1_000_000 * TARGET_MARGIN)
    short = plan_for_target(ff.ClipOptions(format='mp4', target_mb=10), _info(), 10, target)
    assert short.audio_kbps == 128 and 7000 < short.video_kbps < 7500 and short.scale == 1.0
    # A minute in 10 MB: low bitrate, so the resolution steps down instead of turning to mush.
    minute = plan_for_target(ff.ClipOptions(format='mp4', target_mb=10), _info(), 60, target)
    assert minute.video_kbps < 1200 and minute.scale < 1.0
    # Never upscale, and keep the user's own (smaller) size.
    small = plan_for_target(ff.ClipOptions(format='mp4', target_mb=50, scale=0.25), _info(), 10, target * 5)
    assert small.scale == 0.25
    with pytest.raises(ValueError, match='too long'):
        plan_for_target(ff.ClipOptions(format='mp4', target_mb=10), _info(), 3 * 3600, target)
    # GIFs: resolution from a size estimate (no bitrate control); small ones are left alone.
    gif = plan_for_target(ff.ClipOptions(format='gif', target_mb=10), _info(3840, 2160), 12, target)
    assert gif.video_kbps == 0 and 0.12 < gif.scale < 0.2
    assert plan_for_target(ff.ClipOptions(format='gif', scale=0.1, target_mb=10), _info(), 3, target).scale == 0.1


def test_shrink_for_target():
    mp4 = shrink_for_target(ff.ClipOptions(format='mp4', video_kbps=1000), _info(), 10, 9_500_000, 12_000_000, 15)
    assert mp4.video_kbps < 1000 * 9.5 / 12
    gif = shrink_for_target(ff.ClipOptions(format='gif', scale=0.5), _info(), 5, 9_500_000, 20_000_000, 15)
    assert gif.scale < 0.5 and gif.gif_fps < 15


# ----- end to end (real ffmpeg + libass) ---------------------------------------------------------

def _run(client, body):
    r = post(client, '/api/jobs', body)
    assert r.status_code == 201, r.get_json()
    jid = r.get_json()['id']
    return wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed') else None)(
        client.get(f'/api/jobs/{jid}').get_json()), timeout=120)


@needs_ffmpeg
def test_captioned_gif_with_meme_subtitles(client, svc):
    m = movie(svc, 'Test Movie')
    job = _run(client, dict(media_id=m.id, start='0.4', end='3.4', format='gif', scale=0.5, burn_subs=True,
                            sub_style='meme', top_text='me explaining', bottom_text='my code'))
    assert job['state'] == 'done', job
    name = job['clip']
    assert '_subs' in name and '_captions' in name and name.endswith('.gif')
    clip = svc.clips.get(name)
    assert clip.options['sub_style'] == 'meme' and clip.options['captions']
    assert 'Anton' not in (job.get('error') or '')


@needs_ffmpeg
def test_mp4_size_target(client, svc):
    m = movie(svc, 'Test Movie')
    job = _run(client, dict(media_id=m.id, start='0', end='4', format='mp4', target_mb=10))
    assert job['state'] == 'done', job
    name = job['clip']
    clip = svc.clips.get(name)
    assert clip.size <= 10 * 1_000_000 * TARGET_MARGIN and clip.options['target_mb'] == 10


@needs_ffmpeg
def test_option_validation(client, svc):
    m = movie(svc, 'Test Movie')
    bad = dict(media_id=m.id, start='0', end='2', format='mp4')
    assert post(client, '/api/jobs', dict(bad, target_mb=7)).status_code == 400
    assert post(client, '/api/jobs', dict(bad, sub_style='comic sans')).status_code == 400
    long_body = dict(media_id=m.id, start='0', end='4', format='mp4', target_mb=10)
    import jclipper.api as api
    orig = api.plan_for_target
    api.plan_for_target = lambda *a, **k: (_ for _ in ()).throw(ValueError('4s is too long to fit in 10 MB.'))
    try:
        r = post(client, '/api/jobs', long_body)
        assert r.status_code == 400 and 'too long' in r.get_json()['error']
    finally:
        api.plan_for_target = orig


# ----- colour (HDR tone mapping, BT.709 output) --------------------------------------------------

def test_video_filters_colour():
    hdr = ff.MediaInfo(width=3840, height=2160, fps=24, color_transfer='smpte2084', color_primaries='bt2020',
                       color_space='bt2020nc', color_range='tv')
    chain = ff.video_filters(hdr, 1280, 720)
    assert chain[0] == 'scale=1280:720:flags=lanczos'  # shrink first: tone mapping is per pixel
    assert 'zscale=tin=smpte2084:min=bt2020nc:pin=bt2020:rin=tv:t=linear:npl=100' in chain
    assert 'tonemap=tonemap=hable:desat=0' in chain and chain[-1] == 'format=yuv420p'
    hlg = ff.video_filters(ff.MediaInfo(width=1920, height=1080, color_transfer='arib-std-b67'))
    assert hlg[0].startswith('zscale=tin=arib-std-b67')  # no size: no scale step
    # SDR HD: nothing to do unless resizing; SD (tagged or untagged at SD size): BT.601 -> BT.709.
    hd = ff.MediaInfo(width=1920, height=1080, color_space='bt709')
    assert ff.video_filters(hd) == [] and ff.video_filters(hd, 960, 540) == ['scale=960:540:flags=lanczos', 'setsar=1']
    sd = ff.video_filters(ff.MediaInfo(width=720, height=480))
    assert sd == ['scale=iw:ih:flags=lanczos:in_color_matrix=bt601:out_color_matrix=bt709']
    fit = ff.video_filters(ff.MediaInfo(width=720, height=576, color_space='bt470bg', color_range='pc'), 1280, 720, fit=True)
    assert fit == ['scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos:in_color_matrix=bt601'
                   ':out_color_matrix=bt709:in_range=full:out_range=limited', 'setsar=1']


def test_mp4_output_is_tagged_bt709_and_hdr_tonemapped():
    info = ff.MediaInfo(duration=6000, width=3840, height=2160, fps=24, color_transfer='smpte2084')
    cmd = ff.build_clip_command('/m.mkv', '/o.mp4', 60, 5, info, ff.ClipOptions(format='mp4'))
    assert cmd[cmd.index('-colorspace') + 1] == 'bt709' and cmd[cmd.index('-color_trc') + 1] == 'bt709'
    assert 'tonemap=' in cmd[cmd.index('-vf') + 1]
    gif = ff.build_clip_command('/m.mkv', '/o.gif', 60, 5, info, ff.ClipOptions(format='gif', scale=0.25))
    graph = gif[gif.index('-vf') + 1]
    assert graph.index('tonemap=') < graph.index('palettegen')  # palette from the tone-mapped colours


# ----- GPU (NVENC) encoding ----------------------------------------------------------------

def test_gpu_mp4_uses_nvenc_with_the_same_filters():
    info = ff.MediaInfo(duration=6000, width=3840, height=1600, fps=24, color_transfer='smpte2084',
                        color_primaries='bt2020', color_space='bt2020nc', audio=[{'index': 1}])
    opts = ff.ClipOptions(format='mp4', crf=23, preset='veryfast', scale=0.5)
    cpu = ff.build_clip_command('/m.mkv', '/o.mp4', 60, 5, info, opts, subtitle_file='/s.ass')
    gpu = ff.build_clip_command('/m.mkv', '/o.mp4', 60, 5, info, opts, subtitle_file='/s.ass', encoder='gpu')
    assert cpu[cpu.index('-vf') + 1] == gpu[gpu.index('-vf') + 1]  # tone mapping + burn-in unchanged
    assert gpu.index('-hwaccel') < gpu.index('-i') and gpu[gpu.index('-hwaccel') + 1] == 'cuda'
    assert gpu[gpu.index('-c:v') + 1] == 'h264_nvenc' and gpu[gpu.index('-preset') + 1] == 'p3'
    assert gpu[gpu.index('-cq') + 1] == '27' and '-crf' not in gpu and 'libx264' not in gpu
    assert '-hwaccel' not in cpu and cpu[cpu.index('-c:v') + 1] == 'libx264'
    # Size target: constrained bitrate on NVENC too.
    sized = ff.build_clip_command('/m.mkv', '/o.mp4', 60, 5, info, ff.ClipOptions(format='mp4', video_kbps=1500), encoder='gpu')
    assert sized[sized.index('-b:v') + 1] == '1500k' and '-cq' not in sized and sized[sized.index('-rc') + 1] == 'vbr'
    # Editor previews build their GPU command from the same helpers.
    assert ff.h264_args('gpu', 30, 'ultrafast')[:4] == ['-c:v', 'h264_nvenc', '-preset', 'p1']
    assert ff.video_encoders(True) == ['gpu', 'cpu'] and ff.video_encoders(False) == ['cpu']
    # GIF and audio formats never use the GPU.
    for fmt in ('gif', 'mp3', 'wav'):
        cmd = ff.build_clip_command('/m.mkv', f'/o.{fmt}', 60, 5, info, ff.ClipOptions(format=fmt), encoder='gpu')
        assert '-hwaccel' not in cmd and 'h264_nvenc' not in cmd


@needs_ffmpeg
def test_failed_gpu_encode_falls_back_to_the_cpu(client, svc):
    if ff.detect_nvenc():
        pytest.skip('this machine really has NVENC')
    a = movie(svc, 'Test Movie')
    svc.jobs.nvenc = True  # pretend there's a GPU: NVENC/CUDA then fail here, like a busy or broken GPU would
    try:
        r = post(client, '/api/jobs', dict(media_id=a.id, start='1', end='2.5', format='mp4'))
        job = wait_for(lambda: (lambda j: j if j['state'] in ('done', 'failed') else None)(
            client.get(f"/api/jobs/{r.get_json()['id']}").get_json()))
        assert job['state'] == 'done', job
        assert job['encoder'] == 'cpu'
        assert svc.clips.read_meta(job['clip'])['options']['encoder'] == 'cpu'
        assert 'libx264' in svc.clips.read_log(job['clip'])
        svc.clips.delete(job['clip'])
    finally:
        svc.jobs.nvenc = False


# ----- stretched-pixel (anamorphic) sources -------------------------------------------------

@needs_ffmpeg
def test_stretched_pixel_sources_come_out_the_right_shape(tmp_path):
    """PAL DVD-style 716x576 shown at ~16:9 (SAR 45:32, like The IT Crowd S03): GIFs and JPEGs can't
    carry a pixel aspect ratio, so everything is resampled to square pixels (1006x576)."""
    import subprocess
    src = str(tmp_path / 'ana.mkv')
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=716x576:rate=25', '-f', 'lavfi', '-i',
                    'sine', '-t', '2', '-vf', 'setsar=45/32', '-c:v', 'libx264', '-c:a', 'aac', src], check=True)
    info = ff.probe(src)
    assert (info.width, info.height, info.coded_width, round(info.sar, 4)) == (1006, 576, 716, 1.4062)
    assert ff.scaled_size(info, 0.5) == (502, 288)

    def dims(path):
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                              'stream=width,height,sample_aspect_ratio', '-of', 'csv=p=0', path],
                             capture_output=True, text=True).stdout.strip().split(',')
        return int(out[0]), int(out[1]), (out[2] if len(out) > 2 else '')

    for fmt, scale, want in (('gif', 1.0, (1006, 576)), ('mp4', 1.0, (1006, 576)), ('mp4', 0.5, (502, 288))):
        out = str(tmp_path / f'out_{scale}.{fmt}')
        cmd = ff.build_clip_command(src, out, 0.2, 1.0, info, ff.ClipOptions(format=fmt, scale=scale))
        subprocess.run(cmd, check=True, capture_output=True)
        w, h, sar = dims(out)
        assert (w, h) == want, (fmt, scale, w, h)
        assert sar in ('', '1:1', 'N/A', '0:1'), sar
    thumb, poster = str(tmp_path / 't.jpg'), str(tmp_path / 'p.jpg')
    ff.make_thumbnail(src, thumb, at=0.5)
    ff.make_poster(src, poster, at=0.5)
    assert dims(thumb)[:2] == (320, 184) and dims(poster)[:2] == (1006, 576)
    # Square-pixel and unflagged sources are untouched.
    plain = str(tmp_path / 'plain.mkv')
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=640x360:rate=25', '-t', '1',
                    '-c:v', 'libx264', plain], check=True)
    pi = ff.probe(plain)
    assert (pi.width, pi.sar, pi.anamorphic) == (640, 1.0, False) and ff.SQUARE_PIXELS not in ','.join(ff.video_filters(pi))
    ff.make_thumbnail(plain, thumb)
    assert dims(thumb)[:2] == (320, 180)
