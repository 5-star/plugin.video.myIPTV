# -*- coding: utf-8 -*-
"""myIPTV - Kodi addon: M3U/M3U8 and Xtream Codes (CX) IPTV player."""
import calendar
import hashlib
import math
import os
import re
import sys
import time
import unicodedata
from urllib.parse import parse_qsl, urlencode

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')
ADDON_URL = sys.argv[0]
HANDLE = int(sys.argv[1])
PARAMS = dict(parse_qsl(sys.argv[2][1:])) if len(sys.argv) > 2 else {}

ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo('path'))
LIB_PATH = os.path.join(ADDON_PATH, 'resources', 'lib')
if LIB_PATH not in sys.path:
    sys.path.insert(0, LIB_PATH)

import db  # noqa: E402
import hidden  # noqa: E402
import m3u_parser  # noqa: E402
import net  # noqa: E402
import playlists  # noqa: E402
import recapi  # noqa: E402
import site_link  # noqa: E402
import sources  # noqa: E402
import storage  # noqa: E402
import transfer  # noqa: E402
from xtream_client import XtreamClient, credentials_from_m3u_url  # noqa: E402

L = ADDON.getLocalizedString


def build_url(**kwargs):
    return ADDON_URL + '?' + urlencode(kwargs)


def notify(message, icon=xbmcgui.NOTIFICATION_INFO, time_ms=3000):
    xbmcgui.Dialog().notification('myIPTV', message, icon, time_ms)


def refresh():
    xbmc.executebuiltin('Container.Refresh')


PLAY_WINDOW = 250  # entries kept on each side of the one playing (a group can have thousands of channels)
_SYNC = False  # True only in the background update (action=sync): the one place that downloads again
_QUEUE = []  # the playable entries of the screen being built, in order
_QUEUE_TOKEN = str(int(time.time() * 1000))
_MARKUP_RE = re.compile(r'\[/?(?:COLOR[^\]]*|B|I|LIGHT|UPPERCASE|LOWERCASE|CAPITALIZE)\]')

KEYMAP_NAME = 'myiptv.xml'
KEYMAP = """<keymap>
  <FullscreenVideo>
    <remote>
      <channelup>RunPlugin(plugin://plugin.video.myIPTV/?action=next)</channelup>
      <channeldown>RunPlugin(plugin://plugin.video.myIPTV/?action=prev)</channeldown>
      <pageplus>RunPlugin(plugin://plugin.video.myIPTV/?action=next)</pageplus>
      <pageminus>RunPlugin(plugin://plugin.video.myIPTV/?action=prev)</pageminus>
    </remote>
    <keyboard>
      <pageup>RunPlugin(plugin://plugin.video.myIPTV/?action=next)</pageup>
      <pagedown>RunPlugin(plugin://plugin.video.myIPTV/?action=prev)</pagedown>
    </keyboard>
  </FullscreenVideo>
</keymap>
"""


def ensure_keymap():
    """Channel up / down while a channel plays go to the next / previous one of its list (needs a Kodi restart
    the first time, because Kodi reads the key maps at start)."""
    path = xbmcvfs.translatePath('special://userdata/keymaps/' + KEYMAP_NAME)
    try:
        if xbmcvfs.exists(path):
            handle = xbmcvfs.File(path)
            try:
                if handle.read() == KEYMAP:
                    return
            finally:
                handle.close()
        xbmcvfs.mkdirs(xbmcvfs.translatePath('special://userdata/keymaps/'))
        handle = xbmcvfs.File(path, 'w')
        try:
            handle.write(KEYMAP)
        finally:
            handle.close()
        notify('Restart Kodi to use the channel up / down keys on the lists')
    except Exception as exc:
        xbmc.log('myIPTV: could not write the key map: %s' % exc, xbmc.LOGWARNING)


def add_playable(url, li):
    """Add a playable entry. Clicking it plays the stream and remembers the list it came from."""
    art = li.getArt('thumb') or li.getArt('icon') or ''
    _QUEUE.append({'u': net.with_agent(url), 'l': _MARKUP_RE.sub('', li.getLabel()).strip(), 't': art})
    xbmcplugin.addDirectoryItem(HANDLE, build_url(action='play', t=_QUEUE_TOKEN, i=len(_QUEUE) - 1, u=url),
                                li, isFolder=False)


def _save_queue():
    if _QUEUE:
        storage.save_mem('playqueue', {'token': _QUEUE_TOKEN, 'items': _QUEUE})


def _mark_playing(url):
    """Tell the other add-ons (Last Played) that what is about to play was started from myIPTV."""
    try:
        xbmcgui.Window(10000).setProperty('myiptv.playing', url)
    except Exception:
        pass


def play():
    """Play the clicked entry directly; remember its list so channel up / down can move through it."""
    url = net.with_agent(PARAMS.get('u', ''))
    try:
        index = int(PARAMS.get('i', '-1'))
        data = storage.load_mem('playqueue', {})
        items = data.get('items') or []
        if data.get('token') == PARAMS.get('t') and 0 <= index < len(items):
            start = max(0, index - PLAY_WINDOW)
            storage.save_mem('playing', {'items': items[start:index + PLAY_WINDOW + 1], 'pos': index - start})
        else:
            storage.save_mem('playing', {'items': [], 'pos': 0})
    except Exception:
        pass
    _mark_playing(url)
    xbmcplugin.setResolvedUrl(HANDLE, True, xbmcgui.ListItem(path=url))


def _show_video_fullscreen():
    player = xbmc.Player()
    monitor = xbmc.Monitor()
    waited = 0.0
    while waited < 20 and not player.isPlayingVideo():
        if monitor.waitForAbort(0.25):
            return
        waited += 0.25
    if player.isPlayingVideo() and not xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'):
        xbmc.executebuiltin('ActivateWindow(fullscreenvideo)')


def step(direction):
    """Channel up / down: play the next / previous entry of the list the playing one came from."""
    try:
        data = storage.load_mem('playing', {})
        items = data.get('items') or []
        pos = int(data.get('pos', 0))
        player = xbmc.Player()
        if items and player.isPlaying() and player.getPlayingFile() == items[pos]['u']:
            target = pos + direction
            if 0 <= target < len(items):
                entry = items[target]
                item = xbmcgui.ListItem(entry['l'], path=entry['u'])
                item.setInfo('video', {'title': entry['l']})
                if entry.get('t'):
                    item.setArt({'thumb': entry['t'], 'icon': entry['t']})
                data['pos'] = target
                storage.save_mem('playing', data)
                _mark_playing(entry['u'])
                player.play(entry['u'], item)
                _show_video_fullscreen()
            return
    except Exception as exc:
        xbmc.log('myIPTV: channel step failed: %s' % exc, xbmc.LOGWARNING)
    xbmc.executebuiltin('PlayerControl(%s)' % ('Next' if direction > 0 else 'Previous'))


def next_channel():
    step(1)


def prev_channel():
    step(-1)


REQUEST_TIMEOUT = 15


def stream_ext():
    try:
        return ADDON.getSettingString('stream_ext') or 'ts'
    except Exception:
        return 'ts'


def m3u_refresh_days():
    """Days between automatic M3U update checks; 0 means manual only."""
    try:
        return ADDON.getSettingInt('m3u_refresh_days')
    except Exception:
        return 1


def _ctx(label):
    return 'myIPTV: {0}'.format(label)


def _suffix_label(label, service_name):
    if not service_name:
        return label
    return '{0} [COLOR grey][{1}][/COLOR]'.format(label, service_name)


def _service_name(source_id):
    source = sources.get_source(source_id)
    return source.get('name') if source else None


def _with_service_suffix(label, source_id):
    return _suffix_label(label, _service_name(source_id))


# --------------------------------------------------------------------------
# Main menu
# --------------------------------------------------------------------------
def main_menu():
    items = [
        (L(30290), build_url(action='playlists_menu'), 'DefaultPlaylist.png'),
        (L(30280), build_url(action='global_search', n=int(time.time() * 1000)), 'DefaultAddonsSearch.png'),
        (L(30201), build_url(action='lists'), 'DefaultFolder.png'),
        (L(30367), build_url(action='recordings'), 'DefaultAddonPVRClient.png'),
        (L(30204), build_url(action='open_settings'), 'DefaultAddonService.png'),
    ]
    for label, url, icon in items:
        li = xbmcgui.ListItem(label=label)
        li.setArt({'icon': icon, 'thumb': icon})
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


# --------------------------------------------------------------------------
# Sources management (My Lists / Add List)
# --------------------------------------------------------------------------
def list_sources_menu():
    all_sources = sources.get_sources()
    if not all_sources:
        notify(L(30234))
    for source in all_sources:
        type_label = L(30211) if source.get('type') == sources.TYPE_M3U else L(30212)
        label = '{0} [COLOR grey]({1})[/COLOR]'.format(source.get('name', '?'), type_label)
        li = xbmcgui.ListItem(label=label)
        li.setArt({'icon': 'DefaultFolder.png'})
        reload_url = build_url(action='reload_source', source_id=source['id'])
        ctx_items = [(_ctx(L(30255)), 'RunPlugin({0})'.format(reload_url))]
        ctx_items += [
            (_ctx(L(30230)), 'RunPlugin({0})'.format(build_url(action='edit_list', source_id=source['id']))),
            (_ctx(L(30231)), 'RunPlugin({0})'.format(build_url(action='delete_list', source_id=source['id']))),
        ]
        li.addContextMenuItems(ctx_items)
        url = build_url(action='browse_source', source_id=source['id'])
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    add_li = xbmcgui.ListItem(label=L(30202))
    add_li.setArt({'icon': 'DefaultAddonProgram.png'})
    xbmcplugin.addDirectoryItem(HANDLE, build_url(action='add_list_menu'), add_li, isFolder=True)
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def add_list_menu():
    items = [
        (L(30340), build_url(action='add_list_site')),
        (L(30211), build_url(action='add_list_m3u')),
        (L(30212), build_url(action='add_list_xtream')),
    ]
    for label, url in items:
        li = xbmcgui.ListItem(label=label)
        li.setArt({'icon': 'DefaultAddonProgram.png'})
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def _prompt_m3u(existing=None):
    existing = existing or {}
    dialog = xbmcgui.Dialog()
    name = dialog.input(L(30213), defaultt=existing.get('name', ''))
    if not name:
        notify(L(30221), xbmcgui.NOTIFICATION_WARNING)
        return None
    use_url = dialog.yesno(L(30210), L(30270), yeslabel='URL', nolabel=L(30271))
    if use_url:
        location = dialog.input(L(30214), defaultt=existing.get('url', ''))
    else:
        location = dialog.browse(1, L(30214), 'files', mask='.m3u|.m3u8|.txt',
                                  defaultt=existing.get('url', ''))
    if not location:
        notify(L(30222), xbmcgui.NOTIFICATION_WARNING)
        return None
    return {'type': sources.TYPE_M3U, 'name': name, 'url': location}


def add_list_m3u():
    data = _prompt_m3u()
    if not data:
        return list_sources_menu()
    sources.add_source(data)
    notify(L(30219))
    return list_sources_menu()


def _prompt_xtream(existing=None):
    existing = existing or {}
    dialog = xbmcgui.Dialog()
    name = dialog.input(L(30213), defaultt=existing.get('name', ''))
    if not name:
        notify(L(30221), xbmcgui.NOTIFICATION_WARNING)
        return None
    server = dialog.input(L(30216), defaultt=existing.get('url', ''))
    if not server:
        notify(L(30223), xbmcgui.NOTIFICATION_WARNING)
        return None
    username = dialog.input(L(30217), defaultt=existing.get('username', ''))
    if not username:
        notify(L(30224), xbmcgui.NOTIFICATION_WARNING)
        return None
    password = dialog.input(L(30218), defaultt=existing.get('password', ''),
                             type=xbmcgui.INPUT_ALPHANUM, option=xbmcgui.ALPHANUM_HIDE_INPUT)
    if not password:
        notify(L(30225), xbmcgui.NOTIFICATION_WARNING)
        return None
    return {'type': sources.TYPE_XTREAM, 'name': name, 'url': server,
            'username': username, 'password': password}


def _xtream_login_ok(data):
    try:
        return XtreamClient(data['url'], data['username'], data['password'], REQUEST_TIMEOUT).authenticate()
    except Exception:
        return False


def add_list_xtream():
    data = _prompt_xtream()
    if not data:
        return list_sources_menu()
    if not _xtream_login_ok(data):
        if not xbmcgui.Dialog().yesno(L(30210), L(30256)):
            return list_sources_menu()
    sources.add_source(data)
    notify(L(30219))
    return list_sources_menu()


