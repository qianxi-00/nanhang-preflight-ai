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
        assert len(chunk['quote']) <= 1200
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
        assert len(chunk['quote']) <= 1200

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
    for chunk in chunks:
        _record(chunk, 'docx')
        assert len(chunk['quote']) <= 1200
        assert chunk['locator']['section'] == '3 运行规则 / 3.4 应急处置'
        assert chunk['locator']['clause'] == '3.4.1'
    # Verify non-empty overlap between consecutive pieces.
    assert chunks[0]['quote'][-30:] in chunks[1]['quote']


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
        hiagent_qa_api_key='hi-qa-key', hiagent_qa_transport_mode='sync', hiagent_qa_timeout_seconds=35.0,
    )
    r_hi2 = hi_override.capability_route('qa')
    assert (r_hi2.api_key, r_hi2.transport_mode, r_hi2.timeout_seconds, r_hi2.thinking) == (
        'hi-qa-key', 'sync', 35.0, 'disabled',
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
        }
        return Settings(**(values | overrides))

    # Initialize DB once.
    init_settings = base_settings(model_backend='openai', model_base_url='https://api.example.test/v1', model_name='m1')
    monkeypatch.setattr(qa_worker, 'Settings', lambda: init_settings)
    monkeypatch.setattr(sys, 'argv', ['qa_worker', '--init-db'])
    qa_worker.main()

    monkeypatch.setattr(sys, 'argv', ['qa_worker'])
    monkeypatch.setattr(qa_worker.signal, 'signal', lambda *args: None)

    # 1. OpenAI starts with empty QA_DOCREADER_ADDRESS & QA_DOCREADER_ENGINE (local parser mode).
    seen_readers = []
    monkeypatch.setattr(qa_worker, 'create_structured_model', lambda s: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(qa_worker, 'serve', lambda stop, *, turns, knowledge, poll_seconds, turn_threads: seen_readers.append(knowledge.parser))
    qa_worker.main()
    assert len(seen_readers) == 1
    assert isinstance(seen_readers[0], DocReader)
    assert seen_readers[0].read is None

    # 2. HiAgent backend starts with hiagent_base_url + hiagent_qa_api_key (no model_name, no docreader address).
    hi_settings = base_settings(
        model_backend='hiagent_workflow',
        hiagent_base_url='https://hiagent.example.test',
        hiagent_qa_api_key='hi-qa-secret',
    )
    monkeypatch.setattr(qa_worker, 'Settings', lambda: hi_settings)
    qa_worker.main()
    assert len(seen_readers) == 2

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
