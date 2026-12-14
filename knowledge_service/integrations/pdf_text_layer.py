"""Fast extraction for PDFs with a readable, single-column text layer."""
from base64 import b64decode, b64encode
from contextlib import closing
from ctypes import c_float, c_uint
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
import unicodedata


MAX_PAGES = 60
MAX_CHARACTERS = 250_000
MAX_PICTURES = 40
MAX_PICTURE_BYTES = 15 * 1024 * 1024
TIMEOUT_SECONDS = 12
ESCAPE_MARKDOWN = re.compile(r'([\\!#&()*+.\-<>\[\]_~|\x60])')
SECTION_HEADING = re.compile(r'^[一二三四五六七八九十]+、')


def read_pdf_text_layer(path):
    """Probe and extract in an isolated PDFium process, with a bounded fallback."""
    with path.open('rb') as stream:
        if not stream.read(32).lstrip().startswith(b'%PDF-'):
            return None
    try:
        result = subprocess.run(
            [sys.executable, '-I', str(Path(__file__).resolve()), str(path.resolve())],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
            timeout=TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def normalize_pdf_text_layer(pages, ocr_mode, parser_version):
    """Emit the same Markdown image references and PDF locations as Docling."""
    from .document_media import inspect_image

    text, assets, items, summaries = [], [], [], []
    for page_no, entries in enumerate(pages, 1):
        for entry in entries:
            ordinal = len(items)
            if 'text' in entry:
                body = entry['text']
                locations = [_location(page_no, box, span) for box, span in entry['lines']]
                items.append(dict(ordinal=ordinal, label=entry['label'], text=body,
                                  provenance=locations))
                prefix = '## ' if entry['label'] == 'section_header' else ''
                text.append(prefix + ESCAPE_MARKDOWN.sub(r'\\\1', body))
                continue
            path = f'assets/picture-{len(assets) + 1}.png'
            location = _location(page_no, entry['box'], [0, 0])
            data = b64decode(entry['image'])
            assets.append(dict(
                kind='local', status='available', path=path, original_path=path, alt='',
                data=data, provenance=dict(ordinal=ordinal, locations=[location]),
                **inspect_image(data),
            ))
            items.append(dict(ordinal=ordinal, label='picture', image_path=path,
                              provenance=[location]))
            text.append(f'![]({path})')
        preview = ' '.join(entry['text'] for entry in entries if 'text' in entry)[:200]
        summaries.append({'number': page_no, 'preview': preview})
    return '\n\n'.join(text), {
        'document_parser': 'pdf-text-layer', 'parser_version': parser_version,
        'page_count': len(pages), 'page_summaries': summaries, 'page_summaries_truncated': False,
        'table_count': 0, 'table_summaries': [], 'table_summaries_truncated': False,
        'image_count': len(assets), 'ocr_mode': ocr_mode, 'warnings': [],
    }, assets, {'items': items, 'scanned_pages': []}


def _location(page_no, box, span):
    left, bottom, right, top = box
    return dict(page_no=page_no, charspan=span,
                bbox=dict(l=left, b=bottom, r=right, t=top, coord_origin='BOTTOMLEFT'))


class _ComplexLayout(ValueError):
    """A page needs Docling's layout or scan handling."""


def _merge_box(a, b):
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def _overlap(a, b):
    return min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])


def _inside(box, width, height):
    l, b, r, t = box
    return all(math.isfinite(v) for v in box) and 0 <= l < r <= width and 0 <= b < t <= height


