# -*- coding: utf-8 -*-
"""SQLite store: cached M3U playlists (groups/channels) and hidden groups/channels."""
import contextlib
import os
import re
import sqlite3
import time
from collections import Counter

import m3u_parser
import storage

_DB_NAME = 'myiptv.db'
_initialized = False

KINDS = ('live', 'vod', 'series')
# Xtream-generated M3U lists put movies under /movie/ and episodes under /series/.
_KIND_RE = re.compile(r'^[a-z]+://[^/]+/(movie|series)/', re.IGNORECASE)
# Stream id at the end of Xtream live URLs: .../user/pass/123, .../live/user/pass/123.ts
STREAM_ID_RE = re.compile(r'/(\d+)(?:\.\w+)?$')


def url_kind(url):
    match = _KIND_RE.match(url or '')
    if not match:
        return 'live'
    return 'vod' if match.group(1).lower() == 'movie' else 'series'

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT
);
CREATE TABLE IF NOT EXISTS m3u_meta (
    source_id TEXT PRIMARY KEY,
    loaded_at INTEGER NOT NULL,
    content_hash TEXT
);
CREATE TABLE IF NOT EXISTS m3u_groups (
    source_id TEXT NOT NULL,
    name TEXT NOT NULL,
    position INTEGER NOT NULL,
    channel_count INTEGER NOT NULL,
    kind TEXT,
    PRIMARY KEY (source_id, name)
);
CREATE INDEX IF NOT EXISTS idx_m3u_groups_pos ON m3u_groups (source_id, position);
CREATE TABLE IF NOT EXISTS m3u_channels (
    source_id TEXT NOT NULL,
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    logo TEXT,
    grp TEXT NOT NULL,
    position INTEGER NOT NULL,
    tvg_id TEXT,
    show TEXT,
    season INTEGER,
    episode INTEGER
);
CREATE INDEX IF NOT EXISTS idx_m3u_channels_grp ON m3u_channels (source_id, grp, position);
CREATE INDEX IF NOT EXISTS idx_m3u_channels_key ON m3u_channels (source_id, key);
CREATE TABLE IF NOT EXISTS archive_streams (
    source_id TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    days INTEGER,
    name TEXT,
    logo TEXT,
    grp TEXT,
    hide_key TEXT,
    PRIMARY KEY (source_id, stream_id)
);
CREATE TABLE IF NOT EXISTS epg_programmes (
    source_id TEXT NOT NULL,
    epg_id TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    stop_ts INTEGER NOT NULL,
    title TEXT,
    description TEXT
);
CREATE INDEX IF NOT EXISTS idx_epg_programmes ON epg_programmes (source_id, epg_id, start_ts);
CREATE TABLE IF NOT EXISTS epg_ids (
    source_id TEXT NOT NULL,
    epg_id TEXT NOT NULL,
    PRIMARY KEY (source_id, epg_id)
);
CREATE TABLE IF NOT EXISTS xtream_categories (
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    category_id TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (source_id, kind, category_id)
);
CREATE TABLE IF NOT EXISTS xtream_items (
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    category_id TEXT NOT NULL,
    PRIMARY KEY (source_id, kind, item_id)
) WITHOUT ROWID;
-- WITHOUT ROWID stores each of the ~300k pairs once, instead of a row plus a second copy in an index.
CREATE TABLE IF NOT EXISTS xtream_series (
    source_id TEXT NOT NULL,
    series_id TEXT NOT NULL,
    name TEXT NOT NULL,
    cover TEXT,
    category_id TEXT NOT NULL,
    PRIMARY KEY (source_id, series_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS xtream_names (
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    name TEXT NOT NULL,
    logo TEXT,
    ext TEXT,
    archive INTEGER,
    epg TEXT,
    category_id TEXT NOT NULL,
    PRIMARY KEY (source_id, kind, item_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    title TEXT,
    url TEXT NOT NULL,
    logo TEXT,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER NOT NULL,
    status TEXT NOT NULL,
    dest TEXT,
    bytes INTEGER DEFAULT 0,
    error TEXT,
    created INTEGER
);
CREATE TABLE IF NOT EXISTS xtream_epg (
    source_id TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    epg_id TEXT NOT NULL,
    PRIMARY KEY (source_id, stream_id)
);
CREATE TABLE IF NOT EXISTS hidden_groups (
    source_id TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (source_id, name)
);
CREATE TABLE IF NOT EXISTS hidden_channels (
    source_id TEXT NOT NULL,
    key TEXT NOT NULL,
    label TEXT,
    PRIMARY KEY (source_id, key)
);
"""

_NOT_HIDDEN_CHANNEL = ('NOT EXISTS (SELECT 1 FROM hidden_channels h '
                       'WHERE h.source_id = c.source_id AND h.key = c.key)')
_NOT_HIDDEN_GROUP = ('NOT EXISTS (SELECT 1 FROM hidden_groups h '
                     'WHERE h.source_id = c.source_id AND h.name = c.grp)')
# A hidden series is a hidden item keyed 'show:<group>|<series>'; items that are not episodes have no series.
_NOT_HIDDEN_SHOW = ("NOT EXISTS (SELECT 1 FROM hidden_channels hs WHERE hs.source_id = c.source_id "
                    "AND hs.key = 'show:' || c.grp || '|' || c.show)")


def show_key(group, show):
    """The hidden-items key of an M3U series (the same series in another group is a different entry)."""
    return 'show:{0}|{1}'.format(group, show)


def _connect():
    global _initialized
    path = os.path.join(storage.profile_path(), _DB_NAME)
    conn = sqlite3.connect(path, timeout=10)
    # SQLite's lower() only folds ASCII; use Python's for accented names.
    conn.create_function('pylower', 1, lambda value: (value or '').lower())
    conn.create_function('url_kind', 1, url_kind)
    if not _initialized:
        conn.executescript(_SCHEMA)
        _migrate_hidden_json(conn)
        _add_missing_columns(conn)
        _migrate_unique_keys(conn)
        _compact_xtream_items(conn)
        _refresh_old_series_cache(conn)
        _initialized = True
    return conn


def _refresh_old_series_cache(conn):
    """Counters cached before series were stored by name hold no series list: fetch them again."""
    if conn.execute('SELECT 1 FROM xtream_series LIMIT 1').fetchone():
        return
    if conn.execute("SELECT 1 FROM xtream_items WHERE kind = 'series' LIMIT 1").fetchone():
        with conn:
            conn.execute("DELETE FROM xtream_items WHERE kind = 'series'")
            conn.execute("DELETE FROM meta WHERE k LIKE 'xtream_counts:%'")


def _compact_xtream_items(conn):
    """Convert an xtream_items table created with a rowid and an extra index (about 3x the space)."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'xtream_items'").fetchone()
    if not row or 'WITHOUT ROWID' in row[0].upper():
        return
    with conn:
        conn.execute('DROP INDEX IF EXISTS idx_xtream_items_category')
        conn.execute('ALTER TABLE xtream_items RENAME TO xtream_items_old')
        conn.execute('CREATE TABLE xtream_items (source_id TEXT NOT NULL, kind TEXT NOT NULL, item_id TEXT NOT NULL, '
                     'category_id TEXT NOT NULL, PRIMARY KEY (source_id, kind, item_id)) WITHOUT ROWID')
        conn.execute('INSERT INTO xtream_items SELECT source_id, kind, item_id, category_id FROM xtream_items_old')
        conn.execute('DROP TABLE xtream_items_old')
    conn.execute('VACUUM')  # give the freed space back to the disk


def _migrate_unique_keys(conn):
    """Give every cached channel its own key (see m3u_parser.channel_key) without losing what the user did.

    Channels that shared a key (HD/FHD variants with one tvg-id) stay hidden if the shared key was
    hidden, and custom-list entries are pointed at their own channel's new key.
    """
    if conn.execute("SELECT 1 FROM meta WHERE k = 'unique_keys'").fetchone():
        return
    with conn:
        remap = {}
        updates = []
        for rowid, source_id, old, name, url in conn.execute(
                'SELECT rowid, source_id, key, name, url FROM m3u_channels').fetchall():
            new = m3u_parser.channel_key({'name': name, 'url': url})
            if new != old:
                updates.append((new, rowid))
                remap.setdefault((source_id, old), set()).add(new)
        conn.executemany('UPDATE m3u_channels SET key = ? WHERE rowid = ?', updates)
        for source_id, old, label in conn.execute('SELECT source_id, key, label FROM hidden_channels').fetchall():
            new_keys = remap.get((source_id, old), set())
            for new in new_keys:
                conn.execute('INSERT OR IGNORE INTO hidden_channels (source_id, key, label) VALUES (?, ?, ?)',
                             (source_id, new, label))
            if new_keys and old not in new_keys:
                conn.execute('DELETE FROM hidden_channels WHERE source_id = ? AND key = ?', (source_id, old))
        # Catch-up and guide data hold channel keys; they are fetched again on the next open.
        for table in ('archive_streams', 'epg_programmes', 'epg_ids', 'xtream_epg'):
            conn.execute('DELETE FROM {0}'.format(table))
        conn.execute("DELETE FROM meta WHERE k LIKE 'archive:%'")
        conn.execute('DROP TABLE IF EXISTS epg_map')

    playlists_data = storage.load_json('playlists.json', None)
    if playlists_data:
        changed = False
        for playlist in playlists_data:
            for channel in playlist.get('channels', []):
                row = conn.execute('SELECT key FROM m3u_channels WHERE source_id = ? AND url = ? LIMIT 1',
                                   (channel.get('source_id'), channel.get('url'))).fetchone()
                if row and row[0] != channel.get('key'):
                    channel['key'] = row[0]
                    changed = True
        if changed:
            storage.save_json('playlists.json', playlists_data)
    with conn:
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('unique_keys', '1')")


def _add_missing_columns(conn):
    with conn:
        columns = {row[1] for row in conn.execute('PRAGMA table_info(m3u_meta)')}
        if 'content_hash' not in columns:
            conn.execute('ALTER TABLE m3u_meta ADD COLUMN content_hash TEXT')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(m3u_groups)')}
        if 'kind' not in columns:
            conn.execute('ALTER TABLE m3u_groups ADD COLUMN kind TEXT')
        # Backfill playlists cached before groups had a kind, without re-downloading them.
        conn.execute(
            'UPDATE m3u_groups SET kind = (SELECT url_kind(c.url) FROM m3u_channels c '
            'WHERE c.source_id = m3u_groups.source_id AND c.grp = m3u_groups.name '
            'ORDER BY c.position LIMIT 1) WHERE kind IS NULL')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_m3u_groups_kind ON m3u_groups (source_id, kind, position)')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(archive_streams)')}
        missing = [c for c in ('name', 'logo', 'grp', 'hide_key') if c not in columns]
        for column in missing:
            conn.execute('ALTER TABLE archive_streams ADD COLUMN {0} TEXT'.format(column))
        if missing:
            # Older rows lack names/groups: forget them so they are fetched again.
            conn.execute('DELETE FROM archive_streams')
            conn.execute("DELETE FROM meta WHERE k LIKE 'archive:%'")
        columns = {row[1] for row in conn.execute('PRAGMA table_info(m3u_channels)')}
        if 'tvg_id' not in columns:
            conn.execute('ALTER TABLE m3u_channels ADD COLUMN tvg_id TEXT')
            # Cached playlists have no tvg ids yet: make the next open re-read them, and refetch the guide.
            conn.execute('UPDATE m3u_meta SET content_hash = NULL, loaded_at = 0')
            conn.execute("DELETE FROM meta WHERE k LIKE 'archive:%'")
        if 'show' not in columns:
            for column, kind in (('show', 'TEXT'), ('season', 'INTEGER'), ('episode', 'INTEGER')):
                conn.execute('ALTER TABLE m3u_channels ADD COLUMN {0} {1}'.format(column, kind))
            # Work out the series of episodes cached before this existed, from their names.
            updates = []
            for rowid, name, url in conn.execute('SELECT rowid, name, url FROM m3u_channels').fetchall():
                parsed = m3u_parser.parse_episode(name) if url_kind(url) == 'series' else None
                if parsed:
                    updates.append((parsed[0], parsed[1], parsed[2], rowid))
            conn.executemany('UPDATE m3u_channels SET show = ?, season = ?, episode = ? WHERE rowid = ?', updates)
        conn.execute('CREATE INDEX IF NOT EXISTS idx_m3u_channels_show '
                     'ON m3u_channels (source_id, grp, show, season, episode)')


