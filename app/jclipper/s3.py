"""S3 share links: each shared clip gets its own folder with the media, a poster and a share page.

    <bucket>/<clip-stem>/clip.<ext>   the clip itself
    <bucket>/<clip-stem>/clip.jpg     poster image (og:image)
    <bucket>/<clip-stem>/clip.html    share page with Open Graph tags (the link we hand out)
    <bucket>/_share/share.{css,html,js}  shared look + layout for every share page, kept in sync
                                         with app/static/share/ (edit there and redeploy)

The share page only works when objects are publicly readable (S3_LINK_FORMAT=basic). With
presigned links we fall back to sharing a presigned URL of the media file itself.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from urllib.parse import quote

from . import media as ff
from .names import file_ts, parse_clip_basename

log = logging.getLogger('jclipper.s3')

PRESIGN_MAX_SECONDS = 7 * 24 * 3600
ASSETS_PREFIX = '_share'
ASSET_TYPES = {'share.css': 'text/css; charset=utf-8', 'share.html': 'text/html; charset=utf-8',
               'share.js': 'text/javascript; charset=utf-8'}
# Bump when share_page.html changes in a way existing shares should pick up (pages are re-rendered at startup).
PAGE_VERSION = 2
SWEEP_INTERVAL = 600
DAY = 86400


class S3Error(RuntimeError):
    pass


def legacy_object_key(clip_name: str, fmt: str) -> str:
    """Key used by versions before folder-per-clip sharing: 'Title/video_<range>.<ext>'."""
    parsed = parse_clip_basename(clip_name)
    folder = re.sub(r'[^\w\-]+', '_', parsed.title).strip('_') or 'clip'
    stem = clip_name.rsplit('.', 1)[0]
    if parsed.start is not None:
        idx = stem.find(f'{file_ts(parsed.start)}_to_')
        stem = stem[idx:] if idx >= 0 else stem
    return f'{folder}/video_{stem}.{fmt}'


def share_prefix(clip_name: str) -> str:
    stem = clip_name.rsplit('.', 1)[0]
    stem = re.sub(r'[^\w\-.]+', '_', stem)
    return re.sub(r'_+', '_', stem).strip('_.') or 'clip'


class S3Uploader:
    def __init__(self, config, clips):
        self.config = config
        self.clips = clips
        self._client = None
        self._lock = threading.RLock()
        self._pending_path = os.path.join(config.meta_dir, 's3_pending_deletes.json')
        self._sweeper: threading.Thread | None = None
        self._assets_synced = False
        self.last_sweep: float | None = None
        self.assets_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'share')

    # ----- basics -------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self.config.s3_enabled

    @property
    def public(self) -> bool:
        return self.config.s3_link_format == 'basic'

    def _s3(self):
        if self._client is None:
            import boto3  # imported lazily: only needed when S3 is configured
            self._client = boto3.client('s3', endpoint_url=self.config.s3_endpoint, region_name=self.config.s3_region,
                                        aws_access_key_id=self.config.s3_key, aws_secret_access_key=self.config.s3_secret)
        return self._client

    def public_url(self, key: str) -> str:
        base = self.config.s3_public_url or f"{self.config.s3_endpoint.rstrip('/')}/{self.config.s3_bucket}"
        return f"{base.rstrip('/')}/{quote(key)}"

    def _exists(self, key: str) -> bool:
        try:
            self._s3().head_object(Bucket=self.config.s3_bucket, Key=key)
            return True
        except Exception:
            return False  # 404, or HEAD not allowed: uploading again is the safe answer

    def list_objects(self, prefix: str = '') -> list[dict]:
        """All objects in the bucket (under `prefix`). Raises S3Error."""
        if not self.enabled:
            raise S3Error('S3 is not configured.')
        out, token = [], None
        try:
            while True:
                kw = {'Bucket': self.config.s3_bucket, 'Prefix': prefix}
                if token:
                    kw['ContinuationToken'] = token
                resp = self._s3().list_objects_v2(**kw)
                for o in resp.get('Contents') or []:
                    modified = o.get('LastModified')
                    out.append({'key': o['Key'], 'size': int(o.get('Size') or 0),
                                'modified': modified.timestamp() if hasattr(modified, 'timestamp') else None})
                if not resp.get('IsTruncated'):
                    return out
                token = resp.get('NextContinuationToken')
        except Exception as e:
            log.error('S3 list failed: %s', e)
            raise S3Error(f'Could not list the bucket: {e}') from e

    def _presigned(self, key: str, seconds: int) -> str:
        return self._s3().generate_presigned_url('get_object', Params={'Bucket': self.config.s3_bucket, 'Key': key},
                                                 ExpiresIn=max(60, min(seconds, PRESIGN_MAX_SECONDS)))

    # ----- share state ----------------------------------------------------

    @staticmethod
    def expiry_from_days(days) -> float | None:
        try:
            days = float(days or 0)
        except (TypeError, ValueError):
            raise S3Error('Invalid expiry')
        if days < 0 or days > 3650:
            raise S3Error('Expiry must be between 0 and 3650 days')
        return time.time() + days * DAY if days else None

    @staticmethod
    def share_info(clip) -> dict | None:
        """The clip's current share (folder layout) if any."""
        info = clip.s3 or {}
        return info if info.get('prefix') else None

    def link(self, clip, expires_days=None) -> str:
        """Share if needed and return the link (always the same link for a clip).

        Without `expires_days` a new share gets the default expiry and an existing one keeps its own.
        With it (Board), the share's expiry is set to exactly that from now, longer or shorter.
        """
        current = self.share_info(clip)
        if expires_days is None:
            if current and current.get('url') and self.public:
                return current['url']
            expires = current.get('expires') if current else self.expiry_from_days(self.config.share_expiry_days)
            return self.share(clip, expires)['url']
        return self.share(clip, self.expiry_from_days(expires_days))['url']

    def share(self, clip, expires: float | None, render_page=None, new_poster: bool = False) -> dict:
        """Upload (or refresh) a clip's share folder. Returns the share info."""
        if not self.enabled:
            raise S3Error('S3 is not configured.')
        if expires is not None and expires <= time.time():
            raise S3Error('The expiry date is in the past.')
        with self._lock:
            current = self.share_info(clip) or {}
            # An existing share keeps its folder so links already posted keep working.
            prefix = current.get('prefix') or share_prefix(clip.name)
            media_key = f'{prefix}/clip.{clip.format}'
            poster_key = f'{prefix}/clip.jpg'
            page_key = f'{prefix}/clip.html'
            bucket = self.config.s3_bucket
            s3 = self._s3()
            try:
                # Re-upload when the clip changed, or when its files vanished from the bucket
                # (the bucket can be cleaned outside JClipper).
                same = current.get('prefix') == prefix and current.get('size') == clip.size
                upload_media = not same or not self._exists(media_key)
                poster_w, poster_h = current.get('poster_size') or (0, 0)
                if upload_media:
                    s3.upload_file(clip.path, bucket, media_key, ExtraArgs={
                        'ContentType': clip.mime, 'ContentDisposition': 'inline', 'CacheControl': 'public, max-age=86400'})
                if upload_media or new_poster or not poster_w or not self._exists(poster_key):
                    poster_w, poster_h = self._upload_poster(clip, poster_key)
                info = {
                    'prefix': prefix, 'media_key': media_key, 'poster_key': poster_key, 'page_key': page_key,
                    'size': clip.size, 'uploaded': current.get('uploaded') or time.time(), 'updated': time.time(),
                    'expires': expires, 'poster_size': [poster_w, poster_h],
                }
                if self.public:
                    self.ensure_assets()
                    if render_page is None:
                        from flask import render_template
                        render_page = lambda **ctx: render_template('share_page.html', **ctx)  # noqa: E731
                    html = render_page(**self.page_context(clip, info))
                    s3.put_object(Bucket=bucket, Key=page_key, Body=html.encode('utf-8'),
                                  ContentType='text/html; charset=utf-8', CacheControl='no-cache')
                    info['url'] = self.public_url(page_key)
                    info['page_version'] = self.page_version
                else:
                    seconds = int((expires - time.time()) if expires else PRESIGN_MAX_SECONDS)
                    info['url'] = self._presigned(media_key, seconds)
                    info['url_expires'] = time.time() + min(seconds, PRESIGN_MAX_SECONDS)
            except S3Error:
                raise
            except Exception as e:
                log.error('S3 share failed for %s: %s', clip.name, e)
                raise S3Error(f'Upload failed: {e}') from e
            # Keep any legacy-layout object (old links may still be in use); it's removed on unshare/delete.
            if (clip.s3 or {}).get('key'):
                info['key'] = clip.s3['key']
            self.clips.update_meta(clip.name, s3=info)
            log.info('Shared %s -> %s (expires %s)', clip.name, info['url'] if self.public else media_key,
                     time.strftime('%Y-%m-%d %H:%M', time.localtime(expires)) if expires else 'never')
            return info

    def _upload_poster(self, clip, key: str) -> tuple[int, int]:
        with tempfile.TemporaryDirectory(dir=self.config.temp_dir) as tmp:
            dest = os.path.join(tmp, 'poster.jpg')
            try:
                ff.make_poster(clip.path, dest, audio=clip.is_audio, at=clip.thumb_time)
                info = ff.probe(dest)
                size = (info.width, info.height)
            except Exception as e:
                log.warning('Poster generation failed for %s: %s', clip.name, e)
                return 0, 0
            self._s3().upload_file(dest, self.config.s3_bucket, key, ExtraArgs={
                'ContentType': 'image/jpeg', 'CacheControl': 'public, max-age=86400'})
            return size

    def page_context(self, clip, info: dict) -> dict:
        width, height = 0, 0
        if clip.resolution and 'x' in clip.resolution:
            try:
                width, height = (int(v) for v in clip.resolution.split('p')[0].split('x'))
            except ValueError:
                pass
        return {
            'clip': clip,
            'page_url': self.public_url(info['page_key']),
            'media_url': self.public_url(info['media_key']),
            'media_file': f'clip.{clip.format}',
            # ?v= once a frame was chosen: apps cache link-preview images by URL.
            'poster_url': (self.public_url(info['poster_key']) + (f'?v={clip.thumb_version}' if clip.thumb_version else ''))
                          if info.get('poster_size', [0])[0] else '',
            'poster_size': info.get('poster_size') or [0, 0],
            'width': width, 'height': height,
            'expires': info.get('expires'),
            'download_name': clip.name,
            'assets_url': self.public_url(ASSETS_PREFIX),
            'page_head': self.config.share_page_head,
        }

    @property
    def page_version(self) -> int | str:
        """What a share page was rendered with: the layout version, plus a fingerprint of the tracking script,
        so changing the script re-renders existing pages at startup (refresh_pages)."""
        head = self.config.share_page_head
        if not head:
            return PAGE_VERSION
        import hashlib
        return f'{PAGE_VERSION}-{hashlib.sha1(head.encode()).hexdigest()[:10]}'

    # ----- shared page assets (_share/) -----------------------------------------

    def ensure_assets(self, force: bool = False) -> None:
        """Upload app/static/share/* to <bucket>/_share/ when the bucket copy differs."""
        if not self.enabled or not self.public or (self._assets_synced and not force):
            return
        s3 = self._s3()
        for name, ctype in ASSET_TYPES.items():
            path = os.path.join(self.assets_dir, name)
            with open(path, 'rb') as f:
                body = f.read()
            digest = hashlib.sha256(body).hexdigest()
            key = f'{ASSETS_PREFIX}/{name}'
            try:
                head = s3.head_object(Bucket=self.config.s3_bucket, Key=key)
                # Some servers (RustFS) title-case metadata keys; the ETag of a single-part
                # upload is the MD5 of the body, which works even without metadata support.
                meta = {k.lower(): v for k, v in (head.get('Metadata') or {}).items()}
                etag = str(head.get('ETag') or '').strip('"')
                if meta.get('jclipper-sha256') == digest or etag == hashlib.md5(body).hexdigest():
                    continue
            except Exception:
                pass  # missing (or HEAD unsupported): upload
            s3.put_object(Bucket=self.config.s3_bucket, Key=key, Body=body, ContentType=ctype,
                          CacheControl='public, max-age=300', Metadata={'jclipper-sha256': digest})
            log.info('Updated shared page asset %s', key)
        self._assets_synced = True

    def refresh_pages(self, render_page) -> int:
        """Re-render clip.html for shares created with an older page format."""
        if not self.enabled or not self.public:
            return 0
        count = 0
        for clip in self.clips.list():
            info = self.share_info(clip)
            if not info or info.get('page_version') == self.page_version:
                continue
            if info.get('expires') and info['expires'] <= time.time():
                continue  # the sweeper removes it
            try:
                self.share(clip, info.get('expires'), render_page=render_page)
                count += 1
            except S3Error as e:
                log.warning('Could not refresh share page for %s: %s', clip.name, e)
        return count

    # ----- removal ------------------------------------------------------

    def unshare(self, clip, update_meta: bool = True) -> bool:
        """Delete a clip's shared objects (new folder layout and legacy key). Never raises."""
        if not self.enabled:
            return True
        keys = self.keys_for(clip)
        if not keys:
            return True
        ok = self._delete_keys(keys)
        if update_meta and self.clips.get(clip.name):
            self.clips.update_meta(clip.name, s3={})
        return ok

    def delete_folder(self, prefix: str) -> dict:
        """Delete everything under `prefix/` and forget any clip's share of it (Shares page)."""
        with self._lock:
            def inside(key: str) -> bool:
                return bool(key) and key.startswith(prefix + '/')
            keys = {o['key'] for o in self.list_objects(prefix + '/')}
            owners = [c for c in self.clips.list()
                      if (c.s3 or {}).get('prefix') == prefix or inside((c.s3 or {}).get('key') or '')]
            for c in owners:
                keys |= {k for k in self.keys_for(c) if inside(k)}
            keys = sorted(keys)
            ok = self._delete_keys(keys) if keys else True
            for c in owners:
                self.clips.update_meta(c.name, s3={})
        return {'deleted': len(keys), 'ok': ok, 'clips': [c.name for c in owners]}

    def delete_key(self, key: str) -> bool:
        """Delete one loose object at the bucket root (Shares page)."""
        if not key or '/' in key:
            raise S3Error('Invalid key')
        return self._delete_keys([key])

    def pending_deletes(self) -> list[str]:
        return self._read_pending()

    def keys_for(self, clip) -> list[str]:
        info = clip.s3 or {}
        keys = [info[k] for k in ('media_key', 'poster_key', 'page_key') if info.get(k)]
        if info.get('key'):
            keys.append(info['key'])
        # Clips uploaded by older versions may have no metadata at all.
        keys.append(legacy_object_key(clip.name, clip.format))
        return sorted(set(keys))

    def _delete_keys(self, keys: list[str]) -> bool:
        try:
            resp = self._s3().delete_objects(Bucket=self.config.s3_bucket,
                                             Delete={'Objects': [{'Key': k} for k in keys], 'Quiet': True})
            errors = resp.get('Errors') or []
            if errors:
                raise S3Error('; '.join(f"{e.get('Key')}: {e.get('Message')}" for e in errors))
            log.info('Deleted from S3: %s', ', '.join(keys))
            return True
        except Exception as e:
            log.error('S3 delete failed (%s), will retry: %s', ', '.join(keys), e)
            self._queue_pending(keys)
            return False

    def _queue_pending(self, keys: list[str]) -> None:
        with self._lock:
            pending = set(self._read_pending()) | set(keys)
            self._write_pending(sorted(pending))

    def _read_pending(self) -> list[str]:
        try:
            with open(self._pending_path, 'r', encoding='utf-8') as f:
                return list(json.load(f))
        except (OSError, ValueError):
            return []

    def _write_pending(self, keys: list[str]) -> None:
        tmp = self._pending_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(keys, f)
        os.replace(tmp, self._pending_path)

    # ----- expiry sweeper -----------------------------------------------------

    def sweep(self) -> int:
        """Remove expired shares and retry failed deletions. Returns the number of shares removed."""
        if not self.enabled:
            return 0
        removed = 0
        now = time.time()
        for clip in self.clips.list():
            info = self.share_info(clip)
            if info and info.get('expires') and info['expires'] <= now:
                log.info('Share for %s expired, removing from S3', clip.name)
                self.unshare(clip)
                removed += 1
        with self._lock:
            pending = self._read_pending()
            if pending:
                self._write_pending([])
        if pending:
            self._delete_keys(pending)
        self.last_sweep = time.time()
        return removed

    def start_sweeper(self, app=None) -> None:
        if not self.enabled or self._sweeper:
            return

        def startup():
            try:
                self.ensure_assets()
                if app is not None:
                    from flask import render_template
                    with app.app_context():
                        n = self.refresh_pages(lambda **ctx: render_template('share_page.html', **ctx))
                    if n:
                        log.info('Refreshed %d share pages to the current layout', n)
            except Exception:
                log.exception('Share asset sync failed (will retry on next share)')

        def loop():
            startup()
            while True:
                try:
                    self.sweep()
                except Exception:
                    log.exception('Share sweeper failed')
                time.sleep(SWEEP_INTERVAL)

        self._sweeper = threading.Thread(target=loop, name='share-sweeper', daemon=True)
        self._sweeper.start()
