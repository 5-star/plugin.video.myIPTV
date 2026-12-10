# -*- coding: utf-8 -*-
"""Recording of channels: copies a stream into the recordings folder (a local path or an SMB share).

Used by the addon's service (service.py), which starts every recording when its time comes. A recording
is a row of the 'recordings' table: the plugin only adds / changes rows, this module does the copying.
"""
import re
import time
from urllib.parse import urljoin

import xbmcvfs

import db
import net

CHUNK = 262144
CHECK_EVERY = 3  # seconds between looks at the database (stop requests)
READ_TIMEOUT = 20
MIN_BYTES = 50000  # less than this is not a recording
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def folder_path(folder):
    folder = (folder or '').strip()
    if not folder:
        return ''
    return folder if folder.endswith(('/', '\\')) else folder + '/'


def file_name(name, title, start_ts, ext='ts'):
    stamp = time.strftime('%Y-%m-%d %H-%M', time.localtime(start_ts))
    base = ' - '.join(part for part in (name, title) if part)
    base = _ILLEGAL.sub(' ', base)
    base = re.sub(r'\s+', ' ', base).strip(' .')[:120] or 'recording'
    return '{0} {1}.{2}'.format(base, stamp, ext)


def live_recording_url(url):
    """Xtream live links can ask for HLS (.m3u8); a plain transport stream is the simplest thing to record."""
    if '/live/' in url:
        return re.sub(r'\.m3u8(\?.*)?$', '.ts', url)
    return url


class _Stop(Exception):
    pass


class Recording(object):
    """Records one row of the table; run() blocks until it is over."""

    def __init__(self, rec_id, folder, monitor, notify=None):
        self.id = rec_id
        self.folder = folder_path(folder)
        self.monitor = monitor
        self.notify = notify or (lambda message, error=False: None)
        self.out = None
        self.written = 0
        self._checked = 0.0
        self._stop = False

    # -------------------------------------------------------------- state
    def _update(self, **fields):
        with db.session() as conn:
            db.rec_update(conn, self.id, **fields)

    def _should_stop(self, end_ts):
        if self.monitor.abortRequested() or time.time() >= end_ts:
            return True
        if time.time() - self._checked >= CHECK_EVERY:
            self._checked = time.time()
            with db.session() as conn:
                row = db.rec_get(conn, self.id)
            self._stop = not row or row['status'] != 'recording'
        return self._stop

    # ------------------------------------------------------------- output
    def _write(self, data):
        self.out.write(data)
        self.written += len(data)

    # ------------------------------------------------------------- copying
    def _open(self, url):
        from urllib.request import urlopen
        return urlopen(net.request(url), timeout=READ_TIMEOUT)

    def _copy_stream(self, url, end_ts):
        """Copy until the stream ends; returns True when it ended by itself."""
        resp = self._open(url)
        try:
            first = resp.read(CHUNK)
            if first.lstrip()[:7] == b'#EXTM3U':  # HLS: a playlist of segments, not the video itself
                self._copy_hls(resp.geturl(), first.decode('utf-8', 'replace'), end_ts)
                return False
            chunk = first
            while chunk:
                self._write(chunk)
                if self._should_stop(end_ts):
                    raise _Stop()
                chunk = resp.read(CHUNK)
            return True
        finally:
            resp.close()

    def _copy_hls(self, url, text, end_ts):
        seen = set()
        while True:
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            if any(l.startswith('#EXT-X-STREAM-INF') for l in lines):  # a master list: take its first stream
                url = urljoin(url, [l for l in lines if not l.startswith('#')][0])
                text = self._fetch_text(url)
                continue
            target = 4
            for line in lines:
                if line.startswith('#EXT-X-TARGETDURATION:'):
                    try:
                        target = max(1, int(float(line.split(':', 1)[1])))
                    except ValueError:
                        pass
            for line in lines:
                if line.startswith('#'):
                    continue
                segment = urljoin(url, line)
                if segment in seen:
                    continue
                seen.add(segment)
                resp = self._open(segment)
                try:
                    chunk = resp.read(CHUNK)
                    while chunk:
                        self._write(chunk)
                        chunk = resp.read(CHUNK)
                finally:
                    resp.close()
                if self._should_stop(end_ts):
                    raise _Stop()
            if '#EXT-X-ENDLIST' in text:
                return
            for _ in range(target * 2):  # wait for the next segments, looking at stop requests
                if self._should_stop(end_ts):
                    raise _Stop()
                if self.monitor.waitForAbort(0.5):
                    raise _Stop()
            text = self._fetch_text(url)

    def _fetch_text(self, url):
        resp = self._open(url)
        try:
            return resp.read().decode('utf-8', 'replace')
        finally:
            resp.close()

    # ------------------------------------------------------------------ run
    def run(self):
        with db.session() as conn:
            job = db.rec_get(conn, self.id)
        if not job or job['status'] not in ('scheduled', 'recording'):
            return
        if not self.folder:
            self._update(status='failed', error='folder')
            self.notify('folder', True)
            return
        label = ' - '.join(p for p in (job['name'], job['title']) if p)
        live = job['kind'] == 'live'
        # a catch-up is named after the time it was broadcast (its start), the others after when they start
        stamp = job['start_ts'] if job['kind'] == 'catchup' else time.time()
        dest = self.folder + file_name(job['name'], job['title'], stamp)
        count = 1
        while xbmcvfs.exists(dest):  # never overwrite an earlier recording
            count += 1
            dest = self.folder + file_name(job['name'], job['title'], stamp)[:-3] + '({0}).ts'.format(count)
        url = live_recording_url(job['url']) if live else job['url']
        try:
            self.out = xbmcvfs.File(dest, 'w')
        except Exception as exc:
            self._update(status='failed', error='folder: %s' % exc)
            self.notify('folder', True)
            return
        self._update(status='recording', dest=dest, error='')
        self.notify('start:' + label)
        error = ''
        failures = 0
        end_ts = job['end_ts']
        try:
            while True:
                before = self.written
                try:
                    ended = self._copy_stream(url, end_ts)
                    if not live and ended:
                        break  # an archived programme is over when the server stops sending it
                except _Stop:
                    break
                except Exception as exc:  # the connection dropped or the server refused: try again
                    error = str(exc)
                failures = 0 if self.written > before else failures + 1
                if failures >= (3 if not live else 10):
                    break
                if self._should_stop(end_ts) or self.monitor.waitForAbort(2):
                    break
        finally:
            try:
                self.out.close()
            except Exception:
                pass
        if self.written < MIN_BYTES:
            try:
                xbmcvfs.delete(dest)
            except Exception:
                pass
            self._update(status='failed', error=error or 'no data', dest='', bytes=0)
            self.notify('failed:' + label, True)
            return
        with db.session() as conn:
            row = db.rec_get(conn, self.id)
        interrupted = self.monitor.abortRequested() and time.time() < end_ts - 5
        status = 'stopped' if (interrupted or (row and row['status'] == 'stopping' and time.time() < end_ts - 5)) \
            else 'done'
        self._update(status=status, bytes=self.written, end_ts=min(end_ts, int(time.time())), error='')
        self.notify('done:' + label)