def _lines(raw, textpage, width, height, count):
    lines, gaps_by_line = [], []
    chars, gaps = [], []
    line_box = previous = None
    for index in range(count):
        char = chr(raw.FPDFText_GetUnicode(textpage, index))
        if char in '\r\n':
            if line_box:
                lines.append((''.join(chars).strip(), line_box))
                gaps_by_line.append(gaps)
            chars, gaps, line_box, previous = [], [], None, None
            continue
        if char.isspace():
            chars.append(' ')
            continue
        if (char in ('\x00', '\ufffd') or unicodedata.bidirectional(char) in {'R', 'AL', 'AN'}
                or abs(raw.FPDFText_GetCharAngle(textpage, index)) > .05):
            raise _ComplexLayout
        box = textpage.get_charbox(index, loose=True)
        if not _inside(box, width, height):
            raise _ComplexLayout
        if previous:
            line_gap = box[0] - previous[2]
            character_height = max(box[3] - box[1], previous[3] - previous[1])
            if box[0] < previous[0] - .5 or line_gap > max(18, 1.6 * character_height):
                raise _ComplexLayout
            if line_gap > .55 * character_height:
                gaps.append(box[0])
        line_box = _merge_box(line_box, box) if line_box else box
        previous = box
        chars.append(char)
    if line_box:
        lines.append((''.join(chars).strip(), line_box))
        gaps_by_line.append(gaps)
    # Reject an OCR text layer confined to headers, captions, or page numbers.
    if sum(sum(c.isalnum() for c in line) >= 12 for line, _ in lines) < 2:
        raise _ComplexLayout
    for (_, a), (_, b) in zip(lines, lines[1:]):
        if b[3] > a[3] or _overlap(a, b)[1] > .35 * min(a[3] - a[1], b[3] - b[1]):
            raise _ComplexLayout
    # Repeated gaps at the same column can be a borderless table.
    for upper, lower in zip(gaps_by_line, gaps_by_line[1:]):
        if any(abs(a - b) <= 2 for a in upper for b in lower):
            raise _ComplexLayout
    return lines


def _object_box(raw, obj):
    values = [c_float() for _ in range(4)]
    if not raw.FPDFPageObj_GetBounds(obj, *values):
        raise _ComplexLayout
    return tuple(value.value for value in values)


def _has_complex_annotations(raw, page):
    # Link hit areas remain clickable in the original PDF and do not supply page text.
    for index in range(raw.FPDFPage_GetAnnotCount(page)):
        annotation = raw.FPDFPage_GetAnnot(page, index)
        if not annotation:
            return True
        try:
            if raw.FPDFAnnot_GetSubtype(annotation) != raw.FPDF_ANNOT_LINK:
                return True
        finally:
            raw.FPDFPage_CloseAnnot(annotation)
    return False


def _has_opaque_text(raw, obj):
    mode = raw.FPDFTextObj_GetTextRenderMode(obj)
    if mode not in (0, 1, 2):
        return False
    rgba = [c_uint() for _ in range(4)]
    if mode != 1:
        if not raw.FPDFPageObj_GetFillColor(obj, *rgba) or rgba[3].value != 255:
            return False
    return mode == 0 or (raw.FPDFPageObj_GetStrokeColor(obj, *rgba) and rgba[3].value == 255)


def _pictures(raw, page, lines, width, height):
    pictures, rules = [], []
    for obj in page.get_objects(max_depth=1):
        if obj.type == raw.FPDF_PAGEOBJ_TEXT:
            if not _has_opaque_text(raw, obj):
                raise _ComplexLayout
            continue
        box = _object_box(raw, obj)
        if obj.type == raw.FPDF_PAGEOBJ_PATH and 0 <= box[3] - box[1] <= 1.5:
            # One thin horizontal rule (e.g. an underline) cannot form a table.
            rules.append(box)
            continue
        if obj.type != raw.FPDF_PAGEOBJ_IMAGE or not _inside(box, width, height):
            raise _ComplexLayout
        w, h = box[2] - box[0], box[3] - box[1]
        if w * h > width * height * .25 or w * h * 9 > 4_000_000:
            raise _ComplexLayout
        if any(x > 1 and y > 1 for x, y in
               (_overlap(box, other) for other in [*pictures, *(line[1] for line in lines)])):
            raise _ComplexLayout
        pictures.append(box)
    occupied = sum((r - l) * (t - b) for l, b, r, t in pictures)
    if len(rules) > 1 or occupied > width * height * .35 or len(pictures) > MAX_PICTURES:
        raise _ComplexLayout
    return pictures


