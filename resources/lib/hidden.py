# -*- coding: utf-8 -*-
"""Hidden groups/channels (stored in SQLite), scoped per source."""
import db
import storage

_FLAG_FILE = 'hidden_flag.json'


def hide_group(source_id, group):
    with db.session() as conn:
        db.hide_group(conn, source_id, group)


def unhide_group(source_id, group):
    with db.session() as conn:
        db.unhide_group(conn, source_id, group)


def hide_channel(source_id, key, label=''):
    with db.session() as conn:
        db.hide_channel(conn, source_id, key, label)


def unhide_channel(source_id, key):
    with db.session() as conn:
        db.unhide_channel(conn, source_id, key)


def hide_many(source_id, groups, channels):
    """Hide groups (names) and channels ((key, label) pairs) of one service in a single step."""
    with db.session() as conn:
        for group in groups:
            db.hide_group(conn, source_id, group)
        for key, label in channels:
            db.hide_channel(conn, source_id, key, label)


def list_hidden_groups(source_id):
    """Return the hidden group names of one service."""
    with db.session() as conn:
        return [row[1] for row in db.list_hidden_groups(conn) if row[0] == source_id]


def list_hidden_channels(source_id):
    """Return (key, label) tuples of the hidden channels of one service."""
    with db.session() as conn:
        return [(row[1], row[2] or '') for row in db.list_hidden_channels(conn) if row[0] == source_id]


def clear_source(source_id):
    with db.session() as conn:
        db.clear_hidden_for_source(conn, source_id)
    set_show_hidden(source_id, False)


class Snapshot:
    """In-memory view of the hidden state for O(1) checks across a whole listing."""

    def __init__(self, groups, channels, showing):
        self._groups = groups
        self._channels = channels
        self._showing = showing

    def shows_hidden(self, source_id):
        return source_id in self._showing

    def group_hidden(self, source_id, group):
        if source_id in self._showing:
            return False
        return group in self._groups.get(source_id, ())

    def channel_hidden(self, source_id, key):
        if source_id in self._showing:
            return False
        return key in self._channels.get(source_id, ())


def snapshot():
    groups = {}
    channels = {}
    with db.session() as conn:
        for source_id, name in db.list_hidden_groups(conn):
            groups.setdefault(source_id, set()).add(name)
        for source_id, key, _label in db.list_hidden_channels(conn):
            channels.setdefault(source_id, set()).add(key)
    return Snapshot(groups, channels, _showing_sources())


def _showing_sources():
    # Older versions stored one global {'enabled': bool}; that is simply ignored.
    return set(storage.load_json(_FLAG_FILE, {}).get('sources', []))


def is_show_hidden_enabled(source_id):
    """Temporary per-service override: hidden groups/channels stay marked hidden but are shown."""
    return source_id in _showing_sources()


def set_show_hidden(source_id, enabled):
    showing = _showing_sources()
    if enabled:
        showing.add(source_id)
    else:
        showing.discard(source_id)
    storage.save_json(_FLAG_FILE, {'sources': sorted(showing)})


def toggle_show_hidden(source_id):
    enabled = not is_show_hidden_enabled(source_id)
    set_show_hidden(source_id, enabled)
    return enabled
