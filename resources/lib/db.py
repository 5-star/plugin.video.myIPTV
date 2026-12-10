# -*- coding: utf-8 -*-
"""The add-on's database: services, lists, hidden items, recordings and what is cached from the services.

One schema, the MyIPTV site's (plus Recordings), in one of two places chosen in the settings:
  * Local: an SQLite file on this Kodi, created and kept equal to the schema below by the add-on itself;
  * MySQL: the site's database, shared with it and with other Kodis (tables created on the server by the site's
    scripts; the add-on never changes them). Nothing local is used then, and nothing of MySQL in Local.
The SQL is written once: '?' parameters, INSERT OR IGNORE, `Key`/`Show` quoted with backticks (SQLite accepts them),
and two markers that are comments in SQLite: /*BIN*/ (exact, case-sensitive comparison in MySQL, whose texts are
utf8mb4_unicode_ci) and /*LOCK*/ (FOR UPDATE). Hidden keys (utf8mb4_bin) are matched in Python, never joined with
the case-insensitive columns. Texts are cut to the column sizes, as the site does.
"""
import contextlib
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter

import xbmc
import xbmcaddon
import xbmcgui

import m3u_parser
import storage

_DB_NAME = 'myiptv.db'
LOCAL_DB = _DB_NAME  # the Local database's file, in the add-on's data folder
_CHUNK = 500

KINDS = ('live', 'vod', 'series')
# Xtream-generated M3U lists put movies under /movie/ and episodes under /series/.
_KIND_RE = re.compile(r'^[a-z]+://[^/]+/(movie|series)/', re.IGNORECASE)
# Stream id at the end of Xtream live URLs: .../user/pass/123, .../live/user/pass/123.ts
STREAM_ID_RE = re.compile(r'/(\d+)(?:\.\w+)?(?:[?#].*)?$')


class DatabaseUnavailable(Exception):
    """The MySQL database chosen in the settings cannot be reached."""


def url_kind(url):
    match = _KIND_RE.match(url or '')
    if not match:
        return 'live'
    return 'vod' if match.group(1).lower() == 'movie' else 'series'


def show_key(group, show):
    """The hidden-items key of an M3U series (the same series in another group is a different entry)."""
    return 'show:{0}|{1}'.format(group, show)


def _cut(value, size):
    return ('' if value is None else str(value))[:size]


def _chunks(items):
    items = list(items)
    for start in range(0, len(items), _CHUNK):
        yield items[start:start + _CHUNK]


def _marks(count):
    return ','.join('?' * count)


# ------------------------------------------------------------------ schema
# (table, [(column, type)], primary key, [(index name, columns)]); the types are MySQL's (the site's), SQLite gets
# TEXT/INTEGER. Local indexes not in the site keep the local lists quick; they do not change tables or fields.
_SCHEMA = (
    ('Sources', [('Id', 'varchar(32) NOT NULL'), ('Position', 'int NOT NULL'), ('Type', 'varchar(10) NOT NULL'),
                 ('Name', 'varchar(200) NOT NULL'), ('Url', 'varchar(2000) NOT NULL'), ('Epg', 'varchar(2000) NULL'),
                 ('Username', 'varchar(200) NULL'), ('Password', 'varchar(200) NULL')], 'Id', []),
    ('Playlists', [('Id', 'varchar(32) NOT NULL'), ('Position', 'int NOT NULL'), ('Name', 'varchar(200) NOT NULL')],
     'Id', []),
    ('PlaylistChannels', [('PlaylistId', 'varchar(32) NOT NULL'), ('Key', 'varchar(400) NOT NULL'),
                          ('Position', 'int NOT NULL'), ('Name', 'varchar(500) NOT NULL'),
                          ('Url', 'varchar(2000) NOT NULL'), ('Logo', 'varchar(2000) NOT NULL'),
                          ('GroupName', 'varchar(500) NOT NULL'), ('SourceId', 'varchar(32) NOT NULL')],
     'PlaylistId, `Key`', []),
    ('HiddenGroups', [('SourceId', 'varchar(32) NOT NULL'), ('Name', 'varchar(400) NOT NULL')], 'SourceId, Name', []),
    ('HiddenChannels', [('SourceId', 'varchar(32) NOT NULL'), ('Key', 'varchar(400) NOT NULL'),
                        ('Label', 'varchar(1000) NOT NULL')], 'SourceId, `Key`', []),
    ('ShowingHidden', [('SourceId', 'varchar(32) NOT NULL')], 'SourceId', []),
    ('Settings', [('Id', 'int NOT NULL'), ('StreamExt', 'varchar(10) NOT NULL'), ('M3uRefreshDays', 'int NOT NULL')],
     'Id', []),
    ('M3uMeta', [('SourceId', 'varchar(32) NOT NULL'), ('LoadedAt', 'bigint NOT NULL'), ('Hash', 'varchar(64) NULL')],
     'SourceId', []),
    ('M3uChannels', [('SourceId', 'varchar(32) NOT NULL'), ('Position', 'int NOT NULL'), ('Key', 'varchar(64) NOT NULL'),
                     ('Name', 'varchar(1000) NOT NULL'), ('Url', 'varchar(2000) NOT NULL'),
                     ('Logo', 'varchar(2000) NOT NULL'), ('GroupName', 'varchar(500) NOT NULL'),
                     ('TvgId', 'varchar(300) NOT NULL'), ('Kind', 'varchar(10) NOT NULL'), ('Show', 'varchar(1000) NULL'),
                     ('Season', 'int NULL'), ('Episode', 'int NULL')], 'SourceId, Position',
     [('IX_M3uChannels_Group', 'SourceId, GroupName, Position'), ('IX_M3uChannels_Key', 'SourceId, `Key`')]),
    ('LiveInfo', [('SourceId', 'varchar(32) NOT NULL'), ('CheckedAt', 'bigint NULL')], 'SourceId', []),
    ('ArchiveChannels', [('SourceId', 'varchar(32) NOT NULL'), ('Position', 'int NOT NULL'),
                         ('StreamId', 'varchar(20) NOT NULL'), ('Days', 'int NOT NULL'), ('Name', 'varchar(500) NOT NULL'),
                         ('Logo', 'varchar(2000) NOT NULL'), ('GroupName', 'varchar(500) NOT NULL'),
                         ('HideKey', 'varchar(64) NOT NULL')], 'SourceId, Position', []),
    ('EpgProgrammes', [('SourceId', 'varchar(32) NOT NULL'), ('EpgId', 'varchar(300) NOT NULL'),
                       ('Start', 'bigint NOT NULL'), ('Stop', 'bigint NOT NULL'), ('Title', 'varchar(500) NOT NULL'),
                       ('Description', 'varchar(1100) NULL')], None,
     [('IX_EpgProgrammes', 'SourceId, EpgId, Start')]),
    ('XtreamEpg', [('SourceId', 'varchar(32) NOT NULL'), ('StreamId', 'varchar(20) NOT NULL'),
                   ('EpgId', 'varchar(300) NOT NULL')], 'SourceId, StreamId', []),
    ('XtreamMeta', [('SourceId', 'varchar(32) NOT NULL'), ('CheckedAt', 'bigint NOT NULL')], 'SourceId', []),
    ('XtreamCategories', [('SourceId', 'varchar(32) NOT NULL'), ('Kind', 'varchar(10) NOT NULL'),
                          ('Position', 'int NOT NULL'), ('CategoryId', 'varchar(20) NOT NULL'),
                          ('Name', 'varchar(300) NOT NULL')], 'SourceId, Kind, Position', []),
    ('XtreamItems', [('SourceId', 'varchar(32) NOT NULL'), ('Kind', 'varchar(10) NOT NULL'),
                     ('ItemId', 'varchar(20) NOT NULL'), ('CategoryId', 'varchar(20) NOT NULL')],
     'SourceId, Kind, ItemId', []),
    ('XtreamSeries', [('SourceId', 'varchar(32) NOT NULL'), ('SeriesId', 'varchar(20) NOT NULL'),
                      ('Name', 'varchar(500) NOT NULL'), ('Cover', 'varchar(2000) NOT NULL'),
                      ('CategoryId', 'varchar(20) NOT NULL')], 'SourceId, SeriesId', []),
    ('XtreamNames', [('SourceId', 'varchar(32) NOT NULL'), ('Kind', 'varchar(10) NOT NULL'),
                     ('ItemId', 'varchar(20) NOT NULL'), ('Position', 'int NOT NULL'), ('Name', 'varchar(1000) NOT NULL'),
                     ('Logo', 'varchar(2000) NOT NULL'), ('Ext', 'varchar(10) NOT NULL'), ('Archive', 'smallint NOT NULL'),
                     ('EpgId', 'varchar(300) NOT NULL'), ('CategoryId', 'varchar(20) NOT NULL')],
     'SourceId, Kind, ItemId', [('IX_XtreamNames_Category', 'SourceId, Kind, CategoryId, Position')]),
    ('XtreamNamesMeta', [('SourceId', 'varchar(32) NOT NULL'), ('CheckedAt', 'bigint NOT NULL')], 'SourceId', []),
    # Not in the site: each Kodi's recordings (Device = this Kodi's id, so only its own service runs them)
    ('Recordings', [('Id', 'bigint NOT NULL AUTO_INCREMENT'), ('Device', 'varchar(32) NOT NULL'),
                    ('Kind', 'varchar(10) NOT NULL'), ('Name', 'varchar(500) NOT NULL'), ('Title', 'varchar(500) NOT NULL'),
                    ('Url', 'varchar(2000) NOT NULL'), ('Logo', 'varchar(2000) NOT NULL'), ('StartAt', 'bigint NOT NULL'),
                    ('EndAt', 'bigint NOT NULL'), ('Status', 'varchar(20) NOT NULL'), ('Dest', 'varchar(2000) NULL'),
                    ('Bytes', 'bigint NOT NULL'), ('Error', 'varchar(500) NULL'), ('CreatedAt', 'bigint NOT NULL')],
     'Id', [('IX_Recordings_Device', 'Device, Status')]),
)