@contextlib.contextmanager
def session():
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _migrate_hidden_json(conn):
    if conn.execute("SELECT 1 FROM meta WHERE k = 'hidden_json_migrated'").fetchone():
        return
    data = storage.load_json('hidden.json', None) or {}
    with conn:
        conn.executemany(
            'INSERT OR IGNORE INTO hidden_groups (source_id, name) VALUES (?, ?)',
            [(sid, g) for sid, groups in data.get('groups', {}).items() for g in groups])
        conn.executemany(
            'INSERT OR IGNORE INTO hidden_channels (source_id, key, label) VALUES (?, ?, ?)',
            [(sid, e.get('key'), e.get('label', ''))
             for sid, entries in data.get('channels', {}).items() for e in entries])
        conn.execute("INSERT INTO meta (k, v) VALUES ('hidden_json_migrated', '1')")


# ---------------------------------------------------------------- M3U cache
def m3u_meta(conn, source_id):
    """Return (checked_at, content_hash) for a cached playlist, or None if not cached."""
    return conn.execute('SELECT loaded_at, content_hash FROM m3u_meta WHERE source_id = ?',
                        (source_id,)).fetchone()


def m3u_has_channels(conn, source_id):
    """True when the cached playlist has at least one channel."""
    return conn.execute('SELECT 1 FROM m3u_channels WHERE source_id = ? LIMIT 1', (source_id,)).fetchone() is not None


