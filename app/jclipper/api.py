"""JSON API used by the front end."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid

from flask import Blueprint, abort, current_app, jsonify, request, url_for

from . import captions
from . import media as ff
from . import services, settings, shares
from .names import parse_timestamp
from .s3 import S3Error
from .bazarr import BazarrError
from .clips import clean_tags
from .jobs import MAX_LINES_CHARS, TARGET_MARGIN, plan_for_target
from .sync import SyncError

bp = Blueprint('api', __name__, url_prefix='/api')

UPLOAD_HEADER = 'X-JClipper-Upload'
UPLOAD_MAX_BYTES = 8 * 1024 ** 3
# Picture formats aren't clips (ffprobe reads them as one-frame video).
PICTURE_EXTS = {'jpg', 'jpeg', 'png', 'webp', 'heic', 'heif', 'bmp', 'tif', 'tiff', 'avif', 'svg'}


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@bp.errorhandler(ApiError)
def _api_error(e: ApiError):
    return jsonify(error=str(e)), e.status


@bp.before_request
def _require_json_for_writes():
    # Cross-site forms can't send application/json without a CORS preflight, so this
    # doubles as CSRF protection for the state-changing endpoints.
    if request.endpoint in ('api.clip_upload', 'api.clip_upload_chunk'):
        # A file upload can't be JSON; a custom header can't be sent cross-site without a preflight either.
        if request.headers.get(UPLOAD_HEADER) != '1':
            return jsonify(error=f'Expected the {UPLOAD_HEADER} header'), 415
        return None
    if request.method in ('POST', 'DELETE', 'PUT', 'PATCH') and not request.is_json:
        return jsonify(error='Expected a JSON request body'), 415


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _media(media_id: str):
    m = services().library.get(media_id)
    if not m:
        raise ApiError('That video is no longer in the library. Try rescanning.', 404)
    return m


def _range(start_raw, end_raw) -> tuple[float, float]:
    try:
        start = parse_timestamp(start_raw)
        end = parse_timestamp(end_raw)
    except ValueError as e:
        raise ApiError(f'Invalid time: {e}') from e
    if end <= start:
        raise ApiError('The end time must be after the start time.')
    return start, end


# ----- library --------------------------------------------------------------

@bp.get('/library')
def library_status():
    lib = services().library
    return jsonify(scanning=lib.scanning, scanned_at=lib.scanned_at, movies=len(lib.movies), shows=len(lib.shows))


@bp.post('/library/rescan')
def library_rescan():
    started = services().rescan_async()
    return jsonify(started=started, scanning=True), 202


@bp.get('/library/subtitles')
def library_subtitles():
    """Subtitle state of every video without an external .srt, plus background-check progress.

    The Movies/season pages poll this while the post-scan check runs, to update rows in place."""
    svc = services()
    subs = svc.subtitles
    states = {m.id: {'state': m.sub_state, 'available': m.available, 'ready': m.has_srt}
              for m in svc.library.all_media() if m.sub_state != 'external'}
    return jsonify(probing=subs.probing, checked=subs.probe_done, total=subs.probe_total, states=states)


# ----- quote search ------------------------------------------------------------------

def _search_label(lib, m) -> dict:
    if m.kind == 'episode':
        show = lib.show(m.show_id)
        return {'title': lib.episode_label(m), 'group': show.name if show else '', 'year': None}
    return {'title': m.bare_title, 'group': m.group, 'year': m.year}


@bp.get('/search')
def search_quotes():
    """Quote search across all movies (?kind=movies) or all TV episodes (?kind=tv)."""
    svc = services()
    kind = request.args.get('kind', 'movies')
    if kind not in ('movies', 'tv'):
        raise ApiError('kind must be movies or tv')
    q = (request.args.get('q') or '').strip()
    if len(q) > 300:
        raise ApiError('That quote is too long.')
    # Optional scope: one show (?show=), or one season of it (?season=). TV only.
    scope, scope_ids, pending = None, None, []
    show_id, season_id = request.args.get('show'), request.args.get('season')
    if kind == 'tv' and show_id:
        show = svc.library.show(show_id)
        if not show:
            raise ApiError('That show is no longer in the library.', 404)
        seasons = [s for s in show.seasons if s.id == season_id] if season_id else show.seasons
        if not seasons:
            raise ApiError('That season is no longer in the library.', 404)
        episodes = [ep for s in seasons for ep in s.episodes]
        scope_ids = [ep.id for ep in episodes]
        pending = [ep.id for ep in episodes if not ep.has_srt and ep.sub_state == 'embedded']
        scope = {'show': show.id, 'show_name': show.name, 'season': seasons[0].id if season_id else None,
                 'season_name': seasons[0].name if season_id else None}
    results = []
    hits = svc.search.search(kind, q, limit=100 if scope else 60, media_ids=scope_ids) if q else []
    for hit in hits:
        m = svc.library.get(hit['media_id'])
        if not m:
            continue  # removed since it was indexed
        results.append(dict(hit, **_search_label(svc.library, m), id=m.id, show_id=m.show_id))
    index = svc.search.status(kind)
    if scope is not None:
        index['not_searchable'] = len(pending)
    return jsonify(query=q, kind=kind, results=results, index=index, scope=scope, pending_ids=pending)


# ----- subtitles (embedded tracks / Bazarr) --------------------------------------

def _subtitle_status(svc, m) -> dict:
    return svc.subtitles.status(m, bazarr_enabled=svc.bazarr.enabled)


@bp.get('/media/<media_id>/subtitles')
def media_subtitles(media_id):
    svc = services()
    m = _media(media_id)
    svc.subtitles.check(m)
    return jsonify(_subtitle_status(svc, m))


@bp.post('/media/<media_id>/subtitles/extract')
def media_subtitles_extract(media_id):
    svc = services()
    m = _media(media_id)
    if svc.subtitles.check(m) != 'embedded' and not m.has_srt:
        raise ApiError('This video has no embedded text subtitles in your language.', 409)
    svc.subtitles.extract(m)
    return jsonify(_subtitle_status(svc, m)), 202


@bp.post('/subtitles/extract')
def subtitles_extract_many():
    """Queue extraction for several videos (e.g. every episode a show-wide search needs)."""
    svc = services()
    ids = _body().get('ids') or []
    if not isinstance(ids, list) or len(ids) > 500:
        raise ApiError('Send up to 500 media IDs.')
    queued = 0
    for media_id in ids:
        m = svc.library.get(str(media_id))
        if m and not m.has_srt and svc.subtitles.check(m) == 'embedded':
            svc.subtitles.extract(m)
            queued += 1
    return jsonify(queued=queued), 202


@bp.post('/subtitles/status')
def subtitles_status_many():
    """Bulk progress for /subtitles/extract: counts of ready / failed / pending videos."""
    svc = services()
    ids = _body().get('ids') or []
    if not isinstance(ids, list) or len(ids) > 500:
        raise ApiError('Send up to 500 media IDs.')
    ready = failed = pending = 0
    for media_id in ids:
        m = svc.library.get(str(media_id))
        task = svc.subtitles.task(m) if m else None
        if m and m.has_srt:
            ready += 1
        elif not m or (task and task.state == 'error') or m.sub_state not in ('embedded', 'unknown'):
            failed += 1
        else:
            pending += 1
    return jsonify(ready=ready, failed=failed, pending=pending)


# ----- subtitle timing: quick sync (this clip only) and Bazarr (the real file) ---------------

def _audio_index(svc, m, body) -> int:
    try:
        if 'audio_index' in body:
            return int(body['audio_index'])
        return ff.default_audio_index(ff.probe(m.path), svc.config.default_language)
    except (TypeError, ValueError):
        raise ApiError('audio_index must be a number.')
    except ff.FFmpegError as e:
        raise ApiError(str(e), 409)


@bp.post('/media/<media_id>/subtitles/quicksync')
def media_quicksync(media_id):
    """Find the subtitle offset around a selection: {"start", "end"[, "audio_index"]}. Nothing is saved."""
    svc = services()
    m = _media(media_id)
    if not m.has_srt:
        raise ApiError('This video has no subtitles yet.', 409)
    body = _body()
    start, end = _range(body.get('start'), body.get('end'))
    try:
        duration = ff.probe(m.path).duration
        task = svc.quicksync.start(m, start, end, _audio_index(svc, m, body), duration)
    except SyncError as e:
        raise ApiError(str(e), 409)
    except ff.FFmpegError as e:
        raise ApiError(str(e), 409)
    return jsonify(task.to_dict()), 202


@bp.get('/media/<media_id>/subtitles/quicksync')
def media_quicksync_status(media_id):
    task = services().quicksync.task(_media(media_id))
    return jsonify(task.to_dict() if task else None)


@bp.post('/media/<media_id>/subtitles/bazarr/sync')
def media_bazarr_sync(media_id):
    """Have Bazarr re-time the real .srt next to the video against its audio."""
    svc = services()
    if not svc.bazarr.enabled:
        raise ApiError('Bazarr is not configured (BAZARR_URL, BAZARR_API_KEY).', 404)
    m = _media(media_id)
    try:
        task = svc.bazarr.sync(m, _audio_index(svc, m, _body()))
    except BazarrError as e:
        raise ApiError(str(e), 409)
    return jsonify(task.to_dict()), 202


@bp.get('/media/<media_id>/subtitles/bazarr/sync')
def media_bazarr_sync_status(media_id):
    task = services().bazarr.sync_task(_media(media_id))
    return jsonify(task.to_dict() if task else None)


@bp.post('/media/<media_id>/subtitles/bazarr')
def media_subtitles_bazarr(media_id):
    svc = services()
    if not svc.bazarr.enabled:
        raise ApiError('Bazarr is not configured (BAZARR_URL, BAZARR_API_KEY).', 404)
    m = _media(media_id)
    if m.has_srt and not _body().get('replace'):
        raise ApiError('This video already has subtitles.', 409)
    svc.bazarr.fetch(m)
    return jsonify(_subtitle_status(svc, m)), 202


# ----- previews ---------------------------------------------------------------

@bp.get('/media/<media_id>/preview')
def media_preview(media_id):
    svc = services()
    m = _media(media_id)
    start, end = _range(request.args.get('start'), request.args.get('end'))
    try:
        info = ff.probe(m.path)
    except ff.FFmpegError as e:
        raise ApiError(str(e), 500) from e
    # The preview plays the chosen audio track (files can have several languages, sometimes mislabelled).
    try:
        audio = int(request.args.get('audio', ff.default_audio_index(info, svc.config.default_language)))
    except ValueError:
        raise ApiError('audio must be a track number.')
    if info.audio and not 0 <= audio < len(info.audio):
        raise ApiError(f'There is no audio track {audio}.')
    # A browser plays an MP4 directly, but always with its default audio track: only stream files that have
    # just one track; others get a rendered preview with the chosen one.
    if m.path.lower().endswith('.mp4') and info.browser_playable and len(info.audio) <= 1:
        return jsonify(status='ready', url=url_for('views.stream', media_id=m.id), offset=0, duration=info.duration)
    try:
        pad = max(0, min(int(request.args.get('pad', svc.config.preview_pad_seconds)), 1800))
    except ValueError:
        pad = svc.config.preview_pad_seconds
    render_start = max(0.0, start - pad)
    render_end = end + pad
    if info.duration:
        render_end = min(render_end, info.duration)
    result = svc.previews.request(m.path, render_start, render_end - render_start,
                                  retry=request.args.get('retry') == '1', audio_index=audio)
    if result['status'] == 'ready':
        # ?v= names this render: a re-render of the same range (e.g. after an update or a cache cleanup) gets a
        # new URL, so the browser can't mix byte ranges it cached from the old file with the new one.
        key = result.pop('key')
        return jsonify(status='ready', url=url_for('views.preview_file', key=key, v=svc.previews.render_id(key)),
                       offset=render_start, duration=info.duration)
    if result['status'] == 'error':
        return jsonify(status='error', message=result.get('message')), 500
    return jsonify(result)


# ----- jobs ---------------------------------------------------------------------

TARGET_SIZES = (0, 10, 50, 500)  # Discord: free, Nitro Basic, Nitro


def _options(body: dict, info: ff.MediaInfo) -> ff.ClipOptions:
    fmt = str(body.get('format', 'mp4')).lower()
    if fmt not in ff.FORMATS:
        raise ApiError(f'Unsupported format: {fmt}')
    try:
        scale = float(body.get('scale', 1.0))
        crf = int(body.get('crf', 23))
        audio_index = int(body.get('audio_index', 0))
        sub_offset = float(body.get('sub_offset') or 0)
    except (TypeError, ValueError) as e:
        raise ApiError('Invalid numeric option') from e
    if not 0.05 <= scale <= 1.0:
        raise ApiError('Scale must be between 0.05 and 1.0')
    if not -600 <= sub_offset <= 600:
        raise ApiError('Subtitle offset must be within ±10 minutes')
    if not 0 <= crf <= 51:
        raise ApiError('CRF must be between 0 and 51')
    if info.audio and not 0 <= audio_index < len(info.audio):
        raise ApiError('Invalid audio stream')
    preset = str(body.get('preset', 'veryfast'))
    if preset not in ff.PRESETS:
        raise ApiError(f'Unknown preset: {preset}')
    silent = bool(body.get('silent')) and fmt == 'mp4'
    video = fmt in ff.VIDEO_FORMATS
    style = str(body.get('sub_style') or 'classic')
    if style not in captions.SUB_STYLES:
        raise ApiError(f'Unknown subtitle style: {style}')
    position = 'top' if body.get('sub_position') == 'top' else 'bottom'
    try:
        target_mb = int(body.get('target_mb') or 0)
    except (TypeError, ValueError) as e:
        raise ApiError('target_mb must be a number of MB') from e
    if target_mb not in TARGET_SIZES:
        raise ApiError('Size limit must be one of ' + ', '.join(f'{t} MB' for t in TARGET_SIZES if t))
    return ff.ClipOptions(format=fmt, scale=scale, audio_index=audio_index, crf=crf, preset=preset,
                          silent=silent, burn_subs=bool(body.get('burn_subs')) and video,
                          sub_offset=sub_offset, sub_style=style, sub_position=position,
                          top_text=captions.clean_caption(body.get('top_text')) if video else '',
                          bottom_text=captions.clean_caption(body.get('bottom_text')) if video else '',
                          target_mb=target_mb if video else 0)


@bp.post('/jobs')
def create_job():
    svc = services()
    body = _body()
    m = _media(str(body.get('media_id', '')))
    start, end = _range(body.get('start'), body.get('end'))
    if end - start > svc.config.max_clip_seconds:
        raise ApiError(f'Clips are limited to {svc.config.max_clip_seconds} seconds (MAX_CLIP_SECONDS).')
    try:
        info = ff.probe(m.path)
    except ff.FFmpegError as e:
        raise ApiError(str(e), 500) from e
    if info.duration and start >= info.duration:
        raise ApiError('The start time is past the end of the video.')
    if info.duration:
        end = min(end, info.duration)
    opts = _options(body, info)
    if opts.burn_subs and not m.srt:
        raise ApiError('This video has no subtitle file to burn in.')
    if opts.target_mb:
        try:  # fail now, with a clear message, if the clip can't fit at all
            plan_for_target(opts, info, end - start, int(opts.target_mb * 1_000_000 * TARGET_MARGIN))
        except ValueError as e:
            raise ApiError(str(e)) from e
    job = svc.jobs.submit(m, start, end, opts)
    return jsonify(_job_json(job)), 201


def _job_json(job) -> dict:
    data = job.to_dict()
    if job.clip_name:
        data['clip_url'] = url_for('views.clip', name=job.clip_name, new=1)
    data['source_url'] = job_source_url(job)
    return data


def job_source_url(job) -> str:
    """Where the job was made: the editor (which picks the job back up) or the supercut's search."""
    if job.upload:
        return ''  # nothing to go back to
    if job.segments:
        kind = 'tv' if job.media.kind == 'episode' else 'movies'
        return url_for('views.search', q=job.query, kind=kind) if job.query else url_for('views.search', kind=kind)
    # The editor's range is in subtitle time; it re-applies the timing shift from the job's settings.
    shift = job.opts.sub_offset or 0.0
    return url_for('views.editor', media_id=job.media.id, start=f'{max(0.0, job.start - shift):.3f}',
                   end=f'{max(0.001, job.end - shift):.3f}', job=job.id)