def _wait_for_site(pairing):
    """Show the code until the details arrive from the site; None when cancelled, expired or unreachable."""
    message = '{0}[CR][CR][B]{1}[/B][CR][CR]{2}'.format(L(30341).format(site_link.PAGE), pairing['code'], L(30342))
    expires = _safe_int(pairing.get('expires_in')) or 600
    interval = max(2, _safe_int(pairing.get('interval')) or 5)
    monitor = xbmc.Monitor()
    dialog = xbmcgui.DialogProgress()
    dialog.create('myIPTV', message)
    started = time.time()
    next_poll = started + interval
    failures = 0
    try:
        while not dialog.iscanceled() and not monitor.abortRequested():
            elapsed = time.time() - started
            if elapsed >= expires:
                notify(L(30343), xbmcgui.NOTIFICATION_WARNING)
                return None
            dialog.update(int(100 * elapsed / expires), message)
            if time.time() >= next_poll:
                next_poll = time.time() + interval
                try:
                    state, service = site_link.poll(pairing['device_token'])
                    failures = 0
                except Exception:
                    failures += 1  # a short hiccup of the site is tolerated
                    if failures >= 3:
                        notify(L(30344), xbmcgui.NOTIFICATION_ERROR)
                        return None
                    continue
                if state == 'ready':
                    return service
                if state == 'expired':
                    notify(L(30343), xbmcgui.NOTIFICATION_WARNING)
                    return None
            if monitor.waitForAbort(0.5):
                break
    finally:
        dialog.close()
    return None


def add_list_site():
    """Add a service whose details are typed on starmovies.org/myiptv, from a phone or a computer."""
    try:
        pairing = site_link.start()
    except Exception:
        notify(L(30344), xbmcgui.NOTIFICATION_ERROR)
        return list_sources_menu()
    service = _wait_for_site(pairing)
    if service is None:
        return list_sources_menu()
    data = site_link.clean_service(service)
    if not data:
        notify(L(30220), xbmcgui.NOTIFICATION_WARNING)
        return list_sources_menu()
    if data['type'] == sources.TYPE_M3U:
        summary = '[B]{0}[/B][CR]{1}[CR]{2}'.format(data['name'], L(30211), data['url'])
    else:
        summary = '[B]{0}[/B][CR]{1}[CR]{2}[CR]{3}: {4}'.format(
            data['name'], L(30212), data['url'], L(30217), data['username'])
    # Shown before saving, so data sent with someone else's code is never added silently.
    if not xbmcgui.Dialog().yesno(L(30345), summary):
        return list_sources_menu()
    if data['type'] == sources.TYPE_XTREAM and not _xtream_login_ok(data):
        if not xbmcgui.Dialog().yesno(L(30210), L(30256)):
            return list_sources_menu()
    sources.add_source(data)
    notify(L(30219))
    return list_sources_menu()


def edit_list():
    source_id = PARAMS.get('source_id')
    source = sources.get_source(source_id)
    if not source:
        return
    if source.get('type') == sources.TYPE_M3U:
        data = _prompt_m3u(source)
    else:
        data = _prompt_xtream(source)
    if data:
        sources.update_source(source_id, data)
        if data.get('url') != source.get('url'):
            with db.session() as conn:
                db.m3u_clear(conn, source_id)
                db.xtream_clear(conn, source_id)
        notify(L(30219))
    refresh()


def delete_list():
    source_id = PARAMS.get('source_id')
    source = sources.get_source(source_id)
    if not source:
        return
    if not xbmcgui.Dialog().yesno(L(30258), L(30232)):
        return
    sources.delete_source(source_id)
    hidden.clear_source(source_id)
    with db.session() as conn:
        db.m3u_clear(conn, source_id)
        db.xtream_clear(conn, source_id)
    notify(L(30233))
    refresh()


def rec_test():
    """Settings > Recordings: ask the recording server for the list, to check its address and key."""
    import socket
    from urllib.error import URLError
    base, key = recapi.base_url(), recapi.api_key()
    if not base or not key:
        xbmcgui.Dialog().ok('myIPTV', L(30436))
        return
    try:
        count = len(recapi.list_recordings(timeout=15))
    except recapi.ApiError as exc:
        reasons = {401: 30438, 403: 30438, 404: 30439, 429: 30440}
        problem = L(reasons[exc.code]) if exc.code in reasons else 'HTTP {0} {1}'.format(exc.code, exc.message).strip()
        xbmcgui.Dialog().ok('myIPTV', L(30437).format(base, problem))
        return
    except (URLError, socket.error, ValueError) as exc:
        reason = getattr(exc, 'reason', exc)
        xbmcgui.Dialog().ok('myIPTV', L(30437).format(base, L(30441).format(reason)))
        return
    xbmcgui.Dialog().ok('myIPTV', L(30442).format(base, count))


def mysql_test():
    """Settings > Database: connect to the MySQL database and check that its tables are there."""
    settings = db.mysql_settings()
    if not settings:
        notify(L(30433), xbmcgui.NOTIFICATION_WARNING)
        return
    problem = db.mysql_check(settings)
    if problem:
        xbmcgui.Dialog().ok('myIPTV', L(30431).format(problem))
    else:
        notify(L(30430))


def transfer_send():
    """Send hidden items, lists and (optionally) services to another Kodi through a code."""
    dialog = xbmcgui.Dialog()
    chosen = dialog.multiselect(L(30353), [L(30354), L(30290), L(30356)], preselect=[0, 1])
    if not chosen:
        return
    include_services = 2 in chosen
    # Logins and passwords stay out unless asked for; asking is explicit and warned about.
    if include_services and not dialog.yesno(L(30258), L(30358)):
        return
    bundle = transfer.export_bundle(0 in chosen, 1 in chosen, include_services)
    try:
        result = site_link.send(bundle)
    except site_link.TooLarge:
        notify(L(30357), xbmcgui.NOTIFICATION_ERROR)
    except site_link.RateLimited:
        notify(L(30363), xbmcgui.NOTIFICATION_WARNING)
    except Exception as exc:
        xbmc.log('myIPTV: send to another Kodi failed: {0!r}'.format(exc), xbmc.LOGWARNING)
        notify(L(30344), xbmcgui.NOTIFICATION_ERROR)
    else:
        minutes = max(1, (_safe_int(result.get('expires_in')) or 600) // 60)
        dialog.ok('myIPTV', L(30359).format(result['code'], minutes))


def transfer_receive():
    """Fetch what another Kodi sent with a code and merge it into this one, after showing what it holds."""
    dialog = xbmcgui.Dialog()
    code = dialog.input(L(30360)).strip().upper()
    if not code:
        return
    try:
        bundle = site_link.receive(code)
    except site_link.RateLimited:
        notify(L(30363), xbmcgui.NOTIFICATION_WARNING)
        return
    except Exception:
        notify(L(30344), xbmcgui.NOTIFICATION_ERROR)
        return
    if bundle is None:
        notify(L(30361), xbmcgui.NOTIFICATION_WARNING)
        return
    found = transfer.describe(bundle)
    if not transfer.supported(bundle) or not any(found.values()):
        notify(L(30220), xbmcgui.NOTIFICATION_WARNING)
        return
    summary = L(30364).format(found['services'], found['groups'], found['channels'], found['lists'], found['entries'])
    if not dialog.yesno(L(30362), summary):
        return
    done = transfer.import_bundle(bundle, ensure_m3u=_ensure_m3u_cache)
    message = L(30365).format(done['services'], done['groups'], done['channels'], done['lists'], done['entries'])
    if done['skipped']:
        message += '[CR][CR]' + L(30366).format(done['skipped'])
    dialog.ok('myIPTV', message)


def open_settings():
    ADDON.openSettings()
    xbmcplugin.endOfDirectory(HANDLE, succeeded=False, updateListing=False, cacheToDisc=False)


# --------------------------------------------------------------------------
# Browsing a source
# --------------------------------------------------------------------------
def browse_source():
    source_id = PARAMS.get('source_id')
    source = sources.get_source(source_id)
    if not source:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    if source.get('type') == sources.TYPE_M3U:
        return m3u_menu(source)
    return xtream_menu(source)


def _channel_context(source_id, channel):
    key = channel['key']
    hide_url = build_url(action='hide_channel', source_id=source_id, key=key,
                          label=channel['name'])
    add_list_url = build_url(action='add_to_list', source_id=source_id, key=key,
                              name=channel['name'], url=channel['url'],
                              logo=channel.get('logo', ''), group=channel.get('group', ''))
    prefix_url = build_url(action='hide_prefix', source_id=source_id, group=channel.get('group', ''),
                           label=channel['name'])
    return [
        (_ctx(L(30293)), 'RunPlugin({0})'.format(add_list_url)),
        (_ctx(L(30242)), 'RunPlugin({0})'.format(hide_url)),
        (_ctx(L(30406)), 'RunPlugin({0})'.format(prefix_url)),
    ]


def _live_marks(label, catchup, guide):
    marks = ([L(30330)] if catchup else []) + ([L(30336)] if guide else [])
    if not marks:
        return label
    return '{0} [COLOR grey]· {1}[/COLOR]'.format(label, ' · '.join(marks))


def _catchup_context(source_id, stream_id, name, logo):
    url = build_url(action='catchup', source_id=source_id, stream_id=stream_id, name=name, logo=logo)
    return (_ctx(L(30331)), 'Container.Update({0})'.format(url))


def _epg_context(source_id, stream_id, name, logo, live_url):
    url = build_url(action='epg', source_id=source_id, stream_id=stream_id, name=name, logo=logo, live_url=live_url)
    return (_ctx(L(30337)), 'Container.Update({0})'.format(url))


def _live_stream_id(url):
    if db.url_kind(url) != 'live':
        return None
    match = db.STREAM_ID_RE.search(url or '')
    return match.group(1) if match else None


_ACTIVE = None


def _rec_key(url):
    """The channel a live recording records, as a short hash (kept in the database for the server's recordings)."""
    address = recapi.live_recording_url((url or '').split('|')[0])
    return hashlib.sha1(address.encode('utf-8')).hexdigest()


def _server_status(max_age=20):
    """[(id, status)] of the recordings on the recording server, kept for a few seconds so that a list does not ask every time."""
    cached = storage.load_mem('serverstatus', {})
    if cached and time.time() - cached.get('ts', 0) < max_age:
        return cached.get('rows', [])
    rows = [(str(r.get('id')), r.get('status')) for r in recapi.list_recordings(timeout=4)]
    storage.save_mem('serverstatus', {'ts': time.time(), 'rows': rows})
    return rows


def _forget_server_status():
    storage.save_mem('serverstatus', {})


def _active_recordings():
    """{channel address: (where, id)} of the channels being recorded now; worked out once per run."""
    global _ACTIVE
    if _ACTIVE is not None:
        return _ACTIVE
    active = {}
    try:
        with db.session() as conn:
            for row in db.rec_with_status(conn, 'recording'):
                if row['kind'] == 'live':
                    active[_rec_key(row['url'])] = ('local', row['id'])
    except Exception:
        pass
    try:
        with db.session() as conn:  # the channels myIPTV asked the recording server to record
            mine = db.rec_server_mine(conn)
        if mine and recapi.configured():
            rows = dict(_server_status())
            gone = []
            for rec_id, channel in mine.items():
                if rows.get(rec_id) == 'recording':
                    active[channel] = ('server', rec_id)
                elif rec_id not in rows or rows[rec_id] not in ('scheduled', 'recording'):
                    gone.append(rec_id)
            if gone:
                with db.session() as conn:
                    for rec_id in gone:
                        db.unhide_channel(conn, db.REC_MINE, rec_id)
    except Exception:
        pass  # recording server not reachable: no marks, and the list still opens
    _ACTIVE = active
    return active


def _stop_recording_context(active):
    return (_ctx(L(30386)), 'RunPlugin({0})'.format(build_url(action='rec_stop', src=active[0], id=active[1],
                                                               status='recording')))


def _apply_live_extras(li, context, source_id, name, logo, url, catchup_id=None, epg_id=None, known=False):
    """Add the guide / catch-up / recording context entries to a live channel item.

    catchup_id and epg_id are the channel's stream id when the entry is offered; what they show is asked of
    the service only when the user opens it. known: the service told us which channels have them (Xtream), so
    the item is marked.
    """
    active = _active_recordings().get(_rec_key(url))
    if known == 'catchup':  # only the catch-up channels are known
        label = _live_marks(li.getLabel(), catchup_id, None)
    else:
        label = _live_marks(li.getLabel(), catchup_id, epg_id) if known else li.getLabel()
    li.setLabel('{0} [COLOR red]\u25cf {1}[/COLOR]'.format(label, L(30382)) if active else label)
    if active:
        context.append(_stop_recording_context(active))
    else:
        record_url = build_url(action='record_live', source_id=source_id, name=name, logo=logo, url=url,
                               stream_id=epg_id or '')
        context.append((_ctx(L(30372)), 'RunPlugin({0})'.format(record_url)))
    schedule_url = build_url(action='record_schedule', source_id=source_id, name=name, logo=logo, url=url)
    context.append((_ctx(L(30443)), 'RunPlugin({0})'.format(schedule_url)))
    if epg_id:
        context.insert(0, _epg_context(source_id, epg_id, name, logo, url))
    if catchup_id:
        context.insert(0, _catchup_context(source_id, catchup_id, name, logo))


def _channel_list_item(source_id, channel, api=False, archive=None):
    """M3U channel. api: the list is from an Xtream panel, so its guide and catch-up can be asked on demand.
    archive: {stream_id: days} of the channels the playlist says have catch-up."""
    li = xbmcgui.ListItem(label=channel['name'])
    _mark_hide(li, channel['key'], channel['name'])
    logo = channel.get('logo', '')
    li.setArt({'icon': logo or 'DefaultAddonPVRClient.png', 'thumb': logo})
    li.setInfo('video', {'title': channel['name']})
    li.setProperty('IsPlayable', 'true')
    context = _channel_context(source_id, channel)
    stream_id = _live_stream_id(channel['url'])
    offered = stream_id if api and stream_id else None
    catchup_id = offered if offered and archive and offered in archive else None
    _apply_live_extras(li, context, source_id, channel['name'], logo, channel['url'], catchup_id, offered,
                       known='catchup')
    li.addContextMenuItems(context)
    return li


def _ensure_m3u_cache(source, force=False):
    """Make sure the playlist is cached in SQLite.

    Re-downloads it when forced or when the last check is older than the configured
    interval; the database is only rebuilt if the content hash actually changed.
    """
    source_id = source['id']
    with db.session() as conn:
        meta = db.m3u_meta(conn, source_id)
        # A cached list without channels is a failed download kept by an older version: try again
        if meta and not db.m3u_has_channels(conn, source_id):
            meta = None
    if meta and not force:
        days = m3u_refresh_days()
        if not _SYNC or not days or time.time() - meta[0] < days * 86400:
            _m3u_archive_from_api(source)
            return True

    progress = xbmcgui.DialogProgressBG()
    progress.create('myIPTV', L(30257))
    try:
        text = m3u_parser.fetch_text(source['url'])
        if not m3u_parser.is_playlist(text):  # refused (e.g. HTTP 401) or not a list: keep what we had
            raise ValueError('the server did not return a playlist')
        digest = hashlib.sha1(text.encode('utf-8')).hexdigest()
        progress.update(40)
        if meta and meta[1] == digest:
            with db.session() as conn:
                db.m3u_touch(conn, source_id)
            _m3u_archive_from_api(source, retry=True)
            if force:
                notify(L(30317))
            return True
        channels = m3u_parser.parse_text(text)
        progress.update(70)
        with db.session() as conn:
            added, removed = db.m3u_store(conn, source_id, channels, digest)
        progress.update(85)
        _m3u_archive_from_api(source, retry=True)
        if meta:
            notify(L(30316).format(added, removed))
        return True
    except Exception:
        if meta:
            notify(L(30318), xbmcgui.NOTIFICATION_WARNING)
            return True
        notify(L(30256), xbmcgui.NOTIFICATION_ERROR)
        return False
    finally:
        progress.close()


def _m3u_archive_from_api(source, retry=False):
    """Catch-up channels of an Xtream-generated M3U list (get.php) whose playlist does not say which channels
    have it: asked of the panel's API (tv_archive) and matched to the list by stream id.

    Only when the playlist declared none. Without retry it is asked once per cached list (cleared when the
    list changes), so opening menus does not query the panel every time.
    """
    source_id = source['id']
    with db.session() as conn:
        if db.archive_streams(conn, source_id) or (not retry and db.archive_api_checked(conn, source_id)):
            return
    client = _archive_client(source, timeout=60)
    if not client:
        return
    days = {}
    try:
        for item in client.iter_json_array('get_live_streams'):
            if str(item.get('tv_archive')) == '1':
                days[str(item.get('stream_id'))] = _safe_int(item.get('tv_archive_duration'))
    except Exception as exc:
        xbmc.log('myIPTV: catch-up channels from the panel failed: {0!r}'.format(exc), xbmc.LOGWARNING)
    with db.session() as conn:
        if days:
            by_stream = db.m3u_live_channels_by_stream(conn, source_id)  # in playlist order
            entries = [(sid, days[sid], name, logo, grp, key)
                       for sid, (key, name, logo, grp) in by_stream.items() if sid in days]
            db.archive_store(conn, source_id, entries)
        db.archive_api_mark(conn, source_id)


_KIND_LABELS = {'live': 30235, 'vod': 30236, 'series': 30237}


def _visible_catchup_channels(source):
    """The service's catch-up channels that are visible right now (hidden groups and channels left out)."""
    source_id = source['id']
    is_xtream = source.get('type') == sources.TYPE_XTREAM
    snap = hidden.snapshot()
    with db.session() as conn:
        channels = db.archive_channels(conn, source_id)
    return [c for c in channels
            if not snap.group_hidden(source_id, 'live:' + c['group'] if is_xtream else c['group'])
            and not snap.channel_hidden(source_id, c['hide_key'])]


def _add_service_extras(source_id, show_catchup=True):
    """'Catch-up channels', 'Hidden Items' and 'Reload channels' at the end of a service's menu."""
    if show_catchup:
        source = sources.get_source(source_id)
        count = len(_visible_catchup_channels(source)) if source else 0
        li = xbmcgui.ListItem(label='{0} ({1})'.format(L(30334), count))
        li.setArt({'icon': 'DefaultPVRGuide.png'})
        xbmcplugin.addDirectoryItem(HANDLE, build_url(action='catchup_channels', source_id=source_id),
                                    li, isFolder=True)
    hidden_li = xbmcgui.ListItem(label=L(30203))
    hidden_li.setArt({'icon': 'DefaultPlaylist.png'})
    xbmcplugin.addDirectoryItem(HANDLE, build_url(action='hidden_menu', source_id=source_id),
                                hidden_li, isFolder=True)
    refresh_li = xbmcgui.ListItem(label=L(30255))
    refresh_li.setArt({'icon': 'DefaultAddonsUpdates.png'})
    xbmcplugin.addDirectoryItem(HANDLE, build_url(action='refresh_source', source_id=source_id),
                                refresh_li, isFolder=True)


def _m3u_has_catchup(source_id):
    with db.session() as conn:
        return bool(db.archive_streams(conn, source_id))


def m3u_menu(source, update_listing=False):
    """Live TV / Movies / Series split, like Xtream; lists with a single kind go straight to the groups."""
    source_id = source['id']
    if not _ensure_m3u_cache(source):
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    with db.session() as conn:
        kinds = db.m3u_kinds(conn, source_id, hidden.is_show_hidden_enabled(source_id))
    if len(kinds) <= 1:
        return _render_m3u_groups(source_id, None, show_refresh=True, update_listing=update_listing)
    for kind, count in kinds:
        li = xbmcgui.ListItem(label='{0} ({1})'.format(L(_KIND_LABELS[kind]), count))
        li.setArt({'icon': 'DefaultFolder.png'})
        url = build_url(action='m3u_groups', source_id=source_id, kind=kind)
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    _add_service_extras(source_id, _m3u_has_catchup(source_id))
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, updateListing=update_listing, cacheToDisc=False)


