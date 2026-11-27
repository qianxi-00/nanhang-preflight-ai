from os import getenv

import pytest

from preflight_ai.platform.qa_docreader import DocReader


@pytest.fixture
def odl():
    address = getenv('QA_TEST_DOCREADER_ADDRESS')
    if not address:
        pytest.skip('QA_TEST_DOCREADER_ADDRESS is required for the real parser test')
    reader = DocReader(address, engine='opendataloader', timeout=20)
    try:
        yield reader
    finally:
        reader.close()


def make_pdf(page_two):
    """Render two synthetic pages with explicit WinAnsi punctuation."""
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>',
        *(b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources '
          b'<< /Font << /F1 5 0 R >> >> /Contents %d 0 R >>' % obj for obj in (6, 7)),
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
    ]
    for lines in (('Demo reference cover', 'This page has no calibration notes.'), page_two):
        body = b'BT /F1 12 Tf 72 720 Td 20 TL ' + b' T* '.join(
            b'(' + line.encode('cp1252') + b') Tj' for line in lines
        ) + b' ET'
        objects.append(b'<< /Length %d >>\nstream\n' % len(body) + body + b'\nendstream')
    pdf = bytearray(b'%PDF-1.4\n')
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b'%d 0 obj\n' % number + obj + b'\nendobj\n'
    start = len(pdf)
    pdf += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objects) + 1)
    for offset in offsets:
        pdf += b'%010d 00000 n \n' % offset
    pdf += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objects) + 1, start)
    return bytes(pdf)


@pytest.mark.parametrize(('lines', 'visible'), [
    (('Calibration guide', 'Checklist:', '• Record the voltage.', '• Retain the signed receipt.',
      'Reference code: QA-731.'), '• Record the voltage. • Retain the signed receipt.'),
    (('Literal notation', '- • printed as literal punctuation.', '• item with a visible bullet.',
      'Literal inline - • and 5 - 2.'), '- • printed as literal punctuation.'),
])
def test_weknora_pdf_keeps_visible_text_on_its_physical_page(odl, lines, visible):
    first, second = odl('synthetic.pdf', make_pdf(lines))
    assert first['locator'] == {'format': 'pdf', 'page': 1}
    assert second['locator'] == {'format': 'pdf', 'page': 2}
    assert visible in ' '.join(second['quote'].split())
