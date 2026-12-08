from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from hashlib import sha256
from heapq import nsmallest
from io import BytesIO
import logging
from math import hypot, isfinite
import re
from threading import Event, Lock, Thread
from time import monotonic
from unicodedata import normalize
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile

import jieba
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.platform.qa_docreader import (
    ParseError, _DOCX_XML_MAX_BYTES, _DOCX_XML_MAX_RATIO, check_docx_archive, read_zip_member_bounded,
)
from preflight_ai.platform.qa_provider import TemporaryError


log = logging.getLogger(__name__)
_FORMATS = {'pdf', 'txt', 'md', 'docx', 'doc'}
_DOCUMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
_VERSION = re.compile(r'v[1-9][0-9]{0,8}')
_DIGEST = re.compile(r'[a-f0-9]{64}')
_TERMS = re.compile(r'[\u3400-\u9fff]+|[a-z0-9]+(?:[.-][a-z0-9]+)*')
_CLAUSE_REF = re.compile(r'(?<![a-z0-9.])\d+(?:\.\d+)+(?![a-z0-9]|\.[0-9])')
_CJK_RE = re.compile(r'[\u3400-\u9fff]')
_AVIATION_TERMS = (
    '客舱乘务员', '乘务长', '客舱机组', '客舱安全', '安全员', '航空安全员', '空勤人员',
    '体检合格证', '体检证', '训练合格证', '训练证', '空勤登机证', '登机证', '合格证',
    '锂电池', '备用锂电池', '锂离子电池', '锂金属电池', '充电宝', '额定能量', '额定瓦特小时',
    '应急撤离', '灭火瓶', '手提式灭火瓶', '海伦灭火瓶', '水灭火瓶', '防烟面罩', '防烟呼吸器',
    '舱门预位', '滑梯预位', '解除预位', '滑梯解除预位', '交叉检查', '客舱门', '驾驶舱门', '驾驶舱',
    '释压', '客舱释压', '座舱释压', '快速释压', '缓慢释压', '颠簸', '中度颠簸', '严重颠簸', '重度颠簸',
    '安全管理', '安全管理体系', '危险源', '风险评估', '风险控制', '安全隐患', '安全信息',
    '强制报告', '自愿报告', '不安全事件', '差错管理', '安全绩效', '安全文化', '法定自查', '应急响应',
    '危险品', '危险品运输', '应急设备', '应急出口', '应急滑梯', '应急照明', '应急定位发射机',
    '氧气面罩', '便携式氧气瓶', '救生衣', '救生船', '急救箱', '应急医疗箱', '除颤仪', '卫生防疫包',
    '防冲击姿势', '水上迫降', '陆地迫降', '便携式电子设备', '烟雾报警', '洗手间', '失火', '冒烟',
    '特殊旅客', '轮椅旅客', '无陪儿童', '无人陪伴儿童', '担架旅客', '孕妇旅客', '婴儿摇篮', '导盲犬',
    '机长', '飞行机组', '航前协作', '航前准备', '航前协同', '航后讲评', '安全演示', '安全检查', '清舱',
    '执勤期', '值勤期', '飞行时间', '休息期', '排班', '备份', '复训', '差异训练', '转机型训练',
    '最低设备清单', '最低数量配备', '运行规范', '手册修订', '有效版本', '飞行关键阶段',
    '非法干扰', '扰乱行为', '机上安保', '安全带', '清点人数', '突发事件', '民航局', '局方',
)
_STOPWORDS = frozenset({
    '的', '了', '和', '与', '及', '或', '在', '是', '有', '为', '于', '以', '对', '把', '被',
    '从', '由', '将', '向', '到', '之', '中', '上', '下', '内', '等', '这', '那', '其', '该',
    '吗', '呢', '吧', '啊', '呀', '哦', '嘛', '么', '什么', '怎么', '怎样', '如何', '哪里',
    '哪儿', '哪些', '哪个', '谁', '为什么', '为何', '是否', '能否', '请问', '一下', '一些',
    '一个', '一种', '可以吗', '行吗', '能吗', '怎么处理', '怎么办', '是什么', '在哪里',
    '我们', '你们', '他们', '自己', '这里', '那里', '这个', '那个', '这些', '那些',
    '如果', '要是', '的话', '时候', '一般', '通常', '关于', '有关', '相关', '进行', '能',
    'a', 'an', 'the', 'is', 'are', 'was', 'were', 'be', 'to', 'of', 'in', 'on', 'at',
    'for', 'with', 'by', 'from', 'as', 'and', 'or', 'if', 'it', 'this', 'that',
})
_TOKENIZER_LOCK = Lock()
_TOKENIZER = None
_ERROR_MESSAGES = {
    'FILE_FETCH_FAILED': '未能读取或校验文件原件。',
    'PARSE_FAILED': '未能从文件读取可用正文。',
    'INDEX_FAILED': '未能建立文档索引。',
}
_MAX_CHUNKS = 4096
_MAX_QUOTE = 4000
_MAX_RESULTS = 10
_RERANK_CANDIDATES = 24
_EMBED_BATCH = 32
_EMBED_BACKFILL_COOLDOWN_SECONDS = 300.0
# Waits before the second, third and fourth attempt after a download or parser outage.
_RETRY_DELAYS = (30, 60, 120)


