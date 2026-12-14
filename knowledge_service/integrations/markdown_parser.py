"""Token based Markdown source mapping and inert, allowlisted HTML rendering."""
# 正文与安全 HTML 都从解析结果生成，来源范围用于随后定位原文及跳过不应参与时间识别的区域。
import base64
import hashlib
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit, unquote
import bleach
from markdown_it import MarkdownIt
from markdown_it.token import Token

PARSER_VERSION = '1.4'
IMAGE_LIMIT = 10 * 1024 * 1024
HTML_TAGS = {'p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'table',
             'caption', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'colgroup',
             'col', 'ul', 'ol', 'li', 'pre', 'code', 'blockquote', 'strong',
             'em', 'b', 'i', 's', 'del', 'sub', 'sup', 'a', 'hr', 'br', 'span'}
HTML_ATTRIBUTES = {'*': ['data-block-id'], 'a': ['href', 'title'],
                   'th': ['rowspan', 'colspan'], 'td': ['rowspan', 'colspan'],
                   'span': ['class', 'data-image-index']}


def inline_text(token):
    if 'normalized_text' in token.meta:
        return token.meta['normalized_text']
    if not token.children:
        return token.content
    pieces=[]
    for child in token.children:
        if child.type in {'softbreak','hardbreak'}:
            pieces.append('\n')
        elif child.type in {'text','code_inline','image'}:
            pieces.append(child.content)
    return ''.join(pieces)


def temporal_excluded_ranges(tokens, normalized_text):
    """Locate code and nested quotes in the same normalized block coordinates."""
    ranges = []
    cursor = 0
    quote_depth = 0
    for token in tokens:
        if token.type == 'blockquote_open':
            quote_depth += 1
        elif token.type == 'blockquote_close':
            quote_depth -= 1
        if 'normalized_text' in token.meta:
            piece = token.meta['normalized_text']
            start = normalized_text.find(piece, cursor)
            if start >= 0:
                cursor = start + len(piece)
                if quote_depth and piece:
                    ranges.append([start, cursor])
                else:
                    ranges.extend([start + begin, start + end]
                                  for begin, end in token.meta['temporal_excluded_ranges'])
            continue
        children = token.children or []
        if token.type in {'fence', 'code_block'}:
            children = [token]
        for child in children:
            if child.type in {'softbreak', 'hardbreak'}:
                piece = '\n'
            elif child.type in {'text', 'code_inline', 'image', 'fence', 'code_block'}:
                piece = child.content
            else:
                continue
            start = normalized_text.find(piece, cursor)
            if start < 0:
                continue
            cursor = start + len(piece)
            if piece and (quote_depth or child.type in {'code_inline', 'fence', 'code_block'}):
                ranges.append([start, cursor])
    return ranges


def image_reference(url, alt='', max_data_bytes=IMAGE_LIMIT, media_type='image'):
    decoded = unquote(url).strip()
    result = dict(url=url, alt=alt)
    if media_type == 'video':
        result['provenance'] = {'media_type': 'video'}
    scheme = urlsplit(decoded).scheme.lower()
    if scheme == 'data':
        if media_type == 'video':
            return dict(result,kind='unsafe',status='blocked')
        if len(decoded) > max_data_bytes * 4 // 3 + 256:
            raise ValueError('Base64 image exceeds size limit')
        header, encoded = decoded.split(',', 1)
        mime = header[5:].split(';')[0]
        if mime not in {'image/png', 'image/jpeg', 'image/webp', 'image/gif', 'image/bmp', 'image/tiff'} or ';base64' not in header:
            raise ValueError('Unsupported embedded image')
        data = base64.b64decode(encoded, validate=True)
        if len(data) > max_data_bytes:
            raise ValueError('Base64 image exceeds size limit')
        result.update(kind='base64', data=data, mime_type=mime, status='available')
    elif scheme in {'http', 'https'}:
        result.update(kind='external', status='external_unfrozen')
    elif scheme or decoded.startswith(('//', '/', '\\')):
        result.update(kind='unsafe', status='blocked')
    else:
        # Split actual URL delimiters before decoding literal filename %23/%3F.
        path = unquote(url.strip().split('#', 1)[0].split('?', 1)[0])
        result.update(kind='local', path=path, status='pending')
    return result