@bp.post('/supercut')
def create_supercut():
    """Stitch search hits into one MP4.

    Body: {"query": str, "items": [{"media_id", "start", "end"}, ...] (in play order), "pad": seconds around
    each line, "height": 480|720|1080, "subs": bool, "labels": bool}.
    """
    from . import supercut as sc
    from .names import slug
    svc = services()
    body = _body()
    items = body.get('items')
    if not isinstance(items, list) or len(items) < 2:
        raise ApiError('Pick at least two lines for a supercut.')
    if len(items) > sc.MAX_LINES:
        raise ApiError(f'A supercut can have at most {sc.MAX_LINES} lines.')
    try:
        pad = min(max(float(body.get('pad', 0.3)), 0.0), sc.MAX_PAD)
        height = int(body.get('height', 720))
    except (TypeError, ValueError) as e:
        raise ApiError('Invalid pad or height.') from e
    if height not in sc.SIZES:
        raise ApiError('Size must be 480, 720 or 1080.')
    segments = []
    for item in items:
        if not isinstance(item, dict):
            raise ApiError('Invalid line.')
        m = _media(str(item.get('media_id', '')))
        start, end = _range(item.get('start'), item.get('end'))
        if end - start > sc.MAX_LINE_SECONDS:
            raise ApiError(f'Each line can be at most {sc.MAX_LINE_SECONDS:.0f} seconds.')
        lab = _search_label(svc.library, m)
        label = (f"{lab['group']} · {lab['title']}" if m.kind == 'episode' and lab['group']
                 else f"{lab['title']} ({lab['year']})" if lab['year'] else lab['title'])
        segments.append(sc.Segment(media=m, start=max(0.0, start - pad), end=end + pad, label=label))
    total = sum(seg.duration for seg in segments)
    if total > svc.config.max_clip_seconds:
        raise ApiError(f'That supercut would be {total:.0f}s; clips are limited to {svc.config.max_clip_seconds} '
                       'seconds (MAX_CLIP_SECONDS). Pick fewer lines.')
    query = ' '.join(str(body.get('query') or '').split())[:80]
    title = f'Supercut: “{query}”' if query else 'Supercut'
    stem = f"Supercut_{slug(query)[:60] or 'lines'}_{len(segments)}_lines"
    opts = sc.SupercutOptions(height=height, subs=bool(body.get('subs', True)), labels=bool(body.get('labels', True)))
    job = svc.jobs.submit_supercut(segments, title, stem, opts)
    job.query = query
    return jsonify(_job_json(job)), 201