def m3u_groups():
    source = sources.get_source(PARAMS.get('source_id'))
    if not source or not _ensure_m3u_cache(source):
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    _render_m3u_groups(source['id'], PARAMS.get('kind'))


def _render_m3u_groups(source_id, kind, show_refresh=False, update_listing=False):
    with db.session() as conn:
        groups = db.m3u_groups(conn, source_id, hidden.is_show_hidden_enabled(source_id), kind)

    if not groups:
        notify(L(30247))
    for group, count in groups:
        li = xbmcgui.ListItem(label='{0} ({1})'.format(group, count))
        li.setArt({'icon': 'DefaultFolder.png'})
        hide_url = build_url(action='hide_group', source_id=source_id, group=group)
        _mark_hide(li, group, group)
        prefix_url = build_url(action='hide_group_prefix', source_id=source_id, kind=kind or '', label=group)
        li.addContextMenuItems([(_ctx(L(30240)), 'RunPlugin({0})'.format(hide_url)),
                                (_ctx(L(30413)), 'RunPlugin({0})'.format(prefix_url))])
        url = build_url(action='m3u_channels', source_id=source_id, group=group)
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)

    if show_refresh:
        _add_service_extras(source_id, _m3u_has_catchup(source_id))
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, updateListing=update_listing, cacheToDisc=False)


def _reload(source):
    if source.get('type') == sources.TYPE_M3U:
        _ensure_m3u_cache(source, force=True)
    elif _refresh_xtream_counts(source):
        notify(L(30335))


def refresh_source():
    source = sources.get_source(PARAMS.get('source_id'))
    if not source:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    _reload(source)
    if source.get('type') == sources.TYPE_M3U:
        m3u_menu(source, update_listing=True)
    else:
        xtream_menu(source, update_listing=True)


def reload_source():
    source = sources.get_source(PARAMS.get('source_id'))
    if source:
        _reload(source)


def catchup_channels():
    """All channels of a service that have catch-up; opening one lists its past programmes."""
    source = sources.get_source(PARAMS.get('source_id'))
    if not source or (source.get('type') == sources.TYPE_XTREAM and not _ensure_xtream_counts(source)):
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    source_id = source['id']
    channels = _visible_catchup_channels(source)
    for channel in channels:
        li = xbmcgui.ListItem(label='{0} [COLOR grey]({1} · {2})[/COLOR]'.format(
            channel['name'], channel['group'], L(30333).format(channel['days'])))
        li.setArt({'icon': channel['logo'] or 'DefaultAddonPVRClient.png', 'thumb': channel['logo']})
        url = build_url(action='catchup', source_id=source_id, stream_id=channel['stream_id'],
                        name=channel['name'], logo=channel['logo'])
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    if not channels:
        notify(L(30332))
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def m3u_channels():
    source_id = PARAMS.get('source_id')
    group = PARAMS.get('group', '')
    source = sources.get_source(source_id)
    if not source or not _ensure_m3u_cache(source):
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    show = PARAMS.get('show')
    show_hidden = hidden.is_show_hidden_enabled(source_id)
    with db.session() as conn:
        is_series_group = show is None and db.m3u_group_kind(conn, source_id, group) == 'series'
        shows = db.m3u_shows(conn, source_id, group, show_hidden) if is_series_group else []
        if show is not None:
            channels = db.m3u_episodes(conn, source_id, group, show, show_hidden)
        elif is_series_group:
            channels = db.m3u_episodes(conn, source_id, group, None, show_hidden)  # items without S01E01 in the name
        else:
            channels = db.m3u_channels(conn, source_id, group, show_hidden)
        archive = db.archive_streams(conn, source_id)
    api = _archive_client(source) is not None

    for show_name, count, logo in shows:
        li = xbmcgui.ListItem(label='{0} [COLOR grey]({1})[/COLOR]'.format(show_name, count))
        li.setArt({'icon': logo or 'DefaultTVShows.png', 'thumb': logo or ''})
        _mark_hide(li, db.show_key(group, show_name), show_name)
        li.addContextMenuItems([_hide_series_context(source_id, db.show_key(group, show_name), show_name, group),
                                _prefix_context(source_id, show_name, group=group, shows='1')])
        url = build_url(action='m3u_channels', source_id=source_id, group=group, show=show_name)
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    for channel in channels:
        li = _channel_list_item(source_id, channel, api, archive)
        if channel.get('show'):  # the label stays the full name, e.g. "Show (2024) S01 E01"
            li.setInfo('video', {'title': channel['name'], 'tvshowtitle': channel['show'],
                                 'season': channel['season'], 'episode': channel['episode'],
                                 'mediatype': 'episode'})
        add_playable(channel['url'], li)
    if not channels and not shows:
        notify(L(30246))
    xbmcplugin.setContent(HANDLE, 'episodes' if show is not None else ('files' if shows else 'videos'))
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def _m3u_matches(source, term, include_hidden):
    if not _ensure_m3u_cache(source):
        return []
    with db.session() as conn:
        return db.m3u_search(conn, source['id'], term, include_hidden)


