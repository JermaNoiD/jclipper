import pytest

from jclipper import media as ff
from jclipper.names import (build_clip_basename, clean_movie_name, episode_display_name, format_timestamp,
                            parse_clip_basename, parse_timestamp, slug)


@pytest.mark.parametrize('text,expected', [
    ('00:01:02,345', 62.345),
    ('00:01:02.345', 62.345),
    ('1:02:03', 3723.0),
    ('02:03', 123.0),
    ('12.5', 12.5),
    (7, 7.0),
])
def test_parse_timestamp(text, expected):
    assert parse_timestamp(text) == pytest.approx(expected)


@pytest.mark.parametrize('bad', [None, '', 'abc', '00:61:00', '00:00:75', '-1', '1:2:3:4'])
def test_parse_timestamp_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_timestamp(bad)


def test_format_timestamp_rounding():
    assert format_timestamp(62.3456) == '00:01:02,346'
    assert format_timestamp(3599.9996) == '01:00:00,000'
    assert format_timestamp(-3) == '00:00:00,000'


def test_clip_name_roundtrip():
    stem = build_clip_basename('127 Hours (2010)', 61.5, 65.25, 1920, 800, ['silent', 'subs'])
    assert stem == '127_Hours_(2010)_00-01-01.500_to_00-01-05.250_1920x800_silent_subs'
    parsed = parse_clip_basename(stem + '.mp4')
    assert parsed.title == '127 Hours (2010)'
    assert parsed.start == pytest.approx(61.5)
    assert parsed.end == pytest.approx(65.25)
    assert parsed.resolution == '1920x800'
    assert parsed.flags == ('silent', 'subs')


@pytest.mark.parametrize('name,title,start,res', [
    ('2001_A_Space_Odyssey_(1968)_00-25-57.816_to_00-26-00.933_3840x1728.mp4', '2001 A Space Odyssey (1968)', 1557.816, '3840x1728'),
    ('11_22_63_-_1X01_00-24-57.229_to_00-25-00.357_1920x964.mp4', '11 22 63 - 1X01', 1497.229, '1920x964'),
    ('Old_Clip_00-00-01.000_to_00-00-02.000_1280x720p5.mp4', 'Old Clip', 1.0, '1280x720p5'),
])
def test_parse_legacy_names(name, title, start, res):
    parsed = parse_clip_basename(name)
    assert parsed.title == title
    assert parsed.start == pytest.approx(start)
    assert parsed.resolution == res


def test_parse_unstructured_name():
    assert parse_clip_basename('random_file.mp4').title == 'random file'


def test_slug_strips_unsafe_chars():
    assert slug('AC/DC: Live? "Yes"') == 'ACDC_Live_Yes'
    assert slug('   ') == 'clip'


def test_display_names():
    assert clean_movie_name('The.Matrix.1999.1080p.BluRay') == 'The Matrix 1999'
    assert episode_display_name('Some Show', 'Some.Show.S01E02.The.Title.1080p.WEB-DL.mkv') == 'Some Show - S01E02 - The Title'
    assert episode_display_name('Some Show', 'no code here.mkv') is None


# ----- ffmpeg command building -------------------------------------------------

INFO = ff.MediaInfo(width=1920, height=800, duration=100, fps=23.976, video_codec='hevc',
                    audio=[ff.AudioStream(0, 'eng', 'eac3', 6), ff.AudioStream(1, 'fre', 'ac3', 2)])


def cmd_for(**kw):
    return ff.build_clip_command('/in.mkv', '/out.x', 10.0, 4.0, INFO, ff.ClipOptions(**kw))


def test_mp4_command_keeps_source_framerate_and_maps_audio():
    cmd = cmd_for(format='mp4', audio_index=1)
    assert '-r' not in cmd
    assert cmd[cmd.index('-ss') + 1] == '10.000' and cmd.index('-ss') < cmd.index('-i')
    assert '0:a:1' in cmd and '-an' not in cmd
    assert cmd[cmd.index('-vf') + 1] == 'format=yuv420p,' + ff.BT709_PARAMS
    assert '-nostdin' in cmd


def test_mp4_silent_and_scaled():
    cmd = cmd_for(format='mp4', silent=True, scale=0.5)
    assert '-an' in cmd and not any(a.startswith('0:a') for a in cmd)
    assert cmd[cmd.index('-vf') + 1] == 'scale=960:400:flags=lanczos,setsar=1,format=yuv420p,' + ff.BT709_PARAMS


def test_audio_index_is_clamped():
    cmd = cmd_for(format='mp3', audio_index=9)
    assert '0:a:1' in cmd and '-vn' in cmd


def test_gif_uses_palette():
    cmd = cmd_for(format='gif', scale=0.25)
    graph = cmd[cmd.index('-vf') + 1]
    assert graph.startswith('fps=15,scale=480:200')
    assert 'palettegen' in graph and 'paletteuse' in graph
    assert '-an' in cmd


def test_subtitle_burn_in_filter_is_escaped():
    cmd = ff.build_clip_command('/in.mkv', '/out.mp4', 0, 4, INFO, ff.ClipOptions(format='mp4', burn_subs=True),
                                subtitle_file="/tmp/a:b,c's.srt")
    assert "subtitles=filename=/tmp/a\\:b\\,c\\'s.srt" in cmd[cmd.index('-vf') + 1]


def test_scaled_size_is_even():
    assert ff.scaled_size(ff.MediaInfo(width=1921, height=1081), 0.5) == (960, 540)


def test_default_audio_language():
    assert ff.default_audio_index(INFO, 'fr') == 1
    assert ff.default_audio_index(INFO, 'ja') == 0
