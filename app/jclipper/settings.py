"""Settings page + settings.json.

Everything here used to be environment-only. Now it lives in ``settings.json`` (in DATA_DIR, or wherever
SETTINGS_FILE points). On first start the file is created from the environment (so an existing compose /
.env setup carries over, secrets included); after that the file wins and the variables can be dropped from
compose. Paths and SECRET_KEY stay environment-only: they're container mounts or needed before startup.

Values are stored as the same strings the environment variables take, so one parser (config.py) reads both.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass

log = logging.getLogger('jclipper.settings')


@dataclass(frozen=True)
class Setting:
    env: str        # variable name (also the key in settings.json)
    attr: str       # Config attribute
    group: str
    label: str
    help: str
    kind: str       # text | int | bool | choice | list | pathmap | secret | html
    default: str
    restart: bool = False  # only takes effect after a restart (read when services are built)
    toggle: bool = False   # the group's on/off switch: its other fields fold away when off
    choices: tuple = ()
    min: int | None = None
    max: int | None = None


GROUPS = ('Everyday defaults', 'Previews and performance', 'Library scanning', 'Logging', 'S3 sharing', 'Bazarr')

SETTINGS: tuple[Setting, ...] = (
    Setting('DEFAULT_LANGUAGE', 'default_language', 'Everyday defaults', 'Language',
            'Two-letter code (en, fr, de…). Picks the editor\'s starting audio track and the subtitles to use.',
            'text', 'en'),
    Setting('SHARE_EXPIRY_DAYS', 'share_expiry_days', 'Everyday defaults', 'Share links expire after (days)',
            'Default expiry for new share links. 0 = never.', 'int', '7', min=0, max=3650),
    Setting('GIF_FPS', 'gif_fps', 'Everyday defaults', 'GIF frame rate',
            'Frames per second for GIFs (lower = smaller files).', 'int', '15', min=1, max=60),
    Setting('MAX_CLIP_SECONDS', 'max_clip_seconds', 'Everyday defaults', 'Longest clip (seconds)',
            'Clips and supercuts longer than this are refused.', 'int', '600', min=1, max=7200),

    Setting('PREVIEW_HEIGHT', 'preview_height', 'Previews and performance', 'Preview height (pixels)',
            'Height of the editor\'s preview video. Lower renders faster.', 'int', '360', min=144, max=1080),
    Setting('PREVIEW_PAD_SECONDS', 'preview_pad_seconds', 'Previews and performance', 'Preview padding (seconds)',
            'How much video around the selection the editor preview includes.', 'int', '15', min=0, max=120),
    Setting('PREVIEW_MAX_CACHE', 'preview_max_cache', 'Previews and performance', 'Previews kept',
            'How many rendered editor previews are cached.', 'int', '20', min=1, max=500),
    Setting('MAX_CONCURRENT_JOBS', 'max_concurrent_jobs', 'Previews and performance', 'Clips made at once',
            'How many clips encode at the same time; the rest wait their turn.', 'int', '1', restart=True, min=1, max=8),

    Setting('VIDEO_EXTENSIONS', 'video_exts', 'Library scanning', 'Video file types',
            'Comma-separated extensions to include. Takes effect on the next library scan.', 'list',
            'mp4,mkv,avi,mov,wmv,flv'),
    Setting('EXCLUDED_FOLDERS', 'excluded_folders', 'Library scanning', 'Skip folders named',
            'Comma-separated folder names to skip (e.g. @eaDir on Synology). Takes effect on the next scan.',
            'list', ''),

    Setting('FFMPEG_LOG_ENABLED', 'ffmpeg_log', 'Logging', 'Log ffmpeg output',
            'Write ffmpeg\'s console output to the container log.', 'bool', 'false'),
    Setting('STARTUP_SCAN_LOG_ENABLED', 'scan_log', 'Logging', 'Log library scans',
            'List every title found during library scans.', 'bool', 'false'),

    Setting('S3_ENABLED', 's3_on', 'S3 sharing', 'Share links',
            'Upload clips to an S3 bucket to share them by link.', 'bool', 'false', restart=True, toggle=True),
    Setting('S3_ENDPOINT', 's3_endpoint', 'S3 sharing', 'Endpoint', 'e.g. https://s3.example.com. Blank = sharing off.',
            'text', '', restart=True),
    Setting('S3_REGION', 's3_region', 'S3 sharing', 'Region', 'e.g. us-east-1.', 'text', '', restart=True),
    Setting('S3_BUCKET', 's3_bucket', 'S3 sharing', 'Bucket', '', 'text', '', restart=True),
    Setting('S3_KEY', 's3_key', 'S3 sharing', 'Access key', '', 'secret', '', restart=True),
    Setting('S3_SECRET', 's3_secret', 'S3 sharing', 'Secret key', '', 'secret', '', restart=True),
    Setting('S3_LINK_FORMAT', 's3_link_format', 'S3 sharing', 'Link format',
            'basic: public bucket, rich share pages. presigned: private bucket, file only, at most 7 days.',
            'choice', 'presigned', restart=True, choices=('basic', 'presigned')),
    Setting('S3_PUBLIC_URL', 's3_public_url', 'S3 sharing', 'Public URL',
            'Base URL for links if it differs from endpoint/bucket. Usually blank.', 'text', '', restart=True),
    Setting('SHARE_PAGE_HEAD', 'share_page_head', 'S3 sharing', 'Share page tracking script',
            'HTML added to the <head> of every share page, e.g. the tracking script from your analytics '
            '(Rybbit, Umami, Plausible…), to see how often links are opened. Basic links only. On restart, '
            'existing share pages are updated too.', 'html', '', restart=True),

    Setting('BAZARR_ENABLED', 'bazarr_on', 'Bazarr', 'Bazarr',
            'Find, fetch and sync subtitles through Bazarr.', 'bool', 'false', restart=True, toggle=True),
    Setting('BAZARR_URL', 'bazarr_url', 'Bazarr', 'URL', 'e.g. http://bazarr:6767. Blank = Bazarr off.',
            'text', '', restart=True),
    Setting('BAZARR_API_KEY', 'bazarr_api_key', 'Bazarr', 'API key', '', 'secret', '', restart=True),
    Setting('BAZARR_PROVIDER', 'bazarr_provider', 'Bazarr', 'Provider',
            'Provider to download from (e.g. whisperai). Blank = the best-scoring match.', 'text', ''),
    Setting('BAZARR_PATH_MAP', 'bazarr_path_map', 'Bazarr', 'Path map',
            'Bazarr path=JClipper path, comma-separated, when Bazarr sees your library under other paths.',
            'pathmap', ''),
)
BY_ENV = {s.env: s for s in SETTINGS}
MAX_HTML_CHARS = 4000
TOGGLE_NEEDS = {'S3_ENABLED': ('S3_ENDPOINT', 'S3_REGION', 'S3_BUCKET', 'S3_KEY', 'S3_SECRET'),
                'BAZARR_ENABLED': ('BAZARR_URL', 'BAZARR_API_KEY')}


def settings_path(data_dir: str) -> str:
    return os.path.abspath(os.getenv('SETTINGS_FILE') or os.path.join(data_dir, 'settings.json'))


def read_file(path: str) -> dict[str, str] | None:
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.error('Could not read %s (%s); using environment variables', path, e)
        return None
    return {k: ('' if v is None else str(v)) for k, v in data.items() if k in BY_ENV} if isinstance(data, dict) else None


def write_file(path: str, values: dict[str, str]) -> None:
    """Atomically write settings.json, readable only by JClipper's user (it holds keys)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ordered = {s.env: values.get(s.env, s.default) for s in SETTINGS}
    fd, tmp = tempfile.mkstemp(prefix='.settings-', suffix='.json', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(ordered, f, indent=2)
            f.write('\n')
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def load_or_seed(path: str) -> dict[str, str]:
    """The settings to use. Creates the file from the environment on first start, and adds any setting a newer
    version introduced (also from the environment); values already in the file are never replaced."""
    stored = read_file(path)
    values = dict(stored or {})
    missing = [s for s in SETTINGS if s.env not in values]
    for s in missing:
        values[s.env] = (os.getenv(s.env) or s.default).strip()
    # The on/off switches start on when that service is already fully configured (so an existing setup keeps
    # working), unless the environment says otherwise.
    for s in missing:
        if s.toggle and not os.getenv(s.env):
            needed = TOGGLE_NEEDS[s.env]
            values[s.env] = 'true' if all(values.get(n) for n in needed) else 'false'
    if missing:
        try:
            write_file(path, values)
            if stored is None:
                log.info('Created %s from the environment; edit settings on the Settings page from now on', path)
            else:
                log.info('Added %d new setting(s) to %s', len(missing), path)
        except OSError as e:
            log.error('Could not write %s (%s); settings come from environment variables', path, e)
    return values


# ----- live config <-> strings ---------------------------------------------------------------------------

def to_raw(setting: Setting, value) -> str:
    """A Config value as the string the setting is stored as."""
    if setting.kind == 'bool':
        return 'true' if value else 'false'
    if setting.kind == 'list':
        return ','.join(sorted(value) if isinstance(value, (set, frozenset)) else value)
    if setting.kind == 'pathmap':
        return ','.join(f'{a}={b}' for a, b in value)
    if setting.kind == 'int':
        return str(int(value))
    return '' if value is None else str(value)


def validate(setting: Setting, raw) -> str:
    """Clean a submitted value; raises ValueError with a message for the page."""
    raw = '' if raw is None else str(raw).strip()
    if setting.kind == 'bool':
        return 'true' if raw.lower() in ('1', 'true', 'yes', 'on') else 'false'
    if setting.kind == 'int':
        try:
            n = int(raw)
        except ValueError:
            raise ValueError(f'{setting.label}: enter a whole number.') from None
        if setting.min is not None and n < setting.min or setting.max is not None and n > setting.max:
            raise ValueError(f'{setting.label}: must be between {setting.min} and {setting.max}.')
        return str(n)
    if setting.kind == 'choice':
        if raw.lower() not in setting.choices:
            raise ValueError(f'{setting.label}: choose one of {", ".join(setting.choices)}.')
        return raw.lower()
    if setting.kind == 'list':
        return ','.join(p.strip().lstrip('.') if setting.env == 'VIDEO_EXTENSIONS' else p.strip()
                        for p in raw.split(',') if p.strip())
    if setting.kind == 'html':
        if len(raw) > MAX_HTML_CHARS:
            raise ValueError(f'{setting.label}: keep it under {MAX_HTML_CHARS} characters.')
        if raw and '<' not in raw:
            raise ValueError(f'{setting.label}: paste the HTML snippet itself (e.g. <script src="…"></script>).')
        return raw
    if setting.kind == 'pathmap':
        items = [p.strip() for p in raw.split(',') if p.strip()]
        for item in items:
            a, sep, b = item.partition('=')
            if not sep or not a.strip() or not b.strip():
                raise ValueError(f'{setting.label}: write each pair as /bazarr/path=/jclipper/path.')
        return ','.join(items)
    if setting.env == 'DEFAULT_LANGUAGE':
        if not raw.isalpha() or not 2 <= len(raw) <= 3:
            raise ValueError('Language: use a two- or three-letter code such as en.')
        return raw.lower()
    if setting.env in ('S3_ENDPOINT', 'BAZARR_URL', 'S3_PUBLIC_URL') and raw and not raw.startswith(('http://', 'https://')):
        raise ValueError(f'{setting.label}: must start with http:// or https://.')
    return raw


def parse(setting: Setting, raw: str):
    """A stored string as the Config value (the same rules Config.from_env applies)."""
    from .config import _bool, _int, _list, _path_map
    raw = (raw or '').strip()
    if setting.kind == 'bool':
        return _bool(raw, False)
    if setting.kind == 'int':
        n = _int(raw, int(setting.default))
        return max(setting.min, n) if setting.min is not None else n
    if setting.kind == 'list':
        if setting.env == 'VIDEO_EXTENSIONS':
            return tuple(e.lower().lstrip('.') for e in _list(raw or setting.default))
        return frozenset(p.lower() for p in _list(raw))
    if setting.kind == 'pathmap':
        return _path_map(raw)
    if setting.env in ('DEFAULT_LANGUAGE', 'S3_LINK_FORMAT', 'BAZARR_PROVIDER'):
        return raw.lower() or setting.default
    if setting.env == 'BAZARR_URL':
        return raw.rstrip('/')
    return raw


def page_state(config) -> dict:
    """What the Settings page shows: the values in effect, and saved values waiting for a restart."""
    path = settings_path(config.data_dir)
    stored = read_file(path) or {}
    pending = []
    for s in SETTINGS:
        if s.restart and s.env in stored and parse(s, stored[s.env]) != getattr(config, s.attr):
            if s.toggle:
                pending.append(f"{s.group} {'on' if parse(s, stored[s.env]) else 'off'}")
            else:
                pending.append(s.label if s.group in ('Everyday defaults', 'Previews and performance') else f'{s.group}: {s.label}')
    values = {}
    for s in SETTINGS:
        if s.kind == 'secret':
            values[s.env] = bool(stored.get(s.env) if s.env in stored else getattr(config, s.attr))
        elif s.restart and s.env in stored:
            values[s.env] = validate_or_raw(s, stored[s.env])  # show what's saved, even before the restart
        elif s.toggle:  # not in the file (yet): on only if the service is actually configured and on
            values[s.env] = 'true' if (config.s3_enabled if s.env == 'S3_ENABLED' else config.bazarr_enabled) else 'false'
        else:
            values[s.env] = to_raw(s, getattr(config, s.attr))
    return {'values': values, 'pending': pending, 'path': path, 'file_exists': os.path.exists(path)}


def validate_or_raw(setting: Setting, raw: str) -> str:
    try:
        return validate(setting, raw)
    except ValueError:
        return raw


def save(config, submitted: dict) -> dict:
    """Validate and store submitted settings (secrets can't be changed here), apply the ones that work live, and
    report which need a restart and whether the library should be rescanned."""
    if not isinstance(submitted, dict):
        raise ValueError('Send the settings as an object.')
    unknown = [k for k in submitted if k not in BY_ENV]
    if unknown:
        raise ValueError(f'Unknown setting: {unknown[0]}.')
    secret = [k for k in submitted if BY_ENV[k].kind == 'secret']
    if secret:
        raise ValueError('Keys and secrets can only be changed in the settings file.')
    clean = {k: validate(BY_ENV[k], v) for k, v in submitted.items()}
    path = settings_path(config.data_dir)
    values = read_file(path) or {}
    for s in SETTINGS:  # complete the file from what's running (e.g. it was deleted, or never writable)
        values.setdefault(s.env, to_raw(s, getattr(config, s.attr)))
    changed = [k for k, v in clean.items() if values.get(k) != v]
    values.update(clean)
    write_file(path, values)
    rescan = False
    for k in changed:
        s = BY_ENV[k]
        if s.restart:
            continue
        setattr(config, s.attr, parse(s, values[k]))
        rescan = rescan or s.group == 'Library scanning'
    state = page_state(config)
    return {'changed': changed, 'restart': state['pending'], 'rescan': rescan}


# ----- Test buttons ----------------------------------------------------------------------------------------

def _candidate(config, group: str, submitted: dict):
    """The running config with this group's (unsaved) form values, and the saved keys/secrets."""
    import dataclasses
    cand = dataclasses.replace(config)
    stored = read_file(settings_path(config.data_dir)) or {}
    for s in SETTINGS:
        if s.group != group:
            continue
        if s.kind == 'secret':
            if s.env in stored:
                setattr(cand, s.attr, parse(s, stored[s.env]))
        elif s.env in (submitted or {}):
            setattr(cand, s.attr, parse(s, validate(s, submitted[s.env])))
    return cand


def test_s3(config, submitted: dict) -> dict:
    """Connect with the form's S3 values: the bucket is reachable, a tiny file can be written and deleted, and
    (for basic links) read back without a key, as share pages need."""
    import secrets as _secrets
    import urllib.error
    import urllib.request
    c = _candidate(config, 'S3 sharing', submitted)
    missing = [BY_ENV[n].label for n in TOGGLE_NEEDS['S3_ENABLED'] if not getattr(c, BY_ENV[n].attr)]
    if missing:
        return {'ok': False, 'message': 'Missing: ' + ', '.join(missing) + '.', 'steps': []}
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import BotoCoreError, ClientError
    s3 = boto3.client('s3', endpoint_url=c.s3_endpoint, region_name=c.s3_region, aws_access_key_id=c.s3_key,
                      aws_secret_access_key=c.s3_secret,
                      config=BotoConfig(connect_timeout=5, read_timeout=10, retries={'max_attempts': 1}))
    steps = []
    key = f'_jclipper-test/{_secrets.token_hex(6)}.txt'

    def fail(msg):
        return {'ok': False, 'message': msg, 'steps': steps}
    try:
        s3.head_bucket(Bucket=c.s3_bucket)
        steps.append(f'Bucket "{c.s3_bucket}" found')
    except ClientError as e:
        code = str(e.response.get('Error', {}).get('Code', ''))
        if code in ('403', 'AccessDenied', 'InvalidAccessKeyId', 'SignatureDoesNotMatch'):
            return fail(f'Access denied: check the bucket name ("{c.s3_bucket}") and that the keys can use it.')
        if code in ('404', 'NoSuchBucket', 'NotFound'):
            return fail(f'There is no bucket called "{c.s3_bucket}".')
        return fail(f'S3 error: {code or e}')
    except BotoCoreError as e:
        return fail(f'Could not reach {c.s3_endpoint}: {e}')
    try:
        s3.put_object(Bucket=c.s3_bucket, Key=key, Body=b'JClipper settings test', ContentType='text/plain')
        steps.append('Uploading works')
    except (ClientError, BotoCoreError) as e:
        return fail(f'Uploading was refused: {e}')
    try:
        if c.s3_link_format == 'basic':
            base = c.s3_public_url or f"{c.s3_endpoint.rstrip('/')}/{c.s3_bucket}"
            url = f"{base.rstrip('/')}/{key}"
            try:
                with urllib.request.urlopen(url, timeout=10) as r:
                    r.read(64)
                steps.append('Files are publicly readable (share pages work)')
            except (urllib.error.URLError, OSError) as e:
                code = getattr(e, 'code', None)
                return fail(f'Uploaded, but {url} can\'t be read without a key ({code or getattr(e, "reason", e)}). '
                            'Basic links need a publicly readable bucket; use presigned otherwise.')
    finally:
        try:
            s3.delete_object(Bucket=c.s3_bucket, Key=key)
        except (ClientError, BotoCoreError):
            steps.append('Note: the test file could not be deleted (' + key + ')')
    return {'ok': True, 'message': 'S3 works.', 'steps': steps}


def test_bazarr(config, submitted: dict) -> dict:
    """Connect with the form's Bazarr values: the API key works, the provider exists, mapped folders exist."""
    import urllib.error
    import urllib.request
    c = _candidate(config, 'Bazarr', submitted)
    if not c.bazarr_url:
        return {'ok': False, 'message': 'Enter the Bazarr URL.', 'steps': []}
    if not c.bazarr_api_key:
        return {'ok': False, 'message': 'No API key is set: add BAZARR_API_KEY to the settings file and restart.', 'steps': []}
    steps = []

    def get(path):
        req = urllib.request.Request(f'{c.bazarr_url}/api/{path}', headers={'X-API-KEY': c.bazarr_api_key,
                                                                            'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read() or b'null')
    try:
        status = get('system/status') or {}
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return {'ok': False, 'message': 'Bazarr rejected the API key.', 'steps': steps}
        return {'ok': False, 'message': f'Bazarr answered {e.code}. Is the URL right?', 'steps': steps}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {'ok': False, 'message': f'Could not reach Bazarr at {c.bazarr_url}: {getattr(e, "reason", e)}', 'steps': steps}
    version = ((status.get('data') or {}) if isinstance(status, dict) else {}).get('bazarr_version')
    steps.append('Connected' + (f' to Bazarr {version}' if version else ''))
    warnings = []
    if c.bazarr_provider:
        try:
            providers = get('providers') or {}
            names = {str(p.get('name', '')).lower() for p in (providers.get('data') or []) if isinstance(p, dict)}
            if c.bazarr_provider in names:
                steps.append(f'Provider "{c.bazarr_provider}" is enabled in Bazarr')
            elif names:
                warnings.append(f'Provider "{c.bazarr_provider}" isn\'t among Bazarr\'s enabled providers ({", ".join(sorted(names))}).')
        except (urllib.error.URLError, OSError, ValueError):
            pass
    for remote, local in c.bazarr_path_map:
        if os.path.isdir(local):
            steps.append(f'{local} exists here')
        else:
            warnings.append(f'Path map: {local} doesn\'t exist in JClipper.')
    if warnings:
        return {'ok': False, 'message': ' '.join(warnings), 'steps': steps}
    return {'ok': True, 'message': 'Bazarr works.', 'steps': steps}