@bp.get('/jobs')
def list_jobs():
    """Running/queued jobs and those finished in the last 10 minutes (the Clips page's placeholders)."""
    return jsonify(jobs=[_job_json(j) for j in services().jobs.recent()])


@bp.get('/jobs/<job_id>')
def get_job(job_id):
    job = services().jobs.get(job_id)
    if not job:
        raise ApiError('Job not found (the server may have restarted).', 404)
    return jsonify(_job_json(job))


@bp.post('/jobs/<job_id>/cancel')
def cancel_job(job_id):
    job = services().jobs.cancel(job_id)
    if not job:
        raise ApiError('Job not found', 404)
    return jsonify(_job_json(job))


# ----- clips --------------------------------------------------------------------

def _clip(name: str):
    c = services().clips.get(name)
    if not c:
        raise ApiError('Clip not found', 404)
    return c


def _share_json(svc, clip, info: dict | None) -> dict:
    if not info:
        return {'shared': False, 'url': None, 'expires': None}
    return {'shared': True, 'url': info.get('url'), 'expires': info.get('expires'),
            'page': svc.s3.public, 'url_expires': info.get('url_expires')}


@bp.post('/clips/<name>/link')
def clip_link(name):
    """Share and return the link (Copy link button, Board). Optional body {"expires_days": N, 0 = never}:
    the link then lasts at least that long (see S3.link)."""
    svc = services()
    c = _clip(name)
    body = request.get_json(silent=True) or {}
    days = body.get('expires_days')
    if days is not None:
        try:
            svc.s3.expiry_from_days(days)
        except S3Error as e:
            raise ApiError(str(e)) from e
    try:
        url = svc.s3.link(c, days)
    except S3Error as e:
        raise ApiError(str(e), 502) from e
    data = _share_json(svc, c, svc.s3.share_info(svc.clips.get(c.name)))
    data['url'] = url
    return jsonify(data)


