# -*- coding: utf-8 -*-
"""User-created custom channel lists (distinct from IPTV service sources)."""
import uuid

import storage

_FILE = 'playlists.json'


def get_playlists():
    return storage.load_json(_FILE, [])


def get_playlist(playlist_id):
    for playlist in get_playlists():
        if playlist.get('id') == playlist_id:
            return playlist
    return None


def create_playlist(name):
    playlists_data = get_playlists()
    playlist = {'id': uuid.uuid4().hex, 'name': name, 'channels': []}
    playlists_data.append(playlist)
    storage.save_json(_FILE, playlists_data)
    return playlist


def rename_playlist(playlist_id, name):
    playlists_data = get_playlists()
    for playlist in playlists_data:
        if playlist.get('id') == playlist_id:
            playlist['name'] = name
            storage.save_json(_FILE, playlists_data)
            return playlist
    return None


def delete_playlist(playlist_id):
    playlists_data = [p for p in get_playlists() if p.get('id') != playlist_id]
    storage.save_json(_FILE, playlists_data)


def add_channel(playlist_id, channel):
    playlists_data = get_playlists()
    for playlist in playlists_data:
        if playlist.get('id') == playlist_id:
            channels = playlist.setdefault('channels', [])
            if not any(c.get('key') == channel.get('key') for c in channels):
                channels.append(channel)
            storage.save_json(_FILE, playlists_data)
            return True
    return False


def add_channels(playlist_id, new_channels):
    """Add several channels in one write, skipping the ones already there; returns how many were added."""
    playlists_data = get_playlists()
    for playlist in playlists_data:
        if playlist.get('id') == playlist_id:
            channels = playlist.setdefault('channels', [])
            known = {c.get('key') for c in channels}
            added = 0
            for channel in new_channels:
                if channel.get('key') not in known:
                    channels.append(channel)
                    known.add(channel.get('key'))
                    added += 1
            storage.save_json(_FILE, playlists_data)
            return added
    return 0


def remove_channel(playlist_id, key):
    playlists_data = get_playlists()
    for playlist in playlists_data:
        if playlist.get('id') == playlist_id:
            playlist['channels'] = [c for c in playlist.get('channels', []) if c.get('key') != key]
            storage.save_json(_FILE, playlists_data)
            return True
    return False


def move_channel(playlist_id, key, direction):
    """Swap a channel with its neighbour (direction -1 = up, +1 = down)."""
    playlists_data = get_playlists()
    for playlist in playlists_data:
        if playlist.get('id') == playlist_id:
            channels = playlist.get('channels', [])
            idx = next((i for i, c in enumerate(channels) if c.get('key') == key), None)
            if idx is None:
                return False
            new_idx = idx + direction
            if new_idx < 0 or new_idx >= len(channels):
                return False
            channels[idx], channels[new_idx] = channels[new_idx], channels[idx]
            storage.save_json(_FILE, playlists_data)
            return True
    return False