# --------------------------------------------------------------------------
# Xtream Codes browsing
# --------------------------------------------------------------------------
def _refresh_xtream_counts(source):
    """Cache the categories and the item/category pairs of an Xtream service, to count what is visible.

    The lists are read item by item, so even the very large ones do not fill the memory.
    """
    progress = xbmcgui.DialogProgressBG()
    progress.create('myIPTV', L(30257))
    try:
        client = _archive_client(source, timeout=120)
        kinds = (('live', client.get_live_categories, 'get_live_streams', 'stream_id'),
                 ('vod', client.get_vod_categories, 'get_vod_streams', 'stream_id'),
                 ('series', client.get_series_categories, 'get_series', 'series_id'))
        categories = {kind: [(str(c.get('category_id')), c.get('category_name', '')) for c in categories_fn()]
                      for kind, categories_fn, _action, _key in kinds}
        with db.session() as conn:
            db.xtream_begin(conn, source['id'], categories)
        names = dict(categories['live'])
        archive = []
        for step, (kind, _categories_fn, action, id_key) in enumerate(kinds):
            rows = []

            def flush(rows=rows, kind=kind):
                if rows:
                    with db.session() as conn:
                        if kind == 'series':
                            db.xtream_add_series(conn, source['id'], rows)
                        else:
                            db.xtream_add(conn, source['id'], kind, rows)
                    del rows[:]

            for item in client.iter_json_array(action):
                if kind == 'series':  # series are listed directly, by name
                    rows.append((str(item.get('series_id')), item.get('name') or '?',
                                 item.get('cover') or '', str(item.get('category_id'))))
                else:
                    has_archive = kind == 'live' and str(item.get('tv_archive')) == '1'
                    rows.append((str(item.get(id_key)), str(item.get('category_id')), item.get('name') or '?',
                                 item.get('stream_icon') or '', item.get('container_extension') or '',
                                 int(has_archive), (item.get('epg_channel_id') or '').strip()))
                    if has_archive:  # same pass: the catch-up channels
                        archive.append((str(item.get('stream_id')), _safe_int(item.get('tv_archive_duration')),
                                        item.get('name', '?'), item.get('stream_icon', ''),
                                        str(item.get('category_id'))))
                if len(rows) >= 5000:
                    flush()
            flush()
            progress.update(33 * (step + 1))
        entries = [(sid, days, name, logo, names.get(cid, ''), 'live:' + sid) for sid, days, name, logo, cid in archive]
        with db.session() as conn:
            db.archive_store(conn, source['id'], entries, mark_checked=False)
            db.xtream_finish(conn, source['id'])
    except Exception:
        return False
    finally:
        progress.close()
    return True


def _ensure_xtream_counts(source):
    """True when the service's counters are cached, refreshing them when older than the update interval."""
    with db.session() as conn:
        checked = db.xtream_counts_checked_at(conn, source['id'])
    days = m3u_refresh_days()
    if checked and (not _SYNC or not days or time.time() - checked < days * 86400):
        return True
    return _refresh_xtream_counts(source) or checked is not None


def xtream_menu(source, update_listing=False):
    source_id = source['id']
    totals = {}
    has_catchup = False
    if _ensure_xtream_counts(source):
        with db.session() as conn:
            show_hidden = hidden.is_show_hidden_enabled(source_id)
            totals = db.xtream_kind_groups(conn, source_id, show_hidden)  # live and vod count their categories
            totals['series'] = len(db.xtream_visible_series(conn, source_id, show_hidden))  # series count series
            has_catchup = bool(db.archive_streams(conn, source_id))
    items = [
        (L(30235), 'live'),
        (L(30236), 'vod'),
        (L(30237), 'series'),
    ]
    for label, stream_type in items:
        if stream_type in totals:
            label = '{0} ({1})'.format(label, totals[stream_type])
        li = xbmcgui.ListItem(label=label)
        li.setArt({'icon': 'DefaultFolder.png'})
        if stream_type == 'series':  # Series -> list of series -> episodes, with no category level
            url = build_url(action='xtream_all_series', source_id=source_id)
        else:
            url = build_url(action='xtream_categories', source_id=source_id, stream_type=stream_type)
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    _add_service_extras(source_id, has_catchup)
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, updateListing=update_listing, cacheToDisc=False)


def _get_client(source):
    return XtreamClient(source['url'], source.get('username', ''), source.get('password', ''), REQUEST_TIMEOUT)


def _xtream_category_names(client):
    cat_names = {}
    for cats_fn in (client.get_live_categories, client.get_vod_categories, client.get_series_categories):
        for cat in cats_fn():
            cat_names[cat.get('category_id')] = cat.get('category_name', '')
    return cat_names


def _xtream_search_items(source, term, include_hidden):
    """Return (url, ListItem, is_folder) tuples for Xtream streams/series matching term, read from the local index."""
    source_id = source['id']
    if not _ensure_xtream_counts(source):
        return []
    client = _get_client(source)
    with db.session() as conn:
        found = db.xtream_search(conn, source_id, term, include_hidden)
        series = db.xtream_search_series(conn, source_id, term, include_hidden)
    results = []
    for stream_type, stream_id, name, logo, ext, archive, epg, cat_name in found:
        key = '{0}:{1}'.format(stream_type, stream_id)
        if stream_type == 'live':
            url = client.live_stream_url(stream_id, stream_ext())
        else:
            url = client.vod_stream_url(stream_id, ext or 'mp4')
        li = xbmcgui.ListItem(label='[COLOR grey]{0}:[/COLOR] {1}'.format(cat_name, name))
        li.setArt({'icon': logo or 'DefaultAddonPVRClient.png', 'thumb': logo})
        li.setInfo('video', {'title': name})
        li.setProperty('IsPlayable', 'true')
        hide_url = build_url(action='hide_channel', source_id=source_id, key=key, label=name)
        add_list_url = build_url(action='add_to_list', source_id=source_id, key=key,
                                 name=name, url=url, logo=logo, group=cat_name)
        context = [
            (_ctx(L(30293)), 'RunPlugin({0})'.format(add_list_url)),
            (_ctx(L(30242)), 'RunPlugin({0})'.format(hide_url)),
        ]
        if stream_type == 'live':
            _apply_live_extras(li, context, source_id, name, logo, url,
                               stream_id if archive else None, stream_id if epg else None, known=True)
        li.addContextMenuItems(context)
        results.append((url, li, False))
    for series_id, name, cover, cat_name in series:
        key = 'series:{0}'.format(series_id)
        li = xbmcgui.ListItem(label='[COLOR grey]{0}:[/COLOR] {1}'.format(cat_name, name))
        li.setArt({'icon': cover or 'DefaultFolder.png', 'thumb': cover or ''})
        li.addContextMenuItems([_hide_series_context(source_id, key, name)])
        url = build_url(action='xtream_episodes', source_id=source_id, series_id=series_id, series_name=name)
        results.append((url, li, True))
    return results


def global_search():
    # The menu entry carries a number that changes each time the menu is drawn. Kodi opens the same address
    # again when you come back from a channel played from the results (or refresh the list): the term typed
    # for that number is kept, so the results come back instead of asking again. A new draw of the menu asks.
    token = PARAMS.get('n', '')
    term = PARAMS.get('term')
    if not term and token:
        saved = storage.load_mem('search_last', {})
        if saved.get('n') == token:
            term = saved.get('term')
    if not term:
        term = xbmcgui.Dialog().input(L(30281))
        if not term:
            return main_menu()
        if token:
            storage.save_mem('search_last', {'n': token, 'term': term})

    snap = hidden.snapshot()
    collected = []  # (url, li, is_folder, base_label, source_name)
    for source in sources.get_sources():
        source_name = source.get('name', '?')
        if source.get('type') == sources.TYPE_M3U:
            matches = _m3u_matches(source, term, snap.shows_hidden(source["id"]))
            api = _archive_client(source) is not None
            with db.session() as conn:
                archive = db.archive_streams(conn, source['id'])
            series_hits = {}  # (group, show) -> episodes found; one folder per series instead of every episode
            for channel in matches:
                if channel.get('show'):
                    key = (channel['group'], channel['show'])
                    series_hits[key] = series_hits.get(key, 0) + 1
                    continue
                li = _channel_list_item(source['id'], channel, api, archive)
                collected.append((channel['url'], li, False, li.getLabel(), source_name))
            for (group, show_name), count in series_hits.items():
                li = xbmcgui.ListItem(label='{0} [COLOR grey]({1})[/COLOR]'.format(show_name, count))
                li.setArt({'icon': 'DefaultTVShows.png'})
                li.addContextMenuItems([_hide_series_context(source['id'], db.show_key(group, show_name),
                                                             show_name, group)])
                url = build_url(action='m3u_channels', source_id=source['id'], group=group, show=show_name)
                collected.append((url, li, True, li.getLabel(), source_name))
        else:
            try:
                items = _xtream_search_items(source, term, snap.shows_hidden(source['id']))
            except Exception as exc:
                xbmc.log('myIPTV: search in {0} failed: {1}'.format(source_name, exc), xbmc.LOGERROR)
                continue
            for url, li, is_folder in items:
                collected.append((url, li, is_folder, li.getLabel(), source_name))

    for url, li, is_folder, base_label, source_name in collected:
        li.setLabel(_suffix_label(base_label, source_name))
        if is_folder:
            xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
        else:
            add_playable(url, li)
    if not collected:
        notify(L(30282))
    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def xtream_categories():
    source_id = PARAMS.get('source_id')
    stream_type = PARAMS.get('stream_type', 'live')
    source = sources.get_source(source_id)
    if not source:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    if not _ensure_xtream_counts(source):  # the index is the only source; it is built once, then updated by sync
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    with db.session() as conn:
        categories = [{'category_id': cid, 'category_name': name}
                      for cid, name in db.xtream_category_list(conn, source_id, stream_type)]
    snap = hidden.snapshot()
    visible_cats = [c for c in categories
                    if not snap.group_hidden(source_id, '{0}:{1}'.format(
                        stream_type, c.get('category_name', '?')))]
    if not visible_cats:
        notify(L(30247))
    with db.session() as conn:
        counts = db.xtream_counts(conn, source_id, stream_type, hidden.is_show_hidden_enabled(source_id))
    for cat in visible_cats:
        name = cat.get('category_name', '?')
        cat_id = cat.get('category_id', '')
        group_key = '{0}:{1}'.format(stream_type, name)
        li = xbmcgui.ListItem(label='{0} ({1})'.format(name, counts.get(str(cat_id), 0)) if counts else name)
        li.setArt({'icon': 'DefaultFolder.png'})
        hide_url = build_url(action='hide_group', source_id=source_id, group=group_key)
        _mark_hide(li, group_key, name)
        prefix_url = build_url(action='hide_group_prefix', source_id=source_id, stream_type=stream_type, label=name)
        li.addContextMenuItems([(_ctx(L(30240)), 'RunPlugin({0})'.format(hide_url)),
                                (_ctx(L(30413)), 'RunPlugin({0})'.format(prefix_url))])
        url = build_url(action='xtream_streams', source_id=source_id, stream_type=stream_type,
                         category_id=cat_id, category_name=name)
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def xtream_streams():
    source_id = PARAMS.get('source_id')
    stream_type = PARAMS.get('stream_type', 'live')
    category_id = PARAMS.get('category_id', '')
    category_name = PARAMS.get('category_name', '')
    source = sources.get_source(source_id)
    if not source:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    if not _ensure_xtream_counts(source):
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    client = _get_client(source)  # only to build the playing addresses
    with db.session() as conn:
        streams = [{'stream_id': row[0], 'name': row[1], 'stream_icon': row[2] or '',
                    'container_extension': row[3] or '', 'tv_archive': '1' if row[4] else '0',
                    'epg_channel_id': row[5] or ''}
                   for row in db.xtream_category_items(conn, source_id, stream_type, category_id)]
    snap = hidden.snapshot()
    visible = [s for s in streams if not snap.channel_hidden(
        source_id, '{0}:{1}'.format(stream_type, s.get('stream_id')))]
    for stream in visible:
        stream_id = stream.get('stream_id')
        name = stream.get('name', '?')
        logo = stream.get('stream_icon', '')
        key = '{0}:{1}'.format(stream_type, stream_id)
        if stream_type == 'live':
            url = client.live_stream_url(stream_id, stream_ext())
        else:
            ext = stream.get('container_extension') or 'mp4'
            url = client.vod_stream_url(stream_id, ext)
        li = xbmcgui.ListItem(label=name)
        li.setArt({'icon': logo or 'DefaultAddonPVRClient.png', 'thumb': logo})
        li.setInfo('video', {'title': name})
        li.setProperty('IsPlayable', 'true')
        hide_url = build_url(action='hide_channel', source_id=source_id, key=key, label=name)
        add_list_url = build_url(action='add_to_list', source_id=source_id, key=key,
                                  name=name, url=url, logo=logo, group=category_name)
        _mark_hide(li, key, name)
        prefix_url = build_url(action='hide_prefix', source_id=source_id, stream_type=stream_type,
                               category_id=category_id, label=name)
        context = [
            (_ctx(L(30293)), 'RunPlugin({0})'.format(add_list_url)),
            (_ctx(L(30242)), 'RunPlugin({0})'.format(hide_url)),
            (_ctx(L(30406)), 'RunPlugin({0})'.format(prefix_url)),
        ]
        if stream_type == 'live':
            catchup_id = stream_id if str(stream.get('tv_archive')) == '1' else None
            has_guide = (stream.get('epg_channel_id') or '').strip()
            _apply_live_extras(li, context, source_id, name, logo, url, catchup_id,
                               stream_id if has_guide else None, known=True)
        li.addContextMenuItems(context)
        add_playable(url, li)
    if not visible:
        notify(L(30246))
    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def _archive_client(source, timeout=REQUEST_TIMEOUT):
    """Xtream client for catch-up: the source itself, or the panel behind an Xtream-generated M3U link."""
    if source.get('type') == sources.TYPE_XTREAM:
        return XtreamClient(source['url'], source.get('username', ''), source.get('password', ''), timeout)
    creds = credentials_from_m3u_url(source.get('url'))
    return XtreamClient(creds[0], creds[1], creds[2], timeout) if creds else None


