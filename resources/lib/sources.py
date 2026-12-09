# -*- coding: utf-8 -*-
"""CRUD for configured IPTV sources (M3U or Xtream Codes), kept in the database's Sources table."""
import db

TYPE_M3U = 'm3u'
TYPE_XTREAM = 'xtream'


def get_sources():
    with db.session() as conn:
        return db.sources_all(conn)


def get_source(source_id):
    for source in get_sources():
        if source.get('id') == source_id:
            return source
    return None


def add_source(data):
    with db.session() as conn:
        return db.source_add(conn, data)


def update_source(source_id, data):
    with db.session() as conn:
        return db.source_update(conn, source_id, data)


def delete_source(source_id):
    with db.session() as conn:
        db.source_delete(conn, source_id)