def _sqlite_table_sql(name, columns, primary):
    parts, auto = [], False
    for column, kind in columns:
        if 'AUTO_INCREMENT' in kind:
            auto = True
            parts.append('`{0}` INTEGER PRIMARY KEY AUTOINCREMENT'.format(column))
            continue
        sqlite_kind = 'INTEGER' if kind.split('(')[0].split()[0] in ('int', 'smallint', 'bigint') else 'TEXT'
        parts.append('`{0}` {1}{2}'.format(column, sqlite_kind, ' NOT NULL' if 'NOT NULL' in kind else ''))
    if primary and not auto:
        parts.append('PRIMARY KEY ({0})'.format(primary))
    return 'CREATE TABLE {0} ({1})'.format(name, ', '.join(parts))


# ------------------------------------------------------------------ connections
_state = threading.local()
_local_ready = False
_warned = False


def mysql_settings():
    """{host, port, user, password, database} when the add-on is set to use MySQL, else None."""
    addon = xbmcaddon.Addon()
    if addon.getSetting('db_backend') != '1':  # 0 local, 1 MySQL
        return None
    try:
        port = int(addon.getSetting('mysql_port') or 3306)
    except ValueError:
        port = 3306
    return {'host': addon.getSetting('mysql_host').strip(), 'port': port,
            'user': addon.getSetting('mysql_user').strip(), 'password': addon.getSetting('mysql_password'),
            'database': addon.getSetting('mysql_database').strip() or 'myiptv'}


def device_id():
    """This Kodi's id (for its recordings), made once and kept in the settings."""
    cached = getattr(_state, 'device', None)
    if cached:
        return cached
    addon = xbmcaddon.Addon()
    value = addon.getSetting('device_id')
    if not value:
        value = uuid.uuid4().hex
        addon.setSetting('device_id', value)
    _state.device = value
    return value


def _tls_context():
    """TLS whenever the server offers it: the password does not travel in clear, and MySQL 8/9 accounts
    (caching_sha2_password) can log in without the cryptography package Kodi does not have. Servers on a home
    network use self-signed certificates, so the certificate is not checked."""
    try:
        import ssl
    except ImportError:
        return None
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _mysql_open(settings, timeout=5):
    import pymysql  # only loaded when MySQL is used
    return pymysql.connect(host=settings['host'], port=settings['port'], user=settings['user'],
                           password=settings['password'], database=settings['database'], charset='utf8mb4',
                           connect_timeout=timeout, read_timeout=300, write_timeout=300, autocommit=False,
                           init_command="SET SESSION sql_mode = 'NO_ENGINE_SUBSTITUTION'", ssl=_tls_context())


class _MySQL(object):
    """A MySQL connection with the sqlite3.Connection calls used here; it translates the few SQLite-only words."""
    _sql = {}

    def __init__(self, raw):
        self._raw = raw

    @classmethod
    def translate(cls, sql):
        if sql not in cls._sql:
            cls._sql[sql] = (sql.replace('INSERT OR IGNORE', 'INSERT IGNORE').replace('/*BIN*/', 'COLLATE utf8mb4_bin')
                             .replace('/*LOCK*/', 'FOR UPDATE').replace('?', '%s'))
        return cls._sql[sql]

    def _cursor(self):
        cursor = self._raw.cursor()
        rows = cursor.fetchall
        cursor.fetchall = lambda: list(rows())  # a list, like sqlite3 (pymysql gives a tuple)
        return cursor

    def execute(self, sql, params=()):
        cursor = self._cursor()
        cursor.execute(self.translate(sql), tuple(params) if params else None)
        return cursor

    def executemany(self, sql, rows):
        cursor = self._cursor()
        rows = [tuple(row) for row in rows]
        if rows:
            cursor.executemany(self.translate(sql), rows)
        return cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self._raw.commit()
        else:
            self._raw.rollback()
        return False

    def close(self):  # kept open for the next session of this thread
        pass


def _connect_mysql(settings):
    if time.time() < getattr(_state, 'retry_at', 0):
        raise DatabaseUnavailable('MySQL')
    cached = getattr(_state, 'conn', None)
    if cached is not None and getattr(_state, 'settings', None) == settings:
        try:
            cached.ping(reconnect=True)
            return _MySQL(cached)
        except Exception:
            _state.conn = None
    try:
        raw = _mysql_open(settings)
    except Exception as exc:
        _mysql_failed(exc)
        raise DatabaseUnavailable(str(exc))
    _state.conn, _state.settings = raw, settings
    return _MySQL(raw)


