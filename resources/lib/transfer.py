# -*- coding: utf-8 -*-
"""A portable bundle of hidden items, custom lists and (optionally) services, to move between Kodi installs.

Services have a different internal id on every Kodi, so the bundle identifies them by a hash of what
makes them the same service (the M3U address, or the Xtream server and user). The hash does not reveal
the address or any password, so hidden items and lists can travel without the credentials; channel
addresses are not sent either: they are rebuilt on arrival from the receiving Kodi's own service.
"""
import hashlib
import re

import db
import hidden
import playlists
import site_link
import sources
from xtream_client import XtreamClient, normalize_base_url

VERSION = 1
# Xtream stream URLs: <server>/<live|movie|series>/<user>/<password>/<id>.<ext>
_XTREAM_URL = re.compile(r'^https?://[^/]+/(live|movie|series)/[^/]+/[^/]+/(\d+)\.(\w+)$')
_KIND = {'live': 'live', 'movie': 'vod', 'series': 'series_ep'}
_MAX_TEXT = 500


def service_id(service):
    if service.get('type') == sources.TYPE_XTREAM:
        basis = 'xtream|{0}|{1}'.format(normalize_base_url(service.get('url')).lower(), service.get('username', ''))
    else:
        basis = 'm3u|{0}'.format((service.get('url') or '').strip())
    return hashlib.sha256(basis.encode('utf-8')).hexdigest()[:16]


def _ref(service):
    return {'id': service_id(service), 'type': service.get('type'), 'name': service.get('name', '')}


def _portable_channel(channel, service):
    """A list entry without credentials: Xtream ones as kind/id/extension, M3U ones by their key."""
    if not service:
        return None
    entry = {'service': _ref(service), 'key': channel.get('key', ''), 'name': channel.get('name', ''),
             'logo': channel.get('logo', ''), 'group': channel.get('group', '')}
    if service.get('type') == sources.TYPE_XTREAM:
        match = _XTREAM_URL.match(channel.get('url') or '')
        if not match:
            return None
        entry.update(kind=_KIND[match.group(1)], id=match.group(2), ext=match.group(3))
    return entry


def _portable_hidden(key, label):
    """A hidden channel as sent: just the key for an Xtream series (its label is only the series name, which the
    receiving Kodi reads from its own list), so tens of thousands of hidden series stay small."""
    if key.startswith('series:') and label.startswith('Series: '):
        return key
    return {'key': key, 'label': label}


def _series_names(source_id):
    with db.session() as conn:
        return dict(conn.execute('SELECT series_id, name FROM xtream_series WHERE source_id = ?',
                                 (source_id,)).fetchall())


def export_bundle(include_hidden, include_lists, include_services):
    all_sources = sources.get_sources()
    bundle = {'app': 'myIPTV', 'version': VERSION}
    if include_services:
        bundle['services'] = [dict({'id': service_id(s)}, **{k: v for k, v in s.items() if k != 'id'})
                              for s in all_sources]
    if include_hidden:
        bundle['hidden'] = []
        for service in all_sources:
            groups = hidden.list_hidden_groups(service['id'])
            channels = hidden.list_hidden_channels(service['id'])
            if groups or channels:
                bundle['hidden'].append({'service': _ref(service), 'groups': groups,
                                         'channels': [_portable_hidden(key, label) for key, label in sorted(channels)]})
    if include_lists:
        by_id = {s['id']: s for s in all_sources}
        bundle['lists'] = []
        for playlist in playlists.get_playlists():
            entries = [_portable_channel(c, by_id.get(c.get('source_id'))) for c in playlist.get('channels', [])]
            bundle['lists'].append({'name': playlist.get('name', ''), 'channels': [e for e in entries if e]})
    return bundle


# ------------------------------------------------------------------ receiving
# The bundle comes from the internet: every field is checked before it is used.
def _text(value, limit=_MAX_TEXT):
    return value.strip()[:limit] if isinstance(value, str) else ''


def _list(value):
    return value if isinstance(value, list) else []


def supported(bundle):
    """True for a bundle made by this addon in a format version it understands."""
    version = bundle.get('version')
    return bundle.get('app') == 'myIPTV' and isinstance(version, int) and 1 <= version <= VERSION


def describe(bundle):
    """Counts shown to the user before anything is changed."""
    hidden_entries = [h for h in _list(bundle.get('hidden')) if isinstance(h, dict)]
    lists = [p for p in _list(bundle.get('lists')) if isinstance(p, dict)]
    return {
        'services': len(_list(bundle.get('services'))),
        'groups': sum(len(_list(h.get('groups'))) for h in hidden_entries),
        'channels': sum(len(_list(h.get('channels'))) for h in hidden_entries),
        'lists': len(lists),
        'entries': sum(len(_list(p.get('channels'))) for p in lists),
    }


