# -*- coding: utf-8 -*-
"""Streaming XMLTV reader: keeps only upcoming programmes of the wanted channels."""
import calendar
import gzip
import time
import xml.etree.ElementTree as ET
from urllib.request import urlopen

import net

HORIZON_DAYS = 3


def _timestamp(value):
    """XMLTV time, e.g. '20261201183000 +0100', to epoch seconds."""
    value = (value or '').strip()
    seconds = calendar.timegm(time.strptime(value[:14], '%Y%m%d%H%M%S'))
    offset = value[14:].strip()
    if offset:
        sign = -1 if offset[0] == '+' else 1
        seconds += sign * (int(offset[1:3]) * 3600 + int(offset[3:5]) * 60)
    return seconds


def fetch_programmes(url, wanted_ids=None, timeout=60):
    """Return [(channel_id, start, stop, title, description)] ending after now and starting within the horizon.

    Only the given guide ids are kept, or every channel when wanted_ids is None.
    """
    now = time.time()
    limit = now + HORIZON_DAYS * 86400
    programmes = []
    with urlopen(net.request(url), timeout=timeout) as response:
        source = gzip.GzipFile(fileobj=response) if response.peek(2)[:2] == b'\x1f\x8b' else response
        for _event, element in ET.iterparse(source):
            if element.tag == 'programme':
                channel_id = element.get('channel')
                if wanted_ids is None or channel_id in wanted_ids:
                    try:
                        start, stop = _timestamp(element.get('start')), _timestamp(element.get('stop'))
                    except (ValueError, IndexError):
                        start = stop = 0
                    if stop > now and start < limit:
                        programmes.append((channel_id, start, stop, element.findtext('title') or '',
                                           element.findtext('desc') or ''))
                element.clear()
            elif element.tag == 'channel':
                element.clear()
    return programmes
