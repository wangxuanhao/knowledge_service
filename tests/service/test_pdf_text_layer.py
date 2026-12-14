"""Exercise PDF routing with real text, geometry, and image objects."""
from contextlib import contextmanager
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from knowledge_service.integrations.document_parser import DocumentParser
from knowledge_service.integrations.markdown_parser import parse_markdown


BODY = (b"BT /F1 12 Tf 50 730 Td (The source has an extractable text layer.) Tj "
        b"0 -30 Td (The author can quote this paragraph.) Tj ET")
PICTURE = b"q 80 0 0 50 50 610 cm /Image Do Q"


def write_pdf(path: Path, *page_streams: bytes):
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject('/Type'): NameObject('/Font'),
        NameObject('/Subtype'): NameObject('/Type1'),
        NameObject('/BaseFont'): NameObject('/Helvetica'),
    })
    image = DecodedStreamObject()
    image.update({
        NameObject('/Type'): NameObject('/XObject'),
        NameObject('/Subtype'): NameObject('/Image'),
        NameObject('/Width'): NumberObject(2),
        NameObject('/Height'): NumberObject(2),
        NameObject('/ColorSpace'): NameObject('/DeviceRGB'),
        NameObject('/BitsPerComponent'): NumberObject(8),
    })
    image.set_data(bytes((255, 0, 0)) * 4)
    resources = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)}),
        NameObject('/XObject'): DictionaryObject({NameObject('/Image'): writer._add_object(image)}),
        NameObject('/ExtGState'): DictionaryObject({
            NameObject('/Invisible'): DictionaryObject({NameObject('/ca'): NumberObject(0)}),
        }),
    })
    for commands in page_streams:
        page = writer.add_blank_page(width=600, height=800)
        contents = DecodedStreamObject()
        contents.set_data(commands)
        page[NameObject('/Resources')] = resources
        page[NameObject('/Contents')] = writer._add_object(contents)
    writer.write(path)


@pytest.mark.parametrize('ocr_mode', ['auto', 'disabled'])
def test_simple_pdf_reads_native_text_and_retains_picture_provenance(tmp_path, monkeypatch, ocr_mode):
    pytest.importorskip('pypdfium2')
    pytest.importorskip('PIL')
    path = tmp_path / 'manual.pdf'
    write_pdf(path, BODY + b' ' + PICTURE, BODY)

    def fail_if_docling_starts(*args):
        pytest.fail('The supported native PDF should skip Docling')

    monkeypatch.setattr(DocumentParser, '_new_docling_parser', fail_if_docling_starts)
    parsed = DocumentParser(ocr_mode=ocr_mode).parse(path, path.name)

    assert parsed.metadata['document_parser'] == 'pdf-text-layer'
    assert parsed.metadata['page_count'] == 2
    assert parsed.metadata['ocr_mode'] == ocr_mode
    assert parsed.provenance['scanned_pages'] == []
    assert {p['page_no'] for item in parsed.provenance['items'] if item.get('text')
            for p in item['provenance']} == {1, 2}
    asset, = parsed.assets
    assert asset['data'].startswith(b'\x89PNG')
    assert asset['provenance']['locations'][0]['page_no'] == 1
    assert len(parse_markdown(parsed.text)['images']) == 1
    assert parsed.text.index('quote this paragraph') < parsed.text.index(asset['path'])


@pytest.mark.parametrize('streams', [
    (BODY, b'q 600 0 0 790 0 0 cm /Image Do Q'),
    (BODY + b' q 520 0 0 660 40 20 cm /Image Do Q',),
    (BODY + b' 50 650 m 450 650 l 450 580 l 50 580 l h S',),
    (b'BT /F1 12 Tf 1 0 0 1 50 730 Tm (Service name) Tj 1 0 0 1 130 730 Tm (Monthly cost) Tj '
     b'1 0 0 1 50 705 Tm (Online orders) Tj 1 0 0 1 130 705 Tm (350.00 CNY) Tj '
     b'1 0 0 1 50 680 Tm (Product setup) Tj 1 0 0 1 130 680 Tm (650.00 CNY) Tj ET',),
    (BODY + b' BT /F1 12 Tf 390 730 Td (Another column.) Tj ET',),
    (BODY.replace(b'12 Tf', b'12 Tf 3 Tr'),),
    (b'q /Invisible gs ' + BODY + b' Q',),
], ids=['mixed-scan', 'scan-with-native-header', 'ruled-table', 'borderless-table',
        'columns', 'hidden-text', 'transparent-text'])
def test_complex_pdf_still_uses_docling(tmp_path, monkeypatch, streams):
    pytest.importorskip('pypdfium2')
    path = tmp_path / 'complex.pdf'
    write_pdf(path, *streams)

    def full_parser(self, path):
        return 'Docling result', {'document_parser': 'docling-native'}, [], {}

    monkeypatch.setattr(DocumentParser, '_parse_docling', full_parser)
    assert DocumentParser().parse(path, path.name).text == 'Docling result'


def test_waiting_for_pdf_ocr_rechecks_cancellation(tmp_path, monkeypatch):
    from knowledge_service.services.preparation_runner import CachedDocumentParser

    events = []

    @contextmanager
    def permit():
        events.append('acquired')
        try:
            yield
        finally:
            events.append('released')

    def guard():
        events.append('rechecked')
        raise InterruptedError('canceled while waiting')

    def unexpected_docling(*args):
        pytest.fail('Canceled work must not start Docling')

    monkeypatch.setattr(DocumentParser, '_parse_docling', unexpected_docling)
    parser = CachedDocumentParser(ocr_mode='auto', ocr_semaphore=permit())
    with parser.guard_pdf_ocr(guard), pytest.raises(InterruptedError, match='canceled while waiting'):
        parser._parse_docling(tmp_path / 'fallback.pdf')
    assert events == ['acquired', 'rechecked', 'released']