def _read_document(path):
    import pypdfium2 as pdfium
    from pypdfium2 import raw

    output = []
    remaining_chars, remaining_pictures, remaining_bytes = MAX_CHARACTERS, MAX_PICTURES, MAX_PICTURE_BYTES
    with closing(pdfium.PdfDocument(path)) as doc:
        if not 1 <= len(doc) <= MAX_PAGES:
            raise _ComplexLayout
        for page_no in range(len(doc)):
            with closing(doc[page_no]) as page, closing(page.get_textpage()) as textpage:
                width, height = page.get_size()
                if (not 0 < width <= 1_500 or not 0 < height <= 1_500 or page.get_rotation()
                        or any(abs(v - bound) > .05 for v, bound in zip(page.get_bbox(), (0, 0, width, height)))
                        or _has_complex_annotations(raw, page)):
                    raise _ComplexLayout
                count = textpage.count_chars()
                remaining_chars -= count
                if remaining_chars < 0:
                    raise _ComplexLayout
                lines = _lines(raw, textpage, width, height, count)
                pictures = _pictures(raw, page, lines, width, height)
                remaining_pictures -= len(pictures)
                if remaining_pictures < 0:
                    raise _ComplexLayout
                entries = _ordered_entries(lines, pictures)
                for entry in entries:
                    if 'text' in entry:
                        continue
                    l, b, r, t = entry['box']
                    crop = l, b, width - r, height - t
                    with closing(page.render(scale=3, crop=crop)) as bitmap:
                        image = bitmap.to_pil()
                        buffer = BytesIO()
                        image.save(buffer, 'PNG')
                    data = buffer.getvalue()
                    remaining_bytes -= len(data)
                    if remaining_bytes < 0 or len(data) > 10 * 1024 * 1024:
                        raise _ComplexLayout
                    entry['image'] = b64encode(data).decode('ascii')
                output.append(entries)
    return output


def _ordered_entries(lines, pictures):
    # Treat pictures sharing a row as a single reading position, ordered left to right.
    positions = [(box[3], box[0], text, box) for text, box in lines]
    positions.extend((
        max(other[3] for other in pictures if _overlap(box, other)[1] > .5 * (box[3] - box[1])),
        box[0], None, box,
    ) for box in pictures)
    typical_height = median(box[3] - box[1] for _, box in lines)
    right_margin = max(box[2] for _, box in lines)
    entries = []
    previous = None
    for _, _, body, box in sorted(positions, key=lambda p: (-p[0], p[1])):
        if body is None:
            entries.append({'box': box})
            previous = None
            continue
        heading = box[3] - box[1] > 1.25 * typical_height or bool(SECTION_HEADING.match(body))
        label = 'section_header' if heading else 'text'
        if (previous and label == entries[-1]['label'] == 'text'
                and abs(previous[0] - box[0]) <= typical_height / 2
                and previous[2] >= right_margin - typical_height
                and previous[3] - box[3] <= 3 * typical_height
                and not entries[-1]['text'].endswith(tuple('。！？.!?:：'))):
            entry = entries[-1]
            start = len(entry['text']) + 1
            entry['text'] += ' ' + body
            entry['lines'].append((box, (start, start + len(body))))
        else:
            entries.append(dict(text=body, label=label, lines=[(box, (0, len(body)))]))
        previous = box
    return entries


if __name__ == '__main__':
    try:
        response = _read_document(Path(sys.argv[1]))
    except Exception:
        # Local parser/renderer errors fall back to the regular pipeline and its public errors.
        response = None
    sys.stdout.buffer.write(json.dumps(response, separators=(',', ':')).encode('ascii'))
