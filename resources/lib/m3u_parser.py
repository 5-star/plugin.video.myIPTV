# -*- coding: utf-8 -*-
"""Fetch and parse M3U/M3U8 playlists (http/https URL or local file path)."""
import hashlib
import re

import xbmcvfs

import net

_ATTR_RE = re.compile(r'([a-zA-Z0-9\-_]+)="([^"]*)"')
# "Show Name (2024) S01 E02", "show.name.s1e2", ...
_EPISODE_RE = re.compile(r'^(?P<show>.+?)[\s._-]*[Ss](?P<season>\d{1,3})[\s._-]*[Ee](?P<episode>\d{1,4})\b')


def parse_episode(name):
    """Return (show, season, episode) for an episode-style name, or None."""
    match = _EPISODE_RE.match(name or '')
    if not match or not match.group('show').strip():
        return None
    return match.group('show').strip(), int(match.group('season')), int(match.group('episode'))


# Xtream-style stream URLs end in the stream id: .../user/pass/123, .../live/user/pass/123.ts
_STREAM_ID_RE = re.compile(r'/(\d+)(?:\.\w+)?(?:[?#].*)?$')
_KIND_RE = re.compile(r'^[a-z]+://[^/]+/(movie|series)/', re.IGNORECASE)


def channel_key(channel):
    """Unique, stable key of one channel.

    It does not use the tvg-id, which HD/FHD/mobile variants of the same channel share, and for
    Xtream-style URLs it ignores host and credentials, so changing the password keeps hidden channels.
    """
    url = channel.get('url') or ''
    stream = _STREAM_ID_RE.search(url)
    if stream:
        kind = _KIND_RE.match(url)
        basis = '{0}|{1}'.format(kind.group(1).lower() if kind else 'live', stream.group(1))
    else:
        basis = '{0}|{1}'.format(channel.get('name') or '', url)
    return hashlib.md5(basis.encode('utf-8')).hexdigest()


def fetch_text(location):
    handle = xbmcvfs.File(net.with_agent(location))
    try:
        raw = handle.readBytes()
    finally:
        handle.close()
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw)
        for encoding in ('utf-8', 'latin-1'):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        return raw.decode('utf-8', errors='replace')
    return raw


def is_playlist(text):
    """True when the text looks like an M3U playlist (a refused request gives an empty or HTML/JSON body)."""
    head = (text or '')[:4096]
    return '#EXTM3U' in head or '#EXTINF' in head


def parse(location):
    return parse_text(fetch_text(location))


def parse_text(text):
    """Return a list of channel dicts: name, url, group, logo, tvg_id."""
    if not text:
        return []

    lines = text.splitlines()
    channels = []
    pending = None

    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith('#EXTINF'):
            attrs = dict(_ATTR_RE.findall(line))
            # The playlist itself says which channels have catch-up (standard attributes) and for how many days
            days = attrs.get('catchup-days') or attrs.get('tvg-rec') or attrs.get('timeshift') or ''
            has_catchup = bool(attrs.get('catchup') or attrs.get('catchup-source') or days not in ('', '0'))
            after_comma = line.split(',', 1)
            name = after_comma[1].strip() if len(after_comma) > 1 else attrs.get('tvg-name', 'Unknown')
            pending = {
                'name': name or attrs.get('tvg-name') or 'Unknown',
                'group': attrs.get('group-title') or 'Sem Grupo',
                'logo': attrs.get('tvg-logo', ''),
                'tvg_id': attrs.get('tvg-id', ''),
                'catchup_days': days if has_catchup else None,
                'url': '',
            }
        elif line.startswith('#'):
            continue
        else:
            if pending is not None:
                pending['url'] = line
                pending['key'] = channel_key(pending)
                channels.append(pending)
                pending = None
    return channels