@bp.post('/clips/<name>/share')
def clip_share(name):
    """Create or update a share. Body: {"expires_days": 0 for never | N}.

    Without expires_days an existing share keeps its expiry (used by Repair on the Shares page).
    Missing files are re-uploaded either way."""
    svc = services()
    c = _clip(name)
    body = _body()
    current = svc.s3.share_info(c)
    try:
        if 'expires_days' not in body and current:
            expires = current.get('expires')
        else:
            expires = svc.s3.expiry_from_days(body.get('expires_days', svc.config.share_expiry_days))
        info = svc.s3.share(c, expires)
    except S3Error as e:
        raise ApiError(str(e), 502 if 'Upload' in str(e) or 'configured' in str(e) else 400) from e
    return jsonify(_share_json(svc, c, info))


@bp.delete('/clips/<name>/share')
def clip_unshare(name):
    svc = services()
    c = _clip(name)
    ok = svc.s3.unshare(c)
    return jsonify(shared=False, removed=ok,
                   warning=None if ok else 'S3 could not be reached; the link will be removed on the next retry.')


@bp.patch('/clips/<name>')
def clip_update(name):
    """Change a clip's favourite flag and/or tags: {"favorite": bool, "tags": [..] or "a, b"}."""
    svc = services()
    c = _clip(name)
    body = _body()
    changes = {}
    if 'favorite' in body:
        changes['favorite'] = bool(body['favorite'])
    if 'tags' in body:
        if not isinstance(body['tags'], (list, str)):
            raise ApiError('tags must be a list or a comma-separated string.')
        changes['tags'] = clean_tags(body['tags'])
    if not changes:
        raise ApiError('Nothing to change (send favorite and/or tags).')
    svc.clips.update_meta(c.name, **changes)
    c = svc.clips.get(c.name)
    return jsonify(name=c.name, favorite=c.favorite, tags=list(c.tags))