def image_placeholder(index, alt):
    return f'<span class="source-image" data-image-index="{index}">{escape(alt)}</span>'


class SourceHTMLParser(HTMLParser):
    """Keep inert article markup and normalized text in the same reading order."""
    blocked_tags = {'script', 'style', 'iframe', 'object', 'svg', 'math', 'template'}
    line_tags = {'p', 'div', 'table', 'tr', 'caption', 'li', 'blockquote', 'pre',
                 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'br', 'hr'}

    def __init__(self, *, html_document=False):
        super().__init__(convert_charrefs=True)
        if html_document:
            self.blocked_tags = self.blocked_tags | {'head', 'title'}
        self.context = []
        self.blocked = []
        self.register_image = None
        self.reset_capture()

    @property
    def in_code(self):
        return 'code' in self.context or 'pre' in self.context

    def reset_capture(self):
        self.output = []
        self.text = ''
        self.excluded_ranges = []

    def append_text(self, value, excluded=False):
        if not self.blocked:
            start = len(self.text)
            self.text += value
            if value and (excluded or self.in_code or 'blockquote' in self.context):
                self.excluded_ranges.append([start, len(self.text)])

    def line_break(self):
        if self.text and not self.text.endswith('\n'):
            self.append_text('\n')

    def feed_fragment(self, value):
        start = len(self.output)
        self.feed(value)
        return ''.join(self.output[start:])

    def handle_starttag(self, tag, attrs):
        if self.blocked:
            if tag in self.blocked_tags:
                self.blocked.append(tag)
            return
        if self.in_code and tag not in {'code', 'pre'}:
            literal = self.get_starttag_text()
            self.output.append(escape(literal))
            self.append_text(literal)
            return
        if tag in self.blocked_tags:
            self.blocked.append(tag)
            return
        attrs = dict(attrs)
        if tag in {'img', 'video'}:
            alt = attrs.get('alt') or attrs.get('title') or ''
            index = self.register_image(attrs.get('src') or '', alt, 'video' if tag == 'video' else 'image')
            self.output.append(image_placeholder(index, alt))
            return
        if tag not in HTML_TAGS:
            return
        if tag in self.line_tags:
            self.line_break()
        elif tag in {'td', 'th'} and self.text and not self.text.endswith('\n'):
            self.append_text(' | ')
        allowed = {}
        if tag == 'a':
            allowed = {name: value for name, value in attrs.items()
                       if name in {'href', 'title'} and value is not None}
        elif tag in {'td', 'th'}:
            allowed = {name: str(int(value)) for name, value in attrs.items()
                       if name in {'rowspan', 'colspan'} and value is not None
                       and value.isascii() and value.isdigit() and len(value) <= 4
                       and 1 <= int(value) <= 1000}
        rendered_attrs = ''.join(f' {name}="{escape(value, quote=True)}"'
                                 for name, value in allowed.items())
        self.output.append(f'<{tag}{rendered_attrs}>')
        if tag in {'code', 'pre', 'blockquote'}:
            self.context.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in {'img', 'br', 'hr', 'col'}:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.blocked:
            if tag in self.blocked:
                index = len(self.blocked) - 1 - self.blocked[::-1].index(tag)
                del self.blocked[index:]
            return
        if self.in_code and tag not in {'code', 'pre'}:
            literal = f'</{tag}>'
            self.output.append(escape(literal))
            self.append_text(literal)
            return
        if tag in HTML_TAGS:
            if tag in self.line_tags:
                self.line_break()
            self.output.append(f'</{tag}>')
        if tag in self.context:
            index = len(self.context) - 1 - self.context[::-1].index(tag)
            del self.context[index:]

    def handle_data(self, data):
        if not self.blocked:
            self.output.append(escape(data))
            self.append_text(data)