def _mysql_failed(exc):
    """Log it and tell the user once per run; a minute passes before trying again (no wait on every session)."""
    global _warned
    _state.retry_at = time.time() + 60
    xbmc.log('myIPTV: MySQL database not available: {0!r}'.format(exc), xbmc.LOGERROR)
    if not _warned:
        _warned = True
        xbmcgui.Dialog().notification('myIPTV', xbmcaddon.Addon().getLocalizedString(30425),
                                      xbmcgui.NOTIFICATION_ERROR, 6000)


def _connect_sqlite():
    global _local_ready
    conn = sqlite3.connect(os.path.join(storage.profile_path(), _DB_NAME), timeout=10)
    conn.create_function('LOWER', 1, lambda value: None if value is None else value.lower())  # SQLite's: ASCII only
    if not _local_ready:
        _sync_local_schema(conn)
        _migrate_old_local(conn)
        _local_ready = True
    return conn


def _connect():
    settings = mysql_settings()
    return _connect_mysql(settings) if settings else _connect_sqlite()


@contextlib.contextmanager
def session():
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def mysql_check(settings):
    """Connect with the given settings and check the tables; None when fine, else the problem as text."""
    try:
        raw = _mysql_open(settings, timeout=8)
    except Exception as exc:
        return str(exc)
    try:
        cursor = raw.cursor()
        cursor.execute('SHOW TABLES')
        present = {row[0].lower() for row in cursor.fetchall()}
        missing = [name for name, _c, _p, _i in _SCHEMA if name.lower() not in present]
        return ('missing tables: ' + ', '.join(missing)) if missing else None
    finally:
        raw.close()


# ------------------------------------------------------------------ the local database
# Tables of versions before 1.20 (SQLite names ignore case: the old "recordings" is renamed before the new
# Recordings is made).
_OLD_TABLES = ('meta', 'm3u_meta', 'm3u_groups', 'm3u_channels', 'archive_streams', 'epg_programmes', 'epg_ids',
               'epg_map', 'xtream_categories', 'xtream_items', 'xtream_series', 'xtream_names', 'xtream_epg',
               'hidden_groups', 'hidden_channels', 'old_recordings')


def _table_columns(conn, table):
    return [row[1] for row in conn.execute('PRAGMA table_info(`{0}`)'.format(table))]


def _sync_local_schema(conn):
    """Create what is missing and rebuild any table whose columns differ from the schema (keeping the columns both
    have), so the local file always matches it."""
    with conn:
        if 'start_ts' in _table_columns(conn, 'recordings'):
            conn.execute('ALTER TABLE recordings RENAME TO old_recordings')
        existing = {row[0].lower(): row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for name, columns, primary, indexes in _SCHEMA:
            wanted = [c for c, _k in columns]
            current = existing.get(name.lower())
            if current is None:
                conn.execute(_sqlite_table_sql(name, columns, primary))
            else:
                have = _table_columns(conn, current)
                if have != wanted:
                    xbmc.log('myIPTV: local table {0} rebuilt to match the schema'.format(name), xbmc.LOGINFO)
                    # columns both have are kept; a new required one gets 0 / '' so no row is lost
                    kept = [(c, k) for c, k in columns if c in have or ('NOT NULL' in k and 'AUTO_INCREMENT' not in k)]
                    targets = ', '.join('`{0}`'.format(c) for c, _k in kept)
                    values = ', '.join('`{0}`'.format(c) if c in have else ('0' if 'int' in k.split('(')[0] else "''")
                                       for c, k in kept)
                    conn.execute('ALTER TABLE `{0}` RENAME TO `{1}_rebuild`'.format(current, name))
                    conn.execute(_sqlite_table_sql(name, columns, primary))
                    if any(c in have for c, _k in kept):
                        conn.execute('INSERT OR IGNORE INTO {0} ({1}) SELECT {2} FROM `{0}_rebuild`'.format(
                            name, targets, values))
                    conn.execute('DROP TABLE `{0}_rebuild`'.format(name))
            for index, index_columns in indexes:
                conn.execute('CREATE INDEX IF NOT EXISTS {0} ON {1} ({2})'.format(index, name, index_columns))
        conn.execute("INSERT OR IGNORE INTO Settings (Id, StreamExt, M3uRefreshDays) VALUES (1, 'm3u8', 1)")


def _migrate_old_local(conn):
    """Once: bring what the user made in older versions (hidden items, recordings, the JSON files of services, lists
    and "show hidden") into the tables; caches are not kept, they are downloaded again."""
    old = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} & set(_OLD_TABLES)
    files = [n for n in ('sources.json', 'playlists.json', 'hidden_flag.json', 'hidden.json')
             if os.path.exists(os.path.join(storage.profile_path(), n))]
    if not old and not files:
        return
    with conn:
        if 'hidden_groups' in old:
            for source_id, name in conn.execute('SELECT source_id, name FROM hidden_groups').fetchall():
                hide_group(conn, source_id, name)
        if 'hidden_channels' in old:
            for source_id, key, label in conn.execute('SELECT source_id, key, label FROM hidden_channels').fetchall():
                hide_channel(conn, source_id, key, label)
        if 'old_recordings' in old:
            device = device_id()
            for r in conn.execute('SELECT kind, name, title, url, logo, start_ts, end_ts, status, dest, bytes, error, '
                                  'created FROM old_recordings ORDER BY id').fetchall():
                conn.execute('INSERT INTO Recordings (Device, Kind, Name, Title, Url, Logo, StartAt, EndAt, Status, Dest, '
                             'Bytes, Error, CreatedAt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                             (device, r[0], _cut(r[1], 500), _cut(r[2], 500), _cut(r[3], 2000), _cut(r[4], 2000),
                              r[5] or 0, r[6] or 0, r[7], r[8], r[9] or 0, r[10], r[11] or 0))
        legacy = storage.load_json('hidden.json', None) or {}
        for source_id, groups in legacy.get('groups', {}).items():
            for group in groups:
                hide_group(conn, source_id, group)
        for source_id, entries in legacy.get('channels', {}).items():
            for entry in entries:
                hide_channel(conn, source_id, entry.get('key'), entry.get('label', ''))
        for source in storage.load_json('sources.json', None) or []:
            if source.get('id'):
                _source_insert(conn, source['id'], source)
        for playlist in storage.load_json('playlists.json', None) or []:
            if playlist.get('id'):
                _playlist_insert(conn, playlist['id'], playlist.get('name', ''))
                playlist_add_channels(conn, playlist['id'], playlist.get('channels', []))
        for source_id in (storage.load_json('hidden_flag.json', None) or {}).get('sources', []):
            set_showing_hidden(conn, source_id, True)
        for table in old:
            conn.execute('DROP TABLE IF EXISTS {0}'.format(table))
    for name in files:  # now in the tables: the files go
        try:
            os.remove(os.path.join(storage.profile_path(), name))
        except OSError:
            pass
    if old:
        conn.execute('VACUUM')
    xbmc.log('myIPTV: local data moved to the new tables', xbmc.LOGINFO)