@bp.post('/clips/<name>/thumbnail')
def clip_thumbnail(name):
    """Pick the thumbnail frame: {"at": seconds into the clip}. A shared clip's link preview image follows."""
    svc = services()
    c = _clip(name)
    if c.is_audio:
        raise ApiError('Audio clips have no thumbnail.')
    try:
        at = float(_body().get('at'))
    except (TypeError, ValueError):
        raise ApiError('at must be a number of seconds.')
    if not 0 <= at <= (c.duration or 0) + 0.05:
        raise ApiError(f'at must be between 0 and {c.duration or 0:.2f} seconds.')
    c = svc.clips.set_thumbnail(c.name, min(at, max(0.0, (c.duration or 0) - 0.05)))
    warning = None
    share = svc.s3.share_info(c) if svc.config.s3_enabled else None
    if share:
        try:
            svc.s3.share(c, share.get('expires'), new_poster=True)
        except S3Error as e:
            warning = f'Thumbnail saved, but the share link\'s preview image could not be updated: {e}'
    return jsonify(name=c.name, at=c.thumb_at, thumb_url=url_for('views.clip_thumb', name=c.name, v=c.thumb_version),
                   warning=warning)


def upload_plan(ext: str, info: ff.MediaInfo) -> tuple[str, bool]:
    """(format to store, whether it has to be converted) for an uploaded file. Every video goes through the clip
    encoder, like a clip made from the library: even an H.264 MP4 can have its index at the end (no link
    previews, slow start), a huge bitrate, or a GPS tag. GIFs, MP3s and WAVs are kept; other sound becomes MP3."""
    if ext in PICTURE_EXTS:
        raise ApiError('Pictures can\'t be uploaded as clips (GIFs can).')
    if info.has_video:
        if info.video_codec == 'gif':
            return 'gif', False
        return 'mp4', True
    if info.audio:
        if ext == 'mp3' and info.audio[0].codec == 'mp3':
            return 'mp3', False
        if ext == 'wav' and info.audio[0].codec.startswith('pcm'):
            return 'wav', False
        return 'mp3', True
    raise ApiError('That file has no video or sound JClipper can read.')