def m3u_touch(conn, source_id):
    """Record that the playlist was re-checked and found unchanged."""
    conn.execute('UPDATE m3u_meta SET loaded_at = ? WHERE source_id = ?', (int(time.time()), source_id))


def m3u_store(conn, source_id, channels, content_hash):
    """Replace the cached playlist; return (added, removed) channel counts versus the previous copy."""
    old_keys = {row[0] for row in conn.execute(
        'SELECT DISTINCT key FROM m3u_channels WHERE source_id = ?', (source_id,))}
    new_keys = {channel['key'] for channel in channels}
    kinds = {}
    order = []
    rows = []
    for pos, channel in enumerate(channels):
        grp = channel.get('group') or 'Sem Grupo'
        if grp not in kinds:
            kinds[grp] = Counter()
            order.append(grp)
        kind = url_kind(channel['url'])
        kinds[grp][kind] += 1
        parsed = m3u_parser.parse_episode(channel['name']) if kind == 'series' else None
        show, season, episode = parsed if parsed else (None, None, None)
        rows.append((source_id, channel['key'], channel['name'], channel['url'],
                     channel.get('logo', ''), grp, pos, channel.get('tvg_id', ''), show, season, episode))
    m3u_clear(conn, source_id)
    conn.executemany(
        'INSERT INTO m3u_channels (source_id, key, name, url, logo, grp, position, tvg_id, show, season, episode) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows)
    conn.executemany(
        'INSERT INTO m3u_groups (source_id, name, position, channel_count, kind) VALUES (?, ?, ?, ?, ?)',
        [(source_id, grp, i, sum(kinds[grp].values()), kinds[grp].most_common(1)[0][0])
         for i, grp in enumerate(order)])
    conn.execute('INSERT OR REPLACE INTO m3u_meta (source_id, loaded_at, content_hash) VALUES (?, ?, ?)',
                 (source_id, int(time.time()), content_hash))
    archive = []  # the catch-up channels the playlist declares
    for channel in channels:
        match = STREAM_ID_RE.search(channel['url'] or '')
        if channel.get('catchup_days') is None or url_kind(channel['url']) != 'live' or not match:
            continue
        days = channel['catchup_days']
        archive.append((match.group(1), int(days) if str(days).isdigit() else 0, channel['name'],
                        channel.get('logo', ''), channel.get('group') or 'Sem Grupo', channel['key']))
    archive_store(conn, source_id, archive)
    return len(new_keys - old_keys), len(old_keys - new_keys)


def m3u_clear(conn, source_id):
    conn.execute('DELETE FROM m3u_channels WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM m3u_groups WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM m3u_meta WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM archive_streams WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM epg_programmes WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM epg_ids WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM xtream_epg WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM meta WHERE k = ?', ('archive:' + source_id,))


# ----------------------------------------------- Xtream counters (live/vod/series)
def xtream_counts_checked_at(conn, source_id):
    """When the service's index was built; None when missing or built by an older version (no names)."""
    if not conn.execute('SELECT 1 FROM meta WHERE k = ?', ('xtream_names:' + source_id,)).fetchone():
        return None
    row = conn.execute('SELECT v FROM meta WHERE k = ?', ('xtream_counts:' + source_id,)).fetchone()
    return int(row[0]) if row else None


def xtream_begin(conn, source_id, categories):
    """Start a new index of an Xtream service: drops the old one and stores the categories {kind: [(id, name)]}."""
    xtream_clear(conn, source_id)
    conn.executemany('INSERT OR IGNORE INTO xtream_categories (source_id, kind, category_id, name) VALUES (?, ?, ?, ?)',
                     [(source_id, kind, cid, name) for kind, rows in categories.items() for cid, name in rows])


def xtream_add(conn, source_id, kind, rows):
    """rows: [(item_id, category_id, name, logo, ext, archive, epg)]; added in chunks to keep the memory low."""
    conn.executemany('INSERT OR IGNORE INTO xtream_items (source_id, kind, item_id, category_id) VALUES (?, ?, ?, ?)',
                     ((source_id, kind, r[0], r[1]) for r in rows))
    conn.executemany('INSERT OR IGNORE INTO xtream_names (source_id, kind, item_id, name, logo, ext, archive, epg, '
                     'category_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                     ((source_id, kind, r[0], r[2], r[3], r[4], r[5], r[6], r[1]) for r in rows))


def xtream_add_series(conn, source_id, rows):
    """rows: [(series_id, name, cover, category_id)]."""
    conn.executemany('INSERT OR IGNORE INTO xtream_series (source_id, series_id, name, cover, category_id) '
                     'VALUES (?, ?, ?, ?, ?)', ((source_id,) + tuple(r) for r in rows))


def xtream_finish(conn, source_id):
    now = str(int(time.time()))
    conn.execute('INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)', ('xtream_counts:' + source_id, now))
    conn.execute('INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)', ('xtream_names:' + source_id, now))


def xtream_clear(conn, source_id):
    for table in ('xtream_categories', 'xtream_items', 'xtream_names', 'xtream_series'):
        conn.execute('DELETE FROM {0} WHERE source_id = ?'.format(table), (source_id,))
    conn.execute('DELETE FROM meta WHERE k IN (?, ?)', ('xtream_counts:' + source_id, 'xtream_names:' + source_id))


def xtream_search(conn, source_id, term, include_hidden):
    """Live channels and films whose name or category contains term, as (kind, id, name, logo, ext, archive, epg,
    category name); hidden ones are left out unless include_hidden."""
    needle = (term or '').strip().lower()
    if not needle:
        return []
    return conn.execute(
        "SELECT n.kind, n.item_id, n.name, n.logo, n.ext, n.archive, n.epg, COALESCE(c.name, '') "
        "FROM xtream_names n LEFT JOIN xtream_categories c ON c.source_id = n.source_id AND c.kind = n.kind "
        "AND c.category_id = n.category_id "
        "WHERE n.source_id = ? AND (instr(pylower(n.name), ?) > 0 OR instr(pylower(COALESCE(c.name, '')), ?) > 0) "
        "AND (? OR (NOT EXISTS (SELECT 1 FROM hidden_groups g WHERE g.source_id = n.source_id "
        "AND g.name = n.kind || ':' || COALESCE(c.name, '')) "
        "AND NOT EXISTS (SELECT 1 FROM hidden_channels h WHERE h.source_id = n.source_id "
        "AND h.key = n.kind || ':' || n.item_id))) "
        "ORDER BY CASE n.kind WHEN 'live' THEN 0 ELSE 1 END, n.name",
        (source_id, needle, needle, int(include_hidden))).fetchall()


def xtream_search_series(conn, source_id, term, include_hidden):
    """Series whose name or category contains term, as (series_id, name, cover, category name)."""
    needle = (term or '').strip().lower()
    if not needle:
        return []
    return conn.execute(
        "SELECT s.series_id, s.name, s.cover, COALESCE(c.name, '') FROM xtream_series s "
        "LEFT JOIN xtream_categories c ON c.source_id = s.source_id AND c.kind = 'series' "
        "AND c.category_id = s.category_id "
        "WHERE s.source_id = ? AND (instr(pylower(s.name), ?) > 0 OR instr(pylower(COALESCE(c.name, '')), ?) > 0) "
        "AND (? OR (NOT EXISTS (SELECT 1 FROM hidden_groups g WHERE g.source_id = s.source_id "
        "AND g.name = 'series:' || COALESCE(c.name, '')) "
        "AND NOT EXISTS (SELECT 1 FROM hidden_channels h WHERE h.source_id = s.source_id "
        "AND h.key = 'series:' || s.series_id))) "
        "ORDER BY s.name", (source_id, needle, needle, int(include_hidden))).fetchall()


def xtream_category_list(conn, source_id, kind):
    """[(category_id, name)] of a kind, in the order the service gave them."""
    return conn.execute('SELECT category_id, name FROM xtream_categories WHERE source_id = ? AND kind = ? '
                        'ORDER BY rowid', (source_id, kind)).fetchall()


def xtream_item_category(conn, source_id, kind, item_id):
    """(category_id, category name) of a live channel / film, or None."""
    return conn.execute('SELECT n.category_id, COALESCE(c.name, \'\') FROM xtream_names n LEFT JOIN xtream_categories c '
                        'ON c.source_id = n.source_id AND c.kind = n.kind AND c.category_id = n.category_id '
                        'WHERE n.source_id = ? AND n.kind = ? AND n.item_id = ?',
                        (source_id, kind, item_id)).fetchone()


def xtream_category_items(conn, source_id, kind, category_id):
    """[(item_id, name, logo, ext, archive, epg)] of one category, by name."""
    return conn.execute('SELECT item_id, name, logo, ext, archive, epg FROM xtream_names '
                        'WHERE source_id = ? AND kind = ? AND category_id = ? ORDER BY name',
                        (source_id, kind, category_id)).fetchall()


def xtream_counts(conn, source_id, kind, include_hidden):
    """Return {category_id: visible item count}; hidden items are left out unless include_hidden."""
    counts = dict(conn.execute(
        'SELECT category_id, COUNT(*) FROM xtream_items WHERE source_id = ? AND kind = ? GROUP BY category_id',
        (source_id, kind)).fetchall())
    if not include_hidden:
        for (key,) in conn.execute("SELECT key FROM hidden_channels WHERE source_id = ? AND key LIKE ?",
                                   (source_id, kind + ':%')).fetchall():
            row = conn.execute('SELECT category_id FROM xtream_items WHERE source_id = ? AND kind = ? AND item_id = ?',
                               (source_id, kind, key.split(':', 1)[1])).fetchone()
            if row:
                counts[row[0]] = counts.get(row[0], 0) - 1
    return counts


def xtream_visible_series(conn, source_id, include_hidden):
    """Return [(series_id, name, cover)] sorted by name, without hidden series or series of hidden categories."""
    hidden_categories, hidden_keys = set(), set()
    if not include_hidden:
        names = {row[0] for row in conn.execute('SELECT name FROM hidden_groups WHERE source_id = ?', (source_id,))}
        hidden_categories = {cid for cid, name in conn.execute(
            "SELECT category_id, name FROM xtream_categories WHERE source_id = ? AND kind = 'series'", (source_id,))
            if 'series:' + name in names}
        hidden_keys = {row[0] for row in conn.execute(
            "SELECT key FROM hidden_channels WHERE source_id = ? AND key LIKE 'series:%'", (source_id,))}
    rows = conn.execute('SELECT series_id, name, cover, category_id FROM xtream_series WHERE source_id = ?',
                        (source_id,)).fetchall()
    visible = [(sid, name, cover or '') for sid, name, cover, cid in rows
               if cid not in hidden_categories and 'series:' + sid not in hidden_keys]
    visible.sort(key=lambda row: row[1].lower())
    return visible


def xtream_kind_groups(conn, source_id, include_hidden):
    """Return {kind: number of visible categories}; each level counts what is directly below it."""
    hidden_names = set() if include_hidden else {
        row[0] for row in conn.execute('SELECT name FROM hidden_groups WHERE source_id = ?', (source_id,))}
    totals = {'live': 0, 'vod': 0}  # series are listed directly, without categories
    for kind, name in conn.execute('SELECT kind, name FROM xtream_categories WHERE source_id = ?', (source_id,)):
        if kind in totals and '{0}:{1}'.format(kind, name) not in hidden_names:
            totals[kind] += 1
    return totals


# ------------------------------------------------------------ recordings
# status: scheduled -> recording -> done | failed | stopped (stopping = the user asked to stop it)
_REC_COLUMNS = 'id, kind, name, title, url, logo, start_ts, end_ts, status, dest, bytes, error'


def _rec_dict(row):
    return dict(zip(_REC_COLUMNS.split(', '), row)) if row else None


def rec_add(conn, kind, name, title, url, logo, start_ts, end_ts):
    cur = conn.execute('INSERT INTO recordings (kind, name, title, url, logo, start_ts, end_ts, status, created) '
                       "VALUES (?, ?, ?, ?, ?, ?, ?, 'scheduled', ?)",
                       (kind, name, title or '', url, logo or '', int(start_ts), int(end_ts), int(time.time())))
    return cur.lastrowid


def rec_get(conn, rec_id):
    return _rec_dict(conn.execute('SELECT ' + _REC_COLUMNS + ' FROM recordings WHERE id = ?', (rec_id,)).fetchone())


def rec_list(conn):
    """Recording first, then the scheduled by start, then the finished, newest first."""
    rows = [_rec_dict(r) for r in conn.execute('SELECT ' + _REC_COLUMNS + ' FROM recordings').fetchall()]
    order = {'recording': 0, 'stopping': 0, 'scheduled': 1}
    rows.sort(key=lambda r: (order.get(r['status'], 2), r['start_ts'] if r['status'] == 'scheduled' else -r['end_ts']))
    return rows


def rec_with_status(conn, *statuses):
    marks = ','.join('?' * len(statuses))
    return [_rec_dict(r) for r in conn.execute(
        'SELECT ' + _REC_COLUMNS + ' FROM recordings WHERE status IN (' + marks + ') ORDER BY start_ts',
        statuses).fetchall()]


def rec_update(conn, rec_id, **fields):
    names = sorted(fields)
    conn.execute('UPDATE recordings SET ' + ', '.join(n + ' = ?' for n in names) + ' WHERE id = ?',
                 [fields[n] for n in names] + [rec_id])


def rec_delete(conn, rec_id):
    conn.execute('DELETE FROM recordings WHERE id = ?', (rec_id,))


# ------------------------------------------------------------- TV guide
# The whole guide of a source is kept, indexed by guide id (the M3U tvg-id / Xtream epg_channel_id), and
# channels are matched to it through their own id. Nothing here depends on which channels are visible, so a
# guide id stays available as long as any channel using it is shown.
def epg_store(conn, source_id, programmes, xtream_refs=()):
    """Replace a source's guide.

    programmes: (epg_id, start, stop, title, description); xtream_refs: (stream_id, epg_id) for
    Xtream services, whose channel lists are not cached here.
    """
    conn.execute('DELETE FROM epg_programmes WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM epg_ids WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM xtream_epg WHERE source_id = ?', (source_id,))
    conn.executemany(
        'INSERT INTO epg_programmes (source_id, epg_id, start_ts, stop_ts, title, description) '
        'VALUES (?, ?, ?, ?, ?, ?)', [(source_id,) + tuple(p) for p in programmes])
    conn.executemany('INSERT OR IGNORE INTO epg_ids (source_id, epg_id) VALUES (?, ?)',
                     [(source_id, epg_id) for epg_id in {p[0] for p in programmes}])
    conn.executemany('INSERT OR IGNORE INTO xtream_epg (source_id, stream_id, epg_id) VALUES (?, ?, ?)',
                     [(source_id, stream_id, epg_id) for stream_id, epg_id in xtream_refs])


def epg_ids(conn, source_id):
    """Return the set of guide ids of a source that have programmes."""
    return {row[0] for row in conn.execute('SELECT epg_id FROM epg_ids WHERE source_id = ?', (source_id,))}


def xtream_epg_ids(conn, source_id):
    """Return {stream_id: epg_id} for the live streams of an Xtream service."""
    return dict(conn.execute('SELECT stream_id, epg_id FROM xtream_epg WHERE source_id = ?',
                             (source_id,)).fetchall())


def m3u_tvg_for_keys(conn, source_id, keys):
    """Return {channel key: tvg_id} for the given channels of a cached M3U list."""
    keys = list(keys)
    result = {}
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        for key, tvg_id in conn.execute(
                "SELECT key, tvg_id FROM m3u_channels WHERE source_id = ? AND tvg_id <> '' AND key IN (%s)"
                % ','.join('?' * len(chunk)), [source_id] + chunk):
            result[key] = tvg_id
    return result


def epg_programmes(conn, source_id, epg_id, now):
    rows = conn.execute(
        'SELECT start_ts, stop_ts, title, description FROM epg_programmes '
        'WHERE source_id = ? AND epg_id = ? AND stop_ts > ? ORDER BY start_ts',
        (source_id, epg_id, int(now))).fetchall()
    return [{'start_ts': r[0], 'stop_ts': r[1], 'title': r[2] or '', 'description': r[3] or ''} for r in rows]


# ------------------------------------------------------------- catch-up
def archive_checked_at(conn, source_id):
    """Epoch of the last catch-up channel refresh for a source, or None if never done."""
    row = conn.execute('SELECT v FROM meta WHERE k = ?', ('archive:' + source_id,)).fetchone()
    return int(row[0]) if row else None


def archive_store(conn, source_id, entries, mark_checked=True):
    """Replace the catch-up channels of a source.

    entries: (stream_id, days, name, logo, group, hide_key) in display order. mark_checked=False keeps the
    guide refresh pending (that timestamp also decides when the TV guide is downloaded).
    """
    conn.execute('DELETE FROM archive_streams WHERE source_id = ?', (source_id,))
    conn.executemany(
        'INSERT OR IGNORE INTO archive_streams (source_id, stream_id, days, name, logo, grp, hide_key) '
        'VALUES (?, ?, ?, ?, ?, ?, ?)', [(source_id,) + tuple(entry) for entry in entries])
    if mark_checked:
        conn.execute('INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)',
                     ('archive:' + source_id, str(int(time.time()))))


def archive_streams(conn, source_id):
    """Return {stream_id: days} for the catch-up channels of a source."""
    return dict(conn.execute('SELECT stream_id, days FROM archive_streams WHERE source_id = ?',
                             (source_id,)).fetchall())


def archive_channels(conn, source_id):
    """Return catch-up channels as dicts, in display order."""
    rows = conn.execute(
        'SELECT stream_id, days, name, logo, grp, hide_key FROM archive_streams '
        'WHERE source_id = ? ORDER BY rowid', (source_id,)).fetchall()
    return [{'stream_id': r[0], 'days': r[1] or 0, 'name': r[2] or '', 'logo': r[3] or '',
             'group': r[4] or '', 'hide_key': r[5] or ''} for r in rows]


def m3u_live_channels_by_stream(conn, source_id):
    """Map stream id -> (key, name, logo, group) for the live channels of a cached M3U list."""
    result = {}
    for key, name, logo, grp, url in conn.execute(
            'SELECT key, name, logo, grp, url FROM m3u_channels WHERE source_id = ? ORDER BY position',
            (source_id,)):
        if url_kind(url) != 'live':
            continue
        match = STREAM_ID_RE.search(url)
        if match and match.group(1) not in result:
            result[match.group(1)] = (key, name, logo or '', grp)
    return result


_GROUP_VISIBLE = ('(? OR NOT EXISTS (SELECT 1 FROM hidden_groups h '
                  'WHERE h.source_id = g.source_id AND h.name = g.name))')


def _group_rows(conn, source_id, include_hidden, kind=None):
    """Return [(name, item_count, kind)] of the visible groups, in playlist order.

    The count only includes visible items: hidden channels are left out, and for series groups it is the
    number of series that still have a visible episode (plus visible items not named like an episode).
    """
    groups = conn.execute(
        'SELECT name, channel_count, kind FROM m3u_groups g WHERE g.source_id = ? '
        'AND (? IS NULL OR g.kind = ?) AND ' + _GROUP_VISIBLE + ' ORDER BY g.position',
        (source_id, kind, kind, int(include_hidden))).fetchall()
    hidden_per_group = {}
    if not include_hidden:
        hidden_per_group = dict(conn.execute(
            'SELECT c.grp, COUNT(*) FROM hidden_channels h JOIN m3u_channels c '
            'ON c.source_id = h.source_id AND c.key = h.key WHERE h.source_id = ? GROUP BY c.grp',
            (source_id,)).fetchall())
    anything_hidden = not include_hidden and conn.execute(
        'SELECT 1 FROM hidden_channels WHERE source_id = ? LIMIT 1', (source_id,)).fetchone() is not None
    rows = []
    for name, channel_count, group_kind in groups:
        hidden_here = hidden_per_group.get(name, 0)
        if group_kind == 'series':
            visible = (' AND ' + _NOT_HIDDEN_CHANNEL + ' AND ' + _NOT_HIDDEN_SHOW) if anything_hidden else ''
            count = conn.execute(
                'SELECT COUNT(DISTINCT c.show) + COUNT(CASE WHEN c.show IS NULL THEN 1 END) FROM m3u_channels c '
                'WHERE c.source_id = ? AND c.grp = ?' + visible, (source_id, name)).fetchone()[0]
        else:
            count = channel_count - hidden_here
        rows.append((name, count, group_kind))
    return rows


def m3u_groups(conn, source_id, include_hidden, kind=None):
    """Return [(name, visible_item_count)] in playlist order, optionally only one kind (live/vod/series)."""
    return [(name, count) for name, count, _kind in _group_rows(conn, source_id, include_hidden, kind)]


def m3u_kinds(conn, source_id, include_hidden):
    """Return [(kind, visible_group_count)] for the kinds that have visible groups, in live/vod/series order.

    Each level counts what is directly below it: a kind counts its groups, a group counts its items.
    """
    counts = dict(conn.execute(
        'SELECT kind, COUNT(*) FROM m3u_groups g WHERE g.source_id = ? AND ' + _GROUP_VISIBLE + ' GROUP BY kind',
        (source_id, int(include_hidden))).fetchall())
    return [(kind, counts[kind]) for kind in KINDS if counts.get(kind)]


_CHANNEL_COLUMNS = 'key, name, url, logo, grp, show, season, episode, tvg_id'


def _channel_dicts(rows):
    return [{'key': r[0], 'name': r[1], 'url': r[2], 'logo': r[3] or '', 'group': r[4],
             'show': r[5], 'season': r[6], 'episode': r[7], 'tvg_id': r[8] or ''} for r in rows]


def m3u_channels(conn, source_id, group, include_hidden):
    rows = conn.execute(
        'SELECT ' + _CHANNEL_COLUMNS + ' FROM m3u_channels c '
        'WHERE c.source_id = ? AND c.grp = ? AND (? OR ' + _NOT_HIDDEN_CHANNEL + ') '
        'ORDER BY c.position', (source_id, group, int(include_hidden))).fetchall()
    return _channel_dicts(rows)


def m3u_channel_by_key(conn, source_id, key):
    row = conn.execute('SELECT ' + _CHANNEL_COLUMNS + ' FROM m3u_channels WHERE source_id = ? AND key = ? LIMIT 1',
                       (source_id, key)).fetchone()
    return _channel_dicts([row])[0] if row else None


def m3u_group_kind(conn, source_id, group):
    row = conn.execute('SELECT kind FROM m3u_groups WHERE source_id = ? AND name = ?',
                       (source_id, group)).fetchone()
    return row[0] if row else None


def m3u_shows(conn, source_id, group, include_hidden):
    """Series of a group as [(show, episode_count, logo)], in order of first appearance."""
    return conn.execute(
        'SELECT show, COUNT(*), (SELECT c2.logo FROM m3u_channels c2 WHERE c2.source_id = c.source_id '
        'AND c2.grp = c.grp AND c2.show = c.show ORDER BY c2.position LIMIT 1) '
        'FROM m3u_channels c WHERE c.source_id = ? AND c.grp = ? AND c.show IS NOT NULL '
        'AND (? OR (' + _NOT_HIDDEN_CHANNEL + ' AND ' + _NOT_HIDDEN_SHOW + ')) '
        'GROUP BY c.show ORDER BY MIN(c.position)',
        (source_id, group, int(include_hidden))).fetchall()


def m3u_episodes(conn, source_id, group, show, include_hidden):
    """Episodes of one series, ordered by season and episode; show=None gives the group's loose items."""
    if show is None:
        condition, args = 'c.show IS NULL', (source_id, group)
    else:
        condition, args = 'c.show = ?', (source_id, group, show)
    rows = conn.execute(
        'SELECT ' + _CHANNEL_COLUMNS + ' FROM m3u_channels c '
        'WHERE c.source_id = ? AND c.grp = ? AND ' + condition + ' AND (? OR ' + _NOT_HIDDEN_CHANNEL + ') '
        'ORDER BY c.season, c.episode, c.position', args + (int(include_hidden),)).fetchall()
    return _channel_dicts(rows)


def m3u_search(conn, source_id, term, include_hidden):
    needle = (term or '').strip().lower()
    if not needle:
        return []
    rows = conn.execute(
        'SELECT ' + _CHANNEL_COLUMNS + ' FROM m3u_channels c '
        'WHERE c.source_id = ? '
        'AND (instr(pylower(c.name), ?) > 0 OR instr(pylower(c.grp), ?) > 0) '
        'AND (? OR (' + _NOT_HIDDEN_GROUP + ' AND ' + _NOT_HIDDEN_CHANNEL + ' AND ' + _NOT_HIDDEN_SHOW + ')) '
        'ORDER BY c.position', (source_id, needle, needle, int(include_hidden))).fetchall()
    return _channel_dicts(rows)


# ----------------------------------------------------------- hidden items
def hide_group(conn, source_id, group):
    conn.execute('INSERT OR IGNORE INTO hidden_groups (source_id, name) VALUES (?, ?)', (source_id, group))


def unhide_group(conn, source_id, group):
    conn.execute('DELETE FROM hidden_groups WHERE source_id = ? AND name = ?', (source_id, group))


def hide_channel(conn, source_id, key, label):
    conn.execute('INSERT OR IGNORE INTO hidden_channels (source_id, key, label) VALUES (?, ?, ?)',
                 (source_id, key, label))


def unhide_channel(conn, source_id, key):
    conn.execute('DELETE FROM hidden_channels WHERE source_id = ? AND key = ?', (source_id, key))


def list_hidden_groups(conn):
    return conn.execute('SELECT source_id, name FROM hidden_groups ORDER BY source_id, name').fetchall()


def list_hidden_channels(conn):
    return conn.execute(
        'SELECT source_id, key, label FROM hidden_channels ORDER BY source_id, label').fetchall()


def clear_hidden_for_source(conn, source_id):
    conn.execute('DELETE FROM hidden_groups WHERE source_id = ?', (source_id,))
    conn.execute('DELETE FROM hidden_channels WHERE source_id = ?', (source_id,))