class KnowledgeError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class _JobTaken(Exception):
    """Another worker owns the version now, or a newer change ended it."""


class _BackfillStopped(Exception):
    """Idle embedding backfill was interrupted by worker shutdown."""


def _invalid():
    return KnowledgeError(422, 'INVALID_REQUEST', '文档标识、版本或原件信息有误。')


def _version(document_id, version):
    if (not isinstance(document_id, str) or not _DOCUMENT.fullmatch(document_id)
            or not isinstance(version, str) or not _VERSION.fullmatch(version)):
        raise _invalid()
    return int(version[1:])


def _format(file_name):
    _, separator, suffix = file_name.rpartition('.')
    return suffix.lower() if separator else ''


def _checked_format(name, data):
    """Identify the original before passing bytes to a parser. TXT/MD share UTF-8 content."""
    fmt = _format(name)
    if data.startswith(b'%PDF-'):
        actual = 'pdf' if re.match(rb'%PDF-[0-9]\.[0-9]', data) and b'%%EOF' in data[-1024:] else None
    elif data.startswith(b'PK\x03\x04'):
        with ZipFile(BytesIO(data)) as package:
            # Generic ZIP, XLSX and PPTX all have the same magic number as DOCX.
            check_docx_archive(package)
            manifest = package.getinfo('[Content_Types].xml')
            doc_xml = package.getinfo('word/document.xml')
            if manifest.file_size > 1024 * 1024 or not doc_xml.file_size:
                raise ValueError('invalid Word package')
            if doc_xml.file_size > _DOCX_XML_MAX_BYTES or (
                    doc_xml.compress_size > 0 and doc_xml.file_size / doc_xml.compress_size > _DOCX_XML_MAX_RATIO):
                raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
            manifest_bytes = read_zip_member_bounded(
                package, '[Content_Types].xml', max_bytes=1024 * 1024, max_ratio=_DOCX_XML_MAX_RATIO,
            )
            types = ElementTree.fromstring(manifest_bytes)
            overrides = types.findall('{http://schemas.openxmlformats.org/package/2006/content-types}Override')
            main_type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml'
            actual = 'docx' if any(part.get('PartName') == '/word/document.xml' and
                                   part.get('ContentType') == main_type for part in overrides) else None
    elif data.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
        # CFB directory entries are 128-byte aligned. Look for a WordDocument stream.
        entry = 'WordDocument\0'.encode('utf-16le').ljust(64, b'\0') + b'\x1a\x00\x02'
        pos = data.find(entry, 512)
        actual = 'doc' if pos >= 512 and pos % 128 == 0 and data[28:30] == b'\xfe\xff' else None
    else:
        actual = None
        if fmt in ('md', 'txt'):
            text = data.decode('utf-8-sig')
            if text.strip() and not re.search(r'[\x00-\x08\x0e-\x1f\x7f]', text):
                actual = fmt
    if actual != fmt:
        raise ValueError('content does not match the original format')
    return actual


def _valid_url(url):
    if not url.startswith('https://') or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parsed = urlsplit(url)
        return bool(parsed.hostname and parsed.username is None and '\\' not in url
                    and (parsed.port is None or parsed.port > 0))
    except ValueError:
        return False


