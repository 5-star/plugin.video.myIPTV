# -*- coding: utf-8 -*-
"""Add a service through starmovies.org/myiptv: Kodi shows a code and the details are typed on a phone or computer."""
import base64
import json
import zlib
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

BASE_URL = 'https://www.starmovies.org'
PAGE = 'www.starmovies.org/myiptv'
TIMEOUT = 20
# Cloudflare rejects Python's default "Python-urllib/3.x" User-Agent (error 1010).
USER_AGENT = 'myIPTV (Kodi)'


def _post(path, payload):
    # The server answers 411 to a POST without a body, so there is always one (at least "{}").
    request = Request(BASE_URL + path, data=json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8'), method='POST',
                      headers={'Content-Type': 'application/json', 'Accept': 'application/json',
                               'User-Agent': USER_AGENT})
    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            return response.status, json.loads(response.read().decode('utf-8') or '{}')
    except HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode('utf-8') or '{}')
        except ValueError:
            return error.code, {}


class TooLarge(Exception):
    """The settings bundle is over the size the site accepts."""


class RateLimited(Exception):
    """Too many requests; the site asks to try again later."""


def pack(bundle):
    """The bundle with its content deflated: long lists of hidden channels shrink to a small fraction, so they
    fit the size the site accepts. The identifying fields stay readable."""
    body = {k: v for k, v in bundle.items() if k not in ('app', 'version')}
    raw = json.dumps(body, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return {'app': bundle.get('app'), 'version': bundle.get('version'),
            'z': base64.b64encode(zlib.compress(raw, 9)).decode('ascii')}


def unpack(bundle):
    """Inverse of pack(); a bundle that was not packed is returned as it is. None when the content is damaged."""
    if 'z' not in bundle:
        return bundle
    try:
        raw = zlib.decompressobj().decompress(base64.b64decode(bundle['z']), 20 * 1024 * 1024)
        body = json.loads(raw.decode('utf-8'))
    except (ValueError, zlib.error, TypeError):
        return None
    if not isinstance(body, dict):
        return None
    body.update(app=bundle.get('app'), version=bundle.get('version'))
    return body


def send(bundle):
    """Upload a settings bundle for another Kodi; returns {code, expires_in}."""
    status, data = _post('/api/myiptv/send', {'bundle': pack(bundle)})
    if status == 200 and data.get('code'):
        return data
    if status == 413:
        raise TooLarge()
    if status == 429:
        raise RateLimited()
    raise IOError('send not available (HTTP {0})'.format(status))


def receive(code):
    """Fetch the bundle behind a code, once. None when the code is wrong, expired or already used."""
    status, data = _post('/api/myiptv/receive', {'code': code})
    if status == 200 and isinstance(data.get('bundle'), dict):
        return unpack(data['bundle'])
    if status in (404, 410):
        return None
    if status == 429:
        raise RateLimited()
    raise IOError('receive not available (HTTP {0})'.format(status))


def start():
    """Ask the site for a code: {code, device_token, verify_url, expires_in, interval}."""
    status, data = _post('/api/myiptv/pair', {})
    if status != 200 or not data.get('code') or not data.get('device_token'):
        raise IOError('pairing not available (HTTP {0})'.format(status))
    return data


def poll(device_token):
    """Return ('pending' | 'ready' | 'expired', service or None); raises IOError when the site does not answer."""
    status, data = _post('/api/myiptv/poll', {'device_token': device_token})
    state = data.get('status')
    if status == 200 and state == 'ready':
        return 'ready', data.get('service') or {}
    if status in (404, 410) or state == 'expired':
        return 'expired', None
    if status in (200, 202) and state == 'pending':
        return 'pending', None
    raise IOError('unexpected answer (HTTP {0})'.format(status))


def _web_url(value):
    value = str(value or '').strip()
    return value if value.lower().startswith(('http://', 'https://')) else ''


def clean_service(service):
    """Keep only the fields the addon stores, checked; None when the data cannot make a service."""
    text = lambda key: str(service.get(key) or '').strip()  # noqa: E731
    url = _web_url(service.get('url'))
    if not url:
        return None
    name = text('name') or urlparse(url).hostname or url
    if service.get('type') == 'm3u':
        return {'type': 'm3u', 'name': name, 'url': url}
    if service.get('type') == 'xtream' and text('username') and text('password'):
        return {'type': 'xtream', 'name': name, 'url': url, 'username': text('username'), 'password': text('password')}
    return None
