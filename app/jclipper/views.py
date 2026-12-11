"""HTML pages."""
from __future__ import annotations

import os
import re
from urllib.parse import urlparse

from flask import Blueprint, abort, current_app, make_response, redirect, render_template, request, send_file, url_for

from . import media as ff
from .supercut import MAX_LINES as SUPERCUT_MAX_LINES
from . import services
from .names import parse_timestamp
from .api import _job_json as job_json
from .s3 import SWEEP_INTERVAL, S3Error
from .shares import EXPIRING_SOON, inventory

bp = Blueprint('views', __name__)


def safe_back(value: str | None, default: str) -> str:
    """Only allow same-site relative 'back' links (no open redirects)."""
    if not value:
        return default
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc or not value.startswith('/') or value.startswith('//'):
        return default
    return value


def media_or_404(media_id: str):
    m = services().library.get(media_id)
    if not m:
        abort(404)
    return m


def media_back_url(m) -> str:
    if m.kind == 'episode':
        return url_for('views.tv_season', show_id=m.show_id, season_id=m.season_id)
    return url_for('views.movies')


def breadcrumbs_for(m) -> list[tuple[str, str | None]]:
    lib = services().library
    if m.kind == 'episode':
        show, season = lib.season(m.season_id)
        crumbs = [('TV Shows', url_for('views.tv'))]
        if show:
            crumbs.append((show.name, url_for('views.tv_show', show_id=show.id)))
            crumbs.append((season.name, url_for('views.tv_season', show_id=show.id, season_id=season.id)))
        return crumbs
    return [('Movies', url_for('views.movies'))]


# ----- browse ---------------------------------------------------------------

# Clips page views: 'cards' (full cards) or 'condensed' (the reaction-board tiles), remembered per device.
VIEWS = ('cards', 'condensed')
VIEW_COOKIE = 'jc_clips_view'

@bp.route('/')
def home():
    svc = services()
    lib = svc.library
    clips = svc.clips.list()
    # Titles you clipped from most recently ("jump back in"), newest first, one entry per video.
    recent_media, seen = [], {}
    for c in clips:
        if not c.media_id:
            continue
        if c.media_id in seen:
            seen[c.media_id]['count'] += 1
            continue
        m = lib.get(c.media_id)
        if m and len(recent_media) < 8:
            seen[c.media_id] = {'media': m, 'count': 1, 'last': c.created,
                                'label': lib.episode_label(m) if m.kind == 'episode' else m.bare_title,
                                'group': (lib.show(m.show_id).name if m.kind == 'episode' and lib.show(m.show_id) else '')}
            recent_media.append(seen[c.media_id])
    return render_template('home.html', movie_count=len(lib.movies), show_count=len(lib.shows),
                           episode_count=sum(s.episode_count for s in lib.shows), recent=clips[:6],
                           recent_media=recent_media, scanned_at=lib.scanned_at)


@bp.route('/movies')
def movies():
    lib = services().library
    groups = sorted({m.group for m in lib.movies if m.group})
    return render_template('movies.html', movies=lib.movies, groups=groups)


@bp.route('/search')
def search():
    kind = request.args.get('kind', 'movies')
    kind = kind if kind in ('movies', 'tv') else 'movies'
    # Optional scope (TV): one show, or one season of it.
    show = services().library.show(request.args.get('show') or '') if kind == 'tv' else None
    season_id = request.args.get('season') or ''
    if show and not any(s.id == season_id for s in show.seasons):
        season_id = ''
    return render_template('search.html', kind=kind, query=request.args.get('q', ''), max_lines=SUPERCUT_MAX_LINES,
                           show=show, season_id=season_id)


@bp.route('/tv')
def tv():
    return render_template('tv.html', shows=services().library.shows)


@bp.route('/tv/<show_id>')
def tv_show(show_id):
    show = services().library.show(show_id)
    if not show:
        abort(404)
    return render_template('tv_show.html', show=show)


@bp.route('/tv/<show_id>/<season_id>')
def tv_season(show_id, season_id):
    lib = services().library
    show, season = lib.season(season_id)
    if not show or show.id != show_id:
        abort(404)
    episodes = [(ep, lib.episode_label(ep)) for ep in season.episodes]
    return render_template('tv_season.html', show=show, season=season, episodes=episodes)


