# -*- coding: utf-8 -*-
"""JSON file storage helpers for myIPTV, rooted at the addon's profile folder."""
import json
import os

import xbmcvfs
import xbmcaddon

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