# ------------------------------------------------------------------ services, lists, "show hidden"
_SOURCE_FIELDS = (('type', 10), ('name', 200), ('url', 2000), ('epg', 2000), ('username', 200), ('password', 200))


def sources_all(conn):
    result = []
    for row in conn.execute('SELECT Id, Type, Name, Url, Epg, Username, Password FROM Sources ORDER BY Position').fetchall():
        source = {'id': row[0]}
        for (field, _size), value in zip(_SOURCE_FIELDS, row[1:]):
            if value is not None:
                source[field] = value
        result.append(source)
    return result


def _source_values(data):
    return [None if field in ('epg', 'username', 'password') and data.get(field) in (None, '')
            else _cut(data.get(field), size) for field, size in _SOURCE_FIELDS]


def _source_insert(conn, source_id, data):
    if conn.execute('SELECT 1 FROM Sources WHERE Id = ?', (source_id,)).fetchone():
        return False
    position = conn.execute('SELECT COALESCE(MAX(Position), 0) + 1 FROM Sources').fetchone()[0]
    conn.execute('INSERT INTO Sources (Id, Position, Type, Name, Url, Epg, Username, Password) '
                 'VALUES (?, ?, ?, ?, ?, ?, ?, ?)', [source_id, position] + _source_values(data))
    return True


def source_add(conn, data):
    data = dict(data)
    data['id'] = uuid.uuid4().hex
    _source_insert(conn, data['id'], data)
    return data


def source_update(conn, source_id, data):
    current = next((s for s in sources_all(conn) if s['id'] == source_id), None)
    if current is None:
        return None
    current.update(data)
    current['id'] = source_id
    conn.execute('UPDATE Sources SET Type = ?, Name = ?, Url = ?, Epg = ?, Username = ?, Password = ? WHERE Id = ?',
                 _source_values(current) + [source_id])
    return current


def source_delete(conn, source_id):
    conn.execute('DELETE FROM Sources WHERE Id = ?', (source_id,))


def playlists_all(conn):
    playlists = [{'id': r[0], 'name': r[1], 'channels': []}
                 for r in conn.execute('SELECT Id, Name FROM Playlists ORDER BY Position').fetchall()]
    by_id = {p['id']: p for p in playlists}
    for pid, key, name, url, logo, grp, source_id in conn.execute(
            'SELECT PlaylistId, `Key`, Name, Url, Logo, GroupName, SourceId FROM PlaylistChannels '
            'ORDER BY PlaylistId, Position').fetchall():
        if pid in by_id:
            by_id[pid]['channels'].append({'key': key, 'name': name, 'url': url, 'logo': logo, 'group': grp,
                                           'source_id': source_id})
    return playlists


def _playlist_insert(conn, playlist_id, name):
    if conn.execute('SELECT 1 FROM Playlists WHERE Id = ?', (playlist_id,)).fetchone():
        return False
    position = conn.execute('SELECT COALESCE(MAX(Position), 0) + 1 FROM Playlists').fetchone()[0]
    conn.execute('INSERT INTO Playlists (Id, Position, Name) VALUES (?, ?, ?)', (playlist_id, position, _cut(name, 200)))
    return True


def playlist_create(conn, name):
    playlist = {'id': uuid.uuid4().hex, 'name': name, 'channels': []}
    _playlist_insert(conn, playlist['id'], name)
    return playlist


def playlist_rename(conn, playlist_id, name):
    conn.execute('UPDATE Playlists SET Name = ? WHERE Id = ?', (_cut(name, 200), playlist_id))


def playlist_delete(conn, playlist_id):
    conn.execute('DELETE FROM PlaylistChannels WHERE PlaylistId = ?', (playlist_id,))
    conn.execute('DELETE FROM Playlists WHERE Id = ?', (playlist_id,))


def playlist_add_channels(conn, playlist_id, channels):
    """Add the channels not yet in the list, at the end; how many were added (None: no such list)."""
    if not conn.execute('SELECT 1 FROM Playlists WHERE Id = ? /*LOCK*/', (playlist_id,)).fetchone():
        return None
    known = {r[0] for r in conn.execute('SELECT `Key` FROM PlaylistChannels WHERE PlaylistId = ?',
                                        (playlist_id,)).fetchall()}
    position = conn.execute('SELECT COALESCE(MAX(Position), 0) FROM PlaylistChannels WHERE PlaylistId = ?',
                            (playlist_id,)).fetchone()[0]
    rows = []
    for channel in channels:
        key = _cut(channel.get('key'), 400)
        if not key or key in known:
            continue
        known.add(key)
        position += 1
        rows.append((playlist_id, key, position, _cut(channel.get('name'), 500), _cut(channel.get('url'), 2000),
                     _cut(channel.get('logo'), 2000), _cut(channel.get('group'), 500), _cut(channel.get('source_id'), 32)))
    conn.executemany('INSERT INTO PlaylistChannels (PlaylistId, `Key`, Position, Name, Url, Logo, GroupName, SourceId) '
                     'VALUES (?, ?, ?, ?, ?, ?, ?, ?)', rows)
    return len(rows)


def playlist_remove_channel(conn, playlist_id, key):
    conn.execute('DELETE FROM PlaylistChannels WHERE PlaylistId = ? AND `Key` = ?', (playlist_id, key))


def playlist_move_channel(conn, playlist_id, key, direction):
    """Swap a channel with its neighbour (-1 up, +1 down)."""
    order = conn.execute('SELECT `Key`, Position FROM PlaylistChannels WHERE PlaylistId = ? ORDER BY Position /*LOCK*/',
                         (playlist_id,)).fetchall()
    index = next((i for i, row in enumerate(order) if row[0] == key), None)
    if index is None or not 0 <= index + direction < len(order):
        return False
    target = order[index + direction]
    update = 'UPDATE PlaylistChannels SET Position = ? WHERE PlaylistId = ? AND `Key` = ?'
    conn.execute(update, (target[1], playlist_id, key))
    conn.execute(update, (order[index][1], playlist_id, target[0]))
    return True


def showing_hidden(conn):
    return {r[0] for r in conn.execute('SELECT SourceId FROM ShowingHidden').fetchall()}


def set_showing_hidden(conn, source_id, enabled):
    conn.execute('DELETE FROM ShowingHidden WHERE SourceId = ?', (source_id,))
    if enabled:
        conn.execute('INSERT INTO ShowingHidden (SourceId) VALUES (?)', (source_id,))


# ------------------------------------------------------------------ hidden items
def _hidden(conn, source_id):
    """(hidden group names, hidden item keys) of a service."""
    groups = {r[0] for r in conn.execute('SELECT Name FROM HiddenGroups WHERE SourceId = ?', (source_id,)).fetchall()}
    keys = {r[0] for r in conn.execute('SELECT `Key` FROM HiddenChannels WHERE SourceId = ?', (source_id,)).fetchall()}
    return groups, keys


def hide_group(conn, source_id, group):
    conn.execute('INSERT OR IGNORE INTO HiddenGroups (SourceId, Name) VALUES (?, ?)', (source_id, _cut(group, 400)))


