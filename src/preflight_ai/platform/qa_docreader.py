import json
import re

import grpc
from google.protobuf import descriptor_pb2 as pb
from google.protobuf import descriptor_pool, message_factory

from preflight_ai.platform.qa_provider import TemporaryError


class ParseError(ValueError):
    pass


class ReaderUnavailable(ParseError, TemporaryError):
    """The parser service was unreachable, overloaded or too slow. The same request may succeed later."""


_TEMPORARY_CODES = frozenset({grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED,
                              grpc.StatusCode.RESOURCE_EXHAUSTED, grpc.StatusCode.ABORTED})


def _wire_types():
    # Wire subset of WeKnora v0.9.1 docreader/proto/docreader.proto.
    spec = pb.FileDescriptorProto(name='qa_docreader.proto', package='docreader', syntax='proto3')
    field = pb.FieldDescriptorProto
    for name, fields in {
        'ReadConfig': [('parser_engine', 1, field.TYPE_STRING)],
        'ReadRequest': [('file_content', 1, field.TYPE_BYTES), ('file_name', 2, field.TYPE_STRING),
                        ('file_type', 3, field.TYPE_STRING), ('config', 6, 'ReadConfig')],
        'SourceBlock': [('start', 1, field.TYPE_UINT32), ('end', 2, field.TYPE_UINT32),
                        ('locator_json', 3, field.TYPE_STRING)],
        'ReadResponse': [('markdown_content', 1, field.TYPE_STRING), ('error', 5, field.TYPE_STRING),
                         ('source_blocks', 6, 'SourceBlock')],
    }.items():
        message = spec.message_type.add(name=name)
        for field_name, number, kind in fields:
            descriptor = message.field.add(name=field_name, number=number)
            if isinstance(kind, str):
                descriptor.type = field.TYPE_MESSAGE
                descriptor.type_name = '.docreader.' + kind
            else:
                descriptor.type = kind
            if field_name == 'source_blocks':
                descriptor.label = field.LABEL_REPEATED
    pool = descriptor_pool.DescriptorPool()
    pool.Add(spec)
    return tuple(message_factory.GetMessageClass(pool.FindMessageTypeByName('docreader.' + name))
                 for name in ('ReadRequest', 'ReadResponse'))


ReadRequest, ReadResponse = _wire_types()
_HEADING = re.compile(r'^ {0,3}#{1,6}\s+(\S.*)')
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})([^\r\n]*)')
_BOUNDARY = re.compile(r'\n|[。！？!?]|\.(?=\s|$)')
_MAX_CHARS = 1200
_OVERLAP = 120


def _pieces(text):
    start = 0
    while start < len(text):
        end = min(len(text), start + _MAX_CHARS)
        if end < len(text):
            boundaries = list(_BOUNDARY.finditer(text, start + _MAX_CHARS // 2, end))
            if boundaries:
                end = boundaries[-1].end()
        if text[start:end].strip():
            yield start, end
        if end == len(text):
            break
        start = end - _OVERLAP


def _text_chunks(data, fmt):
    text = data.decode('utf-8-sig')
    if '\0' in text:
        raise ParseError('原件包含无效文本。')
    lines = text.splitlines(keepends=True)
    sections = [(0, None)]
    if fmt == 'md':
        fence = None
        for line, value in enumerate(lines):
            marker = _FENCE.match(value)
            if fence is not None:
                if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                    fence = None
                continue
            if marker and (marker[1][0] == '~' or '`' not in marker[2]):
                fence = marker[1]
                continue
            if match := _HEADING.match(value):
                if line == 0:
                    sections[0] = (line, match[1].strip())
                else:
                    sections.append((line, match[1].strip()))
    chunks = []
    for (line, section), (end_line, _) in zip(sections, sections[1:] + [(len(lines), None)]):
        block = ''.join(lines[line:end_line]).rstrip('\r\n')
        for low, high in _pieces(block):
            quote = block[low:high].rstrip('\r\n')
            if not quote.strip():
                continue
            start = line + block[:low].count('\n') + 1
            locator = {'format': fmt, 'start_line': start, 'end_line': start + quote.count('\n')}
            if section:
                locator['section'] = section
            chunks.append({'quote': quote, 'locator': locator})
    return chunks


class DocReader:
    def __init__(self, address, *, engine='', timeout=45):
        self.engine = engine
        self.timeout = timeout
        # The service address is deployment-owned and stays on the private service network.
        self.channel = grpc.insecure_channel(address, options=[
            ('grpc.max_send_message_length', 101_000_000), ('grpc.max_receive_message_length', 32_000_000),
        ]) if address else None
        self.read = self.channel.unary_unary('/docreader.DocReader/Read',
                                           request_serializer=ReadRequest.SerializeToString,
                                           response_deserializer=ReadResponse.FromString) if self.channel else None

    def close(self):
        if self.channel:
            self.channel.close()

    def __call__(self, name, data):
        fmt = name.rsplit('.', 1)[-1].lower()
        if fmt in ('txt', 'md'):
            return _text_chunks(data, fmt)
        signatures = {'pdf': b'%PDF-', 'docx': b'PK\x03\x04', 'doc': b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'}
        if fmt not in signatures or not data.startswith(signatures[fmt]) or self.read is None:
            raise ParseError('原件格式不正确或文档解析服务不可用。')
        request = ReadRequest(file_content=data, file_name=name, file_type=fmt)
        if self.engine:
            request.config.parser_engine = self.engine
        try:
            response = self.read(request, timeout=self.timeout)
        except grpc.RpcError as exc:
            code = exc.code() if isinstance(exc, grpc.Call) else None
            raise (ReaderUnavailable if code in _TEMPORARY_CODES else ParseError)('文档解析请求失败。') from None
        text = response.markdown_content
        if response.error or not text.strip():
            raise ParseError('未能从文件读取可用正文。')
        if fmt != 'pdf':
            return [{'quote': text[start:end], 'locator': {'format': fmt}} for start, end in _pieces(text)]
        chunks = []
        previous_end = 0
        for source in response.source_blocks:
            try:
                locator = json.loads(source.locator_json)
                page = locator['page']
                if not (previous_end <= source.start < source.end <= len(text) and locator['type'] == 'pdf'
                        and type(page) is int and page > 0):
                    raise ValueError
            except (TypeError, KeyError, ValueError):
                raise ParseError('文档解析服务未提供有效的物理页码。') from None
            previous_end = source.end
            part = text[source.start:source.end]
            chunks.extend({'quote': part[start:end], 'locator': {'format': 'pdf', 'page': page}}
                          for start, end in _pieces(part))
        if not chunks:
            raise ParseError('文档解析服务未提供有效的物理页码。')
        return chunks
