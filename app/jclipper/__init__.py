"""JClipper: make clips from a movie/TV library using subtitle timestamps."""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field

from flask import Flask, current_app, jsonify, render_template, request, url_for

from . import media as ff
from .clips import SOURCES, ClipStore
from .config import Config
from .jobs import JobManager
from .library import Library
from .names import format_duration, format_size, format_timestamp
from .previews import PreviewManager
from .s3 import S3Uploader
from .subtitles import SubtitleService
from .bazarr import Bazarr
from .search import SearchIndex
from .sync import QuickSync

__version__ = '2.16.0'

log = logging.getLogger('jclipper')


@dataclass
class Services:
    config: Config
    library: Library
    clips: ClipStore
    jobs: JobManager
    previews: PreviewManager
    s3: S3Uploader
    subtitles: SubtitleService
    bazarr: Bazarr
    search: SearchIndex
    quicksync: QuickSync
    nvenc: bool
    boot_id: str = field(default_factory=lambda: secrets.token_hex(4))  # changes on every (re)start

    def rescan_async(self) -> bool:
        if self.library.scanning:
            return False
        threading.Thread(target=self.library.scan, name='library-scan', daemon=True).start()
        return True


def services() -> Services:
    return current_app.extensions['jclipper']


def _configure_logging() -> None:
    gunicorn = logging.getLogger('gunicorn.error')
    root = logging.getLogger('jclipper')
    if gunicorn.handlers:
        root.handlers = gunicorn.handlers
        root.setLevel(gunicorn.level or logging.INFO)
    elif not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
        root.addHandler(handler)
        root.setLevel(logging.INFO)
    root.propagate = False


def _check_writable(config: Config) -> None:
    """Log a clear, fixable error if the container user can't write the output folder."""
    uid, gid = os.getuid(), os.getgid()
    bad = []
    for top in (config.output_dir, config.meta_dir):
        if not os.path.isdir(top):
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            if not os.access(dirpath, os.W_OK | os.X_OK):
                bad.append(dirpath)
            if top == config.output_dir:
                dirnames.clear()  # top level only; .jclipper is walked fully
            bad += [os.path.join(dirpath, f) for f in filenames if not os.access(os.path.join(dirpath, f), os.W_OK)]
            if len(bad) > 50:
                break
    if bad:
        log.error('JClipper runs as uid %d gid %d but can\'t write %d path(s) under %s (e.g. %s). Clips, metadata '
                  'and extracted subtitles will fail to save. Fix the owner once on the host, e.g. '
                  '`chown -R %d:%d <output folder>`, or set `user:` in docker-compose to the folder\'s owner.',
                  uid, gid, len(bad), config.output_dir, bad[0], uid, gid)


def create_app(config: Config | None = None, scan: bool = True) -> Flask:
    _configure_logging()
    config = config or Config.from_env()
    if scan:
        _check_writable(config)
    app = Flask(__name__, template_folder='../templates', static_folder='../static')
    app.secret_key = config.secret_key
    app.config['JSON_SORT_KEYS'] = False
    app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0

    nvenc = ff.detect_nvenc()
    clips = ClipStore(config)
    library = Library(config)
    subtitles = SubtitleService(config, library)  # registers its post-scan hook before the first scan
    svc = Services(
        config=config,
        library=library,
        clips=clips,
        jobs=JobManager(config, clips, nvenc, library),
        previews=PreviewManager(config, nvenc),
        s3=S3Uploader(config, clips),
        subtitles=subtitles,
        bazarr=Bazarr(config, library, subtitles),
        search=SearchIndex(config, library),  # also hooks into scans and subtitle changes
        quicksync=QuickSync(config, library),
        nvenc=nvenc,
    )
    app.extensions['jclipper'] = svc
    log.info('JClipper %s: movies=%s tv=%s output=%s s3=%s bazarr=%s nvenc=%s', __version__, config.movies_dir,
             ','.join(config.tv_dirs), config.output_dir, 'on' if config.s3_enabled else 'off',
             'on' if config.bazarr_enabled else 'off', nvenc)
    if scan:
        # Clips made before their spoken lines were saved get them from the subtitles (in the background).
        from .jobs import backfill_lines
        svc.library.on_scanned.append(lambda lib: threading.Thread(
            target=backfill_lines, args=(svc.clips, lib), name='lines-backfill', daemon=True).start())
        svc.library.scan()

    _register_template_helpers(app)
    from .api import bp as api_bp
    from .views import bp as views_bp
    app.register_blueprint(views_bp)
    app.register_blueprint(api_bp)
    _register_error_handlers(app)
    if scan:
        svc.s3.start_sweeper(app)
    return app


