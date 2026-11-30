"""Burned-in text: subtitle line styles and meme-style captions, rendered with libass (.ass files).

The classic style keeps the original behaviour (the .srt is handed to ffmpeg's subtitles filter with
libass defaults). Every other combination is written as an .ass file sized to the output video
(PlayResX/Y = output pixels), so font sizes, outlines and margins are fractions of the frame height
and look the same in a 4K MP4 and a 480px GIF.

Fonts: DejaVu Sans (in the image) for clean/boxed, and Anton (SIL OFL, bundled in static/fonts) for
the meme look. ffmpeg gets `fontsdir` pointing at the bundled fonts.
"""
from __future__ import annotations

import os

FONTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'static', 'fonts'))

SUB_STYLES = ('classic', 'clean', 'boxed', 'meme')
POSITIONS = ('bottom', 'top')
MAX_CAPTION = 120


def _colour(rgb: str, alpha: int = 0) -> str:
    """'ffffff' -> ASS &HAABBGGRR."""
    r, g, b = rgb[0:2], rgb[2:4], rgb[4:6]
    return f'&H{alpha:02X}{b}{g}{r}'.upper()


# Sizes are fractions of the output height.
_LOOKS = {
    #          font            size   bold outline shadow border-style back(alpha)
    'classic': ('DejaVu Sans', 0.055, 0, 0.0035, 0.0, 1, 0x80),
    'clean':   ('DejaVu Sans', 0.062, 1, 0.0055, 0.002, 1, 0x80),
    'boxed':   ('DejaVu Sans', 0.052, 1, 0.008, 0.0, 3, 0x50),
    'meme':    ('Anton', 0.11, 0, 0.009, 0.0, 1, 0x80),
}
_CAPTION = ('Anton', 0.14, 0, 0.011, 0.0, 1, 0x80)
_LABEL = ('DejaVu Sans', 0.036, 1, 0.006, 0.0, 3, 0x60)  # small boxed title, top-left (supercuts)


def _style_line(name: str, look: tuple, height: int, alignment: int, margin_v: int, margin_lr: int) -> str:
    font, size, bold, outline, shadow, border, back_alpha = look
    outline_colour = _colour('000000', back_alpha if border == 3 else 0)
    return (f'Style: {name},{font},{max(8, round(size * height))},{_colour("ffffff")},{_colour("ffffff")},'
            f'{outline_colour},{_colour("000000", back_alpha)},{-1 if bold else 0},0,0,0,100,100,0,0,{border},'
            f'{max(1.0, outline * height):.1f},{shadow * height:.1f},{alignment},{margin_lr},{margin_lr},{margin_v},1')


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f'{h}:{m:02d}:{s:02d}.{cs:02d}'


def _ass_text(text: str, upper: bool = False) -> str:
    text = (text or '').replace('\\', '/').replace('{', '(').replace('}', ')')
    text = '\\N'.join(line.strip() for line in text.replace('\r', '').split('\n') if line.strip())
    return text.upper() if upper else text


def clean_caption(text) -> str:
    return ' '.join(str(text or '').split())[:MAX_CAPTION]


def needs_ass(style: str, top_text: str, bottom_text: str) -> bool:
    return style != 'classic' or bool(top_text or bottom_text)


def build_ass(cues, width: int, height: int, duration: float, style: str = 'classic', position: str = 'bottom',
              top_text: str = '', bottom_text: str = '', label: str = '') -> str:
    """An .ass document for a clip of `duration` seconds. `cues` are (start, end, text), clip-relative."""
    style = style if style in SUB_STYLES else 'classic'
    width, height = max(2, int(width)), max(2, int(height))
    margin_v, margin_lr = round(height * 0.05), round(width * 0.04)
    align = 8 if position == 'top' else 2
    # Subtitle lines step out of the way of a caption on the same edge.
    sub_margin = margin_v
    if (align == 2 and bottom_text) or (align == 8 and top_text):
        sub_margin = margin_v + round(height * (_CAPTION[1] * 1.6))
    lines = [
        '[Script Info]', 'ScriptType: v4.00+', f'PlayResX: {width}', f'PlayResY: {height}',
        'WrapStyle: 0', 'ScaledBorderAndShadow: yes', 'YCbCr Matrix: TV.709', '',
        '[V4+ Styles]',
        'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, '
        'Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, '
        'MarginR, MarginV, Encoding',
        _style_line('Sub', _LOOKS[style], height, align, sub_margin, margin_lr),
        _style_line('Top', _CAPTION, height, 8, margin_v, margin_lr),
        _style_line('Bottom', _CAPTION, height, 2, margin_v, margin_lr),
        _style_line('Label', _LABEL, height, 7, round(height * 0.04), round(width * 0.03)),
        '', '[Events]', 'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text',
    ]
    end_all = _ass_time(duration + 1)
    if label:
        lines.append(f'Dialogue: 2,0:00:00.00,{end_all},Label,,0,0,0,,{_ass_text(label)}')
    if top_text:
        lines.append(f'Dialogue: 1,0:00:00.00,{end_all},Top,,0,0,0,,{_ass_text(top_text, upper=True)}')
    if bottom_text:
        lines.append(f'Dialogue: 1,0:00:00.00,{end_all},Bottom,,0,0,0,,{_ass_text(bottom_text, upper=True)}')
    for start, end, text in cues:
        if end <= 0 or start >= duration + 1:
            continue
        body = _ass_text(text, upper=style == 'meme')
        if body:
            lines.append(f'Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Sub,,0,0,0,,{body}')
    return '\n'.join(lines) + '\n'