def unhide_group(conn, source_id, group):
    conn.execute('DELETE FROM HiddenGroups WHERE SourceId = ? AND Name = ?', (source_id, group))


def hide_channel(conn, source_id, key, label):
    if key:
        conn.execute('INSERT OR IGNORE INTO HiddenChannels (SourceId, `Key`, Label) VALUES (?, ?, ?)',
                     (source_id, _cut(key, 400), _cut(label, 1000)))


def unhide_channel(conn, source_id, key):
    conn.execute('DELETE FROM HiddenChannels WHERE SourceId = ? AND `Key` = ?', (source_id, key))


def list_hidden_groups(conn):
    return conn.execute('SELECT SourceId, Name FROM HiddenGroups ORDER BY SourceId, Name').fetchall()


def list_hidden_channels(conn):
    return conn.execute('SELECT SourceId, `Key`, Label FROM HiddenChannels ORDER BY SourceId, Label').fetchall()


def clear_hidden_for_source(conn, source_id):
    for table in ('HiddenGroups', 'HiddenChannels', 'ShowingHidden'):
        conn.execute('DELETE FROM {0} WHERE SourceId = ?'.format(table), (source_id,))


# ------------------------------------------------------------------ recording server
# What myIPTV keeps about the recordings of the recording server lives in HiddenChannels, under two reserved
# service ids that no service can have (ids are hex), so it is in the chosen database like everything else and
# every Kodi on the same MySQL database sees it:
#   REC_HIDDEN: Key = recording id, taken off the list (the file stays on the server)
#   REC_MINE:   Key = recording id, Label = the hash of the channel it records (marks the channel as recording)
REC_HIDDEN = '~rec-hidden'
REC_MINE = '~rec-mine'


def rec_server_hidden(conn):
    return {r[0] for r in conn.execute('SELECT `Key` FROM HiddenChannels WHERE SourceId = ?', (REC_HIDDEN,)).fetchall()}


def rec_server_hide(conn, rec_id):
    hide_channel(conn, REC_HIDDEN, str(rec_id), '')


def rec_server_mine(conn):
    """{recording id: channel hash} of the live recordings myIPTV asked the server for."""
    return {r[0]: r[1] for r in conn.execute('SELECT `Key`, Label FROM HiddenChannels WHERE SourceId = ?',
                                             (REC_MINE,)).fetchall()}


def rec_server_mine_add(conn, rec_id, channel_hash):
    hide_channel(conn, REC_MINE, str(rec_id), channel_hash)


def rec_server_forget(conn, rec_id):
    """Drop what is kept about a recording the server no longer has (or no longer records)."""
    for source_id in (REC_HIDDEN, REC_MINE):
        unhide_channel(conn, source_id, str(rec_id))


# ------------------------------------------------------------------ M3U lists
_CHANNEL_COLUMNS = 'c.`Key`, c.Name, c.Url, c.Logo, c.GroupName, c.`Show`, c.Season, c.Episode, c.TvgId'


def _channel_dicts(rows):
    return [{'key': r[0], 'name': r[1], 'url': r[2], 'logo': r[3] or '', 'group': r[4],
             'show': r[5], 'season': r[6], 'episode': r[7], 'tvg_id': r[8] or ''} for r in rows]


def m3u_meta(conn, source_id):
    """(checked_at, content_hash) of a cached list, or None."""
    return conn.execute('SELECT LoadedAt, Hash FROM M3uMeta WHERE SourceId = ?', (source_id,)).fetchone()


def m3u_has_channels(conn, source_id):
    return conn.execute('SELECT 1 FROM M3uChannels WHERE SourceId = ? LIMIT 1', (source_id,)).fetchone() is not None


def m3u_touch(conn, source_id):
    """The list was checked again and found unchanged."""
    conn.execute('UPDATE M3uMeta SET LoadedAt = ? WHERE SourceId = ?', (int(time.time()), source_id))


