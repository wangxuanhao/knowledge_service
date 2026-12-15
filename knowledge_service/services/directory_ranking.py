"""Short-lived directory ranking hints. No text, vectors or authority decisions."""
from collections import OrderedDict
from hashlib import sha256
from threading import Lock
from time import monotonic


_pages = OrderedDict()
_lock = Lock()
_TTL = 180
_MAX_PAGES = 64


class DirectoryRanking:
    """Reuse only a complete keyword rerank, under the original v2 cursor."""

    def __init__(self, fingerprint):
        self.digest = sha256()
        self.previous = None
        self.replaying = False
        with _lock:
            entry = _pages.get(fingerprint)
            if entry and entry[0] > monotonic():
                self.previous = entry

    def observe(self, versions):
        # PG streams all eligible versions in a deterministic order on every
        # page. Version IDs uniquely identify immutable rows.
        for version in versions:
            raw = version.encode()
            self.digest.update(len(raw).to_bytes(4, 'big'))
            self.digest.update(raw)

    def hits(self, eligible):
        self.replaying = True
        return [dict(hit) for hit in self.previous[2] if hit['version_id'] in eligible]

    def verify(self):
        if self.replaying and self.digest.digest() != self.previous[1]:
            raise ValueError('资料检索游标已失效，请重新搜索')

    def remember(self, fingerprint, chunks):
        if self.replaying or any(row.get('matched_source_context') for row in chunks):
            return
        rows = tuple(dict(record_id=row['id'], version_id=row['version_id'], kind='chunk',
                          score=row['score'], match_channels=list(row.get('match_channels') or ()))
                     for row in chunks)
        with _lock:
            _pages[fingerprint] = (monotonic() + _TTL, self.digest.digest(), rows)
            _pages.move_to_end(fingerprint)
            while len(_pages) > _MAX_PAGES:
                _pages.popitem(last=False)
