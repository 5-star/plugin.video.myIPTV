# -*- coding: utf-8 -*-
"""CRUD for configured IPTV sources (M3U or Xtream Codes)."""
import uuid

import storage

_FILE = 'sources.json'

TYPE_M3U = 'm3u'
TYPE_XTREAM = 'xtream'


def get_sources():
    return storage.load_json(_FILE, [])


def get_source(source_id):
    for source in get_sources():
        if source.get('id') == source_id:
            return source
    return None


def add_source(data):
    sources = get_sources()
    data = dict(data)
    data['id'] = uuid.uuid4().hex
    sources.append(data)
    storage.save_json(_FILE, sources)
    return data


def update_source(source_id, data):
    sources = get_sources()
    for i, source in enumerate(sources):
        if source.get('id') == source_id:
            updated = dict(source)
            updated.update(data)
            updated['id'] = source_id
            sources[i] = updated
            storage.save_json(_FILE, sources)
            return updated
    return None


def delete_source(source_id):
    sources = [s for s in get_sources() if s.get('id') != source_id]
    storage.save_json(_FILE, sources)