def m3u_store(conn, source_id, channels, content_hash):
    """Replace the cached list (channels and meta, as the site does); returns (added, removed) channel counts."""
    old_keys = {r[0] for r in conn.execute('SELECT DISTINCT `Key` FROM M3uChannels WHERE SourceId = ?',
                                           (source_id,)).fetchall()}
    new_keys = {channel['key'] for channel in channels}
    rows = []
    for pos, channel in enumerate(channels):
        kind = url_kind(channel['url'])
        parsed = m3u_parser.parse_episode(channel['name']) if kind == 'series' else None
        show, season, episode = parsed if parsed else (None, None, None)
        rows.append((source_id, pos, channel['key'], _cut(channel['name'], 1000), _cut(channel['url'], 2000),
                     _cut(channel.get('logo'), 2000), _cut(channel.get('group') or 'Sem Grupo', 500),
                     _cut(channel.get('tvg_id'), 300), kind, _cut(show, 1000) if show else None, season, episode))
    conn.execute('DELETE FROM M3uChannels WHERE SourceId = ?', (source_id,))
    conn.execute('DELETE FROM M3uMeta WHERE SourceId = ?', (source_id,))
    for start in range(0, len(rows), 5000):
        conn.executemany('INSERT INTO M3uChannels (SourceId, Position, `Key`, Name, Url, Logo, GroupName, TvgId, Kind, '
                         '`Show`, Season, Episode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows[start:start + 5000])
    conn.execute('INSERT INTO M3uMeta (SourceId, LoadedAt, Hash) VALUES (?, ?, ?)',
                 (source_id, int(time.time()), content_hash))
    archive = []  # the catch-up channels the playlist declares; otherwise the ones asked of the panel stay
    for channel in channels:
        match = STREAM_ID_RE.search(channel['url'] or '')
        if channel.get('catchup_days') is None or url_kind(channel['url']) != 'live' or not match:
            continue
        days = channel['catchup_days']
        archive.append((match.group(1), int(days) if str(days).isdigit() else 0, channel['name'],
                        channel.get('logo', ''), channel.get('group') or 'Sem Grupo', channel['key']))
    if archive:
        archive_store(conn, source_id, archive)
    return len(new_keys - old_keys), len(old_keys - new_keys)


def m3u_clear(conn, source_id):
    """Everything cached for a service's list, catch-up and guide (its address changed or it was deleted)."""
    for table in ('M3uChannels', 'M3uMeta', 'LiveInfo', 'ArchiveChannels', 'EpgProgrammes', 'XtreamEpg'):
        conn.execute('DELETE FROM {0} WHERE SourceId = ?'.format(table), (source_id,))


def _group_index(conn, source_id):
    """[(name, item_count, kind)] of the list's groups in playlist order; a group's kind is its most common one."""
    groups = {}
    for name, kind, count, first in conn.execute(
            'SELECT GroupName, Kind, COUNT(*), MIN(Position) FROM M3uChannels WHERE SourceId = ? '
            'GROUP BY GroupName /*BIN*/, Kind', (source_id,)).fetchall():
        entry = groups.setdefault(name, [first, 0, []])
        entry[0] = min(entry[0], first)
        entry[1] += count
        entry[2].append((-count, first, kind))
    ordered = sorted(groups.items(), key=lambda item: item[1][0])
    return [(name, entry[1], min(entry[2])[2]) for name, entry in ordered]


def _hidden_in_list(conn, source_id, keys):
    """Counter of the hidden items per (group, series) of the cached list."""
    found = Counter()
    for chunk in _chunks(k for k in keys if not k.startswith(('show:', 'series:', 'live:', 'vod:'))):
        for grp, show in conn.execute('SELECT GroupName, `Show` FROM M3uChannels WHERE SourceId = ? AND `Key` IN ('
                                      + _marks(len(chunk)) + ')', [source_id] + chunk).fetchall():
            found[(grp, show)] += 1
    return found


def _group_rows(conn, source_id, include_hidden, kind=None):
    """[(name, visible item count, kind)]; a series group counts its visible series plus its loose items."""
    hidden_groups, keys = (set(), set()) if include_hidden else _hidden(conn, source_id)
    chosen = [g for g in _group_index(conn, source_id) if (kind is None or g[2] == kind) and g[0] not in hidden_groups]
    hidden_items = _hidden_in_list(conn, source_id, keys) if keys else Counter()
    hidden_per_group = Counter()
    for (grp, _show), count in hidden_items.items():
        hidden_per_group[grp] += count
    series_counts = {}
    if any(g[2] == 'series' for g in chosen):
        for grp, show, count in conn.execute(
                'SELECT GroupName, `Show`, COUNT(*) FROM M3uChannels WHERE SourceId = ? '
                'GROUP BY GroupName /*BIN*/, `Show` /*BIN*/', (source_id,)).fetchall():
            visible = count - hidden_items.get((grp, show), 0)
            if show is None:
                series_counts[grp] = series_counts.get(grp, 0) + visible
            elif visible > 0 and show_key(grp, show) not in keys:
                series_counts[grp] = series_counts.get(grp, 0) + 1
    return [(name, series_counts.get(name, 0) if group_kind == 'series' else count - hidden_per_group[name], group_kind)
            for name, count, group_kind in chosen]


def m3u_groups(conn, source_id, include_hidden, kind=None):
    """[(name, visible item count)] in playlist order, optionally of one kind (live/vod/series)."""
    return [(name, count) for name, count, _kind in _group_rows(conn, source_id, include_hidden, kind)]


def m3u_kinds(conn, source_id, include_hidden):
    """[(kind, visible group count)] for the kinds that have visible groups, in live/vod/series order."""
    hidden_groups = set() if include_hidden else _hidden(conn, source_id)[0]
    counts = Counter(kind for name, _count, kind in _group_index(conn, source_id) if name not in hidden_groups)
    return [(kind, counts[kind]) for kind in KINDS if counts.get(kind)]


def _channels(conn, where, params, order='c.Position'):
    return _channel_dicts(conn.execute('SELECT ' + _CHANNEL_COLUMNS + ' FROM M3uChannels c WHERE ' + where
                                       + ' ORDER BY ' + order, params).fetchall())


def m3u_channels(conn, source_id, group, include_hidden):
    channels = _channels(conn, 'c.SourceId = ? AND c.GroupName = ? /*BIN*/', (source_id, group))
    if include_hidden:
        return channels
    keys = _hidden(conn, source_id)[1]
    return [c for c in channels if c['key'] not in keys]


def m3u_channel_by_key(conn, source_id, key):
    found = _channels(conn, 'c.SourceId = ? AND c.`Key` = ?', (source_id, key), 'c.Position LIMIT 1')
    return found[0] if found else None


def m3u_group_kind(conn, source_id, group):
    return next((kind for name, _count, kind in _group_index(conn, source_id) if name == group), None)


def m3u_shows(conn, source_id, group, include_hidden):
    """Series of a group as [(show, episode_count, logo)], in order of first appearance (logo of the first episode)."""
    keys = set() if include_hidden else _hidden(conn, source_id)[1]
    counts, logos = {}, {}
    for key, show, logo in conn.execute('SELECT `Key`, `Show`, Logo FROM M3uChannels WHERE SourceId = ? '
                                        'AND GroupName = ? /*BIN*/ AND `Show` IS NOT NULL ORDER BY Position',
                                        (source_id, group)).fetchall():
        logos.setdefault(show, logo)
        if key not in keys and show_key(group, show) not in keys:
            counts[show] = counts.get(show, 0) + 1
    return [(show, count, logos[show]) for show, count in counts.items()]


def m3u_episodes(conn, source_id, group, show, include_hidden):
    """Episodes of one series by season and episode; show=None gives the group's loose items."""
    if show is None:
        where, params = 'c.SourceId = ? AND c.GroupName = ? /*BIN*/ AND c.`Show` IS NULL', (source_id, group)
    else:
        where, params = 'c.SourceId = ? AND c.GroupName = ? /*BIN*/ AND c.`Show` = ? /*BIN*/', (source_id, group, show)
    channels = _channels(conn, where, params, 'c.Season, c.Episode, c.Position')
    if include_hidden:
        return channels
    keys = _hidden(conn, source_id)[1]
    return [c for c in channels if c['key'] not in keys]


def m3u_search(conn, source_id, term, include_hidden):
    needle = (term or '').strip().lower()
    if not needle:
        return []
    channels = _channels(conn, 'c.SourceId = ? AND (INSTR(LOWER(c.Name) /*BIN*/, ?) > 0 '
                               'OR INSTR(LOWER(c.GroupName) /*BIN*/, ?) > 0)', (source_id, needle, needle))
    if include_hidden:
        return channels
    groups, keys = _hidden(conn, source_id)
    return [c for c in channels if c['group'] not in groups and c['key'] not in keys
            and not (c['show'] and show_key(c['group'], c['show']) in keys)]


def m3u_live_channels_by_stream(conn, source_id):
    """stream id -> (key, name, logo, group) for the live channels of a cached list."""
    result = {}
    for key, name, logo, grp, url in conn.execute("SELECT `Key`, Name, Logo, GroupName, Url FROM M3uChannels "
                                                  "WHERE SourceId = ? AND Kind = 'live' ORDER BY Position",
                                                  (source_id,)).fetchall():
        match = STREAM_ID_RE.search(url)
        if match and match.group(1) not in result:
            result[match.group(1)] = (key, name, logo or '', grp)
    return result


# ------------------------------------------------------------------ catch-up
def archive_store(conn, source_id, entries, mark_checked=True):
    """Replace the catch-up channels: (stream_id, days, name, logo, group, hide_key) in display order.
    LiveInfo.CheckedAt (the time of the site's catch-up and guide check) is left to the site; mark_checked is kept
    for the callers and only records that the panel was asked."""
    rows, seen = [], set()
    for stream_id, days, name, logo, grp, hide_key in entries:
        stream_id = _cut(stream_id, 20)
        if stream_id in seen:
            continue
        seen.add(stream_id)
        rows.append((source_id, len(rows) + 1, stream_id, int(days or 0), _cut(name, 500), _cut(logo, 2000),
                     _cut(grp, 500), _cut(hide_key, 64)))
    conn.execute('DELETE FROM ArchiveChannels WHERE SourceId = ?', (source_id,))
    conn.executemany('INSERT INTO ArchiveChannels (SourceId, Position, StreamId, Days, Name, Logo, GroupName, HideKey) '
                     'VALUES (?, ?, ?, ?, ?, ?, ?, ?)', rows)


def archive_streams(conn, source_id):
    """{stream_id: days} of a service's catch-up channels."""
    return dict(conn.execute('SELECT StreamId, Days FROM ArchiveChannels WHERE SourceId = ?', (source_id,)).fetchall())


def archive_channels(conn, source_id):
    return [{'stream_id': r[0], 'days': r[1] or 0, 'name': r[2] or '', 'logo': r[3] or '', 'group': r[4] or '',
             'hide_key': r[5] or ''}
            for r in conn.execute('SELECT StreamId, Days, Name, Logo, GroupName, HideKey FROM ArchiveChannels '
                                  'WHERE SourceId = ? ORDER BY Position', (source_id,)).fetchall()]


def archive_api_checked(conn, source_id):
    """True when the catch-up channels were already asked of the panel (a LiveInfo row, the site's or ours)."""
    return conn.execute('SELECT 1 FROM LiveInfo WHERE SourceId = ?', (source_id,)).fetchone() is not None


def archive_api_mark(conn, source_id):
    # CheckedAt NULL: for the site, its guide refresh is still due
    conn.execute('INSERT OR IGNORE INTO LiveInfo (SourceId, CheckedAt) VALUES (?, NULL)', (source_id,))


def archive_api_forget(conn, source_id):
    """Ask the panel again next time (the list changed)."""
    conn.execute('DELETE FROM LiveInfo WHERE SourceId = ? AND CheckedAt IS NULL', (source_id,))


# ------------------------------------------------------------------ Xtream index
# Categories, item/category pairs and series, plus the names index (search, category listings); the names are used
# while XtreamNamesMeta.CheckedAt equals XtreamMeta.CheckedAt (the same refresh), as on the site.
def xtream_counts_checked_at(conn, source_id):
    """When the service's index was built; None when missing or without its names."""
    row = conn.execute('SELECT m.CheckedAt FROM XtreamMeta m JOIN XtreamNamesMeta n ON n.SourceId = m.SourceId '
                       'AND n.CheckedAt = m.CheckedAt WHERE m.SourceId = ?', (source_id,)).fetchone()
    return int(row[0]) if row else None


def xtream_clear(conn, source_id):
    for table in ('XtreamCategories', 'XtreamItems', 'XtreamSeries', 'XtreamNames', 'XtreamMeta', 'XtreamNamesMeta'):
        conn.execute('DELETE FROM {0} WHERE SourceId = ?'.format(table), (source_id,))


def xtream_begin(conn, source_id, categories):
    """Start a new index: drops the old one and stores the categories {kind: [(id, name)]} in the panel's order."""
    xtream_clear(conn, source_id)
    rows = []
    for kind, entries in categories.items():
        for position, (category_id, name) in enumerate(entries, 1):
            rows.append((source_id, kind, position, _cut(category_id, 20), _cut(name, 300)))
    conn.executemany('INSERT OR IGNORE INTO XtreamCategories (SourceId, Kind, Position, CategoryId, Name) '
                     'VALUES (?, ?, ?, ?, ?)', rows)


def xtream_add(conn, source_id, kind, rows):
    """rows: [(item_id, category_id, name, logo, ext, archive, epg)] in the panel's order, added in parts."""
    rows = [r for r in rows if 0 < len(r[0] or '') <= 20]
    position = conn.execute('SELECT COALESCE(MAX(Position), 0) FROM XtreamNames WHERE SourceId = ? AND Kind = ?',
                            (source_id, kind)).fetchone()[0]
    conn.executemany('INSERT OR IGNORE INTO XtreamItems (SourceId, Kind, ItemId, CategoryId) VALUES (?, ?, ?, ?)',
                     [(source_id, kind, r[0], _cut(r[1], 20)) for r in rows])
    conn.executemany('INSERT OR IGNORE INTO XtreamNames (SourceId, Kind, ItemId, Position, Name, Logo, Ext, Archive, '
                     'EpgId, CategoryId) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                     [(source_id, kind, r[0], position + i, _cut(r[2], 1000), _cut(r[3], 2000), _cut(r[4], 10),
                       1 if r[5] in (1, '1', True) else 0, _epg_id(r[6]), _cut(r[1], 20))
                      for i, r in enumerate(rows, 1)])