def _validate_submission(body):
    if not isinstance(body, dict) or set(body) != {'file_name', 'file_url', 'sha256'}:
        raise _invalid()
    if any(not isinstance(value, str) for value in body.values()):
        raise _invalid()
    name = body['file_name']
    if not name.strip() or any(ord(ch) < 32 for ch in name):
        raise _invalid()
    if not _valid_url(body['file_url']) or not _DIGEST.fullmatch(body['sha256']):
        raise _invalid()
    if _format(name) not in _FORMATS:
        raise KnowledgeError(415, 'UNSUPPORTED_FILE_TYPE', '当前不支持此文件格式。')


def _tokenizer():
    global _TOKENIZER
    if _TOKENIZER is None:
        with _TOKENIZER_LOCK:
            if _TOKENIZER is None:
                jieba.setLogLevel(logging.WARNING)
                tok = jieba.Tokenizer()
                for word in _AVIATION_TERMS:
                    tok.add_word(word, freq=20000)
                _TOKENIZER = tok
    return _TOKENIZER


def _clause_refs(text):
    normalized = normalize('NFKC', text).casefold()
    return tuple(dict.fromkeys(_CLAUSE_REF.findall(normalized)))


def _terms(text, *, query=False):
    normalized = normalize('NFKC', text).casefold()
    tokenizer = _tokenizer()
    emitted = []
    fallback = []
    for span in _TERMS.findall(normalized):
        if not '\u3400' <= span[0] <= '\u9fff':
            fallback.append(span)
            if span not in _STOPWORDS:
                emitted.append(span)
            if '-' in span:
                for part in span.split('-'):
                    if part:
                        fallback.append(part)
                        if part not in _STOPWORDS:
                            emitted.append(part)
            continue
        if not query:
            for word in tokenizer.cut_for_search(span):
                fallback.append(word)
                if word not in _STOPWORDS:
                    emitted.append(word)
            for i in range(len(span) - 1):
                gram = span[i:i + 2]
                if gram not in _STOPWORDS:
                    emitted.append(gram)
            continue
        singles = []
        for word, start, end in tokenizer.tokenize(span, mode='search'):
            fallback.append(word)
            if word in _STOPWORDS:
                continue
            if len(word) >= 2:
                emitted.append(word)
            else:
                singles.append((word, start, end))
        paired = set()
        for idx in range(len(singles) - 1):
            w1, _, e1 = singles[idx]
            w2, s2, _ = singles[idx + 1]
            if e1 == s2:
                gram = w1 + w2
                if gram not in _STOPWORDS:
                    emitted.append(gram)
                paired.add(idx)
                paired.add(idx + 1)
        for idx, (word, _, _) in enumerate(singles):
            if idx not in paired:
                emitted.append(word)
    yield from (emitted if emitted else fallback)


def _parse_error_message(exc):
    if not isinstance(exc, ParseError) or isinstance(exc, TemporaryError):
        return None
    message = ' '.join(str(exc).split())
    if not message or len(message) > 500 or not _CJK_RE.search(message):
        return None
    return message


def _positive_int(value):
    return type(value) is int and value > 0


def _record(parsed, fmt):
    quote, locator = parsed['quote'], parsed['locator']
    if (not isinstance(quote, str) or not quote.strip() or '\0' in quote or len(quote) > _MAX_QUOTE
            or not isinstance(locator, dict) or locator.get('format', fmt) != fmt):
        raise ValueError('invalid quote or source format')
    fields = {'pdf': ('page',), 'txt': ('start_line', 'end_line'), 'md': ('start_line', 'end_line')}.get(fmt, ())
    if any(not _positive_int(locator.get(field)) for field in fields):
        raise ValueError('missing or invalid source coordinates')
    if len(fields) == 2 and locator['end_line'] < locator['start_line']:
        raise ValueError('reversed line range')
    coordinates = dict(format=fmt, **{field: locator[field] for field in fields})
    for field in ('section', 'clause'):
        value = locator.get(field)
        if value is not None:
            if not isinstance(value, str) or not value.strip() or '\0' in value:
                raise ValueError('invalid section or clause')
            coordinates[field] = value
    searchable = ' '.join([quote, coordinates.get('section', ''), coordinates.get('clause', '')])
    terms = ' '.join(dict.fromkeys(_terms(searchable)))
    return {'quote': quote, 'locator': coordinates, 'terms': f' {terms} ', 'embedding': None}


