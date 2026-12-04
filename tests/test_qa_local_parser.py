from io import BytesIO
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pymupdf
import pytest

from preflight_ai.app import qa_worker
from preflight_ai.modules.qa.knowledge import _record
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader, ParseError, ReadResponse


_W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_CT_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>'
)


def _make_docx(body_xml: str, *, media_files: dict[str, bytes] | None = None) -> bytes:
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W_NS}">'
        f'<w:body>{body_xml}</w:body>'
        f'</w:document>'
    )
    buf = BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr('[Content_Types].xml', _CT_XML)
        zf.writestr('word/document.xml', doc_xml.encode('utf-8'))
        for path, blob in (media_files or {}).items():
            zf.writestr(path, blob)
    return buf.getvalue()


def _make_pdf(pages_lines: list[list[tuple[float, float, str]]]) -> bytes:
    """Create an in-memory PDF with PyMuPDF using built-in CJK font."""
    doc = pymupdf.open()
    try:
        for lines in pages_lines:
            page = doc.new_page(width=595, height=842)
            for x, y, text in lines:
                page.insert_text((x, y), text, fontname='china-s', fontsize=11)
        return doc.tobytes()
    finally:
        doc.close()


def _make_scanned_pdf(*, with_image: bool = True) -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        if with_image:
            # Draw a raster pixmap with zero text layer to simulate a scanned manual page.
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 32, 32), False)
            pix.set_rect(pix.irect, (200, 200, 200))
            page.insert_image(pymupdf.Rect(50, 50, 500, 700), pixmap=pix)
        return doc.tobytes()
    finally:
        doc.close()