def _epg_id(value):
    value = (value or '').strip()
    return '' if len(value) > 300 else value


def xtream_add_series(conn, source_id, rows):
    """rows: [(series_id, name, cover, category_id)]."""
    conn.executemany('INSERT OR IGNORE INTO XtreamSeries (SourceId, SeriesId, Name, Cover, CategoryId) '
                     'VALUES (?, ?, ?, ?, ?)',
                     [(source_id, r[0], _cut(r[1], 500), _cut(r[2], 2000), _cut(r[3], 20)) for r in rows
                      if 0 < len(r[0] or '') <= 20])


def xtream_finish(conn, source_id):
    now = int(time.time())
    conn.execute('REPLACE INTO XtreamMeta (SourceId, CheckedAt) VALUES (?, ?)', (source_id, now))
    conn.execute('REPLACE INTO XtreamNamesMeta (SourceId, CheckedAt) VALUES (?, ?)', (source_id, now))


def xtream_category_list(conn, source_id, kind):
    """[(category_id, name)] of a kind, in the panel's order."""
    return conn.execute('SELECT CategoryId, Name FROM XtreamCategories WHERE SourceId = ? AND Kind = ? ORDER BY Position',
                        (source_id, kind)).fetchall()


def _category_names(conn, source_id):
    return {(kind, cid): name for kind, cid, name in conn.execute(
        'SELECT Kind, CategoryId, Name FROM XtreamCategories WHERE SourceId = ?', (source_id,)).fetchall()}


def xtream_item_category(conn, source_id, kind, item_id):
    """(category_id, category name) of a live channel / film, or None."""
    row = conn.execute('SELECT CategoryId FROM XtreamItems WHERE SourceId = ? AND Kind = ? AND ItemId = ?',
                       (source_id, kind, str(item_id))).fetchone()
    if not row:
        return None
    name = conn.execute('SELECT Name FROM XtreamCategories WHERE SourceId = ? AND Kind = ? AND CategoryId = ?',
                        (source_id, kind, row[0])).fetchone()
    return row[0], name[0] if name else ''


def xtream_category_items(conn, source_id, kind, category_id):
    """[(item_id, name, logo, ext, archive, epg)] of one category, in the panel's order."""
    return conn.execute('SELECT ItemId, Name, Logo, Ext, Archive, EpgId FROM XtreamNames '
                        'WHERE SourceId = ? AND Kind = ? AND CategoryId = ? ORDER BY Position',
                        (source_id, kind, category_id)).fetchall()


