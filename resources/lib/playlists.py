# -*- coding: utf-8 -*-
"""User-created custom channel lists (distinct from IPTV service sources), in the Playlists and PlaylistChannels
tables."""
import db


def get_playlists():
    with db.session() as conn:
        return db.playlists_all(conn)


def get_playlist(playlist_id):
    for playlist in get_playlists():
        if playlist.get('id') == playlist_id:
            return playlist
    return None


def create_playlist(name):
    with db.session() as conn:
        return db.playlist_create(conn, name)


def rename_playlist(playlist_id, name):
    with db.session() as conn:
        db.playlist_rename(conn, playlist_id, name)
    return get_playlist(playlist_id)


def delete_playlist(playlist_id):
    with db.session() as conn:
        db.playlist_delete(conn, playlist_id)


def add_channel(playlist_id, channel):
    with db.session() as conn:
        return db.playlist_add_channels(conn, playlist_id, [channel]) is not None


def add_channels(playlist_id, new_channels):
    """Add several channels in one write, skipping the ones already there; returns how many were added."""
    with db.session() as conn:
        return db.playlist_add_channels(conn, playlist_id, new_channels) or 0


def remove_channel(playlist_id, key):
    with db.session() as conn:
        db.playlist_remove_channel(conn, playlist_id, key)
    return True


def move_channel(playlist_id, key, direction):
    """Swap a channel with its neighbour (direction -1 = up, +1 = down)."""
    with db.session() as conn:
        return db.playlist_move_channel(conn, playlist_id, key, direction)