@pytest.fixture
def isolate_qa_env(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def test_local_pdf_extracts_page_section_clause_filters_headers_and_fixes_cjk_wraps():
    header = [(400, 32, 'CSN-FOM-01'), (400, 46, '版本号：01')]
    pages = [
        header + [
            (90, 100, '3 主要风险管控'),
            (90, 125, '3.1 目的和适用'),
            (150, 155, '本章针对公司确定的与客舱机组相关的核心风险开展系统'),
            (150, 175, '分析，为客舱机组提供具体明确的风险管控策略和措施。'),
            (90, 790, '客舱机组操作手册（试行）'),
            (90, 805, '27'),
        ],
        header + [
            (90, 100, '3.2 舱门风险'),
            (90, 125, '3.2.1 操作规范'),
            (150, 155, '开关舱门前必须严格落实双人制确认与交叉核对，防止滑'),
            (150, 175, '梯误放和人员跌落受伤。'),
            (90, 790, '客舱机组操作手册（试行）'),
            (90, 805, '28'),
        ],
        header + [
            (90, 100, '3.2.2 应急处置'),
            (150, 130, '发现舱门机械卡阻或滑梯预位指示异常时，应立即向机长报告。'),
            (90, 790, '客舱机组操作手册（试行）'),
            (90, 805, '29'),
        ],
    ]
    reader = DocReader()
    chunks = reader('safety.pdf', _make_pdf(pages))

    assert len(chunks) == 3
    for chunk in chunks:
        _record(chunk, 'pdf')
        assert len(chunk['quote']) <= 1000
        assert 'CSN-FOM-01' not in chunk['quote']
        assert '客舱机组操作手册（试行）' not in chunk['quote']

    assert [c['locator']['page'] for c in chunks] == [1, 2, 3]
    assert chunks[0]['locator']['section'] == '3 主要风险管控 / 3.1 目的和适用'
    assert chunks[0]['locator']['clause'] == '3.1'
    assert '开展系统分析，为客舱机组' in chunks[0]['quote']

    assert chunks[1]['locator']['section'] == '3.2 舱门风险 / 3.2.1 操作规范'
    assert chunks[1]['locator']['clause'] == '3.2.1'
    assert '防止滑梯误放和人员跌落受伤。' in chunks[1]['quote']

    assert chunks[2]['locator']['section'] == '3.2 舱门风险 / 3.2.2 应急处置'
    assert chunks[2]['locator']['clause'] == '3.2.2'


@pytest.mark.parametrize('with_image', [False, True], ids=['blank-pdf', 'image-only-pdf'])
def test_local_pdf_rejects_scanned_or_empty_pdf_with_clear_chinese_error(with_image):
    reader = DocReader()
    with pytest.raises(ParseError, match='扫描件'):
        reader('scanned.pdf', _make_scanned_pdf(with_image=with_image))


def test_local_docx_preserves_tables_repairs_wraps_ignores_media_and_extracts_clauses():
    body = (
        '<w:p><w:r><w:t>2 工作标准和职责</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>2.1 客舱乘务员管理</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>2.1.1.3 客舱乘务员须按公司经局方批准的大纲进行训</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>练，经客舱乘务检查员检查合格后方可执行航班任务。</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>2.1.1.4 乘务员在执勤中应携带现行有效证件，严禁擅</w:t><w:br/><w:t>自涂改证照内容。</w:t></w:r></w:p>'
        '<w:tbl>'
        '  <w:tr>'
        '    <w:tc><w:p><w:r><w:t>岗位角色</w:t></w:r></w:p></w:tc>'
        '    <w:tc><w:p><w:r><w:t>航前检查职责</w:t></w:r></w:p></w:tc>'
        '  </w:tr>'
        '  <w:tr>'
        '    <w:tc><w:p><w:r><w:t>主任乘务长</w:t></w:r></w:p></w:tc>'
        '    <w:tc><w:p><w:r><w:t>核查乘务组人数配备与证照有效性</w:t></w:r></w:p></w:tc>'
        '  </w:tr>'
        '</w:tbl>'
    )
    # Include a large fake embedded image under word/media/* to verify it is never parsed or broken.
    docx_bytes = _make_docx(body, media_files={'word/media/image1.png': b'\x89PNG\r\n\x1a\n' + b'\x00' * 4096})

    reader = DocReader()
    chunks = reader('cabin_manual.docx', docx_bytes)
    assert len(chunks) >= 1
    combined = '\n'.join(c['quote'] for c in chunks)
    for chunk in chunks:
        _record(chunk, 'docx')
        assert len(chunk['quote']) <= 1000

    assert '大纲进行训练，经客舱乘务检查员检查合格后方可执行航班任务。' in combined
    assert '严禁擅自涂改证照内容。' in combined
    assert '| 岗位角色 | 航前检查职责 |' in combined
    assert '| --- | --- |' in combined
    assert '| 主任乘务长 | 核查乘务组人数配备与证照有效性 |' in combined
    assert chunks[0]['locator']['section'] == '2 工作标准和职责 / 2.1 客舱乘务员管理'
    assert chunks[0]['locator']['clause'] == '2.1.1.3-2.1.1.4'


def test_local_docx_splits_oversized_clause_with_sentence_boundary_and_overlap():
    sentence = '客舱乘务员在应急撤离准备阶段必须逐项核对舱门状态并向机长清晰报告准备情况。'
    long_clause = '3.4.1 ' + sentence * 50  # ~1900 chars
    body = (
        '<w:p><w:r><w:t>3 运行规则</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>3.4 应急处置</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t>{long_clause}</w:t></w:r></w:p>'
    )
    reader = DocReader()
    chunks = reader('long_clause.docx', _make_docx(body))

    assert len(chunks) >= 3
    for idx, chunk in enumerate(chunks):
        _record(chunk, 'docx')
        quote = chunk['quote']
        assert len(quote) <= 1000
        assert quote.endswith('。')
        if idx > 0:
            assert quote.startswith('客舱乘务员')
        assert chunk['locator']['section'] == '3 运行规则 / 3.4 应急处置'
        assert chunk['locator']['clause'] == '3.4.1'
    # Verify whole-sentence overlap between consecutive pieces.
    assert sentence in chunks[0]['quote'] and chunks[1]['quote'].startswith(sentence)


@pytest.mark.parametrize(('cap', 'overlap'), [(300, 60), (1000, 100)])
def test_strict_chunk_max_chars_on_long_paragraphs_without_mid_sentence_cuts(cap, overlap):
    sentences = [
        f'要点{i:02d}要求乘务员在滑梯预位前确认安全带与舱门状态并向乘务长复诵' + ('。！？；;!'[i % 6])
        for i in range(1, 45)
    ]
    paragraph = '4.2.1 ' + ''.join(sentences)
    body = (
        '<w:p><w:r><w:t>4 客舱安全管理</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>4.2 舱门检查</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t>{paragraph}</w:t></w:r></w:p>'
    )
    reader = DocReader(chunk_max_chars=cap, chunk_overlap_chars=overlap)
    chunks = reader('strict_para.docx', _make_docx(body))
    assert len(chunks) >= 2
    for idx, chunk in enumerate(chunks):
        _record(chunk, 'docx')
        quote = chunk['quote']
        assert len(quote) <= cap
        assert quote[-1] in '。！？；;!'
        if idx > 0:
            assert quote.startswith('要点')

    # Single unbroken sentence with no punctuation still obeys the hard cap via character fallback.
    unbroken_body = f'<w:p><w:r><w:t>{"安" * (cap * 2 + 55)}</w:t></w:r></w:p>'
    hard_chunks = reader('unbroken.docx', _make_docx(unbroken_body))
    assert len(hard_chunks) >= 3
    assert all(len(c['quote']) <= cap for c in hard_chunks)


@pytest.mark.parametrize(('cap', 'overlap'), [(300, 50), (1000, 100)])
def test_oversized_markdown_table_splits_by_rows_and_repeats_header_on_every_chunk(cap, overlap):
    rows_xml = [
        '<w:tr>'
        '<w:tc><w:p><w:r><w:t>风险类别</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>触发条件</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>处置要求</w:t></w:r></w:p></w:tc>'
        '</w:tr>'
    ]
    for i in range(1, 26):
        rows_xml.append(
            '<w:tr>'
            f'<w:tc><w:p><w:r><w:t>风险{i:02d}</w:t></w:r></w:p></w:tc>'
            f'<w:tc><w:p><w:r><w:t>第{i:02d}类客舱异常告警触发</w:t></w:r></w:p></w:tc>'
            f'<w:tc><w:p><w:r><w:t>立即报告机长并执行编号{i:02d}的应急处置核对单。</w:t></w:r></w:p></w:tc>'
            '</w:tr>'
        )
    # Include an oversized single row that itself exceeds `cap` to verify row-level splitting preserves headers.
    long_row_detail = '；'.join(f'步骤{j}核对舱门并广播安抚旅客' for j in range(1, 25)) + '。'
    rows_xml.append(
        '<w:tr>'
        '<w:tc><w:p><w:r><w:t>综合应急</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>复合险情</w:t></w:r></w:p></w:tc>'
        f'<w:tc><w:p><w:r><w:t>{long_row_detail}</w:t></w:r></w:p></w:tc>'
        '</w:tr>'
    )
    body = (
        '<w:p><w:r><w:t>5 应急处置速查</w:t></w:r></w:p>'
        f'<w:tbl>{"".join(rows_xml)}</w:tbl>'
    )
    reader = DocReader(chunk_max_chars=cap, chunk_overlap_chars=overlap)
    chunks = reader('big_table.docx', _make_docx(body))

    table_chunks = [c for c in chunks if '| --- | --- | --- |' in c['quote']]
    assert len(table_chunks) >= 3
    for chunk in chunks:
        _record(chunk, 'docx')
        assert len(chunk['quote']) <= cap
    for chunk in table_chunks:
        lines = chunk['quote'].splitlines()
        header_idx = next(i for i, ln in enumerate(lines) if ln == '| 风险类别 | 触发条件 | 处置要求 |')
        assert lines[header_idx + 1] == '| --- | --- | --- |'
        assert len(lines) > header_idx + 2
    combined = '\n'.join(c['quote'] for c in chunks)
    for i in range(1, 26):
        assert f'编号{i:02d}' in combined
    assert '步骤24核对舱门并广播安抚旅客。' in combined


def test_legacy_doc_fails_locally_with_clear_chinese_error_but_delegates_when_remote():
    ole_header = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + b'\x00' * 512
    local_reader = DocReader()
    with pytest.raises(ParseError, match=r'老式 \.doc 格式'):
        local_reader('legacy.doc', ole_header)

    remote_reader = DocReader()
    called = []

    def fake_rpc(request, timeout):
        called.append((request.file_name, request.file_type, timeout))
        return ReadResponse(markdown_content='远程解析出的老式文档正文。')

    remote_reader.read = fake_rpc
    chunks = remote_reader('legacy.doc', ole_header)
    assert called == [('legacy.doc', 'doc', 45)]
    assert chunks == [{'quote': '远程解析出的老式文档正文。', 'locator': {'format': 'doc'}}]


def test_config_qa_limits_and_capability_routes_across_all_three_backends(isolate_qa_env):
    defaults = Settings(_env_file=None)
    assert defaults.qa_file_max_bytes == 100_000_000
    assert defaults.qa_chunk_max_chars == 1000
    assert defaults.qa_chunk_overlap_chars == 100
    assert defaults.qa_retrieval_top_k == 10
    assert Settings(_env_file=None, qa_file_max_bytes=200_000_000).qa_file_max_bytes == 200_000_000
    with pytest.raises(ValueError):
        Settings(_env_file=None, qa_file_max_bytes=200_000_001)

    # OpenAI backend: default qa_thinking='disabled', explicit overrides and fallback.
    openai_default = Settings(_env_file=None, model_backend='openai', model_name='deepseek-flash')
    r_oa = openai_default.capability_route('qa')
    assert (r_oa.backend, r_oa.model_name, r_oa.thinking) == ('openai', 'deepseek-flash', 'disabled')
    assert openai_default.capability_route('qa_answer').thinking == 'disabled'

    openai_override = Settings(
        _env_file=None, model_backend='openai', model_name='base-model',
        qa_model_name='qa-fast-model', qa_thinking='enabled',
    )
    r_oa2 = openai_override.capability_route('qa')
    assert (r_oa2.model_name, r_oa2.thinking) == ('qa-fast-model', 'enabled')

    openai_fallback = Settings(
        _env_file=None, model_backend='openai', model_name='base-model',
        v07_model_thinking='enabled', qa_thinking=None,
    )
    assert openai_fallback.capability_route('qa').thinking == 'enabled'

    # Dify backend: qa_* overrides with fallback to dify_*.
    dify_fallback = Settings(
        _env_file=None, model_backend='dify_workflow', model_name='dify-model',
        dify_workflow_id='wf-default', dify_api_key='key-default', dify_profile_id='prof-default',
    )
    r_df = dify_fallback.capability_route('qa')
    assert (r_df.workflow_id, r_df.api_key, r_df.profile_id, r_df.thinking) == (
        'wf-default', 'key-default', 'prof-default', 'disabled',
    )

    dify_override = Settings(
        _env_file=None, model_backend='dify_workflow', model_name='dify-model',
        dify_workflow_id='wf-default', dify_api_key='key-default', dify_profile_id='prof-default',
        qa_workflow_id='wf-qa', qa_api_key='key-qa', qa_profile_id='prof-qa',
    )
    r_df2 = dify_override.capability_route('qa')
    assert (r_df2.workflow_id, r_df2.api_key, r_df2.profile_id, r_df2.thinking) == (
        'wf-qa', 'key-qa', 'prof-qa', 'disabled',
    )

    # HiAgent backend: hiagent_qa_* overrides with clean fallback to hiagent_*.
    hi_fallback = Settings(
        _env_file=None, model_backend='hiagent_workflow',
        hiagent_api_key='hi-default', hiagent_transport_mode='async',
    )
    r_hi = hi_fallback.capability_route('qa')
    assert (r_hi.backend, r_hi.api_key, r_hi.transport_mode, r_hi.timeout_seconds, r_hi.thinking) == (
        'hiagent_workflow', 'hi-default', 'async', None, 'disabled',
    )

    hi_override = Settings(
        _env_file=None, model_backend='hiagent_workflow',
        hiagent_api_key='hi-default', hiagent_transport_mode='async',
        hiagent_qa_api_key='hi-qa-key',
    )
    r_hi2 = hi_override.capability_route('qa')
    assert (r_hi2.api_key, r_hi2.transport_mode, r_hi2.timeout_seconds, r_hi2.thinking) == (
        'hi-qa-key', 'async', None, 'disabled',
    )


def test_qa_worker_starts_without_docreader_address_and_supports_hiagent(tmp_path, monkeypatch, isolate_qa_env):
    db_url = 'sqlite:///' + (tmp_path / 'qa_local.db').as_posix()

    def base_settings(**overrides):
        values = {
            '_env_file': None,
            'qa_database_url': db_url,
            'qa_provider_base_url': 'http://business.example.test:8081',
            'qa_provider_token': 'synthetic-provider',
            'qa_file_origin': 'http://files.example.test:8080',
            'qa_docreader_address': '',
            'qa_docreader_engine': '',
            'qa_chunk_max_chars': 650,
            'qa_chunk_overlap_chars': 80,
            'qa_retrieval_top_k': 6,
        }
        return Settings(**(values | overrides))

    # Initialize DB once.
    init_settings = base_settings(model_backend='openai', model_base_url='https://api.example.test/v1', model_name='m1')
    monkeypatch.setattr(qa_worker, 'Settings', lambda: init_settings)
    monkeypatch.setattr(sys, 'argv', ['qa_worker', '--init-db'])
    qa_worker.main()

    # api_services also wires settings.qa_retrieval_top_k into Knowledge.
    api_turns, api_knowledge = qa_worker.api_services(init_settings)
    try:
        assert api_knowledge.retrieval_top_k == 6
    finally:
        api_turns.store.close()
        api_knowledge.store.close()

    monkeypatch.setattr(sys, 'argv', ['qa_worker'])
    monkeypatch.setattr(qa_worker.signal, 'signal', lambda *args: None)

    # 1. OpenAI starts with empty QA_DOCREADER_ADDRESS & QA_DOCREADER_ENGINE (local parser mode).
    seen = []
    monkeypatch.setattr(qa_worker, 'create_structured_model', lambda s: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(qa_worker, 'serve', lambda stop, *, turns, knowledge, poll_seconds, turn_threads: seen.append(knowledge))
    qa_worker.main()
    assert len(seen) == 1
    assert isinstance(seen[0].parser, DocReader)
    assert seen[0].parser.read is None
    assert seen[0].parser.chunk_max_chars == 650
    assert seen[0].parser.chunk_overlap_chars == 80
    assert seen[0].retrieval_top_k == 6

    # 2. HiAgent backend starts with hiagent_base_url + hiagent_qa_api_key (no model_name, no docreader address).
    hi_settings = base_settings(
        model_backend='hiagent_workflow',
        hiagent_base_url='https://hiagent.example.test',
        hiagent_qa_api_key='hi-qa-secret',
    )
    monkeypatch.setattr(qa_worker, 'Settings', lambda: hi_settings)
    qa_worker.main()
    assert len(seen) == 2

    # 3. HiAgent backend without base_url or key exits cleanly with code 2.
    bad_hi = base_settings(model_backend='hiagent_workflow', hiagent_base_url='https://hiagent.example.test')
    monkeypatch.setattr(qa_worker, 'Settings', lambda: bad_hi)
    with pytest.raises(SystemExit) as caught:
        qa_worker.main()
    assert caught.value.code == 2


def test_model_adapter_passes_qa_capability_safely():
    settings = Settings(_env_file=None, model_timeout_seconds=30)
    seen_modern = []
    seen_legacy = []

    def modern_model(key, prompt, payload, schema, *, timeout, output_tokens, capability=None):
        seen_modern.append((key, capability, timeout, output_tokens))
        return 'modern-ok'

    def legacy_double(key, prompt, payload, schema, *, timeout, output_tokens):
        seen_legacy.append((key, timeout, output_tokens))
        return 'legacy-ok'

    class DummySchema:
        @staticmethod
        def model_json_schema():
            return {'type': 'object'}

    assert qa_worker._model_adapter(modern_model, settings)('answer', {'q': 'test'}, DummySchema) == 'modern-ok'
    assert seen_modern == [('qa:answer', 'qa', 30, settings.v07_model_output_tokens)]

    assert qa_worker._model_adapter(legacy_double, settings)('answer', {'q': 'test'}, DummySchema) == 'legacy-ok'
    assert seen_legacy == [('qa:answer', 30, settings.v07_model_output_tokens)]


def test_local_docx_extracts_nested_tables_and_sdt_inside_table_cells():
    body = (
        '<w:p><w:r><w:t>6 应急设备分布</w:t></w:r></w:p>'
        '<w:tbl>'
        '  <w:tr>'
        '    <w:tc><w:p><w:r><w:t>区域</w:t></w:r></w:p></w:tc>'
        '    <w:tc><w:p><w:r><w:t>配置与子表</w:t></w:r></w:p></w:tc>'
        '  </w:tr>'
        '  <w:tr>'
        '    <w:tc>'
        '      <w:sdt><w:sdtContent>'
        '        <w:p><w:r><w:t>前客舱</w:t></w:r></w:p>'
        '      </w:sdtContent></w:sdt>'
        '    </w:tc>'
        '    <w:tc>'
        '      <w:p><w:r><w:t>主设备清单如下：</w:t></w:r></w:p>'
        '      <w:tbl>'
        '        <w:tr>'
        '          <w:tc><w:p><w:r><w:t>海伦灭火瓶</w:t></w:r></w:p></w:tc>'
        '          <w:tc><w:p><w:r><w:t>2具</w:t></w:r></w:p></w:tc>'
        '        </w:tr>'
        '        <w:tr>'
        '          <w:tc><w:sdt><w:sdtContent><w:p><w:r><w:t>便携式氧气瓶</w:t></w:r></w:p></w:sdtContent></w:sdt></w:tc>'
        '          <w:tc><w:p><w:r><w:t>4瓶</w:t></w:r></w:p></w:tc>'
        '        </w:tr>'
        '      </w:tbl>'
        '    </w:tc>'
        '  </w:tr>'
        '</w:tbl>'
    )
    reader = DocReader()
    chunks = reader('nested.docx', _make_docx(body))
    assert len(chunks) >= 1
    for chunk in chunks:
        _record(chunk, 'docx')
        assert len(chunk['quote']) <= 1000
    combined = '\n'.join(c['quote'] for c in chunks)
    assert '前客舱' in combined
    assert '海伦灭火瓶' in combined and '2具' in combined
    assert '便携式氧气瓶' in combined and '4瓶' in combined


def test_local_docx_rejects_zip_bomb_ratio_and_streaming_xml_limit(monkeypatch):
    from zipfile import ZIP_DEFLATED
    from preflight_ai.platform import qa_docreader

    bomb_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W_NS}">'
        f'<w:body><w:p><w:r><w:t>{" " * (512 * 1024)}</w:t></w:r></w:p></w:body>'
        f'</w:document>'
    ).encode('utf-8')
    buf = BytesIO()
    with ZipFile(buf, 'w', compression=ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', _CT_XML)
        zf.writestr('word/document.xml', bomb_xml)

    reader = DocReader()
    with pytest.raises(ParseError, match='DOCX 正文过大或压缩异常'):
        reader('bomb.docx', buf.getvalue())

    # Spoofed/low-limit streaming test without allocating >128 MB: tighten cap via monkeypatch.
    normal_docx = _make_docx('<w:p><w:r><w:t>' + ('客舱安全检查规范。' * 400) + '</w:t></w:r></w:p>')
    monkeypatch.setattr(qa_docreader, '_DOCX_XML_MAX_BYTES', 2048)
    with pytest.raises(ParseError, match='DOCX 正文过大或压缩异常'):
        reader('oversized_xml.docx', normal_docx)


def test_clause_lookahead_keeps_complete_clause_together_without_mid_clause_cut():
    clause_a = '3.1.1 航前准备工作总则：' + '客舱乘务员须提前确认岗位分工并检查个人飞行装具完整性。' * 10
    clause_b_parts = [
        '3.1.2 客舱安全检查细则：',
        '（1）检查前客舱应急设备固定销与压力表指针处于正常绿色区域。' * 2,
        '（2）检查后服务间微波炉、烧水杯锁扣完好且断电保险有效。' * 2,
        '（3）检查客舱座椅安全带、救生衣及行李架锁扣状态正常。' * 2,
        '（4）全部检查结果须口头及书面同步报告乘务长汇总确认。' * 2,
    ]
    body = (
        '<w:p><w:r><w:t>3 运行管理</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>3.1 航前要求</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t>{clause_a}</w:t></w:r></w:p>'
        + ''.join(f'<w:p><w:r><w:t>{p}</w:t></w:r></w:p>' for p in clause_b_parts)
    )
    reader = DocReader(chunk_max_chars=700, chunk_overlap_chars=80)
    chunks = reader('lookahead.docx', _make_docx(body))

    assert len(chunks) == 2
    assert '3.1.1' in chunks[0]['quote'] and '3.1.2' not in chunks[0]['quote']
    assert chunks[1]['quote'].startswith('3.1.2 客舱安全检查细则：')
    for sub in ('（1）', '（2）', '（3）', '（4）'):
        assert sub in chunks[1]['quote']


def test_oversized_clause_splits_on_subitems_and_repeats_original_title_on_continuations():
    subs = [
        f'（{i}）第{i}项值勤规范要求乘务员核对证件资料与装具状态并严格保管防遗失，禁止外借或违规托运重要箱包物品。' * 2
        for i in range(1, 10)
    ]
    body = (
        '<w:p><w:r><w:t>3 运行规则</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>3.1.5 装具与证件管理</w:t></w:r></w:p>'
        + ''.join(f'<w:p><w:r><w:t>{s}</w:t></w:r></w:p>' for s in subs)
    )
    reader = DocReader(chunk_max_chars=550, chunk_overlap_chars=60)
    chunks = reader('subitems.docx', _make_docx(body))

    assert len(chunks) >= 3
    for idx, chunk in enumerate(chunks):
        _record(chunk, 'docx')
        assert len(chunk['quote']) <= 550
        assert '3.1.5 装具与证件管理' in chunk['quote']
        if idx > 0:
            assert chunk['quote'].startswith('3.1.5 装具与证件管理')


def test_short_fragments_and_repeated_table_banners_are_absorbed_without_tiny_chunks():
    def table_xml(tag: str) -> str:
        rows = ['<w:tr><w:tc><w:p><w:r><w:t>物品</w:t></w:r></w:p></w:tc>'
                '<w:tc><w:p><w:r><w:t>装载限制</w:t></w:r></w:p></w:tc></w:tr>']
        for i in range(1, 14):
            rows.append(
                f'<w:tr><w:tc><w:p><w:r><w:t>{tag}项目{i:02d}</w:t></w:r></w:p></w:tc>'
                f'<w:tc><w:p><w:r><w:t>按危险品规定第{i}条执行并须核对额定容量参数与包装标识。</w:t></w:r></w:p></w:tc></w:tr>'
            )
        return f'<w:tbl>{"".join(rows)}</w:tbl>'

    body = (
        '<w:p><w:r><w:t>3.4 特殊运输</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>3.4.5 携带规范：</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>必须通知机长装载位置</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        + table_xml('甲类')
        + '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>必须通知机长装载位置</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        + table_xml('乙类')
    )
    reader = DocReader(chunk_max_chars=600, chunk_overlap_chars=60)
    chunks = reader('banners.docx', _make_docx(body))

    assert len(chunks) >= 2
    assert all(len(c['quote']) >= 80 for c in chunks)
    assert all(len(c['quote']) <= 600 for c in chunks)
    assert '必须通知机长装载位置' in chunks[0]['quote']


def test_local_pdf_extracts_drawn_grid_tables_as_markdown_without_duplication():
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        page.insert_text((80, 70), '3.2 舱门风险防控', fontname='china-s', fontsize=12)
        page.insert_text((80, 95), '3.2.2 威胁和差错对照表如下：', fontname='china-s', fontsize=11)

        # Draw a crisp 2-column x 3-row bordered grid table below the intro prose.
        xs = [80, 220, 500]
        ys = [120, 150, 185, 220]
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            page.draw_line((x, ys[0]), (x, ys[-1]))

        cells = [
            ('威胁类别', '防控举措'),
            ('误触手柄', '执行双人确认与交叉口述复诵'),
            ('未查预位', '落座前再次核对滑梯指示状态'),
        ]
        for r_idx, (c1, c2) in enumerate(cells):
            y_pos = ys[r_idx] + 20
            page.insert_text((90, y_pos), c1, fontname='china-s', fontsize=10)
            page.insert_text((230, y_pos), c2, fontname='china-s', fontsize=10)

        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    reader = DocReader()
    chunks = reader('table_grid.pdf', pdf_bytes)
    assert len(chunks) >= 1
    combined = '\n'.join(c['quote'] for c in chunks)
    for chunk in chunks:
        _record(chunk, 'pdf')
        assert chunk['locator']['page'] == 1
        assert len(chunk['quote']) <= 1000
    assert '| 威胁类别 | 防控举措 |' in combined
    assert '| --- | --- |' in combined
    assert '| 误触手柄 | 执行双人确认与交叉口述复诵 |' in combined
    assert combined.count('执行双人确认与交叉口述复诵') == 1