@bp.route('/tv/<show_id>/search')
def tv_search(show_id):
    """Old per-show search page: the main Search page now does this (indexed), scoped to the show/season."""
    if not services().library.show(show_id):
        abort(404)
    return redirect(url_for('views.search', kind='tv', show=show_id, season=request.args.get('season') or None,
                            q=request.args.get('q') or None))


# ----- clip workflow ----------------------------------------------------------

@bp.route('/media/<media_id>')
def subtitles(media_id):
    svc = services()
    m = media_or_404(media_id)
    if not m.has_srt:
        # Cheap folder re-check: picks up an .srt added since the scan (by hand, or by Bazarr later).
        if not svc.library.refresh_external(m):
            svc.subtitles.check(m)
    cues = svc.library.cues(m)
    status = svc.subtitles.status(m, bazarr_enabled=svc.bazarr.enabled) if not cues else None
    return render_template(
        'subtitles.html', media=m,
        cues=[[round(c.start, 3), round(c.end, 3), c.text] for c in cues],
        sub_status=status,
        back_url=safe_back(request.args.get('back'), media_back_url(m)),
        crumbs=breadcrumbs_for(m),
        query=request.args.get('q', ''),
        sel_start=request.args.get('start', ''), sel_end=request.args.get('end', ''),
    )


@bp.route('/media/<media_id>/clip')
def editor(media_id):
    svc = services()
    m = media_or_404(media_id)
    if not m.has_srt:  # e.g. a bookmarked editor URL for a video whose subtitles aren't extracted yet
        return redirect(url_for('views.subtitles', media_id=m.id, start=request.args.get('start'),
                                end=request.args.get('end')))
    try:
        start = parse_timestamp(request.args.get('start'))
        end = parse_timestamp(request.args.get('end'))
    except ValueError:
        abort(400, 'Missing or invalid start/end time. Pick a range on the subtitles page.')
    if end <= start:
        abort(400, 'The end time must be after the start time.')
    try:
        info = ff.probe(m.path)
    except ff.FFmpegError as e:
        return render_template('error.html', code=500, message=str(e)), 500
    # Subtitle lines around the selection, drawn as markers on the trim timeline.
    window_lo, window_hi = start - 900, end + 900
    near = [[round(c.start, 3), round(c.end, 3), c.text] for c in svc.library.cues(m)
            if c.end >= window_lo and c.start <= window_hi]
    # 'Edit a copy' of an existing clip (?from=<clip name>): open with that clip's settings.
    copy_of = svc.clips.get(request.args.get('from') or '') if request.args.get('from') else None
    settings = copy_of.edit_settings if copy_of and copy_of.media_id == m.id else None
    return render_template(
        'editor.html', media=m, info=info, start=start, end=end, cues=near, settings=settings,
        crumbs=breadcrumbs_for(m) + [(m.title, url_for('views.subtitles', media_id=m.id))],
        default_audio=ff.default_audio_index(info, svc.config.default_language),
        quicksync=svc.quicksync.available, bazarr_enabled=svc.bazarr.enabled,
        external_srt=m.sub_state == 'external', config_bazarr_provider=svc.config.bazarr_provider,
        formats=ff.FORMATS, presets=ff.PRESETS,
        pad=svc.config.preview_pad_seconds, max_clip=svc.config.max_clip_seconds,
        back_url=url_for('views.subtitles', media_id=m.id, start=request.args.get('start'),
                         end=request.args.get('end')),
    )


@bp.route('/media/<media_id>/stream')
def stream(media_id):
    """Serve a library file directly; only allowed for browser-playable MP4 sources."""
    m = media_or_404(media_id)
    if not m.path.lower().endswith('.mp4') or not ff.probe(m.path).browser_playable:
        abort(404)
    return send_file(m.path, mimetype='video/mp4', conditional=True)


@bp.route('/previews/<key>.mp4')
def preview_file(key):
    if not re.fullmatch(r'[0-9a-f]{32}', key):
        abort(404)
    path = services().previews.path(key)
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype='video/mp4', conditional=True, max_age=3600)


