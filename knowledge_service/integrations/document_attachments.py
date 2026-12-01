"""Resolve PDF links and discover attachments in validated ZIP members."""
# 在已校验的包内成员中解析 PDF 引用，并保留附件定位所需的信息。
from html import unescape
from pathlib import PurePosixPath
import posixpath
import re
from urllib.parse import unquote, urlsplit

from .document_parser import MAX_UPLOAD_BYTES
from .markdown_package import safe_path


# The Markdown sanitizer emits quoted attributes and escapes their delimiters.
_ANCHOR_HREF = re.compile(r'(<a\b(?:\s+[\w-]+="[^"]*")*)\s+href="([^"]*)"')
_MAX_ATTACHMENTS = 100


def _pdf_link(href):
    href = href.strip()
    if href.startswith('/') or len(href) > 4096 or any(ord(char) < 32 for char in href):
        return None
    try:
        parts = urlsplit(href)
        path = unquote(parts.path, errors='strict')
        if not path.lower().endswith('.pdf'):
            return None
        if parts.scheme or parts.netloc:
            if parts.scheme == 'https' and parts.hostname and not (parts.username or parts.password or '\\' in href):
                return 'external', href, path
            return None
        return 'local', path, path
    except ValueError:
        return None


class PdfAttachments:
    def __init__(self, rendered_html, *, preserve_href=False, include_html=True):
        self._links = {}
        if include_html:
            self.html = _ANCHOR_HREF.sub(lambda match: self._collect(match, preserve_href), rendered_html)
        else:
            for match in _ANCHOR_HREF.finditer(rendered_html):
                self._collect(match, preserve_href)

    def _collect(self, match, preserve_href):
        link = _pdf_link(unescape(match[2]))
        if link is None:
            return match[0]
        kind, target, path = link
        key = kind, target
        if key not in self._links:
            if len(self._links) >= _MAX_ATTACHMENTS:
                return match[1]
            name = PurePosixPath(path.replace('\\', '/')).name[:250]
            self._links[key] = len(self._links) + 1, name
        identifier, _ = self._links[key]
        anchor = match[0] if preserve_href else f'{match[1]} href="#pdf-attachment-{identifier}"'
        return f'{anchor} data-pdf-attachment-id="{identifier}"'

    def _entries(self, primary='', members=None, *, unavailable=False):
        listed = set()
        for (kind, target), (identifier, name) in self._links.items():
            item = dict(id=identifier, name=name)
            member = None
            if kind == 'external':
                item.update(status='external', url=target)
            else:
                item['status'] = 'unavailable' if unavailable else 'missing'
                if members is not None and not target.startswith(('/', '\\')) and ':' not in target:
                    try:
                        relative = posixpath.normpath(posixpath.join(posixpath.dirname(primary), target.replace('\\', '/')))
                        member = members.get(safe_path(relative))
                    except ValueError:
                        pass
                    if member is not None:
                        listed.add(relative)
                        self._identify_package_member(item, relative, member)
            yield item, member

        if members is not None:
            unlinked = (path for path in sorted(members)
                        if path.lower().endswith('.pdf') and path not in listed)
            for identifier, path in enumerate(unlinked, len(self._links) + 1):
                member = members[path]
                item = dict(id=identifier, name=PurePosixPath(path).name[:250])
                self._identify_package_member(item, path, member)
                yield item, member

    @staticmethod
    def _identify_package_member(item, path, member):
        item.update(package_path=path,
                    status='available' if member.file_size <= MAX_UPLOAD_BYTES else 'too_large')

    def describe(self, primary='', members=None, *, unavailable=False):
        return [item for item, _ in self._entries(primary, members, unavailable=unavailable)]

    def read(self, identifier, archive, primary, members):
        for item, member in self._entries(primary, members):
            if item['id'] == identifier and item['status'] == 'available':
                return dict(name=item['name'], data=archive.read(member))
        raise KeyError('PDF attachment is unavailable')
