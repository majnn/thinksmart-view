"""HTTP negotiation for the precompressed ThinkSmart assets (RFC 9110)."""
from __future__ import annotations

import re


def accepts_gzip(value: str | None) -> bool:
    if not value:
        return False
    gzip_q = wildcard_q = None
    identity_q = 0.0
    for item in value.lower().split(','):
        coding, _, param = item.partition(';')
        coding = coding.strip()
        if coding not in ('gzip', 'x-gzip', '*', 'identity'):
            continue
        quality = 1.0
        if param:
            name, _, raw = param.partition('=')
            if name.strip() == 'q':
                try:
                    quality = float(raw)
                except ValueError:
                    quality = 0.0
                if not 0 <= quality <= 1:
                    quality = 0.0
        if coding == 'identity':
            identity_q = quality
        elif coding == '*':
            wildcard_q = quality
        else:
            gzip_q = quality if gzip_q is None else min(gzip_q, quality)
    quality = gzip_q if gzip_q is not None else wildcard_q
    return quality is not None and quality > 0 and quality >= identity_q


_ENTITY_TAG = re.compile(r'(?:^|,)\s*(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")\s*(?=,|$)')


def etag_matches(value: str | None, current: str) -> bool:
    """Weak comparison for If-None-Match against the selected representation."""
    if not value or not current:
        return False
    cur = current[2:] if current.startswith('W/') else current
    if value == current or value == cur:
        return True
    value = value.strip()
    if value == '*':
        return True
    return any(tag[1] == cur for tag in _ENTITY_TAG.finditer(value))