def epg_guide():
    """Current and upcoming programmes of a channel; the one on now plays the live channel."""
    source_id = PARAMS.get('source_id', '')
    logo = PARAMS.get('logo', '')
    live_url = PARAMS.get('live_url', '')
    now = time.time()
    source = sources.get_source(source_id)
    client = _archive_client(source, timeout=20) if source else None
    programmes = []
    if client:  # asked of the service now, for this channel only
        try:
            programmes = client.get_epg(PARAMS.get('stream_id', ''))
        except Exception:
            notify(L(30256), xbmcgui.NOTIFICATION_ERROR)
    if not programmes:
        notify(L(30339))
    for prog in programmes:
        start, stop = time.localtime(prog['start_ts']), time.localtime(prog['stop_ts'])
        on_now = prog['start_ts'] <= now < prog['stop_ts']
        if on_now:
            label = '[COLOR yellow]{0} {1}-{2}[/COLOR]  {3}'.format(
                L(30338), time.strftime('%H:%M', start), time.strftime('%H:%M', stop), prog['title'])
        else:
            label = '[COLOR grey]{0}[/COLOR]  {1}'.format(time.strftime('%d/%m %H:%M', start), prog['title'])
        li = xbmcgui.ListItem(label=label)
        li.setArt({'icon': logo or 'DefaultAddonPVRClient.png', 'thumb': logo})
        li.setInfo('video', {'title': prog['title'], 'plot': prog['description'],
                             'duration': prog['stop_ts'] - prog['start_ts']})
        active = _active_recordings().get(_rec_key(live_url)) if on_now else None
        if active:
            li.addContextMenuItems([_stop_recording_context(active)])
        else:
            li.addContextMenuItems([(_ctx(L(30372) if on_now else L(30393)), 'RunPlugin({0})'.format(build_url(
                action='record_programme', name=PARAMS.get('name', ''), logo=logo, url=live_url, title=prog['title'],
                start_ts=prog['start_ts'], stop_ts=prog['stop_ts'])))])
        if on_now:
            li.setProperty('IsPlayable', 'true')
            url = live_url
        else:
            url = build_url(action='noop')
        # a programme on air plays through the add-on, which marks it as started from myIPTV
        xbmcplugin.addDirectoryItem(HANDLE, build_url(action='play', u=net.with_agent(url)) if on_now else url,
                                    li, isFolder=False)
    xbmcplugin.setContent(HANDLE, 'videos')
    # Keep the time order and show the full label (the default mask would show only the title).
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_NONE, labelMask='%L')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


# --------------------------------------------------------------------------
# Recordings: the plugin only adds / changes the jobs; the service (service.py) does the recording
# --------------------------------------------------------------------------
def _use_server():
    return xbmcaddon.Addon().getSetting('rec_mode') not in ('', 'Local')


def _rec_folder():
    """The local recordings folder from the settings; offers to open the settings when it is not set."""
    folder = xbmcaddon.Addon().getSetting('rec_folder').strip()
    if folder:
        return folder
    if xbmcgui.Dialog().yesno('myIPTV', L(30373)):
        ADDON.openSettings()
    return ''


def _rec_ready():
    """True when recordings can be made: the folder (local) or the recording server address and key are set."""
    if not _use_server():
        return bool(_rec_folder())
    if recapi.configured():
        return True
    if xbmcgui.Dialog().yesno('myIPTV', L(30402)):
        ADDON.openSettings()
    return False


def _catchup_padded(start, minutes, pad_start, pad_end):
    """The archive's start ('YYYY-MM-DD HH:MM:SS', the service's own clock) moved pad_start minutes earlier, and the
    minutes to ask for with both margins; unchanged when the start cannot be read."""
    try:
        moved = time.gmtime(calendar.timegm(time.strptime(start[:16], '%Y-%m-%d %H:%M')) - pad_start * 60)
    except (ValueError, TypeError):
        return start, minutes
    return time.strftime('%Y-%m-%d %H:%M:00', moved), minutes + pad_start + pad_end


def _rec_pad(setting, default):
    try:
        return max(0, int(xbmcaddon.Addon().getSetting(setting))) * 60
    except ValueError:
        return default * 60


def _server_call(method, path, payload=None):
    """A request to the recording server; tells the user what went wrong and returns None when it failed."""
    try:
        return recapi.call(method, path, payload)
    except recapi.ApiError as exc:
        if exc.code == 401:
            notify(L(30397), xbmcgui.NOTIFICATION_ERROR)
        elif exc.code == 409:
            raise
        else:
            notify(L(30401).format(exc.message), xbmcgui.NOTIFICATION_ERROR)
    except Exception as exc:
        notify(L(30398).format(exc), xbmcgui.NOTIFICATION_ERROR)
    return None


def _rec_add(kind, name, title, url, logo, start_ts, end_ts):
    label = ' - '.join(p for p in (name, title) if p)
    if _use_server():
        payload = {'name': label, 'title': title or name, 'url': recapi.live_recording_url(url) if kind == 'live' else url}
        if kind == 'catchup':
            payload['catchup'] = True
            payload['aired'] = recapi.iso(start_ts)
        else:
            payload['end'] = recapi.iso(end_ts)
            if start_ts > time.time() + 30:
                payload['start'] = recapi.iso(start_ts)
        created = _server_call('POST', '/api/recordings', payload)
        if created is None:
            return
        _forget_server_status()
        if kind == 'live' and isinstance(created, dict) and created.get('id') is not None:
            with db.session() as conn:
                db.rec_server_mine_add(conn, created['id'], _rec_key(url))
    else:
        with db.session() as conn:
            db.rec_add(conn, kind, name, title, url, logo, start_ts, end_ts)
    if start_ts > time.time() + 30:
        notify(L(30380).format(label))
    else:
        notify(L(30379).format(label))


def record_live():
    """Record a live channel: until the end of the programme on now (when the guide knows it) or for a set time."""
    if not _rec_ready():
        return
    name, now = PARAMS.get('name', ''), int(time.time())
    labels, ends, title = [], [], ''
    if PARAMS.get('stream_id'):
        source = sources.get_source(PARAMS.get('source_id', ''))
        client = _archive_client(source, timeout=8) if source else None
        try:
            programmes = client.get_epg(PARAMS['stream_id'], limit=3) if client else []
        except Exception:
            programmes = []
        current = [p for p in programmes if p['start_ts'] <= now < p['stop_ts']]
        if current:
            title = current[0]['title']
            labels.append(L(30375).format(title, time.strftime('%H:%M', time.localtime(current[0]['stop_ts']))))
            ends.append(current[0]['stop_ts'] + _rec_pad('rec_pad_end', 5))
    for minutes in (30, 60, 120, 180):
        labels.append(L(30376).format(minutes))
        ends.append(now + minutes * 60)
    labels.append(L(30377))
    choice = xbmcgui.Dialog().select(L(30374), labels)
    if choice < 0:
        return
    if choice == len(labels) - 1:
        value = xbmcgui.Dialog().numeric(0, L(30378))
        if not value or not value.isdigit() or int(value) <= 0:
            return
        end = now + int(value) * 60
        title = ''
    else:
        end = ends[choice]
        if not (PARAMS.get('stream_id') and title and choice == 0):
            title = ''
    _rec_add('live', name, title, PARAMS.get('url', ''), PARAMS.get('logo', ''), now, end)


def _parse_numbers(value, sep, count):
    """The numbers of a Kodi numeric dialog answer ('12/ 3/2026', ' 9:05'), or None when it cannot be read."""
    parts = [p.strip() for p in (value or '').split(sep)]
    if len(parts) != count or not all(p.isdigit() for p in parts):
        return None
    return [int(p) for p in parts]


def _ask_time(heading, default):
    """A time of day from the user as (hour, minute), or None when cancelled or not valid."""
    numbers = _parse_numbers(xbmcgui.Dialog().numeric(2, heading, default), ':', 2)
    if not numbers or numbers[0] > 23 or numbers[1] > 59:
        return None
    return numbers[0], numbers[1]


def record_schedule():
    """Schedule a recording of a live channel for a day and a start and end time chosen by the user."""
    if not _rec_ready():
        return
    now = time.localtime()
    day = _parse_numbers(xbmcgui.Dialog().numeric(1, L(30444), time.strftime('%d/%m/%Y', now)), '/', 3)
    if not day:
        return
    begin = _ask_time(L(30445), time.strftime('%H:%M', now))
    if not begin:
        return
    end = _ask_time(L(30446), time.strftime('%H:%M', time.localtime(time.time() + 3600)))
    if not end:
        return
    try:
        start_ts = int(time.mktime((day[2], day[1], day[0], begin[0], begin[1], 0, 0, 0, -1)))
        end_ts = int(time.mktime((day[2], day[1], day[0], end[0], end[1], 0, 0, 0, -1)))
    except (OverflowError, ValueError):
        notify(L(30447), xbmcgui.NOTIFICATION_ERROR)
        return
    if time.localtime(start_ts)[:3] != (day[2], day[1], day[0]):  # e.g. 31/02
        notify(L(30447), xbmcgui.NOTIFICATION_ERROR)
        return
    if end_ts <= start_ts:  # ends after midnight
        end_ts += 24 * 3600
    if end_ts <= time.time():
        notify(L(30448), xbmcgui.NOTIFICATION_ERROR)
        return
    if end_ts - start_ts > 12 * 3600:
        notify(L(30449), xbmcgui.NOTIFICATION_ERROR)
        return
    _rec_add('live', PARAMS.get('name', ''), '', PARAMS.get('url', ''), PARAMS.get('logo', ''),
             max(start_ts, int(time.time())), end_ts)


def record_programme():
    """Record a programme of the guide: now when it is on, otherwise scheduled for its start."""
    if not _rec_ready():
        return
    now = int(time.time())
    start, stop = int(PARAMS.get('start_ts', 0)), int(PARAMS.get('stop_ts', 0))
    if stop <= now:
        notify(L(30394), xbmcgui.NOTIFICATION_ERROR)
        return
    begin = now if start <= now else max(now, start - _rec_pad('rec_pad_start', 1))
    _rec_add('live', PARAMS.get('name', ''), PARAMS.get('title', ''), PARAMS.get('url', ''), PARAMS.get('logo', ''),
             begin, stop + _rec_pad('rec_pad_end', 5))


def record_catchup():
    """Record a programme that has already been broadcast, from the service's archive."""
    if not _rec_ready():
        return
    now = int(time.time())
    minutes = max(1, int(PARAMS.get('minutes', 1)))
    try:  # when it was broadcast: it names the recording; it starts now all the same
        aired = min(int(PARAMS.get('aired') or now), now)
    except ValueError:
        aired = now
    # the archive may send it as fast as it can or in real time: leave room for both
    _rec_add('catchup', PARAMS.get('name', ''), PARAMS.get('title', ''), PARAMS.get('url', ''),
             PARAMS.get('logo', ''), aired, now + minutes * 60 + 600)