def _upload_name(filename: str) -> tuple[str, str, str]:
    """(original file name, its stem, lower-case extension) of an uploaded file's name."""
    original = os.path.basename((filename or '').replace('\\', '/'))
    stem, _, ext = original.rpartition('.')
    return original, stem, (ext.lower() if stem else '')


def _upload_folder(svc) -> str:
    folder = os.path.join(svc.config.temp_dir, f'upload-{uuid.uuid4().hex}')
    os.makedirs(folder, exist_ok=True)
    return folder


def _source_path(folder: str, ext: str) -> str:
    return os.path.join(folder, 'source' + (f'.{ext}' if ext.isalnum() else ''))


def _upload_job(svc, folder: str, path: str, filename: str, form) -> dict:
    """Turn a received file (in its own temp folder) into an upload job; the folder is removed on refusal."""
    original, stem, ext = _upload_name(filename)
    try:
        title = ' '.join((form.get('title') or '').split())[:120]
        if not title:
            title = ' '.join((stem or original).replace('_', ' ').replace('.', ' ').split())[:120] or 'Upload'
        expires = None
        share = str(form.get('share') or '') in ('1', 'true', 'True')
        if share:
            if not svc.config.s3_enabled:
                raise ApiError('Share links are off (S3 sharing in Settings).')
            try:
                expires = svc.s3.expiry_from_days(form.get('expires_days', svc.config.share_expiry_days))
            except S3Error as e:
                raise ApiError(str(e)) from e
        try:
            info = ff.probe(path)
        except ff.FFmpegError as e:
            raise ApiError('That file isn\'t a video, GIF or audio file JClipper can read.') from e
        fmt, convert = upload_plan(ext, info)
        if convert and not info.duration:
            raise ApiError('JClipper can\'t tell how long that file is, so it can\'t convert it.')
        if info.duration and info.duration > svc.config.max_clip_seconds:
            raise ApiError(f'That file is {info.duration / 60:.1f} minutes long; clips can be at most '
                           f'{svc.config.max_clip_seconds // 60} minutes (Longest clip, in Settings).')
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    after = None
    if share:
        app = current_app._get_current_object()

        def after(clip):
            with app.app_context():
                svc.s3.share(clip, expires)
    job = svc.jobs.submit_upload({
        'path': path, 'filename': original, 'info': info, 'convert': convert, 'title': title,
        'tags': clean_tags(form.get('tags') or ''), 'favorite': str(form.get('favorite') or '') in ('1', 'true', 'True'),
        'lines': ' '.join((form.get('description') or '').split())[:MAX_LINES_CHARS], 'after': after,
    }, fmt)
    return _job_json(job)


@bp.post('/clips/upload')
def clip_upload():
    """Add a clip from a file in one request (multipart: file, title, tags, description, favorite, share,
    expires_days). The Clips page sends files in chunks instead (below), because reverse proxies cut long
    requests off (Traefik after 60 s, Cloudflare at 100 MB). Either way it's stored like a made clip; files
    browsers can't play are converted first (a job, shown on the Clips page). With share=1 it's shared once
    stored."""
    svc = services()
    if (request.content_length or 0) > UPLOAD_MAX_BYTES:
        raise ApiError(f'That file is too big (the limit is {UPLOAD_MAX_BYTES // 1024 ** 3} GB).', 413)
    f = request.files.get('file')
    if not f or not f.filename:
        raise ApiError('Choose a file to upload.')
    _, _, ext = _upload_name(f.filename)
    folder = _upload_folder(svc)
    path = _source_path(folder, ext)
    try:
        f.save(path)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return jsonify(_upload_job(svc, folder, path, f.filename, request.form)), 201


# ----- chunked uploads: start, send the file in pieces, finish ------------------------------------

UPLOAD_CHUNK_BYTES = 32 * 1024 ** 2  # each piece is a short request, well inside any proxy's limits
UPLOAD_STALE_SECONDS = 3600  # an unfinished upload with no new piece for this long is thrown away
_PENDING = 'pending.json'