def _unit_vectors(vectors, count):
    if len(vectors) != count:
        raise ValueError('wrong number of embeddings')
    result = []
    for vector in vectors:
        if not 0 < len(vector) <= 8192 or (result and len(vector) != len(result[0])):
            raise ValueError('inconsistent embedding dimensions')
        if any(type(value) not in (int, float) or not isfinite(value) for value in vector):
            raise ValueError('invalid embedding value')
        norm = hypot(*vector)
        if not norm or not isfinite(norm):
            raise ValueError('invalid embedding norm')
        result.append([value / norm for value in vector])
    return result


def _chunk_key(row):
    return row['document_id'], row['version'], row['position']


def _fused(lists, depth):
    """Reciprocal rank fusion of each route's first hits. Ranks need no common score scale."""
    scores = {}
    for results in lists:
        for rank, row in enumerate(results[:depth], 1):
            key = _chunk_key(row)
            scores[key] = scores.get(key, 0) + 1 / (60 + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))[:depth]


def _evidence(row, titles):
    document_id, version, position = _chunk_key(row)
    return {
        'chunk_id': f'{document_id}/v{version}/{position + 1}',
        'document_id': document_id,
        'version': f'v{version}',
        'file_name': titles.get((document_id, version), row['body']['file_name']),
        'preview_url': row['body']['file_url'],
        'quote': row['quote'],
        'locator': row['locator'],
    }