def xtream_search(conn, source_id, term, include_hidden):
    """Live channels and films whose name or category contains term, as (kind, id, name, logo, ext, archive, epg,
    category name); live first, then in the panel's order."""
    needle = (term or '').strip().lower()
    if not needle:
        return []
    categories = _category_names(conn, source_id)
    found = {}
    columns = 'SELECT Kind, ItemId, Name, Logo, Ext, Archive, EpgId, CategoryId, Position FROM XtreamNames '
    for row in conn.execute(columns + "WHERE SourceId = ? AND Kind IN ('live', 'vod') "
                            'AND INSTR(LOWER(Name) /*BIN*/, ?) > 0', (source_id, needle)).fetchall():
        found[(row[0], row[1])] = row
    for (kind, category_id), name in categories.items():
        if kind in ('live', 'vod') and needle in name.lower():
            for row in conn.execute(columns + 'WHERE SourceId = ? AND Kind = ? AND CategoryId = ?',
                                    (source_id, kind, category_id)).fetchall():
                found[(row[0], row[1])] = row
    rows = sorted(found.values(), key=lambda r: (r[0] != 'live', r[8]))
    result = [tuple(r[:7]) + (categories.get((r[0], r[7]), ''),) for r in rows]
    if include_hidden:
        return result
    groups, keys = _hidden(conn, source_id)
    return [r for r in result if '{0}:{1}'.format(r[0], r[7]) not in groups and '{0}:{1}'.format(r[0], r[1]) not in keys]


def xtream_search_series(conn, source_id, term, include_hidden):
    """Series whose name or category contains term, as (series_id, name, cover, category name), by name."""
    needle = (term or '').strip().lower()
    if not needle:
        return []
    categories = {cid: name for (kind, cid), name in _category_names(conn, source_id).items() if kind == 'series'}
    rows = [(sid, name, cover, categories.get(cid, '')) for sid, name, cover, cid in conn.execute(
        'SELECT SeriesId, Name, Cover, CategoryId FROM XtreamSeries WHERE SourceId = ?', (source_id,)).fetchall()]
    rows = sorted((r for r in rows if needle in r[1].lower() or needle in r[3].lower()), key=lambda r: r[1].lower())
    if include_hidden:
        return rows
    groups, keys = _hidden(conn, source_id)
    return [r for r in rows if 'series:' + r[3] not in groups and 'series:' + r[0] not in keys]


def xtream_counts(conn, source_id, kind, include_hidden):
    """{category_id: visible item count}."""
    counts = dict(conn.execute('SELECT CategoryId, COUNT(*) FROM XtreamItems WHERE SourceId = ? AND Kind = ? '
                               'GROUP BY CategoryId', (source_id, kind)).fetchall())
    if not include_hidden:
        prefix = kind + ':'
        ids = [key[len(prefix):] for key in _hidden(conn, source_id)[1] if key.startswith(prefix)]
        for chunk in _chunks(ids):
            for (category_id,) in conn.execute('SELECT CategoryId FROM XtreamItems WHERE SourceId = ? AND Kind = ? '
                                               'AND ItemId IN (' + _marks(len(chunk)) + ')',
                                               [source_id, kind] + chunk).fetchall():
                counts[category_id] = counts.get(category_id, 0) - 1
    return counts


def xtream_visible_series(conn, source_id, include_hidden):
    """[(series_id, name, cover)] by name, without hidden series or series of hidden categories."""
    hidden_categories, hidden_keys = set(), set()
    if not include_hidden:
        names, hidden_keys = _hidden(conn, source_id)
        hidden_categories = {cid for (kind, cid), name in _category_names(conn, source_id).items()
                             if kind == 'series' and 'series:' + name in names}
    visible = [(sid, name, cover or '') for sid, name, cover, cid in conn.execute(
        'SELECT SeriesId, Name, Cover, CategoryId FROM XtreamSeries WHERE SourceId = ?', (source_id,)).fetchall()
        if cid not in hidden_categories and 'series:' + sid not in hidden_keys]
    visible.sort(key=lambda row: row[1].lower())
    return visible


def xtream_kind_groups(conn, source_id, include_hidden):
    """{kind: number of visible categories} (series are listed directly)."""
    hidden_names = set() if include_hidden else _hidden(conn, source_id)[0]
    totals = {'live': 0, 'vod': 0}
    for (kind, _cid), name in _category_names(conn, source_id).items():
        if kind in totals and '{0}:{1}'.format(kind, name) not in hidden_names:
            totals[kind] += 1
    return totals


def xtream_series_names(conn, source_id):
    """{series_id: name} of an Xtream service."""
    return dict(conn.execute('SELECT SeriesId, Name FROM XtreamSeries WHERE SourceId = ?', (source_id,)).fetchall())


# ------------------------------------------------------------------ recordings (this Kodi's only)
# status: scheduled -> recording -> done | failed | stopped (stopping = the user asked to stop it)
_REC_FIELDS = (('id', 'Id'), ('kind', 'Kind'), ('name', 'Name'), ('title', 'Title'), ('url', 'Url'), ('logo', 'Logo'),
               ('start_ts', 'StartAt'), ('end_ts', 'EndAt'), ('status', 'Status'), ('dest', 'Dest'),
               ('bytes', 'Bytes'), ('error', 'Error'))
_REC_SELECT = 'SELECT ' + ', '.join(column for _f, column in _REC_FIELDS) + ' FROM Recordings WHERE Device = ?'


def _rec_dict(row):
    return dict(zip([field for field, _c in _REC_FIELDS], row)) if row else None


def rec_add(conn, kind, name, title, url, logo, start_ts, end_ts):
    cursor = conn.execute('INSERT INTO Recordings (Device, Kind, Name, Title, Url, Logo, StartAt, EndAt, Status, Bytes, '
                          "CreatedAt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'scheduled', 0, ?)",
                          (device_id(), kind, _cut(name, 500), _cut(title, 500), _cut(url, 2000), _cut(logo, 2000),
                           int(start_ts), int(end_ts), int(time.time())))
    return cursor.lastrowid


def rec_get(conn, rec_id):
    return _rec_dict(conn.execute(_REC_SELECT + ' AND Id = ?', (device_id(), rec_id)).fetchone())


def rec_list(conn):
    """Recording first, then the scheduled by start, then the finished, newest first."""
    rows = [_rec_dict(r) for r in conn.execute(_REC_SELECT, (device_id(),)).fetchall()]
    order = {'recording': 0, 'stopping': 0, 'scheduled': 1}
    rows.sort(key=lambda r: (order.get(r['status'], 2), r['start_ts'] if r['status'] == 'scheduled' else -r['end_ts']))
    return rows


def rec_with_status(conn, *statuses):
    return [_rec_dict(r) for r in conn.execute(_REC_SELECT + ' AND Status IN (' + _marks(len(statuses)) + ') '
                                               'ORDER BY StartAt', (device_id(),) + statuses).fetchall()]


def rec_update(conn, rec_id, **fields):
    columns = dict(_REC_FIELDS)
    names = sorted(fields)
    values = [_cut(fields[n], 500) if n == 'error' and fields[n] is not None else fields[n] for n in names]
    conn.execute('UPDATE Recordings SET ' + ', '.join(columns[n] + ' = ?' for n in names) + ' WHERE Id = ? AND Device = ?',
                 values + [rec_id, device_id()])


def rec_delete(conn, rec_id):
    conn.execute('DELETE FROM Recordings WHERE Id = ? AND Device = ?', (rec_id, device_id()))