def _sweep_stale_uploads(svc) -> None:
    now = time.time()
    try:
        names = os.listdir(svc.config.temp_dir)
    except OSError:
        return
    for name in names:
        folder = os.path.join(svc.config.temp_dir, name)
        marker = os.path.join(folder, _PENDING)
        if not name.startswith('upload-') or not os.path.isfile(marker):
            continue  # not a chunked upload, or already handed to its job
        try:
            last = max(os.path.getmtime(os.path.join(folder, f)) for f in os.listdir(folder))
        except (OSError, ValueError):
            continue
        if now - last > UPLOAD_STALE_SECONDS:
            shutil.rmtree(folder, ignore_errors=True)


def _pending_upload(upload_id: str) -> tuple[str, dict]:
    """(folder, state) of an unfinished chunked upload."""
    if not re.fullmatch(r'[0-9a-f]{32}', upload_id or ''):
        raise ApiError('No such upload.', 404)
    folder = os.path.join(services().config.temp_dir, f'upload-{upload_id}')
    try:
        with open(os.path.join(folder, _PENDING)) as fh:
            return folder, json.load(fh)
    except (OSError, ValueError):
        raise ApiError('That upload is gone (it was finished, cancelled, or left unfinished too long).', 404) from None


@bp.post('/clips/upload/start')
def clip_upload_start():
    """Begin a chunked upload: {filename, size} -> {id, chunk_size}."""
    svc = services()
    data = _body()
    original, _, ext = _upload_name(str(data.get('filename') or ''))
    if not original:
        raise ApiError('Choose a file to upload.')
    try:
        size = int(data.get('size'))
    except (TypeError, ValueError):
        raise ApiError('Missing the file size.') from None
    if size <= 0:
        raise ApiError('That file is empty.')
    if size > UPLOAD_MAX_BYTES:
        raise ApiError(f'That file is too big (the limit is {UPLOAD_MAX_BYTES // 1024 ** 3} GB).', 413)
    if ext in PICTURE_EXTS:
        raise ApiError('Pictures can\'t be uploaded as clips (GIFs can).')
    _sweep_stale_uploads(svc)
    free = shutil.disk_usage(svc.config.temp_dir).free if os.path.isdir(svc.config.temp_dir) else None
    if free is not None and free < size * 2:  # the file, plus room for the converted copy
        raise ApiError(f'Not enough free space on the server for that file ({free // 1024 ** 2} MB free).', 507)
    folder = _upload_folder(svc)
    path = _source_path(folder, ext)
    open(path, 'wb').close()
    with open(os.path.join(folder, _PENDING), 'w') as fh:
        json.dump({'filename': original, 'size': size, 'path': os.path.basename(path)}, fh)
    return jsonify(id=os.path.basename(folder)[len('upload-'):], chunk_size=UPLOAD_CHUNK_BYTES), 201


@bp.put('/clips/upload/<upload_id>')
def clip_upload_chunk(upload_id):
    """One piece of a chunked upload (raw body), written at ?offset=. A piece sent again after a network error
    overwrites what arrived of it; a gap is refused with what the server has (`received`)."""
    folder, state = _pending_upload(upload_id)
    path = os.path.join(folder, state['path'])
    try:
        offset = int(request.args.get('offset', ''))
    except ValueError:
        raise ApiError('Missing the offset.') from None
    have = os.path.getsize(path)
    if offset < 0 or offset > have:
        return jsonify(error='That piece doesn\'t follow what the server has.', received=have), 409
    length = request.content_length
    if length is None or length > UPLOAD_CHUNK_BYTES or offset + length > state['size']:
        raise ApiError('That piece is the wrong size.', 413)
    with open(path, 'r+b') as fh:
        fh.truncate(offset)
        fh.seek(offset)
        left = length
        while left:
            buf = request.stream.read(min(left, 1024 ** 2))
            if not buf:
                break
            fh.write(buf)
            left -= len(buf)
        received = fh.tell()
    if received != offset + length:
        return jsonify(error='The piece arrived incomplete.', received=received), 400
    return jsonify(received=received)


@bp.post('/clips/upload/<upload_id>/finish')
def clip_upload_finish(upload_id):
    """All pieces sent: {title, tags, description, favorite, share, expires_days} -> the upload's job."""
    svc = services()
    folder, state = _pending_upload(upload_id)
    path = os.path.join(folder, state['path'])
    have = os.path.getsize(path)
    if have != state['size']:
        raise ApiError(f'The upload isn\'t complete ({have} of {state["size"]} bytes).', 409)
    os.remove(os.path.join(folder, _PENDING))  # from here on the job owns the folder
    return jsonify(_upload_job(svc, folder, path, state['filename'], _body())), 201


@bp.delete('/clips/upload/<upload_id>')
def clip_upload_cancel(upload_id):
    folder, _ = _pending_upload(upload_id)
    shutil.rmtree(folder, ignore_errors=True)
    return jsonify(cancelled=True)


@bp.get('/clips/tags')
def clip_tags():
    return jsonify(tags=[{'tag': t, 'count': n} for t, n in services().clips.all_tags()])