def prepare_source_tokens(tokens, html_parser, register_image):
    """Resolve HTML and Markdown images together before rendering either syntax."""
    for token in tokens:
        if token.type not in {'inline', 'html_block'}:
            continue
        html_parser.reset_capture()
        token.meta['source_media_positions'] = []
        def capture_image(url, alt, media_type='image'):
            index = register_image(url, alt, media_type)
            token.meta['source_media_positions'].append((index, len(html_parser.text)))
            return index
        html_parser.register_image = capture_image
        if token.type == 'html_block':
            token.content = html_parser.feed_fragment(token.content)
        else:
            children = token.children or []
            for index, child in enumerate(children):
                if child.type == 'link_open' and urlsplit(unquote(child.attrGet('href') or '')).path.lower().endswith(('.mp4', '.webm')) and not html_parser.in_code and not html_parser.blocked:
                    stop = next((end for end in range(index+1,len(children)) if children[end].type == 'link_close'),None)
                    if stop is not None:
                        label = ''.join(item.content for item in children[index+1:stop])
                        child.type = 'image';child.nesting = 0;child.content = label
                        child.attrSet('src',child.attrGet('href'));child.meta['media_type'] = 'video'
                        for item in children[index+1:stop+1]:item.type='text';item.content='';item.nesting=0
                if child.type == 'html_inline':
                    child.content = html_parser.feed_fragment(child.content)
                elif child.type == 'image':
                    if html_parser.in_code or html_parser.blocked:
                        child.type = 'text'
                        child.content = f'![{child.content}]({child.attrGet("src") or ""})'
                        html_parser.append_text(child.content)
                    else:
                        child.meta['source_image_index'] = capture_image(child.attrGet('src') or '', child.content, child.meta.get('media_type','image'))
                elif child.type in {'text', 'code_inline'}:
                    html_parser.append_text(child.content, excluded=child.type == 'code_inline')
                elif child.type in {'softbreak', 'hardbreak'}:
                    html_parser.append_text('\n')
        token.meta['normalized_text'] = html_parser.text
        token.meta['temporal_excluded_ranges'] = html_parser.excluded_ranges


