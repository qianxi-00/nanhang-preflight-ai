import pytest

from preflight_ai.platform.qa_docreader import DocReader, ParseError


def test_text_source_lines_and_markdown_headings():
    parser = DocReader('')
    assert parser('manual.txt', b'first\r\nsecond\r\n') == [
        {'quote': 'first\r\nsecond', 'locator': {'format': 'txt', 'start_line': 1, 'end_line': 2}}]
    sections = parser('manual.md', '# 第一节\n第一段\n\n## 第二节\n第二段'.encode())
    assert [(s['locator']['section'], s['locator']['start_line']) for s in sections] == [
        ('第一节', 1), ('第一节 / 第二节', 4),
    ]
    with pytest.raises(ParseError):
        parser('manual.txt', b'bad\0bytes')


def test_markdown_code_fences_do_not_create_sections():
    parser = DocReader('')
    markdown = '# Start\n```md\n## Code sample\n```\n~~~\n# More sample\n~~~\n# Real section\nText'

    chunks = parser('manual.md', markdown.encode())

    assert [(chunk['locator'].get('section'), chunk['locator']['start_line']) for chunk in chunks] == [
        ('Start', 1), ('Real section', 8),
    ]
    assert chunks[0]['quote'] == markdown.split('\n# Real section')[0]


def test_long_chunks_overlap_at_sentence_boundaries_and_preserve_lines():
    parser = DocReader('', chunk_max_chars=1000, chunk_overlap_chars=100)
    first = '甲' * 850 + '。' + '乙' * 850
    second = '丙' * 850 + '。' + '丁' * 850
    text = first + '\n' + second

    chunks = parser('manual.txt', text.encode())

    assert len(chunks) == 4
    assert all(len(chunk['quote']) <= 1000 for chunk in chunks)
    assert [chunk['quote'] for chunk in chunks] == [
        '甲' * 850 + '。',
        '甲' * 99 + '。' + '乙' * 850,
        '乙' * 99 + '\n' + '丙' * 850 + '。',
        '丙' * 99 + '。' + '丁' * 850,
    ]
    assert [(chunk['locator']['start_line'], chunk['locator']['end_line']) for chunk in chunks] == [
        (1, 1), (1, 1), (1, 2), (2, 2),
    ]

    # Default DocReader enforces v2.0.0 600-char / 80-char overlap bounds.
    default_parser = DocReader('')
    assert (default_parser.chunk_max_chars, default_parser.chunk_overlap_chars) == (600, 80)
    default_chunks = default_parser('manual.txt', text.encode())
    assert all(len(chunk['quote']) <= 600 for chunk in default_chunks)


def test_text_chunks_enforce_custom_chunk_max_chars_and_sentence_overlap():
    sentences = [f'第{i:02d}条规定客舱乘务员在执行航前检查时必须逐项核对设备状态。' for i in range(1, 21)]
    text = ''.join(sentences)

    parser = DocReader('', chunk_max_chars=300, chunk_overlap_chars=60)
    chunks = parser('manual.txt', text.encode())
    assert len(chunks) >= 3
    for chunk in chunks:
        quote = chunk['quote']
        assert len(quote) <= 300
        assert quote.startswith('第')
        assert quote.endswith('。')
    assert chunks[0]['quote'].endswith(chunks[1]['quote'].split('。')[0] + '。')

    # Markdown enforces the same cap per section.
    md = '# 第一节 安全规定\n' + text
    md_chunks = parser('manual.md', md.encode())
    assert len(md_chunks) >= 3
    assert all(len(chunk['quote']) <= 300 for chunk in md_chunks)
    assert all(chunk['locator']['section'] == '第一节 安全规定' for chunk in md_chunks)

    # Single unbroken sentence with no punctuation falls back to character hard-split.
    unbroken = '航' * 750
    hard_chunks = parser('unbroken.txt', unbroken.encode())
    assert len(hard_chunks) >= 3
    assert all(len(chunk['quote']) <= 300 for chunk in hard_chunks)

    with pytest.raises(ValueError):
        DocReader('', chunk_max_chars=0)
    with pytest.raises(ValueError):
        DocReader('', chunk_max_chars=200, chunk_overlap_chars=200)
    with pytest.raises(ValueError):
        DocReader('', chunk_max_chars=200, chunk_overlap_chars=-1)


def test_remote_grpc_docreader_address_rejected_in_v200():
    parser = DocReader('127.0.0.1:50051', engine='configured', timeout=2)
    try:
        with pytest.raises(ParseError, match='gRPC'):
            parser('manual.pdf', b'%PDF-1.7')
    finally:
        parser.close()


def test_text_chunks_linear_line_numbers_match_exact_offsets_on_large_text():
    parser = DocReader('')
    # > 80k chars across 2000 lines to ensure linear-time line tracking matches exact newline positions.
    lines = [f'第{i:04d}行：客舱安全检查记录说明内容。' for i in range(1, 2001)]
    text = '\n'.join(lines)
    chunks = parser('large.txt', text.encode())
    assert len(chunks) > 40
    cursor = 0
    for chunk in chunks:
        quote = chunk['quote']
        pos = text.find(quote, cursor)
        if pos < 0:
            # Overlap can start slightly before previous chunk end; search from last start.
            pos = text.index(quote)
        expected_start = text[:pos].count('\n') + 1
        expected_end = expected_start + quote.count('\n')
        assert chunk['locator']['start_line'] == expected_start
        assert chunk['locator']['end_line'] == expected_end
        cursor = pos


def test_markdown_text_chunks_repeat_table_headers_and_bound_chunk_size():
    parser = DocReader('', chunk_max_chars=400, chunk_overlap_chars=50)
    header = '| 序号 | 处置科目 | 具体操作要求 |\n| --- | --- | --- |'
    rows = [f'| {i:02d} | 科目{i:02d} | 执行第{i:02d}项客舱安全核对步骤并报告。 |' for i in range(1, 61)]
    md = '# 应急处置表\n' + header + '\n' + '\n'.join(rows) + '\n\n表后补充说明。'

    chunks = parser('table.md', md.encode())
    table_chunks = [c for c in chunks if '| 序号 | 处置科目 | 具体操作要求 |' in c['quote']]
    assert len(table_chunks) >= 5
    for chunk in chunks:
        assert len(chunk['quote']) <= 400
        assert chunk['locator']['format'] == 'md'
        assert chunk['locator']['section'] == '应急处置表'
        assert 1 <= chunk['locator']['start_line'] <= chunk['locator']['end_line']
    for chunk in table_chunks:
        lines = chunk['quote'].splitlines()
        hdr_idx = next(i for i, ln in enumerate(lines) if ln == '| 序号 | 处置科目 | 具体操作要求 |')
        assert lines[hdr_idx + 1] == '| --- | --- | --- |'
    combined = '\n'.join(c['quote'] for c in chunks)
    for i in range(1, 61):
        assert f'执行第{i:02d}项客舱安全核对步骤并报告。' in combined
    assert '表后补充说明。' in combined

    # Pure Markdown table without heading: every single chunk must carry the table header.
    pure_md = header + '\n' + '\n'.join(rows)
    pure_chunks = parser('pure_table.md', pure_md.encode())
    assert len(pure_chunks) >= 5
    for chunk in pure_chunks:
        assert len(chunk['quote']) <= 400
        lines = chunk['quote'].splitlines()
        assert lines[0] == '| 序号 | 处置科目 | 具体操作要求 |'
        assert lines[1] == '| --- | --- | --- |'