def _server_rows():
    """The recordings kept by the recording server, in the same shape as the local ones."""
    if not recapi.configured():
        return []
    try:
        listed = recapi.list_recordings()
    except recapi.ApiError as exc:
        notify(L(30397) if exc.code == 401 else L(30401).format(exc.message), xbmcgui.NOTIFICATION_ERROR)
        return []
    except Exception as exc:
        notify(L(30398).format(exc), xbmcgui.NOTIFICATION_ERROR)
        return []
    with db.session() as conn:
        hidden_ids = db.rec_server_hidden(conn)
    ids = {str(item.get('id')) for item in listed}
    # taken off this list before, but with no file on the server: nothing is kept, so the server forgets it and it
    # leaves the other Kodis' lists too
    for item in listed:
        rec_id = str(item.get('id'))
        if rec_id in hidden_ids and not recapi.download_url(item) and item.get('status') not in ('scheduled', 'recording', 'stopping'):
            try:
                recapi.call('DELETE', '/api/recordings/{0}'.format(rec_id), timeout=4)
                ids.discard(rec_id)
            except Exception as exc:  # noqa: BLE001 - it stays hidden here and is tried again next time
                xbmc.log('myIPTV: recording {0} not removed from the server: {1!r}'.format(rec_id, exc), xbmc.LOGWARNING)
    gone = [i for i in hidden_ids if i not in ids]
    if gone:  # forget the ones the server no longer has
        with db.session() as conn:
            for rec_id in gone:
                db.rec_server_forget(conn, rec_id)
    rows = []
    for item in listed:
        if str(item.get('id')) in hidden_ids or str(item.get('id')) not in ids:
            continue
        start, end = recapi.parse_iso(item.get('start')), recapi.parse_iso(item.get('end'))
        rows.append({'src': 'server', 'id': item.get('id'), 'label': item.get('name') or item.get('title') or '?',
                     'status': item.get('status') or '', 'start_ts': start or 0, 'end_ts': end or 0,
                     'bytes': item.get('bytes') or item.get('size') or 0, 'error': item.get('error') or '',
                     'dest': recapi.download_url(item), 'logo': ''})
    return rows


def _rec_period(start_ts, end_ts):
    """'20/12 21:00-23:30' (24-hour clock); the end's day too when it ends on another day."""
    start = time.localtime(start_ts)
    text = time.strftime('%d/%m %H:%M', start)
    if not end_ts:
        return text
    end = time.localtime(end_ts)
    return text + '\u2013' + time.strftime('%H:%M' if end[:3] == start[:3] else '%d/%m %H:%M', end)


def recordings():
    """The recordings: the ones in progress, the scheduled ones and the finished ones, here and on the recording server."""
    _clean_profile()
    with db.session() as conn:
        rows = [dict(r, src='local', label=' - '.join(p for p in (r['name'], r['title']) if p))
                for r in db.rec_list(conn)]
    rows += _server_rows()
    order = {'recording': 0, 'stopping': 0, 'scheduled': 1}
    rows.sort(key=lambda r: (order.get(r['status'], 2), r['start_ts'] if r['status'] == 'scheduled' else -r['end_ts']))
    if not rows:
        notify(L(30381))
    status_labels = {'recording': (L(30382), 'red'), 'stopping': (L(30382), 'red'), 'scheduled': (L(30383), 'yellow'),
                     'done': (L(30384), 'green'), 'failed': (L(30385), 'orange'), 'stopped': (L(30395), 'grey')}
    for row in rows:
        status = row['status']
        text, colour = status_labels.get(status, (status, 'grey'))
        label = row['label']
        if status == 'scheduled':
            detail = _rec_period(row['start_ts'], row['end_ts'])
        elif status in ('recording', 'stopping') and row['end_ts']:
            detail = (_rec_period(row['start_ts'], row['end_ts']) if row['start_ts']
                      else '-> ' + time.strftime('%H:%M', time.localtime(row['end_ts'])))
        elif status in ('done', 'stopped') and row['bytes']:
            detail = '{0:.0f} MB'.format(float(row['bytes']) / 1048576.0)
        else:
            detail = row['error'] or ''
        where = '[COLOR grey][Server][/COLOR] ' if row['src'] == 'server' else ''
        li = xbmcgui.ListItem(label='[COLOR {0}]{1}[/COLOR]  {2}{3}  [COLOR grey]{4}[/COLOR]'.format(
            colour, text, where, label, detail))
        li.setArt({'icon': row['logo'] or 'DefaultAddonPVRClient.png', 'thumb': row['logo']})
        li.setInfo('video', {'title': label})
        context = []
        if status in ('recording', 'scheduled'):
            context.append((_ctx(L(30386) if status == 'recording' else L(30387)), 'RunPlugin({0})'.format(
                build_url(action='rec_stop', src=row['src'], id=row['id'], status=status))))
        else:
            context.append((_ctx(L(30403)), 'RunPlugin({0})'.format(
                build_url(action='rec_remove', src=row['src'], id=row['id'], status=status,
                          file='1' if row['dest'] else '0'))))
            if row['dest']:  # there is a file to delete
                context.append((_ctx(L(30404)), 'RunPlugin({0})'.format(
                    build_url(action='rec_delete', src=row['src'], id=row['id']))))
        li.addContextMenuItems(context)
        if status in ('done', 'stopped') and row['dest']:
            li.setProperty('IsPlayable', 'true')
            xbmcplugin.addDirectoryItem(HANDLE, row['dest'], li, isFolder=False)
        else:
            xbmcplugin.addDirectoryItem(HANDLE, build_url(action='noop'), li, isFolder=False)
    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_NONE, labelMask='%L')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def rec_stop():
    """Stop a recording in progress (what was recorded is kept) or cancel a scheduled one."""
    status = PARAMS.get('status', '')
    if PARAMS.get('src') == 'server':
        rec_id = PARAMS.get('id', '')
        if status == 'scheduled':
            _server_call('DELETE', '/api/recordings/{0}'.format(rec_id))
        else:
            _server_call('POST', '/api/recordings/{0}/stop'.format(rec_id))
        _forget_server_status()
    else:
        rec_id = int(PARAMS.get('id', 0))
        with db.session() as conn:
            row = db.rec_get(conn, rec_id)
            if row and row['status'] == 'scheduled':
                db.rec_delete(conn, rec_id)
            elif row and row['status'] == 'recording':
                db.rec_update(conn, rec_id, status='stopping')
    xbmc.sleep(1500)
    refresh()


def rec_remove():
    """Take a finished recording off the list, keeping its file."""
    if PARAMS.get('src') == 'server':
        rec_id = PARAMS.get('id', '')
        if PARAMS.get('status') == 'failed' or PARAMS.get('file') == '0':
            # nothing was kept (failed, or its file is gone): the server forgets it, so it leaves every Kodi's list
            _server_call('DELETE', '/api/recordings/{0}'.format(rec_id))
        else:  # the server has no "remove only": it stays there, and the database keeps it off the list
            with db.session() as conn:  # (of every Kodi on the same MySQL database)
                db.rec_server_hide(conn, rec_id)
    else:
        with db.session() as conn:
            db.rec_delete(conn, int(PARAMS.get('id', 0)))
    refresh()


def rec_delete():
    """Take a finished recording off the list and delete its file."""
    if PARAMS.get('src') == 'server':
        path = '/api/recordings/{0}'.format(PARAMS.get('id', ''))
        try:
            _server_call('DELETE', path)
        except recapi.ApiError:  # 409: still recording, stop it first
            _server_call('POST', path + '/stop')
            xbmc.sleep(2000)
            _server_call('DELETE', path)
        refresh()
        return
    rec_id = int(PARAMS.get('id', 0))
    with db.session() as conn:
        row = db.rec_get(conn, rec_id)
    if not row:
        return
    if row['dest']:
        try:
            xbmcvfs.delete(row['dest'])
        except Exception:
            pass
    with db.session() as conn:
        db.rec_delete(conn, rec_id)
    refresh()


def sync():
    """Background update: the only place where the services are downloaded again, and only when they are
    older than the update interval. Everything else (menus, search) reads the database."""
    global _SYNC
    window = xbmcgui.Window(10000)
    if window.getProperty('myiptv.sync') == '1':  # already running
        return
    window.setProperty('myiptv.sync', '1')
    _SYNC = True
    try:
        for source in sources.get_sources():
            try:
                if source.get('type') == sources.TYPE_M3U:
                    _ensure_m3u_cache(source)
                else:
                    _ensure_xtream_counts(source)
            except Exception as exc:
                xbmc.log('myIPTV: update of {0} failed: {1}'.format(source.get('name', '?'), exc), xbmc.LOGERROR)
    finally:
        window.clearProperty('myiptv.sync')


def _updates_due():
    """True when a service that was downloaded before is older than the update interval (database only)."""
    days = m3u_refresh_days()
    if not days:
        return False
    limit = time.time() - days * 86400
    with db.session() as conn:
        for source in sources.get_sources():
            if source.get('type') == sources.TYPE_M3U:
                meta = db.m3u_meta(conn, source['id'])
                when = meta[0] if meta else None
            else:
                when = db.xtream_counts_checked_at(conn, source['id'])
            if when and when < limit:
                return True
    return False


def update_on_start():
    """When the addon is opened and the update interval has passed, start the download in the background."""
    try:
        if xbmcgui.Window(10000).getProperty('myiptv.sync') == '1' or not _updates_due():
            return
        notify(L(30405))
        xbmc.executebuiltin('RunPlugin(plugin://{0}/?action=sync)'.format(ADDON.getAddonInfo('id')))
    except Exception as exc:
        xbmc.log('myIPTV: update check failed: {0}'.format(exc), xbmc.LOGERROR)


def noop():
    """Target of informational items (upcoming programmes) that do nothing when selected."""