def _finder():
    """A function that finds the local service a bundle reference points to, or None."""
    local = sources.get_sources()
    by_id = {service_id(s): s for s in local}
    by_name = {}
    for service in local:
        by_name.setdefault((service.get('type'), service.get('name', '').lower()), []).append(service)

    def find(ref):
        if not isinstance(ref, dict):
            return None
        if by_id.get(ref.get('id')):
            return by_id[ref['id']]
        same_name = by_name.get((ref.get('type'), _text(ref.get('name')).lower()), [])
        return same_name[0] if len(same_name) == 1 else None  # only when it cannot be another service
    return find


def _entry_for(item, service, ensure_m3u):
    """The list entry to store on this Kodi for a bundle entry, with its address rebuilt locally."""
    key, name = _text(item.get('key')), _text(item.get('name')) or '?'
    if not key:
        return None
    entry = {'key': key, 'name': name, 'logo': _text(item.get('logo'), 2048), 'group': _text(item.get('group')),
             'source_id': service['id']}
    if service.get('type') == sources.TYPE_XTREAM:
        stream_id, ext = _text(item.get('id'), 20), _text(item.get('ext'), 10)
        if not (stream_id.isdigit() and ext.isalnum()):
            return None
        client = XtreamClient(service['url'], service.get('username', ''), service.get('password', ''))
        builders = {'live': client.live_stream_url, 'vod': client.vod_stream_url,
                    'series_ep': client.series_episode_url}
        build = builders.get(item.get('kind'))
        if not build:
            return None
        entry['url'] = build(stream_id, ext)
        return entry
    if not ensure_m3u(service):
        return None
    with db.session() as conn:
        found = db.m3u_channel_by_key(conn, service['id'], key)
    if not found:
        return None
    entry['url'] = found['url']
    return entry


def import_bundle(bundle, ensure_m3u):
    """Merge a received bundle into this Kodi; nothing is overwritten. Returns what was added and skipped.

    ensure_m3u(service) makes sure an M3U service's channel list is cached here (True when it is).
    """
    result = {'services': 0, 'groups': 0, 'channels': 0, 'lists': 0, 'entries': 0, 'skipped': 0}
    for item in _list(bundle.get('services')):
        data = site_link.clean_service(item) if isinstance(item, dict) else None
        if not data:
            result['skipped'] += 1
        elif service_id(data) not in {service_id(s) for s in sources.get_sources()}:
            sources.add_source(data)
            result['services'] += 1
    find = _finder()  # after the services above, so references to them resolve

    for item in (h for h in _list(bundle.get('hidden')) if isinstance(h, dict)):
        groups = [_text(g) for g in _list(item.get('groups')) if _text(g)]
        service = find(item.get('service'))
        names = None
        channels = []
        for c in _list(item.get('channels')):
            if isinstance(c, str) and _text(c):  # key only: the label is this Kodi's own name for the series
                key = _text(c)
                if names is None:
                    names = _series_names(service['id']) if service else {}
                name = names.get(key.partition(':')[2])
                channels.append((key, 'Series: ' + name if name else key))
            elif isinstance(c, dict) and _text(c.get('key')):
                channels.append((_text(c.get('key')), _text(c.get('label'))))
        if not service:
            result['skipped'] += len(groups) + len(channels)
            continue
        known_groups = set(hidden.list_hidden_groups(service['id']))
        known_channels = {key for key, _ in hidden.list_hidden_channels(service['id'])}
        hidden.hide_many(service['id'], groups, channels)
        result['groups'] += len(set(groups) - known_groups)
        result['channels'] += len({key for key, _ in channels} - known_channels)

    for item in (p for p in _list(bundle.get('lists')) if isinstance(p, dict)):
        name = _text(item.get('name'))
        if not name:
            result['skipped'] += len(_list(item.get('channels')))
            continue
        entries = []
        raw_channels = [c for c in _list(item.get('channels')) if isinstance(c, dict)]
        for raw in raw_channels:
            service = find(raw.get('service'))
            entry = _entry_for(raw, service, ensure_m3u) if service else None
            if entry:
                entries.append(entry)
            else:
                result['skipped'] += 1
        if raw_channels and not entries:
            continue  # none of its channels can be used on this Kodi: do not leave an empty list behind
        existing = next((p for p in playlists.get_playlists() if p.get('name', '').strip().lower() == name.lower()), None)
        if not existing:
            existing = playlists.create_playlist(name)
            result['lists'] += 1
        result['entries'] += playlists.add_channels(existing['id'], entries)
    return result
