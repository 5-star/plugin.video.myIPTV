# -*- coding: utf-8 -*-
"""myIPTV service: starts the recordings when their time comes (scheduled, live and catch-up ones)."""
import os
import sys
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

_ADDON = xbmcaddon.Addon()
_LIB = os.path.join(xbmcvfs.translatePath(_ADDON.getAddonInfo('path')), 'resources', 'lib')
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import db  # noqa: E402
import recorder  # noqa: E402

TICK = 3


def _notify(message, error=False):
    addon = xbmcaddon.Addon()
    kind, _, label = message.partition(':')
    text = {'start': addon.getLocalizedString(30379), 'done': addon.getLocalizedString(30390),
            'failed': addon.getLocalizedString(30391), 'folder': addon.getLocalizedString(30392)}.get(kind, message)
    xbmcgui.Dialog().notification('myIPTV', text.format(label), xbmcgui.NOTIFICATION_ERROR if error
                                  else xbmcgui.NOTIFICATION_INFO, 4000)


def _run(rec_id, monitor):
    try:
        folder = xbmcaddon.Addon().getSetting('rec_folder')
        recorder.Recording(rec_id, folder, monitor, _notify).run()
    except Exception as exc:
        xbmc.log('myIPTV: recording %s failed: %s' % (rec_id, exc), xbmc.LOGERROR)
        try:
            with db.session() as conn:
                db.rec_update(conn, rec_id, status='failed', error=str(exc)[:200])
        except Exception:
            pass


def _recover():
    """Recordings left 'recording' by a Kodi that was closed: go on with them when there is time left."""
    with db.session() as conn:
        now = time.time()
        for job in db.rec_with_status(conn, 'recording', 'stopping'):
            if job['status'] == 'recording' and job['end_ts'] > now + 60:
                # a catch-up keeps its start: it is when it was broadcast, and it names the file
                start = job['start_ts'] if job['kind'] == 'catchup' else int(now)
                db.rec_update(conn, job['id'], status='scheduled', start_ts=start)
            else:
                db.rec_update(conn, job['id'], status='done' if job['bytes'] or job['dest'] else 'failed')


def main():
    monitor = xbmc.Monitor()
    try:
        _recover()
    except Exception as exc:
        xbmc.log('myIPTV: recording recovery failed: %s' % exc, xbmc.LOGERROR)
    threads = {}
    while not monitor.waitForAbort(TICK):
        try:
            for rec_id in [i for i, t in threads.items() if not t.is_alive()]:
                del threads[rec_id]
            now = time.time()
            with db.session() as conn:
                due = db.rec_with_status(conn, 'scheduled')
                for job in due:
                    if job['end_ts'] <= now and job['id'] not in threads:
                        db.rec_update(conn, job['id'], status='failed', error='missed')
            for job in due:
                if job['start_ts'] <= now < job['end_ts'] and job['id'] not in threads:
                    thread = threading.Thread(target=_run, args=(job['id'], monitor))
                    thread.daemon = True
                    threads[job['id']] = thread
                    thread.start()
        except Exception as exc:
            xbmc.log('myIPTV: recording service: %s' % exc, xbmc.LOGERROR)
    for thread in list(threads.values()):
        thread.join(10)  # let them close their files


if __name__ == '__main__':
    main()
