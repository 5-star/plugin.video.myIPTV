# -*- coding: utf-8 -*-
"""Minimal Xtream Codes (CX) API client."""
import base64
import codecs
import json
import re
import time
from urllib.parse import parse_qsl, urlencode, urlparse
from urllib.request import urlopen

import net

CATEGORY_NAME_KEYS = ('category_name',)


def _b64(text):
    """Xtream EPG titles/descriptions are base64-encoded."""
    try:
        return base64.b64decode(text).decode('utf-8')
    except Exception:
        return text or ''


def credentials_from_m3u_url(url):
    """Return (base_url, username, password) for an Xtream-generated M3U link (get.php), else None."""
    parsed = urlparse(url or '')
    if not parsed.path.endswith('get.php'):
        return None
    query = dict(parse_qsl(parsed.query))
    if not query.get('username') or not query.get('password'):
        return None
    return normalize_base_url(url), query['username'], query['password']


def normalize_base_url(raw):
    raw = (raw or '').strip()
    if not raw:
        return ''
    if not re.match(r'^https?://', raw, re.IGNORECASE):
        raw = 'http://' + raw
    parsed = urlparse(raw)
    port = ''
    if parsed.port:
        port = ':' + str(parsed.port)
    return '{0}://{1}{2}'.format(parsed.scheme, parsed.hostname, port)


class XtreamClient(object):
    def __init__(self, base_url, username, password, timeout=15):
        self.base_url = normalize_base_url(base_url)
        self.username = username or ''
        self.password = password or ''
        self.timeout = timeout

    def _api_url(self, action, extra=None):
        params = {'username': self.username, 'password': self.password}
        if action:
            params['action'] = action
        if extra:
            params.update(extra)
        return '{0}/player_api.php?{1}'.format(self.base_url, urlencode(params))

    def _get_json(self, action, extra=None):
        url = self._api_url(action, extra)
        with urlopen(net.request(url), timeout=self.timeout) as response:
            raw = response.read()
        if not raw:
            return None
        return json.loads(raw.decode('utf-8', errors='replace'))

    def iter_json_array(self, action, extra=None, chunk_size=65536):
        """Yield the objects of a large JSON array one by one, without holding the whole response in memory."""
        decoder = json.JSONDecoder()
        text_decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        text, started = '', False
        with urlopen(net.request(self._api_url(action, extra)), timeout=self.timeout) as response:
            while True:
                data = response.read(chunk_size)
                text += text_decoder.decode(data, final=not data)
                pos = 0
                if not started:
                    stripped = text.lstrip()
                    if not stripped:
                        if not data:
                            return
                        continue
                    if stripped[0] != '[':
                        return  # an empty or error answer ({} / false), not a list
                    pos, started = len(text) - len(stripped) + 1, True
                while True:
                    while pos < len(text) and text[pos] in ' \t\r\n,':
                        pos += 1
                    if pos >= len(text) or text[pos] == ']':
                        break
                    try:
                        item, pos = decoder.raw_decode(text, pos)
                    except ValueError:
                        break  # the object continues in the next chunk
                    yield item
                if not data or (pos < len(text) and text[pos] == ']'):
                    return
                text = text[pos:]

    def authenticate(self):
        data = self._get_json(None)
        if not data:
            return False
        info = data.get('user_info', {})
        return str(info.get('auth', '0')) == '1'

    def get_live_categories(self):
        return self._get_json('get_live_categories') or []

    def get_live_streams(self, category_id=None):
        extra = {'category_id': category_id} if category_id else None
        return self._get_json('get_live_streams', extra) or []

    def get_vod_categories(self):
        return self._get_json('get_vod_categories') or []

    def get_vod_streams(self, category_id=None):
        extra = {'category_id': category_id} if category_id else None
        return self._get_json('get_vod_streams', extra) or []

    def get_series_categories(self):
        return self._get_json('get_series_categories') or []

    def get_series(self, category_id=None):
        extra = {'category_id': category_id} if category_id else None
        return self._get_json('get_series', extra) or []

    def get_series_info(self, series_id):
        return self._get_json('get_series_info', {'series_id': series_id}) or {}

    def live_stream_url(self, stream_id, ext='ts'):
        return '{0}/live/{1}/{2}/{3}.{4}'.format(
            self.base_url, self.username, self.password, stream_id, ext)

    def vod_stream_url(self, stream_id, ext='mp4'):
        return '{0}/movie/{1}/{2}/{3}.{4}'.format(
            self.base_url, self.username, self.password, stream_id, ext)

    def series_episode_url(self, episode_id, ext='mp4'):
        return '{0}/series/{1}/{2}/{3}.{4}'.format(
            self.base_url, self.username, self.password, episode_id, ext)

    def get_epg(self, stream_id, limit=30):
        """The programme on now and the next ones of a channel, asked when the user opens the guide."""
        data = self._get_json('get_short_epg', {'stream_id': stream_id, 'limit': limit}) or {}
        now = time.time()
        programmes = []
        for item in data.get('epg_listings', []):
            try:
                start_ts, stop_ts = int(item['start_timestamp']), int(item['stop_timestamp'])
            except (KeyError, TypeError, ValueError):
                continue
            if stop_ts <= now:
                continue
            programmes.append({'title': _b64(item.get('title')), 'description': _b64(item.get('description')),
                               'start_ts': start_ts, 'stop_ts': stop_ts})
        programmes.sort(key=lambda p: p['start_ts'])
        return programmes

    def get_archive_programmes(self, stream_id):
        """Past programmes of a catch-up channel that can be replayed, newest first."""
        data = self._get_json('get_simple_data_table', {'stream_id': stream_id}) or {}
        now = time.time()
        programmes = []
        for item in data.get('epg_listings', []):
            if str(item.get('has_archive')) != '1':
                continue
            start_ts, stop_ts = int(item['start_timestamp']), int(item['stop_timestamp'])
            if stop_ts > now:
                continue
            programmes.append({'title': _b64(item.get('title')), 'description': _b64(item.get('description')),
                               'start': item.get('start', ''), 'start_ts': start_ts, 'stop_ts': stop_ts})
        programmes.sort(key=lambda p: p['start_ts'], reverse=True)
        return programmes

    def xmltv_url(self):
        return '{0}/xmltv.php?{1}'.format(
            self.base_url, urlencode({'username': self.username, 'password': self.password}))

    def timeshift_url(self, stream_id, start, duration_min, ext='ts'):
        # 'start' is the EPG's own 'YYYY-MM-DD HH:MM:SS' string, which is what the server expects.
        stamp = '{0}:{1}'.format(start[:10], start[11:16].replace(':', '-'))
        return '{0}/timeshift/{1}/{2}/{3}/{4}/{5}.{6}'.format(
            self.base_url, self.username, self.password, duration_min, stamp, stream_id, ext)
