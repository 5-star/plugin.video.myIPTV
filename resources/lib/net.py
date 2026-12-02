# -*- coding: utf-8 -*-
"""One network identity for every request to a provider.

Some providers refuse Kodi's own User-Agent (it says "Android" on a TV box) with HTTP 401 and
accept a player such as VLC, so the same User-Agent is always sent: when downloading lists,
calling the Xtream API, reading the guide and when playing a channel.
"""
from urllib.parse import quote
from urllib.request import Request

USER_AGENT = 'VLC/3.0.20 LibVLC/3.0.20'


def request(url):
    """A urllib request that carries the fixed User-Agent."""
    return Request(url, headers={'User-Agent': USER_AGENT})


def with_agent(url):
    """The url with Kodi's "|User-Agent=..." suffix (for Kodi's own downloads and for playback).

    Local paths, plugin:// urls and urls that already carry their own headers are left alone.
    """
    if not url or not url.lower().startswith(('http://', 'https://')) or '|' in url:
        return url
    return '{0}|User-Agent={1}'.format(url, quote(USER_AGENT, safe=''))