# ----- clips (history) ------------------------------------------------------

def clip_or_404(name: str):
    clip = services().clips.get(name)
    if not clip:
        abort(404)
    return clip


@bp.route('/clips')
def clips():
    """All clips, as cards or condensed tiles (the old reaction board). The view comes from ?view= and is
    remembered per device in a cookie, so only that view is built."""
    svc = services()
    clips = svc.clips.list()  # audio clips too: in the condensed view they make a soundboard
    chosen = request.args.get('view')
    view = chosen if chosen in VIEWS else request.cookies.get(VIEW_COOKIE)
    view = view if view in VIEWS else 'cards'
    resp = make_response(render_template('clips.html', clips=clips, tags=svc.clips.all_tags(clips), view=view,
                                         jobs=[job_json(j) for j in svc.jobs.recent(0)],
                                         max_clip=svc.config.max_clip_seconds))
    if chosen in VIEWS:
        resp.set_cookie(VIEW_COOKIE, chosen, max_age=365 * 86400, samesite='Lax')
    return resp


@bp.route('/clips/<name>/card')
def clip_card(name):
    """One Clips-page card or condensed tile (the page swaps it in for a finished job's placeholder)."""
    tpl = '_clip_tile.html' if request.args.get('view') == 'condensed' else '_clip_card.html'
    return render_template(tpl, clip=clip_or_404(name))


@bp.route('/board')
def board():
    """The reaction board is now the Clips page's condensed view; old links and home-screen icons land there."""
    args = request.args.to_dict(flat=False)
    args['view'] = 'condensed'
    return redirect(url_for('views.clips', **args))


@bp.route('/clips/<name>')
def clip(name):
    svc = services()
    c = clip_or_404(name)
    source = svc.library.get(c.media_id) if c.media_id else None
    share = svc.s3.share_info(c) if svc.config.s3_enabled else None
    share_state = {'shared': bool(share), 'url': (share or {}).get('url'), 'expires': (share or {}).get('expires'),
                   'page': svc.s3.public}
    edit_url = None
    if source and c.start is not None and not c.supercut:
        # The editor's range is in subtitle time; it re-applies the clip's timing shift itself.
        shift = (c.options or {}).get('sub_offset') or 0.0
        edit_url = url_for('views.editor', media_id=source.id, start=f'{max(0.0, c.start - shift):.3f}',
                           end=f'{max(0.001, c.end - shift):.3f}', **{'from': c.name})
    return render_template('clip.html', clip=c, source=source, log_text=svc.clips.read_log(c.name), edit_url=edit_url,
                           is_new=request.args.get('new') == '1', share_state=share_state,
                           all_tags=svc.clips.all_tags())


@bp.route('/settings')
def settings_page():
    from . import settings
    svc = services()
    return render_template('settings.html', settings=settings.SETTINGS, groups=settings.GROUPS,
                           state=settings.page_state(svc.config), boot_id=svc.boot_id)


@bp.route('/shares')
def shares_page():
    svc = services()
    if not svc.config.s3_enabled:
        abort(404)
    try:
        data, error = inventory(svc.s3), None
    except S3Error as e:
        data, error = None, str(e)
    return render_template('shares.html', data=data, error=error, sweep_interval=SWEEP_INTERVAL,
                           expiring_soon=EXPIRING_SOON)


@bp.route('/files/<name>')
def clip_file(name):
    c = clip_or_404(name)
    download = request.args.get('download') == '1'
    return send_file(c.path, mimetype=c.mime, conditional=True, as_attachment=download, download_name=c.name)


@bp.route('/thumbs/<name>.jpg')
def clip_thumb(name):
    thumb = services().clips.thumbnail(name)
    if not thumb:
        abort(404)
    return send_file(thumb, mimetype='image/jpeg', conditional=True, max_age=86400)


@bp.route('/sw.js')
def service_worker():
    resp = send_file(os.path.join(current_app.static_folder, 'js', 'sw.js'), mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp


@bp.route('/healthz')
def healthz():
    return {'status': 'ok', 'scanned_at': services().library.scanned_at}