class MarkdownParser:
    def __init__(self):
        self.md = MarkdownIt('commonmark', {'html': True}).enable('table')

    def parse(self, text, document_version_id='', *, html_document=False):
        lines = text.splitlines(keepends=True)
        if html_document:
            # Keep HTML parser state across blank lines and indented markup.
            tokens = [Token('html_block', '', 0, map=[0, len(lines)], content=text)] if lines else []
        else:
            tokens = self.md.parse(text)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        blocks, images, headings = [], [], []
        html_parser = SourceHTMLParser(html_document=html_document)
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.map is None or token.type in {'inline', 'list_item_open'}:
                index += 1
                continue
            start, end = token.map
            last = index
            if token.nesting == 1:
                depth = 1
                while last + 1 < len(tokens) and depth:
                    last += 1
                    depth += tokens[last].nesting
            segment = tokens[index:last + 1]
            kind = {'heading_open': 'heading', 'paragraph_open': 'paragraph', 'table_open': 'table', 'bullet_list_open': 'list', 'ordered_list_open': 'list', 'fence': 'code', 'code_block': 'code', 'blockquote_open': 'blockquote'}.get(token.type, token.type)
            payload = {}
            block_images = []
            block_id = 'block-' + hashlib.sha256(f'{document_version_id}:{start}:{end}:{kind}'.encode()).hexdigest()[:24]
            def register_image(url, alt, media_type='image'):
                ref = image_reference(url, alt, media_type=media_type)
                ref.update(block_id=block_id, source_start_line=start + 1, source_end_line=end)
                ordinal = len(images)
                ref['source_image_ordinal'] = ordinal
                images.append(ref)
                block_images.append(ordinal)
                return ordinal
            prepare_source_tokens(segment, html_parser, register_image)
            content_parts, token_offsets = [], {}
            content_length = 0
            for t in segment:
                if t.type not in {'inline', 'html_block', 'fence', 'code_block'}:
                    continue
                if content_parts:
                    content_length += 1
                token_offsets[id(t)] = content_length
                piece = inline_text(t) if t.type in {'inline', 'html_block'} else t.content
                content_parts.append(piece)
                content_length += len(piece)
            content = '\n'.join(content_parts)
            if kind == 'heading':
                level = int(token.tag[1:])
                headings = headings[:level - 1] + [content]
                payload['level'] = level
            if kind == 'code':
                payload['language'] = token.info.strip()
            if kind == 'table':
                headers, rows, row = [], [], []
                row_tokens, table_length = [], 0
                in_header = False
                for t in segment:
                    if t.type == 'thead_open': in_header = True
                    elif t.type == 'thead_close': in_header = False
                    elif t.type == 'tr_open': row = []; row_tokens = []
                    elif t.type == 'inline': row.append(inline_text(t)); row_tokens.append(t)
                    elif t.type == 'tr_close':
                        cell_offset = table_length
                        for cell_token, cell in zip(row_tokens, row):
                            token_offsets[id(cell_token)] = cell_offset
                            cell_offset += len(cell) + len(' | ')
                        table_length += len(' | '.join(row)) + 1
                        if in_header: headers = row
                        else: rows.append(row)
                payload.update(headers=headers, rows=rows, row_source_lines=list(range(start + 3, start + 3 + len(rows))))
                content = '\n'.join(' | '.join(r) for r in [headers, *rows])
            for t in segment:
                for image_index, local_offset in t.meta.get('source_media_positions', []):
                    images[image_index]['block_text_offset'] = token_offsets[id(t)] + local_offset
            if block_images:
                payload['images'] = [{key: value for key, value in images[ordinal].items() if key != 'data'}
                                     for ordinal in block_images]
            payload['temporal_excluded_ranges'] = temporal_excluded_ranges(segment, content)
            if token.nesting == 1 or kind in {'code', 'html_block'}:
                token.attrSet('data-block-id', block_id)
            blocks.append(dict(block_id=block_id, document_version_id=document_version_id, type=kind,
                ordinal=len(blocks), normalized_text=content, source_start_char=offsets[start],
                source_end_char=offsets[min(end, len(lines))], source_start_line=start + 1,
                source_end_line=end, heading_path=list(headings), payload=payload))
            index = last + 1
        # Never emit remote or user-path images; authorized asset URLs are added by the reader.
        def render_image(ts, idx, opts, env):
            return image_placeholder(ts[idx].meta['source_image_index'], ts[idx].content)
        self.md.renderer.rules['image'] = render_image
        def render_html_block(ts, idx, opts, env):
            anchor = ts[idx].attrGet('data-block-id')
            return '<div data-block-id="' + anchor + '">' + ts[idx].content + '</div>\n' if anchor else ts[idx].content
        self.md.renderer.rules['html_block'] = render_html_block
        for code_type in ('fence','code_block'):
            original_renderer=self.md.renderer.rules[code_type]
            def render_code(ts,idx,opts,env,rule=original_renderer):
                rendered=rule(ts,idx,opts,env)
                anchor=ts[idx].attrGet('data-block-id')
                return rendered.replace('<pre>', '<pre data-block-id="'+anchor+'">',1) if anchor else rendered
            self.md.renderer.rules[code_type]=render_code
        html = bleach.clean(self.md.renderer.render(tokens, self.md.options, {}), tags=HTML_TAGS, attributes=HTML_ATTRIBUTES, protocols=['http','https','mailto'], strip=True)
        return dict(parser_name='markdown-it-py', parser_version=PARSER_VERSION, blocks=blocks, images=images, rendered_html=html, text=text)


