# -*- coding: utf-8 -*-
"""Client of the recording server (Server): the requests of the addon's "Record" entries and the list of recordings."""
import calendar
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

import xbmcaddon

TIMEOUT = 20
# Cloudflare rejects Python's default "Python-urllib/3.x" User-Agent (error 1010).
USER_AGENT = 'myIPTV (Kodi)'


class ApiError(Exception):
    def __init__(self, code, message=''):
        Exception.__init__(self, message or 'HTTP {0}'.format(code))
        self.code = code
        self.message = message or 'HTTP {0}'.format(code)


def base_url():
    value = xbmcaddon.Addon().getSetting('rec_server').strip().rstrip('/')
    if value and not value.lower().startswith(('http://', 'https://')):
        value = 'https://' + value
    return value


def api_key():
    return xbmcaddon.Addon().getSetting('rec_key').strip()


def configured():
    return bool(base_url() and api_key())


def call(method, path, payload=None, timeout=TIMEOUT):
    """One request to the server; returns the decoded JSON ({} when empty), raises ApiError on a refusal."""
    headers = {'X-Api-Key': api_key(), 'Accept': 'application/json', 'User-Agent': USER_AGENT}
    data = None
    if method == 'POST':  # the server answers 411 to a POST without a body, so there is always one
        data = json.dumps(payload or {}).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    request = Request(base_url() + path, data=data, method=method, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read().decode('utf-8') or '{}'
    except HTTPError as error:
        try:
            body = json.loads(error.read().decode('utf-8') or '{}')
            message = body.get('error') or body.get('message') or '' if isinstance(body, dict) else ''
        except ValueError:
            message = ''
        raise ApiError(error.code, str(message))
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def iso(ts):
    """A timestamp as ISO-8601 in UTC, which is what the server expects."""
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))


def parse_iso(text):
    """Seconds since the epoch of an ISO-8601 date (UTC when it has no zone); None when it cannot be read."""
    match = re.match(r'(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)', text or '')
    if not match:
        return None
    return calendar.timegm(tuple(int(g) for g in match.groups()) + (0, 0, 0))


def live_recording_url(url):
    """Xtream live links can ask for HLS (.m3u8); a plain transport stream is the simplest thing to record."""
    if '/live/' in url:
        return re.sub(r'\.m3u8(\?.*)?$', '.ts', url)
    return url


def list_recordings(timeout=TIMEOUT):
    data = call('GET', '/api/recordings', timeout=timeout)
    if isinstance(data, dict):
        data = data.get('recordings') or data.get('items') or []
    return [row for row in data if isinstance(row, dict)]


def download_url(row):
    link = row.get('download_url') or ''
    return urljoin(base_url() + '/', link) if link else ''