def catchup():
    """Past programmes of a catch-up channel; each one plays from the server's archive."""
    source = sources.get_source(PARAMS.get('source_id'))
    stream_id = PARAMS.get('stream_id', '')
    logo = PARAMS.get('logo', '')
    client = _archive_client(source) if source else None
    if not client:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    try:  # asked of the service now, for this channel only
        programmes = client.get_archive_programmes(stream_id)
    except Exception:
        notify(L(30256), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    if not programmes:
        notify(L(30332))
    pad_start, pad_end = _rec_pad('rec_pad_start', 1) // 60, _rec_pad('rec_pad_end', 5) // 60
    for prog in programmes:
        minutes = max(1, int(math.ceil((prog['stop_ts'] - prog['start_ts']) / 60.0)))
        when = time.strftime('%d/%m %H:%M', time.localtime(prog['start_ts']))
        li = xbmcgui.ListItem(label='[COLOR grey]{0}[/COLOR]  {1}'.format(when, prog['title']))
        li.setArt({'icon': logo or 'DefaultAddonPVRClient.png', 'thumb': logo})
        li.setInfo('video', {'title': prog['title'], 'plot': prog['description'], 'duration': minutes * 60})
        li.setProperty('IsPlayable', 'true')
        url = client.timeshift_url(stream_id, prog['start'], minutes)
        # recorded with the same minutes before and after as a live recording
        rec_start, rec_minutes = _catchup_padded(prog['start'], minutes, pad_start, pad_end)
        li.addContextMenuItems([(_ctx(L(30372)), 'RunPlugin({0})'.format(build_url(
            action='record_catchup', name=PARAMS.get('name', ''), logo=logo, title=prog['title'],
            url=client.timeshift_url(stream_id, rec_start, rec_minutes), minutes=rec_minutes,
            aired=int(prog['start_ts']))))])
        xbmcplugin.addDirectoryItem(HANDLE, build_url(action='play', u=net.with_agent(url)), li, isFolder=False)
    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def xtream_all_series():
    """Every visible series of an Xtream service, by name; opening one lists its episodes."""
    source = sources.get_source(PARAMS.get('source_id'))
    if not source or not _ensure_xtream_counts(source):
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    source_id = source['id']
    with db.session() as conn:
        series = db.xtream_visible_series(conn, source_id, hidden.is_show_hidden_enabled(source_id))
    items = []
    for series_id, name, cover in series:
        li = xbmcgui.ListItem(label=name)
        li.setArt({'icon': cover or 'DefaultTVShows.png', 'thumb': cover})
        _mark_hide(li, 'series:' + series_id, name)
        li.addContextMenuItems([_hide_series_context(source_id, 'series:' + series_id, name),
                                _prefix_context(source_id, name, series='xtream')])
        url = build_url(action='xtream_episodes', source_id=source_id, series_id=series_id, series_name=name)
        items.append((url, li, True))
    if not items:
        notify(L(30247))
    xbmcplugin.addDirectoryItems(HANDLE, items, len(items))  # one call: tens of thousands of series
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def _episode_full_name(series_name, season, episode, title):
    """The episode's full name: the server's title when it already carries the series and S01E01, else built."""
    title = (title or '').strip()
    if re.search(r'[Ss]\d+\s*[Ee]\d+', title):
        return title
    name = '{0} S{1:02d}E{2:02d}'.format(series_name, _safe_int(season), _safe_int(episode))
    return '{0} - {1}'.format(name, title) if title else name


def xtream_episodes():
    source_id = PARAMS.get('source_id')
    series_id = PARAMS.get('series_id', '')
    series_name = PARAMS.get('series_name', '?')
    source = sources.get_source(source_id)
    if not source:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    client = _get_client(source)
    try:  # Xtream gives the episodes of one series quickly: asked now, for this series only
        info = client.get_series_info(series_id)
    except Exception:
        notify(L(30256), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    episodes_by_season = info.get('episodes', {}) or {}
    snap = hidden.snapshot()
    flattened = []
    for season_num in sorted(episodes_by_season.keys(), key=_safe_int):
        for ep in episodes_by_season[season_num]:
            key = 'series_ep:{0}'.format(ep.get('id'))
            if snap.channel_hidden(source_id, key):
                continue
            flattened.append((season_num, ep, key))

    if not flattened:
        notify(L(30246))
    for season_num, ep, key in flattened:
        episode_id = ep.get('id')
        ep_num = ep.get('episode_num', '?')
        base_label = _episode_full_name(series_name, season_num, ep_num, ep.get('title'))
        ext = (ep.get('container_extension') or 'mp4')
        url = client.series_episode_url(episode_id, ext)
        li = xbmcgui.ListItem(label=base_label)
        li.setInfo('video', {'title': base_label, 'season': _safe_int(season_num), 'episode': _safe_int(ep_num)})
        li.setProperty('IsPlayable', 'true')
        add_list_url = build_url(action='add_to_list', source_id=source_id, key=key,
                                  name=base_label, url=url, logo='', group=series_name)
        hide_url = build_url(action='hide_channel', source_id=source_id, key=key, label=base_label)
        li.addContextMenuItems([
            (_ctx(L(30293)), 'RunPlugin({0})'.format(add_list_url)),
            (_ctx(L(30242)), 'RunPlugin({0})'.format(hide_url)),
        ])
        add_playable(url, li)
    xbmcplugin.setContent(HANDLE, 'episodes')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------
# Custom playlists (user-created lists of channels)
# --------------------------------------------------------------------------
def playlists_menu():
    all_playlists = playlists.get_playlists()
    if not all_playlists:
        notify(L(30295))
    for playlist in all_playlists:
        label = '{0} [COLOR grey]({1})[/COLOR]'.format(
            playlist.get('name', '?'), len(playlist.get('channels', [])))
        li = xbmcgui.ListItem(label=label)
        li.setArt({'icon': 'DefaultPlaylist.png'})
        li.addContextMenuItems([
            (_ctx(L(30297)), 'RunPlugin({0})'.format(
                build_url(action='rename_playlist', playlist_id=playlist['id']))),
            (_ctx(L(30298)), 'RunPlugin({0})'.format(
                build_url(action='delete_playlist', playlist_id=playlist['id']))),
        ])
        url = build_url(action='playlist_channels', playlist_id=playlist['id'])
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)

    create_li = xbmcgui.ListItem(label=L(30291))
    create_li.setArt({'icon': 'DefaultAddonProgram.png'})
    xbmcplugin.addDirectoryItem(HANDLE, build_url(action='create_playlist'), create_li, isFolder=True)

    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def create_playlist():
    name = xbmcgui.Dialog().input(L(30292))
    if not name:
        notify(L(30306), xbmcgui.NOTIFICATION_WARNING)
        return playlists_menu()
    playlists.create_playlist(name)
    notify(L(30296))
    return playlists_menu()


def rename_playlist():
    playlist_id = PARAMS.get('playlist_id')
    playlist = playlists.get_playlist(playlist_id)
    if not playlist:
        return
    name = xbmcgui.Dialog().input(L(30292), defaultt=playlist.get('name', ''))
    if name:
        playlists.rename_playlist(playlist_id, name)
    refresh()


def delete_playlist():
    playlist_id = PARAMS.get('playlist_id')
    if not xbmcgui.Dialog().yesno(L(30258), L(30299)):
        return
    playlists.delete_playlist(playlist_id)
    notify(L(30300))
    refresh()


def _playlist_live_info(channels):
    """{source_id: {stream_id: days}} (catch-up channels) for the services of a list's live channels whose guide
    and catch-up can be asked."""
    info = {}
    live = [c for c in channels if db.url_kind(c.get('url', '')) == 'live']
    for source_id in {c.get('source_id') for c in live}:
        source = sources.get_source(source_id)
        if source and _archive_client(source) is not None:
            with db.session() as conn:
                info[source_id] = db.archive_streams(conn, source_id)
    return info


def playlist_channels():
    playlist_id = PARAMS.get('playlist_id')
    playlist = playlists.get_playlist(playlist_id)
    if not playlist:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    channels = playlist.get('channels', [])
    if not channels:
        notify(L(30301))
    live_info = _playlist_live_info(channels)
    total = len(channels)
    for idx, channel in enumerate(channels):
        name = channel.get('name', '?')
        logo = channel.get('logo', '')
        key = channel.get('key', '')
        url = channel.get('url', '')
        source_id = channel.get('source_id', '')
        li = xbmcgui.ListItem(label=name)
        li.setArt({'icon': logo or 'DefaultAddonPVRClient.png', 'thumb': logo})
        li.setInfo('video', {'title': name})
        li.setProperty('IsPlayable', 'true')
        remove_url = build_url(action='remove_from_list', playlist_id=playlist_id, key=key)
        ctx_items = []
        stream_id = _live_stream_id(url)
        if stream_id and source_id in live_info:
            _apply_live_extras(li, ctx_items, source_id, name, logo, url,
                               stream_id if stream_id in live_info[source_id] else None, stream_id,
                               known='catchup')
        li.setLabel(_with_service_suffix(li.getLabel(), source_id))
        if idx > 0:
            move_up_url = build_url(action='move_channel', playlist_id=playlist_id, key=key, direction='-1')
            ctx_items.append((_ctx(L(30312)), 'RunPlugin({0})'.format(move_up_url)))
        if idx < total - 1:
            move_down_url = build_url(action='move_channel', playlist_id=playlist_id, key=key, direction='1')
            ctx_items.append((_ctx(L(30313)), 'RunPlugin({0})'.format(move_down_url)))
        if source_id and key:
            ctx_items.append((_ctx(L(30411)), 'RunPlugin({0})'.format(
                build_url(action='goto_group', source_id=source_id, key=key, name=name))))
        ctx_items.append((_ctx(L(30294)), 'RunPlugin({0})'.format(remove_url)))
        li.addContextMenuItems(ctx_items)
        add_playable(channel.get('url', ''), li)
    xbmcplugin.setContent(HANDLE, 'videos')
    # Without an explicit mask Kodi shows the video title (%T), hiding the catch-up and service marks.
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_NONE, labelMask='%L')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def remove_from_list():
    playlists.remove_channel(PARAMS.get('playlist_id'), PARAMS.get('key', ''))
    notify(L(30305))
    refresh()


def move_channel():
    playlist_id = PARAMS.get('playlist_id')
    key = PARAMS.get('key', '')
    direction = int(PARAMS.get('direction', '0'))
    playlists.move_channel(playlist_id, key, direction)
    refresh()


def add_to_list():
    channel = {
        'key': PARAMS.get('key', ''),
        'name': PARAMS.get('name', '?'),
        'url': PARAMS.get('url', ''),
        'logo': PARAMS.get('logo', ''),
        'group': PARAMS.get('group', ''),
        'source_id': PARAMS.get('source_id', ''),
    }
    key = channel['key']
    all_playlists = playlists.get_playlists()
    options = [playlist.get('name', '?') for playlist in all_playlists] + [L(30303)]
    preselect = [i for i, playlist in enumerate(all_playlists)
                 if any(c.get('key') == key for c in playlist.get('channels', []))]
    choices = xbmcgui.Dialog().multiselect(L(30302), options, preselect=preselect)
    if choices is None:
        return
    chosen = set(choices)
    for i, playlist in enumerate(all_playlists):
        if i in chosen:
            playlists.add_channel(playlist['id'], channel)
        else:
            playlists.remove_channel(playlist['id'], key)
    if len(all_playlists) in chosen:
        name = xbmcgui.Dialog().input(L(30292))
        if name:
            new_playlist = playlists.create_playlist(name)
            playlists.add_channel(new_playlist['id'], channel)
    notify(L(30307))


# --------------------------------------------------------------------------
# Hidden items management
# --------------------------------------------------------------------------
def hidden_menu(update_listing=False):
    """Hidden items of one service."""
    source_id = PARAMS.get('source_id', '')
    toggle_label = L(30309) if hidden.is_show_hidden_enabled(source_id) else L(30308)
    items = [
        (toggle_label, build_url(action='toggle_show_hidden', source_id=source_id)),
        (L(30251), build_url(action='hidden_groups', source_id=source_id)),
        (L(30252), build_url(action='hidden_channels', source_id=source_id)),
        (L(30260), build_url(action='unhide_all', source_id=source_id)),
    ]
    for label, url in items:
        li = xbmcgui.ListItem(label=label)
        li.setArt({'icon': 'DefaultPlaylist.png'})
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, updateListing=update_listing, cacheToDisc=False)


def _hidden_group_label(group):
    """Xtream groups are stored as 'live:Name' / 'vod:Name' / 'series:Name'."""
    kind, sep, name = group.partition(':')
    if sep and kind in _KIND_LABELS:
        return '[COLOR grey]{0} ·[/COLOR] {1}'.format(L(_KIND_LABELS[kind]), name)
    return group


def hidden_groups():
    source_id = PARAMS.get('source_id', '')
    entries = hidden.list_hidden_groups(source_id)
    if not entries:
        notify(L(30250))
    for group in entries:
        li = xbmcgui.ListItem(label=_hidden_group_label(group))
        li.setArt({'icon': 'DefaultFolder.png'})
        unhide_url = build_url(action='unhide_group', source_id=source_id, group=group)
        li.addContextMenuItems([(_ctx(L(30253)), 'RunPlugin({0})'.format(unhide_url))])
        url = build_url(action='hidden_groups', source_id=source_id)
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def hidden_channels():
    source_id = PARAMS.get('source_id', '')
    entries = hidden.list_hidden_channels(source_id)
    if not entries:
        notify(L(30250))
    for key, label in entries:
        li = xbmcgui.ListItem(label=label or key)
        li.setArt({'icon': 'DefaultAddonPVRClient.png'})
        unhide_url = build_url(action='unhide_channel', source_id=source_id, key=key)
        li.addContextMenuItems([(_ctx(L(30253)), 'RunPlugin({0})'.format(unhide_url))])
        url = build_url(action='hidden_channels', source_id=source_id)
        xbmcplugin.addDirectoryItem(HANDLE, url, li, isFolder=True)
    xbmcplugin.setContent(HANDLE, 'files')
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def hide_group():
    hidden.hide_group(PARAMS.get('source_id', ''), PARAMS.get('group', ''))
    notify(L(30240))
    refresh()


def unhide_group():
    hidden.unhide_group(PARAMS.get('source_id', ''), PARAMS.get('group', ''))
    notify(L(30254))
    refresh()


def _hide_series_context(source_id, key, name, group=''):
    """Context entry that hides a whole series (all its episodes) in one step."""
    label = '{0}: {1}'.format(L(30237), name) + (' · ' + group if group else '')  # how it reads under Hidden Items
    url = build_url(action='hide_channel', source_id=source_id, key=key, label=label)
    return (_ctx(L(30346)), 'RunPlugin({0})'.format(url))


def hide_channel():
    key = PARAMS.get('key', '')
    hidden.hide_channel(PARAMS.get('source_id', ''), key, PARAMS.get('label', ''))
    notify(L(30346) if key.startswith(('show:', 'series:')) else L(30242))
    refresh()


def _mark_hide(li, key, name):
    """Remember on the entry what hiding it would hide, so a bulk hide can act on what is shown (filters included)."""
    li.setProperty('hk', key)
    li.setProperty('hn', name)


def _plain(text):
    """Lower case, no accents, no leading symbols or spaces: how names are compared when hiding in bulk."""
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(ch for ch in text if not unicodedata.combining(ch)).lower()
    return text.lstrip(' \t[](){}<>"\'`.,;:|-_*#!~')


def _prefix_match(name, text):
    """True when name starts with text; with a * the text is a pattern for the whole name ('*' is everything)."""
    name, text = _plain(name), (text or '').strip().lower()
    if '*' in text:
        pattern = '.*'.join(re.escape(_plain(part) if part else '') for part in text.split('*'))
        return re.fullmatch(pattern, name, re.S) is not None
    return name.startswith(_plain(text))