class Knowledge:
    @property
    def snapshot_query(self):
        return self.store.snapshot_query

    def __init__(self, store, *, provider, parser, embed=None, rerank=None, lease_seconds=120,
                 embedding_id='default', retrieval_top_k=_MAX_RESULTS):
        if not isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError('lease_seconds must be positive and finite')
        if not _positive_int(retrieval_top_k):
            raise ValueError('retrieval_top_k must be a positive integer')
        if embed is not None and (not isinstance(embedding_id, str) or not embedding_id.strip()):
            raise ValueError('embedding_id must identify the configured embedding model')
        self.store = store
        self.provider = provider
        self.parser = parser
        self.embed = embed
        self.rerank = rerank
        self.embedding_id = embedding_id
        self.lease_seconds = lease_seconds
        self.retrieval_top_k = retrieval_top_k
        self._embed_backfill_cooldowns: dict[tuple[str, int], float] = {}

    def _vectors(self, texts, keep=None):
        """Unit vectors for one version or query, with bounded concurrent embedding batches."""
        batches = [texts[offset:offset + _EMBED_BATCH] for offset in range(0, len(texts), _EMBED_BATCH)]
        if not batches:
            return []
        # Single batch or short test leases run sequentially so per-batch lease renewal hooks behave predictably.
        if len(batches) == 1 or (keep is not None and self.lease_seconds < 30):
            vectors = []
            for idx, batch in enumerate(batches):
                if keep is not None and idx:
                    keep()
                vectors += _unit_vectors(self.embed(batch), len(batch))
                if len(vectors[-1]) != len(vectors[0]):
                    raise ValueError('embedding dimensions changed between batches')
            return vectors

        results: list[list[list[float]] | None] = [None] * len(batches)
        max_workers = min(4, len(batches))
        aborted = Event()

        def _run_batch(batch):
            if aborted.is_set():
                return None
            return self.embed(batch)

        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='qa-embed') as pool:
            future_to_idx = {pool.submit(_run_batch, batch): idx for idx, batch in enumerate(batches)}
            completed = 0
            try:
                for future in as_completed(future_to_idx):
                    idx = future_to_idx[future]
                    raw = future.result()
                    if raw is None:
                        continue
                    results[idx] = _unit_vectors(raw, len(batches[idx]))
                    completed += 1
                    if keep is not None and completed < len(batches):
                        keep()
            except BaseException:
                aborted.set()
                for fut in future_to_idx:
                    fut.cancel()
                raise
        vectors = []
        for chunk_vecs in results:
            vectors.extend(chunk_vecs)
            if len(vectors[-1]) != len(vectors[0]):
                raise ValueError('embedding dimensions changed between batches')
        return vectors

    def sync_item(self, item, *, validate_new=None):
        return self.store.sync_item(item, validate_new=validate_new)

    def sync_batch(self, items, apply_fn):
        return self.store.sync_batch(items, apply_fn)

    def submit(self, document_id, version, body):
        number = _version(document_id, version)
        _validate_submission(body)
        status, error = self.store.submit(document_id, number, body)
        if status == 'conflict':
            raise KnowledgeError(409, 'DOCUMENT_VERSION_CONFLICT', '文档版本冲突。')
        if status == 'busy':
            raise KnowledgeError(409, 'DOCUMENT_BUSY', '该文档已有版本正在处理。')
        payload = {'document_id': document_id, 'version': version, 'status': status}
        if error:
            payload['error'] = error
        return (202 if status == 'processing' else 200), payload

    def disable(self, document_id, version):
        self.store.disable(document_id, _version(document_id, version))

    def _fail(self, claim, code, fmt=None, message=None):
        text = message if message else _ERROR_MESSAGES[code]
        self.store.finish(claim, error={'code': code, 'message': text}, actual_format=fmt)
        return True

    def _failed(self, claim, code, exc, fmt=None):
        attempts = (claim['error'] or {}).get('attempts', 0) + 1
        if not isinstance(exc, TemporaryError) or attempts > len(_RETRY_DELAYS):
            message = _parse_error_message(exc) if code == 'PARSE_FAILED' else None
            return self._fail(claim, code, fmt, message=message)
        # An outage of the file service or parser is not a property of the file. Keep the version processing.
        delay = _RETRY_DELAYS[attempts - 1]
        error = {'code': code, 'message': _ERROR_MESSAGES[code], 'attempts': attempts}
        if self.store.release(claim, delay=delay, error=error):
            log.warning('qa_index %s looks temporary; attempt %d retries in %d s', code, attempts, delay)
        return True

    def _keep(self, claim):
        # Renew between steps. A lapsed lease lets another worker repeat the job and discards this result.
        if not self.store.renew(claim, self.lease_seconds):
            raise _JobTaken

    def once(self):
        claim = self.store.claim(self.lease_seconds)
        if claim is None:
            return False
        try:
            with self._heartbeat(claim):
                self._index(claim)
        except _JobTaken:
            log.warning('qa_index job was taken over or superseded; result discarded')
        return True

    @contextmanager
    def _heartbeat(self, claim):
        done = Event()
        max_consecutive_errors = 5

        def renew():
            interval = self.lease_seconds / 3
            failures = 0
            while True:
                wait_s = interval if failures == 0 else min(interval, min(5.0, 0.5 * (2 ** (failures - 1))))
                if done.wait(wait_s):
                    return
                try:
                    if not self.store.renew(claim, self.lease_seconds):
                        return
                except SQLAlchemyError as exc:
                    failures += 1
                    log.warning(
                        'qa_index heartbeat transient error=%s consecutive_failures=%d',
                        type(exc).__name__, failures,
                    )
                    if failures >= max_consecutive_errors:
                        return
                else:
                    failures = 0

        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join(timeout=min(1.0, self.lease_seconds / 3))

    def _index(self, claim):
        started = monotonic()
        body = claim['body']
        doc_id = claim.get('document_id', '-')
        ver = claim.get('version', '-')
        log.debug('qa_index_start document_id=%s version=v%s file_name=%r', doc_id, ver, body.get('file_name', '-'))
        try:
            data = self.provider.file(body['file_url'])
            if not isinstance(data, bytes) or not data:
                raise ValueError('empty file')
            if 'sha256' in body and sha256(data).hexdigest() != body['sha256']:
                raise ValueError('file digest mismatch')
        except Exception as exc:
            log.warning('qa_index_fetch_failed document_id=%s version=v%s error=%s duration_ms=%.1f',
                        doc_id, ver, type(exc).__name__, (monotonic() - started) * 1000)
            return self._failed(claim, 'FILE_FETCH_FAILED', exc)
        self._keep(claim)
        fmt = None
        try:
            fmt = _checked_format(body['file_name'], data)
            parsed = self.parser(body['file_name'], data)
            if not parsed:
                raise ValueError('invalid number of parsed chunks')
            if len(parsed) > _MAX_CHUNKS:
                raise ParseError('文档切片数超过上限（4096），请拆分文档后上传。')
            records = [_record(chunk, fmt) for chunk in parsed]
        except Exception as exc:
            return self._failed(claim, 'PARSE_FAILED', exc, fmt)
        finally:
            # Release raw file bytes before embedding and DB writes to cut peak RSS.
            data = None
        self._keep(claim)
        dimensions = None
        if self.embed is not None:
            try:
                vectors = self._vectors([row['quote'] for row in records], keep=lambda: self._keep(claim))
            except _JobTaken:
                raise
            except Exception:
                # Vectors are optional. Publish the lexical index; --backfill-embeddings can add them later.
                log.warning('qa_index embedding unavailable; version indexed without vectors')
            else:
                for row, vector in zip(records, vectors):
                    row['embedding'] = vector
                dimensions = len(vectors[0])
        try:
            self.store.finish(claim, records=records, dimensions=dimensions, actual_format=fmt,
                              embedding_id=self.embedding_id if dimensions is not None else None)
            log.debug('qa_index_done document_id=%s version=v%s format=%s chunks=%d dims=%s duration_ms=%.1f',
                      doc_id, ver, fmt, len(records), dimensions if dimensions is not None else 'lexical',
                      (monotonic() - started) * 1000)
        except SQLAlchemyError as exc:
            attempts = (claim['error'] or {}).get('attempts', 0) + 1
            if attempts <= len(_RETRY_DELAYS):
                delay = _RETRY_DELAYS[attempts - 1]
                err = {'code': 'INDEX_FAILED', 'message': _ERROR_MESSAGES['INDEX_FAILED'], 'attempts': attempts}
                try:
                    if self.store.release(claim, delay=delay, error=err):
                        log.warning('qa_index finish transient db error=%s; retrying in %ds', type(exc).__name__, delay)
                        return True
                except SQLAlchemyError:
                    pass
            return self._fail(claim, 'INDEX_FAILED', fmt)

    def notify_once(self):
        claim = self.store.claim_notice(self.lease_seconds)
        if claim is None:
            return False
        try:
            self.provider.document_status(claim['payload'])
        except Exception as exc:
            attempt = self.store.finish_notice(claim, delivered=False)
            if attempt is not None:
                log.log(logging.ERROR if attempt >= 3 else logging.WARNING,
                        'qa_callback document_id=%s version=v%s status=%s attempt=%s error=%s',
                        claim['document_id'], claim['version'], claim['status'], attempt, type(exc).__name__)
        else:
            self.store.finish_notice(claim, delivered=True)
        return True

    def snapshot(self):
        return self.store.snapshot()

    def search(self, scope, query):
        if not scope or not query.strip():
            return []
        query = query[:2000]
        words = list(dict.fromkeys(_terms(query, query=True)))[:48]
        clause_refs = _clause_refs(query)
        # 0.7 scopes contained just the content key; their titles come from the immutable original.
        titles = {(row[0], row[1]): row[2] for row in scope if len(row) == 3}
        scope = [row[:2] for row in scope]
        # A reranker gets a wider candidate pool. Without one, each route keeps the final result size.
        top_k = self.retrieval_top_k
        rerank_pool = max(_RERANK_CANDIDATES, top_k)
        depth = top_k if self.rerank is None else rerank_pool
        lists = [self.store.lexical(scope, words, depth, query_text=query, clause_refs=clause_refs)]
        if self.embed is not None and self.store.has_vectors(scope, self.embedding_id):
            try:
                vector, = self._vectors([query])
            except Exception:
                log.warning('qa_search embedding unavailable; using lexical results')
            else:
                if hasattr(self.store, 'vector_search'):
                    lists.append(self.store.vector_search(scope, self.embedding_id, vector, depth))
                else:
                    # Fallback exact scan over compatible vectors for lightweight stub stores.
                    with self.store.vectors(scope, self.embedding_id, len(vector)) as rows:
                        scores = ((sum(a * b for a, b in zip(vector, row['embedding'])), row) for row in rows)
                        hits = nsmallest(depth, ((score, row) for score, row in scores if score > 0),
                                         key=lambda hit: (-hit[0], _chunk_key(hit[1])))
                    lists.append([row for _, row in hits])
        found = {_chunk_key(row): row for results in lists for row in results}
        # Prefixes of each route equal the unreranked lists, so a reranker failure changes nothing.
        keys = _fused(lists, top_k)
        if self.rerank is not None:
            pool = _fused(lists, rerank_pool)
            if len(pool) > 1:
                try:
                    keys = self._reranked(query, pool, found)
                except Exception:
                    log.warning('qa_search reranker unavailable; using fused ranks')
        return [_evidence(found[key], titles) for key in keys]

    def _reranked(self, query, pool, found):
        scores = self.rerank(query, [found[key]['quote'] for key in pool])
        if len(scores) != len(pool) or any(type(score) not in (int, float) or not isfinite(score)
                                           for score in scores):
            raise ValueError('invalid rerank scores')
        order = sorted(range(len(pool)), key=lambda i: (-scores[i], i))
        return [pool[i] for i in order[:self.retrieval_top_k]]

    def backfill_one_embedding(self, *, stop=None) -> bool:
        """Backfill vectors for at most one searchable completed version; intended for idle background execution."""
        if self.embed is None or (stop is not None and stop.is_set()):
            return False
        now = monotonic()
        expired = [key for key, until in self._embed_backfill_cooldowns.items() if until <= now]
        for key in expired:
            self._embed_backfill_cooldowns.pop(key, None)

        target = None
        for document_id, version, previous in self.store.embedding_backlog(self.embedding_id):
            if self._embed_backfill_cooldowns.get((document_id, version), 0.0) <= now:
                target = (document_id, version, previous)
                break
        if target is None:
            return False

        def _check_stop() -> None:
            if stop is not None and stop.is_set():
                raise _BackfillStopped

        document_id, version, previous = target
        try:
            _check_stop()
            chunks = self.store.chunk_quotes(document_id, version)
            if not chunks:
                self._embed_backfill_cooldowns[(document_id, version)] = monotonic() + _EMBED_BACKFILL_COOLDOWN_SECONDS
                log.warning(
                    'qa_embedding_backfill_empty document_id=%s version=v%s cooldown_s=%.0f',
                    document_id, version, _EMBED_BACKFILL_COOLDOWN_SECONDS,
                )
                return False
            _check_stop()
            vectors = self._vectors(
                [quote for _, quote in chunks],
                keep=_check_stop if stop is not None else None,
            )
            _check_stop()
            stored = bool(vectors) and self.store.set_embeddings(
                document_id, version, previous, self.embedding_id,
                [(position, vector) for (position, _), vector in zip(chunks, vectors)],
            )
        except _BackfillStopped:
            log.info(
                'qa_embedding_backfill_interrupted document_id=%s version=v%s',
                document_id, version,
            )
            return False
        except Exception as exc:
            self._embed_backfill_cooldowns[(document_id, version)] = monotonic() + _EMBED_BACKFILL_COOLDOWN_SECONDS
            log.warning(
                'qa_embedding_backfill_failed document_id=%s version=v%s error=%s cooldown_s=%.0f',
                document_id, version, type(exc).__name__, _EMBED_BACKFILL_COOLDOWN_SECONDS,
            )
            return False

        if stored:
            self._embed_backfill_cooldowns.pop((document_id, version), None)
            log.info(
                'qa_embedding_backfill_done document_id=%s version=v%s chunks=%d',
                document_id, version, len(chunks),
            )
            return True
        log.info(
            'qa_embedding_backfill_skipped document_id=%s version=v%s reason=cas_conflict',
            document_id, version,
        )
        return False

    def backfill_embeddings(self):
        """Add vectors to searchable versions indexed without the configured embedding model."""
        if self.embed is None:
            raise ValueError('embeddings are not configured')
        result = {'embedded': 0, 'skipped': 0, 'failed': []}
        for document_id, version, previous in self.store.embedding_backlog(self.embedding_id):
            chunks = self.store.chunk_quotes(document_id, version)
            try:
                vectors = self._vectors([quote for _, quote in chunks])
            except Exception:
                result['failed'].append(f'{document_id}/v{version}')
                continue
            stored = bool(vectors) and self.store.set_embeddings(
                document_id, version, previous, self.embedding_id,
                [(position, vector) for (position, _), vector in zip(chunks, vectors)])
            result['embedded' if stored else 'skipped'] += 1
        return result