def parse_markdown(text, document_version_id=''):
    return MarkdownParser().parse(text, document_version_id)


def parse_html(text, document_version_id=''):
    """Render a standalone HTML document using the source markup allowlist."""
    return MarkdownParser().parse(text, document_version_id, html_document=True)


def _table_chunk_ranges(text, payload, header_end, max_chars):
    rows = payload['rows']
    if len(text) <= max_chars:
        yield 0, len(text), {'table_start_row': 0, 'table_end_row': len(rows)}
        return

    row_widths = [len(' | '.join(row)) for row in rows]
    prefix_width = header_end + 1
    row_budget = max_chars - prefix_width
    # An oversized row needs fragments. Avoid duplicating a wide header for
    # fragments that would each have less room for source text than the prefix.
    repeat_header = row_budget > 0 and (
        row_budget >= prefix_width or max(row_widths, default=0) <= row_budget
    )
    if not repeat_header:
        for start in range(0, header_end, max_chars):
            yield start, min(start + max_chars, header_end), {'table_start_row': 0, 'table_end_row': 0}
        row_budget = max_chars

    def row_range(start, end, first_row, last_row):
        metadata = {
            'table_start_row': first_row,
            'table_end_row': last_row,
            'table_source_lines': payload['row_source_lines'][first_row:last_row],
        }
        if repeat_header:
            metadata['repeated_header'] = True
        elif start == end:
            # An empty row can still map to its preceding newline.
            start -= 1
        return start, end, metadata

    first_row = 0
    row_start = group_start = prefix_width
    for ordinal, width in enumerate(row_widths):
        row_end = row_start + width
        if ordinal > first_row and row_end - group_start > row_budget:
            yield row_range(group_start, row_start - 1, first_row, ordinal)
            first_row, group_start = ordinal, row_start
        if width > row_budget:
            for start in range(row_start, row_end, row_budget):
                yield row_range(start, min(start + row_budget, row_end), ordinal, ordinal + 1)
            first_row, group_start = ordinal + 1, row_end + 1
        row_start = row_end + 1
    if first_row < len(rows):
        yield row_range(group_start, row_start - 1, first_row, len(rows))


def chunk_markdown_blocks(parsed, max_chars=2000):
    """Keep table rows together when possible and map each chunk to the original block."""
    if max_chars < 1:
        raise ValueError('max_chars must be positive')
    chunks = []
    for block in parsed['blocks']:
        text = block['normalized_text']
        if block['type'] == 'table':
            payload = block['payload']
            header_end = len(' | '.join(payload['headers']))
            ranges = _table_chunk_ranges(text, payload, header_end, max_chars)
        else:
            ranges = ((start, min(start + max_chars, len(text)), {})
                      for start in range(0, len(text), max_chars))
        for start, end, metadata in ranges:
            spans = []
            prefix = ''
            if metadata.get('repeated_header'):
                prefix = text[:header_end + 1]
                spans.append(dict(block_id=block['block_id'], chunk_start_char=0, chunk_end_char=header_end,
                                  block_start_char=0, block_end_char=header_end,
                                  payload={'table_header': True, 'repeated_header': True}))
            part = prefix + text[start:end]
            spans.append(dict(block_id=block['block_id'], chunk_start_char=len(prefix), chunk_end_char=len(part),
                              block_start_char=start, block_end_char=end, payload=metadata))
            ordinal = len(chunks)
            chunks.append(dict(id='md-' + str(ordinal), text=part, ordinal=ordinal, source_spans=spans,
                               metadata=dict(source_kind='markdown', source_document_version_id=block['document_version_id'],
                                             heading_path=block['heading_path'], **metadata)))
    return chunks