def _displayed_items():
    """[(hide key, name)] of the entries shown right now in the open list (after any filter the user applied)."""
    try:
        total = int(xbmc.getInfoLabel('Container.NumItems') or 0)
    except ValueError:
        return []
    shown = []
    for position in range(total):
        base = 'Container.ListItemAbsolute({0}).'.format(position)
        key = xbmc.getInfoLabel(base + 'Property(hk)')
        if key:
            shown.append((key, xbmc.getInfoLabel(base + 'Property(hn)')))
    return shown


def _prefix_context(source_id, label, **scope):
    return (_ctx(L(30406)), 'RunPlugin({0})'.format(build_url(action='hide_prefix', source_id=source_id,
                                                                label=label, **scope)))


def _focus_item(action, index, name):
    """Put the cursor on the index-th entry of the list that has just been opened (the plugin waits for it)."""
    monitor = xbmc.Monitor()
    for _ in range(50):  # up to ~15 s: a group can have thousands of channels
        if monitor.waitForAbort(0.3):
            return
        if ('action=' + action) in xbmc.getInfoLabel('Container.FolderPath') and \
                not xbmc.getCondVisibility('Container.IsUpdating'):
            break
    else:
        return
    control = xbmc.getInfoLabel('System.CurrentControlId')
    if not control:
        return
    for offset in (0, 1, -1):  # some skins list a ".." entry first: check the cursor is on the right channel
        position = max(0, index + offset)
        xbmc.executebuiltin('SetFocus({0},{1},absolute)'.format(control, position))
        monitor.waitForAbort(0.4)
        if name.lower() in xbmc.getInfoLabel('ListItem.Label').lower():
            return


def goto_group():
    """From a channel of one of the user's lists: open the group (or category) it belongs to in its service and
    put the cursor on it."""
    source_id, key = PARAMS.get('source_id', ''), PARAMS.get('key', '')
    source = sources.get_source(source_id)
    if not source:
        notify(L(30412))
        return
    snap = hidden.snapshot()
    with db.session() as conn:
        if source.get('type') == sources.TYPE_M3U:
            channel = db.m3u_channel_by_key(conn, source_id, key)
            if not channel:
                notify(L(30412))
                return
            action = 'm3u_channels'
            url = build_url(action=action, source_id=source_id, group=channel['group'])
            keys = [c['key'] for c in db.m3u_channels(conn, source_id, channel['group'],
                                                       hidden.is_show_hidden_enabled(source_id))]
        else:
            kind, _, item_id = key.partition(':')
            found = db.xtream_item_category(conn, source_id, kind, item_id)
            if not found:
                notify(L(30412))
                return
            action = 'xtream_streams'
            url = build_url(action=action, source_id=source_id, stream_type=kind, category_id=found[0],
                            category_name=found[1])
            keys = ['{0}:{1}'.format(kind, row[0]) for row in db.xtream_category_items(conn, source_id, kind, found[0])
                    if not snap.channel_hidden(source_id, '{0}:{1}'.format(kind, row[0]))]
    if key not in keys:  # hidden, or the list changed
        notify(L(30412))
        return
    xbmc.executebuiltin('Container.Update({0})'.format(url))
    _focus_item(action, keys.index(key), PARAMS.get('name', ''))


def _group_rows(source_id):
    stream_type = PARAMS.get('stream_type')
    with db.session() as conn:
        if stream_type:  # Xtream: the hidden name carries the kind
            return [('{0}:{1}'.format(stream_type, name), name)
                    for _cid, name in db.xtream_category_list(conn, source_id, stream_type)]
        return [(group, group) for group, _count in db.m3u_groups(conn, source_id, False, PARAMS.get('kind') or None)]


def _group_matches(source_id, rows, prefix):
    snap = hidden.snapshot()
    return list(dict.fromkeys(key for key, name in rows
                              if _prefix_match(name, prefix) and not snap.group_hidden(source_id, key)))


def hide_group_prefix():
    """Hide, in one step, the groups (M3U) or categories (Xtream) shown at this level that start with the text the
    user gives ('*' hides them all)."""
    source_id = PARAMS.get('source_id', '')
    start = re.match(r'^\s*[^\s:|\-]+\s*[:|\-]*\s*', PARAMS.get('label', ''))
    prefix = xbmcgui.Dialog().input(L(30414), defaultt=start.group(0) if start else '')
    if not (prefix or '').strip():
        return
    shown = _displayed_items()
    matches = _group_matches(source_id, shown, prefix) if shown else []
    if not matches:
        matches = _group_matches(source_id, _group_rows(source_id), prefix)
        if not matches:
            notify(L(30417))
            return
        ask = L(30418).format(len(matches)) if shown else L(30415).format(len(matches), prefix.strip())
    else:
        ask = L(30415).format(len(matches), prefix.strip())
    if not xbmcgui.Dialog().yesno(L(30258), ask):
        return
    hidden.hide_many(source_id, matches, [])
    notify(L(30416).format(len(matches)))
    refresh()


def _list_rows(source_id):
    """[(hide key, name)] of the whole list the context entry belongs to (not only what is on the screen)."""
    with db.session() as conn:
        if PARAMS.get('series') == 'xtream':
            return [('series:' + item[0], item[1]) for item in db.xtream_visible_series(conn, source_id, False)]
        if PARAMS.get('shows'):
            group = PARAMS.get('group', '')
            return [(db.show_key(group, item[0]), item[0]) for item in db.m3u_shows(conn, source_id, group, False)]
        if PARAMS.get('stream_type'):  # an Xtream category
            kind = PARAMS['stream_type']
            return [('{0}:{1}'.format(kind, item[0]), item[1])
                    for item in db.xtream_category_items(conn, source_id, kind, PARAMS.get('category_id', ''))]
        return [(c['key'], c['name']) for c in db.m3u_channels(conn, source_id, PARAMS.get('group', ''), False)]


def _channel_matches(source_id, rows, prefix):
    snap = hidden.snapshot()
    found = {}
    for key, name in rows:
        if _prefix_match(name, prefix) and not snap.channel_hidden(source_id, key):
            found[key] = '{0}: {1}'.format(L(30237), name) if key.startswith(('show:', 'series:')) else name
    return list(found.items())


def hide_prefix():
    """Hide, in one step, the channels or series shown in the open list that start with the text the user gives
    ('*' hides them all)."""
    source_id = PARAMS.get('source_id', '')
    # Suggest the start of the name up to its first separator ("PT: ", "UK | ", "SIC "); the user edits it
    start = re.match(r'^\s*[^\s:|\-]+\s*[:|\-]*\s*', PARAMS.get('label', ''))
    prefix = xbmcgui.Dialog().input(L(30407), defaultt=start.group(0) if start else '')
    if not (prefix or '').strip():
        return
    shown = _displayed_items()  # what is on the screen, so a filter the user applied is respected
    xbmc.log('myIPTV: bulk hide, {0} entries read from the screen'.format(len(shown)), xbmc.LOGINFO)
    matches = _channel_matches(source_id, shown, prefix) if shown else []
    if not matches:  # nothing on the screen (or it could not be read): look at the whole list
        matches = _channel_matches(source_id, _list_rows(source_id), prefix)
        if not matches:
            notify(L(30410))
            return
        ask = L(30418).format(len(matches)) if shown else L(30408).format(len(matches), prefix.strip())
    else:
        ask = L(30408).format(len(matches), prefix.strip())
    if not xbmcgui.Dialog().yesno(L(30258), ask):
        return
    hidden.hide_many(source_id, [], matches)
    notify(L(30409).format(len(matches)))
    refresh()


def unhide_channel():
    hidden.unhide_channel(PARAMS.get('source_id', ''), PARAMS.get('key', ''))
    notify(L(30254))
    refresh()


def unhide_all():
    if xbmcgui.Dialog().yesno(L(30258), L(30260)):
        hidden.clear_source(PARAMS.get('source_id', ''))
        notify(L(30259))
    hidden_menu(update_listing=True)


def toggle_show_hidden():
    enabled = hidden.toggle_show_hidden(PARAMS.get('source_id', ''))
    notify(L(30310) if enabled else L(30311))
    hidden_menu(update_listing=True)


# --------------------------------------------------------------------------
# Router
# --------------------------------------------------------------------------
ROUTES = {
    None: main_menu,
    'play': play,
    'next': next_channel,
    'prev': prev_channel,
    'global_search': global_search,
    'playlists_menu': playlists_menu,
    'create_playlist': create_playlist,
    'rename_playlist': rename_playlist,
    'delete_playlist': delete_playlist,
    'playlist_channels': playlist_channels,
    'add_to_list': add_to_list,
    'remove_from_list': remove_from_list,
    'move_channel': move_channel,
    'lists': list_sources_menu,
    'add_list_menu': add_list_menu,
    'add_list_m3u': add_list_m3u,
    'add_list_xtream': add_list_xtream,
    'add_list_site': add_list_site,
    'transfer_send': transfer_send,
    'transfer_receive': transfer_receive,
    'mysql_test': mysql_test,
    'rec_test': rec_test,
    'edit_list': edit_list,
    'delete_list': delete_list,
    'open_settings': open_settings,
    'browse_source': browse_source,
    'm3u_groups': m3u_groups,
    'm3u_channels': m3u_channels,
    'refresh_source': refresh_source,
    'reload_source': reload_source,
    'xtream_categories': xtream_categories,
    'xtream_streams': xtream_streams,
    'catchup': catchup,
    'catchup_channels': catchup_channels,
    'epg': epg_guide,
    'recordings': recordings,
    'record_live': record_live,
    'record_programme': record_programme,
    'record_schedule': record_schedule,
    'record_catchup': record_catchup,
    'rec_stop': rec_stop,
    'rec_delete': rec_delete,
    'rec_remove': rec_remove,
    'noop': noop,
    'sync': sync,
    'xtream_all_series': xtream_all_series,
    'xtream_episodes': xtream_episodes,
    'hidden_menu': hidden_menu,
    'hidden_groups': hidden_groups,
    'hidden_channels': hidden_channels,
    'hide_group': hide_group,
    'unhide_group': unhide_group,
    'hide_channel': hide_channel,
    'hide_prefix': hide_prefix,
    'goto_group': goto_group,
    'hide_group_prefix': hide_group_prefix,
    'unhide_channel': unhide_channel,
    'unhide_all': unhide_all,
    'toggle_show_hidden': toggle_show_hidden,
}


def _clean_profile():
    """Keep in the add-on's data folder only what the chosen database needs: settings.xml, plus myiptv.db in Local.

    Before 1.20.1 some state was kept in files whatever the database chosen. What is data in them (the server
    recordings taken off the list, the ones myIPTV asked for) goes to the chosen database first. In Local, opening
    the database has already moved the files of versions before 1.20 into it. In MySQL everything is in the
    site's database, so the local database and the old files are not needed and go too."""
    folder = storage.profile_path()
    try:
        names = [n for n in os.listdir(folder) if os.path.isfile(os.path.join(folder, n))]
    except OSError:
        return
    keep = {'settings.xml'}
    if not db.mysql_settings():
        keep |= {db.LOCAL_DB, db.LOCAL_DB + '-journal', db.LOCAL_DB + '-wal', db.LOCAL_DB + '-shm'}
    extra = [n for n in names if n not in keep]
    if not extra:
        return
    with db.session() as conn:  # the chosen database answers (MySQL down: DatabaseUnavailable, nothing is deleted)
        for rec_id in storage.load_json('serverhidden.json', None) or []:
            db.rec_server_hide(conn, rec_id)
        for rec_id, address in (storage.load_json('serverrecs.json', None) or {}).items():
            db.rec_server_mine_add(conn, rec_id, _rec_key(address))
    for name in extra:  # (in Local, the session above may already have moved and deleted some)
        try:
            if os.path.exists(os.path.join(folder, name)):
                os.remove(os.path.join(folder, name))
        except OSError as exc:
            xbmc.log('myIPTV: {0} not deleted: {1!r}'.format(name, exc), xbmc.LOGWARNING)


def router():
    action = PARAMS.get('action')
    handler = ROUTES.get(action)
    if action is None or handler is None:  # the main menu (also the first thing the user opens)
        _clean_profile()
        ensure_keymap()
        update_on_start()
        main_menu()
        return
    try:
        handler()
    finally:
        if action not in ('next', 'prev'):
            _save_queue()


if __name__ == '__main__':
    try:
        router()
    except db.DatabaseUnavailable as exc:  # MySQL chosen and not reachable: already logged and told to the user
        xbmc.log('myIPTV: {0} not done, database not available: {1}'.format(PARAMS.get('action') or 'menu', exc),
                 xbmc.LOGWARNING)
        if HANDLE >= 0:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
