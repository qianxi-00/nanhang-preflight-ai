"""Validate one pushed item before opening its database transaction."""
import re

from preflight_ai.platform.qa_provider import ProviderError, file_url, https_url
from preflight_ai.platform.qa_sync_ledger import InvalidChange


_IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
_VERSION = re.compile(r'v[1-9][0-9]{0,8}')
_OPERATIONS = ('create', 'update', 'enable', 'disable', 'delete')
_FORMATS = ('pdf', 'txt', 'md', 'doc', 'docx')


def _text(value):
    # Both JSON stores must be able to round-trip every accepted string.
    return isinstance(value, str) and value and '\x00' not in value and not re.search(r'[\ud800-\udfff]', value)


def _identity(kind, item):
    if not isinstance(item, dict):
        return {}
    identity = {}
    for key, pattern in ((kind + '_id', _IDENTIFIER), ('version', _VERSION)):
        value = item.get(key)
        if isinstance(value, str) and pattern.fullmatch(value):
            identity[key] = value
    return identity


def _payload(kind, item):
    if len(_identity(kind, item)) != 2 or item.get('operation') not in _OPERATIONS:
        raise InvalidChange('业务 ID、操作或版本格式无效。')
    _fields(kind, item)


def validate_item(kind, item, origin):
    _payload(kind, item)
    if kind == 'document' and 'file_url' in item:
        _check_origin(item, origin)


def _check_origin(item, origin):
    file_url(origin, origin)  # Missing or invalid deployment configuration is a service error.
    try:
        file_url(item['file_url'], origin)
    except ProviderError:
        raise InvalidChange('原件不在配置的文件服务范围内。') from None


def receive_item(kind, item, service, origin):
    try:
        _payload(kind, item)
        if kind == 'document' and 'file_url' in item:
            # A deployment source change affects new writes, never previously accepted receipts.
            return service.sync_item(item, validate_new=lambda: _check_origin(item, origin))
        return service.sync_item(item)
    except InvalidChange as exc:
        return {**_identity(kind, item), 'result': 'error', 'message': str(exc)}


def _fields(kind, item):
    fields = item.keys() - {kind + '_id', 'operation', 'version'}
    if item['operation'] not in ('create', 'update'):
        if fields:
            raise InvalidChange('启用、停用和删除只需业务 ID、操作与版本。')
        return
    if kind == 'faq':
        if not {'question', 'answer'} <= fields <= {'question', 'answer', 'category', 'keywords'}:
            raise InvalidChange('标准问答需要问题和答案，或含有不支持的字段。')
        if any(not _text(item[k]) or not item[k].strip() for k in ('question', 'answer')):
            raise InvalidChange('标准问题和答案须含非空白文字。')
        if 'category' in item and not _text(item['category']):
            raise InvalidChange('FAQ 分类须为非空字符串。')
        words = item.get('keywords', [])
        if not isinstance(words, list) or not all(_text(word) for word in words):
            raise InvalidChange('关键词须为非空字符串组成的数组。')
        return
    if fields != {'file_name', 'file_url', 'category'}:
        raise InvalidChange('文件新增和修改须传文件名、固定原件地址和分类。')
    if any(not _text(item[k]) or not item[k].strip() for k in fields):
        raise InvalidChange('文件名、原件地址和分类须含非空白文字。')
    if item['file_name'].rpartition('.')[2].lower() not in _FORMATS or '.' not in item['file_name']:
        raise InvalidChange('文件名须使用支持的原件格式后缀。')
    address = item['file_url']
    if not address.startswith('https://') or any(ch.isspace() or ord(ch) < 32 for ch in address) or '\\' in address:
        raise InvalidChange('原件需要固定的 HTTPS 地址。')
    try:
        https_url(address)
    except ProviderError:
        raise InvalidChange('原件需要固定的 HTTPS 地址。') from None