@bp.delete('/clips/<name>')
def clip_delete(name):
    svc = services()
    c = _clip(name)
    s3_ok = svc.s3.unshare(c, update_meta=False)
    try:
        svc.clips.delete(c.name)
    except OSError as e:
        raise ApiError(f'Could not delete: {e.strerror}', 500) from e
    return jsonify(deleted=c.name,
                   warning=None if s3_ok else 'Deleted locally. The shared link will be removed from S3 on the next retry.')


@bp.post('/clips/clear')
def clips_clear():
    svc = services()
    s3_failed = 0
    for c in svc.clips.list():
        if not svc.s3.unshare(c, update_meta=False):
            s3_failed += 1
    deleted, failed = svc.clips.delete_all()
    if failed:
        raise ApiError(f'Deleted {deleted} clips, {failed} could not be deleted.', 500)
    return jsonify(deleted=deleted,
                   warning=f'{s3_failed} shared links will be removed from S3 on the next retry.' if s3_failed else None)


# ----- settings ---------------------------------------------------------------------

@bp.post('/settings')
def settings_save():
    """Save settings from the Settings page (all but keys/secrets). Most apply at once; the reply lists the ones
    that need a restart, and whether a library rescan is due (file types / skipped folders changed)."""
    svc = services()
    try:
        result = settings.save(svc.config, _body().get('values'))
    except ValueError as e:
        raise ApiError(str(e)) from e
    except OSError as e:
        raise ApiError(f'Could not save the settings file: {e.strerror or e}', 500) from e
    return jsonify(result)


@bp.post('/settings/test/<service>')
def settings_test(service):
    """The Settings page's Test buttons: try S3 / Bazarr with the values in the form (not yet saved)."""
    tests = {'s3': settings.test_s3, 'bazarr': settings.test_bazarr}
    if service not in tests:
        abort(404)
    try:
        return jsonify(tests[service](services().config, _body().get('values') or {}))
    except ValueError as e:
        raise ApiError(str(e)) from e


@bp.get('/settings/status')
def settings_status():
    svc = services()
    return jsonify(boot=svc.boot_id, active_jobs=len(svc.jobs.active()), pending=settings.page_state(svc.config)['pending'])


@bp.post('/settings/restart')
def settings_restart():
    """Restart JClipper to apply settings that are read at startup. Under gunicorn (the Docker image) a SIGHUP to
    the master starts a fresh worker, which reads settings.json again; the container keeps running."""
    import os
    import signal
    import threading
    svc = services()
    if svc.jobs.active():
        raise ApiError('Clips are being made. Restart once they have finished.', 409)
    if not request.environ.get('SERVER_SOFTWARE', '').startswith('gunicorn'):
        raise ApiError('Restart JClipper yourself to apply these settings (it is not running under gunicorn).', 409)
    threading.Timer(0.5, os.kill, args=(os.getppid(), signal.SIGHUP)).start()
    return jsonify(restarting=True, boot=svc.boot_id)


# ----- shares (bucket management) ----------------------------------------------

def _require_s3(svc):
    if not svc.config.s3_enabled:
        raise ApiError('S3 is not configured.', 404)


@bp.get('/shares')
def shares_list():
    svc = services()
    _require_s3(svc)
    try:
        return jsonify(shares.inventory(svc.s3))
    except S3Error as e:
        raise ApiError(str(e), 502) from e


@bp.delete('/shares')
def shares_delete():
    """Delete a bucket folder (or one loose root object). Body: {"prefix": "..."} or {"key": "..."}."""
    svc = services()
    _require_s3(svc)
    body = _body()
    try:
        if body.get('key'):
            ok = svc.s3.delete_key(str(body['key']))
            result = {'deleted': 1, 'ok': ok, 'clips': []}
        else:
            result = svc.s3.delete_folder(shares.validate_prefix(str(body.get('prefix', ''))))
    except S3Error as e:
        raise ApiError(str(e), 400 if 'Invalid' in str(e) or 'managed' in str(e) else 502) from e
    result['warning'] = None if result['ok'] else 'S3 could not be reached; the files will be removed on the next retry.'
    return jsonify(result)


@bp.post('/shares/sweep')
def shares_sweep():
    """Remove expired shares and retry failed deletions now, instead of waiting for the sweeper."""
    svc = services()
    _require_s3(svc)
    removed = svc.s3.sweep()
    return jsonify(removed=removed, pending=len(svc.s3.pending_deletes()))


@bp.post('/shares/assets')
def shares_assets():
    """Re-upload the shared page assets (_share/) if any are missing or out of date."""
    svc = services()
    _require_s3(svc)
    if not svc.s3.public:
        raise ApiError('Share pages are only used with public (basic) links.')
    try:
        svc.s3.ensure_assets(force=True)
    except Exception as e:
        raise ApiError(f'Asset sync failed: {e}', 502) from e
    return jsonify(ok=True)


@bp.app_errorhandler(405)
def _method_not_allowed(e):
    if request.path.startswith('/api/'):
        return jsonify(error='Method not allowed'), 405
    abort(404)
