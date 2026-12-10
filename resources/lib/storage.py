# -*- coding: utf-8 -*-
"""Helpers for myIPTV's profile folder and for short-lived state.

Data lives only in the database chosen in the settings (db.py). The profile folder holds the local SQLite
database (Local mode) and the files read once by the migration from versions before 1.20. What only matters
while Kodi runs (the play queue, a few-second cache, the last search) is kept in memory, in properties of the
home window: nothing of it is written to disk, in either mode.
"""
import json
import os

import xbmcaddon
import xbmcgui
import xbmcvfs

_ADDON = xbmcaddon.Addon()


def profile_path():
    path = xbmcvfs.translatePath(_ADDON.getAddonInfo('profile'))
    if not xbmcvfs.exists(path):
        xbmcvfs.mkdirs(path)
    return path


def _file_path(name):
    return os.path.join(profile_path(), name)


def load_json(name, default):
    path = _file_path(name)
    if not xbmcvfs.exists(path):
        return default
    try:
        handle = xbmcvfs.File(path)
        try:
            raw = handle.read()
        finally:
            handle.close()
        if not raw:
            return default
        return json.loads(raw)
    except (ValueError, OSError):
        return default


def save_json(name, data, compact=False):
    path = _file_path(name)
    handle = xbmcvfs.File(path, 'w')
    try:
        handle.write(json.dumps(data, ensure_ascii=False, separators=(',', ':')) if compact
                     else json.dumps(data, ensure_ascii=False, indent=2))
    finally:
        handle.close()


def delete(name):
    """Remove a file of the profile folder, if it is there."""
    path = _file_path(name)
    if xbmcvfs.exists(path):
        xbmcvfs.delete(path)


def exists(name):
    return xbmcvfs.exists(_file_path(name))


def load_mem(name, default):
    """Read short-lived state kept in memory while Kodi runs."""
    try:
        raw = xbmcgui.Window(10000).getProperty('myiptv.mem.' + name)
        return json.loads(raw) if raw else default
    except (ValueError, RuntimeError):
        return default


def save_mem(name, data):
    xbmcgui.Window(10000).setProperty('myiptv.mem.' + name, json.dumps(data, ensure_ascii=False,
                                                                       separators=(',', ':')))
