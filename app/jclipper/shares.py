"""Bucket inventory for the Shares page: what is in S3, joined with JClipper's clip metadata.

Every top-level folder in the bucket becomes one entry with a status:

    active      linked to a clip, all files present
    expiring    active, but the link expires within EXPIRING_SOON
    expired     past its expiry; the sweeper removes it within SWEEP_INTERVAL
    incomplete  linked to a clip, but some of its files are gone from the bucket
    missing     a clip says it is shared, but its folder is gone entirely
    legacy      old 'Title/video_<range>.<ext>' upload from before folder-per-clip sharing
    orphan      nothing in JClipper refers to it (e.g. the clip was deleted while S3 was down)
"""
from __future__ import annotations

import time
from collections import defaultdict

from .clips import Clip
from .s3 import ASSETS_PREFIX, ASSET_TYPES, S3Error

EXPIRING_SOON = 3 * 86400
PROBLEM_STATUSES = ('incomplete', 'missing', 'orphan')


def _file(uploader, obj: dict) -> dict:
    key = obj['key']
    return {'key': key, 'name': key.split('/', 1)[-1], 'size': obj['size'], 'modified': obj['modified'],
            'url': uploader.public_url(key) if uploader.public else None}


def _clip_json(clip) -> dict:
    return {'name': clip.name, 'title': clip.title, 'format': clip.format, 'size': clip.size,
            'is_audio': clip.is_audio, 'start': clip.start, 'end': clip.end,
            'thumb_version': clip.thumb_version}  # thumbnails are cached a day: a new choice needs a new URL


def _expected_keys(uploader, info: dict) -> list[str]:
    keys = [info.get('media_key')]
    if (info.get('poster_size') or [0])[0]:
        keys.append(info.get('poster_key'))
    if uploader.public and info.get('page_version'):
        keys.append(info.get('page_key'))
    return [k for k in keys if k]


def _share_status(info: dict, missing: list[str], now: float) -> str:
    expires = info.get('expires')
    if expires and expires <= now:
        return 'expired'
    if missing:
        return 'incomplete'
    if expires and expires - now <= EXPIRING_SOON:
        return 'expiring'
    return 'active'


def inventory(uploader, now: float | None = None) -> dict:
    """Everything in the bucket, grouped by folder and matched to clips. Raises S3Error."""
    now = now or time.time()
    objects = uploader.list_objects()
    clips = uploader.clips.list()

    folders: dict[str, list[dict]] = defaultdict(list)
    loose: list[dict] = []
    for obj in objects:
        if '/' in obj['key']:
            folders[obj['key'].split('/', 1)[0]].append(obj)
        else:
            loose.append(obj)

    by_prefix: dict[str, Clip] = {}
    by_key: dict[str, Clip] = {}
    for clip in clips:
        info = clip.s3 or {}
        if info.get('prefix'):
            by_prefix.setdefault(info['prefix'], clip)
        for key in uploader.keys_for(clip):  # includes the guessed legacy key for every clip
            by_key.setdefault(key, clip)

    entries = []
    for prefix, objs in folders.items():
        if prefix == ASSETS_PREFIX:
            continue
        objs.sort(key=lambda o: o['key'])
        present = {o['key'] for o in objs}
        entry = {
            'prefix': prefix, 'files': [_file(uploader, o) for o in objs],
            'size': sum(o['size'] for o in objs), 'modified': max(o['modified'] for o in objs),
            'clip': None, 'url': None, 'expires': None, 'uploaded': None, 'missing': [],
        }
        clip = by_prefix.get(prefix)
        if clip is not None:
            info = clip.s3
            entry['missing'] = [k.split('/', 1)[-1] for k in _expected_keys(uploader, info) if k not in present]
            entry.update(status=_share_status(info, entry['missing'], now), clip=_clip_json(clip),
                         url=info.get('url'), expires=info.get('expires'), uploaded=info.get('uploaded'))
        else:
            owner = next((by_key[k] for k in sorted(present) if k in by_key), None)
            entry['status'] = 'legacy' if owner is not None or all('/video_' in k for k in present) else 'orphan'
            if owner is not None:
                entry['clip'] = _clip_json(owner)
                entry['url'] = (owner.s3 or {}).get('url')
        entries.append(entry)

    # Clips that think they're shared but whose folder is gone from the bucket.
    for prefix, clip in by_prefix.items():
        if prefix in folders:
            continue
        info = clip.s3
        entries.append({
            'prefix': prefix, 'files': [], 'size': 0, 'modified': info.get('updated') or info.get('uploaded'),
            'clip': _clip_json(clip), 'url': info.get('url'), 'expires': info.get('expires'),
            'uploaded': info.get('uploaded'), 'missing': [k.split('/', 1)[-1] for k in _expected_keys(uploader, info)],
            'status': 'expired' if info.get('expires') and info['expires'] <= now else 'missing',
        })

    for obj in loose:
        entries.append({'prefix': '', 'key': obj['key'], 'files': [_file(uploader, obj)], 'size': obj['size'],
                        'modified': obj['modified'], 'clip': None, 'url': None, 'expires': None,
                        'uploaded': None, 'missing': [], 'status': 'orphan'})

    entries.sort(key=lambda e: e['modified'] or 0, reverse=True)

    asset_objs = {o['key'].split('/', 1)[1]: o for o in folders.get(ASSETS_PREFIX, [])}
    assets = {
        'prefix': ASSETS_PREFIX,
        'files': [_file(uploader, o) for o in sorted(asset_objs.values(), key=lambda o: o['key'])],
        'missing': [name for name in ASSET_TYPES if name not in asset_objs],
    } if uploader.public else None

    counts = defaultdict(int)
    for e in entries:
        counts[e['status']] += 1
    return {
        'bucket': uploader.config.s3_bucket,
        'public': uploader.public,
        'entries': entries,
        'assets': assets,
        'counts': dict(counts),
        'problems': sum(counts[s] for s in PROBLEM_STATUSES),
        'objects': len(objects),
        'size': sum(o['size'] for o in objects),
        'pending_deletes': uploader.pending_deletes(),
        'last_sweep': uploader.last_sweep,
        'generated': now,
    }


def validate_prefix(prefix: str) -> str:
    prefix = (prefix or '').strip()
    if not prefix or '/' in prefix or prefix in ('.', '..') or '\x00' in prefix:
        raise S3Error('Invalid folder')
    if prefix == ASSETS_PREFIX:
        raise S3Error('The shared page assets are managed by JClipper; use Resync instead.')
    return prefix