def _register_template_helpers(app: Flask) -> None:
    asset_versions: dict[str, str] = {}

    def asset(filename: str) -> str:
        """Static URL with a content-hash query param, so deploys never serve stale JS/CSS."""
        version = asset_versions.get(filename)
        if version is None or app.debug:
            path = os.path.join(app.static_folder, filename)
            try:
                with open(path, 'rb') as f:
                    version = hashlib.md5(f.read()).hexdigest()[:10]
            except OSError:
                version = __version__
            asset_versions[filename] = version
        return url_for('static', filename=filename, v=version)

    def timeago(ts: float) -> str:
        delta = max(0, time.time() - ts)
        for unit, secs in (('year', 31536000), ('month', 2592000), ('week', 604800), ('day', 86400),
                           ('hour', 3600), ('minute', 60)):
            if delta >= secs:
                n = int(delta // secs)
                return f"{n} {unit}{'s' if n != 1 else ''} ago"
        return 'just now'

    def timeuntil(ts: float) -> str:
        delta = ts - time.time()
        if delta <= 0:
            return 'soon'
        for unit, secs in (('year', 31536000), ('month', 2592000), ('week', 604800), ('day', 86400), ('hour', 3600)):
            if delta >= secs:
                n = int(delta // secs)
                return f"in {n} {unit}{'s' if n != 1 else ''}"
        return 'in under an hour'

    app.jinja_env.globals.update(asset=asset, app_version=__version__)
    app.jinja_env.filters.update(
        timestamp=lambda s: format_timestamp(s) if s is not None else '',
        short_ts=lambda s: format_timestamp(s)[:-4] if s is not None else '',
        duration=lambda s: format_duration(s) if s is not None else '',
        filesize=format_size,
        timeago=timeago,
        timeuntil=timeuntil,
        datetime=lambda ts: time.strftime('%Y-%m-%d %H:%M', time.localtime(ts)),
    )

    @app.context_processor
    def inject():
        svc = app.extensions['jclipper']
        return {'s3_enabled': svc.config.s3_enabled, 's3_public': svc.s3.public,
                'bazarr_enabled': svc.config.bazarr_enabled, 'config_language': svc.config.default_language,
                'share_expiry_days': svc.config.share_expiry_days, 'active_jobs': len(svc.jobs.active()),
                'clip_sources': SOURCES}


def _register_error_handlers(app: Flask) -> None:
    def wants_json() -> bool:
        return request.path.startswith('/api/') or request.accept_mimetypes.best == 'application/json'

    @app.errorhandler(404)
    def not_found(e):
        if wants_json():
            return jsonify(error='Not found'), 404
        return render_template('error.html', code=404, message="We couldn't find that page or file."), 404

    @app.errorhandler(400)
    def bad_request(e):
        msg = getattr(e, 'description', None) or 'Bad request'
        if wants_json():
            return jsonify(error=msg), 400
        return render_template('error.html', code=400, message=msg), 400

    @app.errorhandler(500)
    def server_error(e):
        log.exception('Unhandled error on %s', request.path)
        if wants_json():
            return jsonify(error='Internal server error'), 500
        return render_template('error.html', code=500, message='Something went wrong. Check the server log.'), 500
