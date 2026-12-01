import json
from concurrent.futures import ThreadPoolExecutor

import grpc
import pytest

from preflight_ai.platform.qa_docreader import DocReader, ParseError, ReadRequest, ReadResponse, ReaderUnavailable
from preflight_ai.platform.qa_provider import TemporaryError


def test_text_source_lines_and_markdown_headings():
    parser = DocReader('')
    assert parser('manual.txt', b'first\r\nsecond\r\n') == [
        {'quote': 'first\r\nsecond', 'locator': {'format': 'txt', 'start_line': 1, 'end_line': 2}}]
    sections = parser('manual.md', '# 第一节\n第一段\n\n## 第二节\n第二段'.encode())
    assert [(s['locator']['section'], s['locator']['start_line']) for s in sections] == [('第一节', 1), ('第二节', 4)]
    with pytest.raises(ParseError):
        parser('manual.txt', b'bad\0bytes')


def test_docreader_grpc_keeps_real_page_offsets_and_rejects_missing_locator():
    def read(request, context):
        assert request.file_content.startswith(b'%PDF-') and request.file_type == 'pdf'
        assert request.config.parser_engine == 'configured'
        text = '合成第一段\n合成第二段'
        response = ReadResponse(markdown_content=text)
        if request.file_name == 'manual.pdf':
            response.source_blocks.add(start=0, end=5, locator_json=json.dumps({'type': 'pdf', 'page': 4}))
            response.source_blocks.add(start=6, end=len(text), locator_json=json.dumps({'type': 'pdf', 'page': 7}))
        return response

    with ThreadPoolExecutor(max_workers=1) as executor:
        server = grpc.server(executor)
        server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler('docreader.DocReader', {
            'Read': grpc.unary_unary_rpc_method_handler(read, request_deserializer=ReadRequest.FromString,
                                                       response_serializer=ReadResponse.SerializeToString),
        }),))
        port = server.add_insecure_port('127.0.0.1:0')
        server.start()
        parser = DocReader(f'127.0.0.1:{port}', engine='configured')
        try:
            chunks = parser('manual.pdf', b'%PDF-1.7')
            assert [s['locator']['page'] for s in chunks] == [4, 7]
            assert [s['quote'] for s in chunks] == ['合成第一段', '合成第二段']
            with pytest.raises(ParseError):
                parser('unknown.pdf', b'%PDF-1.7')
        finally:
            parser.close()
            server.stop(0).wait()


def test_unreachable_reader_is_temporary_but_other_rpc_failures_are_not():
    parser = DocReader('127.0.0.1:9', engine='configured', timeout=2)
    try:
        with pytest.raises(ReaderUnavailable):
            parser('manual.pdf', b'%PDF-1.7')

        def broken(request, timeout):
            raise grpc.RpcError()

        parser.read = broken
        with pytest.raises(ParseError) as failure:
            parser('manual.pdf', b'%PDF-1.7')
        assert not isinstance(failure.value, TemporaryError)
    finally:
        parser.close()
