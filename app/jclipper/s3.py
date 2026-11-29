"""S3 upload/sharing for finished clips."""
from __future__ import annotations

import logging
import re
import threading
import time

from .names import file_ts, parse_clip_basename

log = logging.getLogger('jclipper.s3')

PRESIGN_SECONDS = 7 * 24 * 3600


class S3Error(RuntimeError):
    pass


class S3Uploader:
    def __init__(self, config, clips):
        self.config = config
        self.clips = clips
        self._client = None
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.config.s3_enabled

    def _s3(self):
        if self._client is None:
            import boto3  # imported lazily: only needed when S3 is configured
            self._client = boto3.client('s3', endpoint_url=self.config.s3_endpoint, region_name=self.config.s3_region,
                                        aws_access_key_id=self.config.s3_key, aws_secret_access_key=self.config.s3_secret)
        return self._client

    @staticmethod
    def object_key(clip) -> str:
        folder = re.sub(r'[^\w\-]+', '_', parse_clip_basename(clip.name).title).strip('_') or 'clip'
        stem = clip.name.rsplit('.', 1)[0]
        parsed = parse_clip_basename(clip.name)
        if parsed.start is not None:
            idx = stem.find(f'{file_ts(parsed.start)}_to_')
            stem = stem[idx:] if idx >= 0 else stem
        # Keeps the legacy 'Title/video_<start>_to_<end>_<res>.<ext>' layout; flags and
        # de-dup suffixes stay in the name so different variants never overwrite each other.
        return f'{folder}/video_{stem}.{clip.format}'

    def _url(self, key: str) -> str:
        if self.config.s3_link_format == 'basic':
            return f"{self.config.s3_endpoint.rstrip('/')}/{self.config.s3_bucket}/{key}"
        return self._s3().generate_presigned_url('get_object', Params={'Bucket': self.config.s3_bucket, 'Key': key},
                                                 ExpiresIn=PRESIGN_SECONDS)

    def link(self, clip) -> str:
        """Upload the clip once, then return a (fresh) link. Re-uploads only if the file changed."""
        if not self.enabled:
            raise S3Error('S3 is not configured.')
        with self._lock:
            info = clip.s3 or {}
            key = info.get('key')
            if not key or info.get('size') != clip.size:
                key = self.object_key(clip)
                try:
                    self._s3().upload_file(clip.path, self.config.s3_bucket, key, ExtraArgs={'ContentType': clip.mime})
                except Exception as e:
                    log.error('S3 upload failed for %s: %s', clip.name, e)
                    raise S3Error(f'Upload failed: {e}') from e
                self.clips.update_meta(clip.name, s3={'key': key, 'size': clip.size, 'uploaded': time.time()})
                log.info('Uploaded %s to s3://%s/%s', clip.name, self.config.s3_bucket, key)
            try:
                return self._url(key)
            except Exception as e:
                raise S3Error(f'Could not create link: {e}') from e
