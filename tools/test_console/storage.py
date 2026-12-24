"""Safe upload storage and pure-stdlib streaming multipart/form-data parser."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import AsyncIterator
from urllib.parse import unquote
from uuid import uuid4

from fastapi import Request
from starlette.concurrency import run_in_threadpool

DEFAULT_MAX_UPLOAD_BYTES = 100_000_000
DEFAULT_MAX_MULTIPART_PARTS = 64
DEFAULT_MAX_STORAGE_BYTES = 2 * 1024 * 1024 * 1024
DEFAULT_MAX_STORAGE_FILES = 500
ALLOWED_EXTENSIONS = frozenset({'.pdf', '.docx', '.doc', '.txt', '.md'})
STORAGE_KEY_RE = re.compile(r'^[0-9a-f]{32}-[0-9a-f]{64}\.(?:pdf|docx|doc|txt|md)$')
MEDIA_TYPES: dict[str, str] = {
    '.pdf': 'application/pdf',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.doc': 'application/msword',
    '.txt': 'text/plain; charset=utf-8',
    '.md': 'text/markdown; charset=utf-8',
}
_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_PARAM_RE = re.compile(r';\s*([A-Za-z0-9_*-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;\s]+))')
_HEADER_LIMIT = 16_384
_WINDOWS_RESERVED = re.compile(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$', re.IGNORECASE)


class UploadError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass(frozen=True)
class StagedUpload:
    field_name: str
    filename: str
    temp_path: Path
    size: int
    sha256_hex: str


@dataclass(frozen=True)
class ParsedMultipart:
    fields: dict[str, str]
    file: StagedUpload | None


@dataclass(frozen=True)
class StoredFile:
    key: str
    path: Path
    size: int
    sha256_hex: str
    ext: str


def extract_extension(filename: str | None) -> str:
    if not filename:
        return ''
    leaf = filename.replace('\\', '/').rsplit('/', 1)[-1].strip()
    if '.' not in leaf:
        return ''
    return '.' + leaf.rsplit('.', 1)[-1].lower()


def sanitize_display_filename(display_name: str | None, raw_filename: str | None, ext: str) -> str:
    """Produce a clean display/sync file_name guaranteed to keep the validated extension."""
    candidate = (display_name or '').strip() or (raw_filename or '').strip()
    candidate = candidate.replace('\\', '/').rsplit('/', 1)[-1].strip()
    candidate = ''.join(ch for ch in candidate if ord(ch) >= 32 and ord(ch) != 127)
    candidate = re.sub(r'[<>:"/\\|?*]+', '_', candidate).strip(' .')
    if not candidate:
        candidate = f'document{ext}'
    stem = candidate.rsplit('.', 1)[0] if '.' in candidate else candidate
    if _WINDOWS_RESERVED.match(stem):
        candidate = f'file_{candidate}'
    if not candidate.lower().endswith(ext):
        candidate = f'{candidate}{ext}'
    if len(candidate) > 200:
        candidate = candidate[: 200 - len(ext)].rstrip(' .') + ext
    return candidate


def _parse_content_disposition(header_value: str) -> tuple[str | None, str | None]:
    name: str | None = None
    filename: str | None = None
    filename_star: str | None = None
    for match in _PARAM_RE.finditer(header_value):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else match.group(3)
        if val is None:
            continue
        if match.group(2) is not None:
            val = val.replace('\\"', '"').replace('\\\\', '\\')
        if key == 'name':
            name = val
        elif key == 'filename':
            filename = val
        elif key == 'filename*':
            # RFC 5987: charset'lang'percent-encoded-value
            parts = val.split("'", 2)
            encoded = parts[2] if len(parts) == 3 else val
            charset = (parts[0] or 'utf-8').strip() if len(parts) == 3 else 'utf-8'
            try:
                filename_star = unquote(encoded, encoding=charset, errors='replace')
            except LookupError:
                filename_star = unquote(encoded, encoding='utf-8', errors='replace')
    return name, (filename_star if filename_star is not None else filename)


def _extract_boundary(content_type: str) -> bytes:
    if not content_type.lower().startswith('multipart/form-data'):
        raise UploadError(415, 'UNSUPPORTED_MEDIA_TYPE', '请求必须使用 multipart/form-data 格式。')
    match = _BOUNDARY_RE.search(content_type)
    if not match:
        raise UploadError(400, 'INVALID_MULTIPART', '缺少 multipart boundary 参数。')
    boundary = (match.group(1) or match.group(2) or '').strip()
    if not boundary or len(boundary) > 200:
        raise UploadError(400, 'INVALID_MULTIPART', '无效的 multipart boundary。')
    return boundary.encode('latin-1')


def _parse_part_headers(raw_headers: bytes) -> tuple[str | None, str | None]:
    text = raw_headers.decode('utf-8', errors='replace')
    for line in text.split('\r\n'):
        if ':' not in line:
            continue
        key, val = line.split(':', 1)
        if key.strip().lower() == 'content-disposition':
            return _parse_content_disposition(val.strip())
    return None, None


@asynccontextmanager
async def parse_multipart_request(
    request: Request,
    *,
    staging_dir: Path,
    max_file_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    max_field_bytes: int = 65_536,
    max_parts: int = DEFAULT_MAX_MULTIPART_PARTS,
    file_field_name: str | None = 'file',
) -> AsyncIterator[ParsedMultipart]:
    """Stream multipart/form-data from a FastAPI Request without python-multipart."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    boundary = _extract_boundary(request.headers.get('content-type', ''))
    first_delim = b'--' + boundary
    body_delim = b'\r\n--' + boundary
    keep_tail = len(body_delim) - 1
    max_total_bytes = max_file_bytes + 2_097_152

    content_length = request.headers.get('content-length')
    if content_length is not None:
        if not re.fullmatch(r'[0-9]{1,15}', content_length.strip()):
            raise UploadError(400, 'INVALID_CONTENT_LENGTH', '无效的 Content-Length 请求头。')
        if int(content_length.strip()) > max_total_bytes:
            raise UploadError(413, 'UPLOAD_TOO_LARGE', f'上传文件超过上限（{max_file_bytes} 字节）。')

    fields: dict[str, str] = {}
    staged_file: StagedUpload | None = None
    temp_paths: list[Path] = []

    state = 'PREAMBLE'
    buf = bytearray()
    total_read = 0
    part_count = 0
    max_parts_limit = max(1, int(max_parts))

    current_name: str | None = None
    current_filename: str | None = None
    is_file_part = False
    field_buf = bytearray()
    file_stream = None
    file_path: Path | None = None
    file_size = 0
    file_hash = sha256()

    async def _write_file_chunk(data: bytes) -> None:
        nonlocal file_size
        if not data:
            return
        file_size += len(data)
        if file_size > max_file_bytes:
            raise UploadError(413, 'UPLOAD_TOO_LARGE', f'上传文件超过上限（{max_file_bytes} 字节）。')
        assert file_stream is not None
        await run_in_threadpool(file_stream.write, data)
        file_hash.update(data)

    def _append_field_chunk(data: bytes) -> None:
        if not data:
            return
        if len(field_buf) + len(data) > max_field_bytes:
            raise UploadError(413, 'FIELD_TOO_LARGE', '表单字段过长。')
        field_buf.extend(data)

    async def _finish_part() -> None:
        nonlocal staged_file, file_stream, file_path, file_size, file_hash, is_file_part
        if is_file_part:
            assert file_stream is not None and file_path is not None
            await run_in_threadpool(file_stream.flush)
            file_stream.close()
            file_stream = None
            if staged_file is None and (file_field_name is None or current_name == file_field_name):
                staged_file = StagedUpload(
                    field_name=current_name or 'file',
                    filename=current_filename or '',
                    temp_path=file_path,
                    size=file_size,
                    sha256_hex=file_hash.hexdigest(),
                )
            else:
                file_path.unlink(missing_ok=True)
            file_path = None
            file_size = 0
            file_hash = sha256()
            is_file_part = False
        elif current_name:
            fields[current_name] = field_buf.decode('utf-8', errors='replace')
            field_buf.clear()

    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            total_read += len(chunk)
            if total_read > max_total_bytes:
                raise UploadError(413, 'UPLOAD_TOO_LARGE', f'上传请求体超过上限（{max_file_bytes} 字节）。')
            buf.extend(chunk)

            while True:
                if state == 'PREAMBLE':
                    if buf.startswith(first_delim):
                        del buf[: len(first_delim)]
                        state = 'AFTER_BOUNDARY'
                        continue
                    idx = buf.find(body_delim)
                    if idx != -1:
                        del buf[: idx + len(body_delim)]
                        state = 'AFTER_BOUNDARY'
                        continue
                    if len(buf) > keep_tail + 4096:
                        del buf[: len(buf) - keep_tail]
                    break

                if state == 'AFTER_BOUNDARY':
                    if len(buf) < 2:
                        break
                    if buf[:2] == b'--':
                        state = 'DONE'
                        buf.clear()
                        break
                    if buf[:2] == b'\r\n':
                        del buf[:2]
                        part_count += 1
                        if part_count > max_parts_limit:
                            raise UploadError(400, 'TOO_MANY_MULTIPART_PARTS', f'multipart 分段数量超过上限（最多 {max_parts_limit} 个）。')
                        state = 'HEADERS'
                        continue
                    if buf[:1] == b'\n':
                        del buf[:1]
                        part_count += 1
                        if part_count > max_parts_limit:
                            raise UploadError(400, 'TOO_MANY_MULTIPART_PARTS', f'multipart 分段数量超过上限（最多 {max_parts_limit} 个）。')
                        state = 'HEADERS'
                        continue
                    raise UploadError(400, 'INVALID_MULTIPART', 'multipart 边界格式无效。')

                if state == 'HEADERS':
                    sep = buf.find(b'\r\n\r\n')
                    sep_len = 4
                    if sep == -1:
                        if len(buf) > _HEADER_LIMIT:
                            raise UploadError(400, 'INVALID_MULTIPART', 'multipart 分段请求头过长。')
                        break
                    raw_headers = bytes(buf[:sep])
                    del buf[: sep + sep_len]
                    current_name, current_filename = _parse_part_headers(raw_headers)
                    field_buf.clear()
                    if current_filename is not None:
                        is_file_part = True
                        tmp = await run_in_threadpool(
                            lambda: NamedTemporaryFile(dir=staging_dir, prefix='.upload-', delete=False)
                        )
                        file_stream = tmp
                        file_path = Path(tmp.name)
                        temp_paths.append(file_path)
                        file_size = 0
                        file_hash = sha256()
                    else:
                        is_file_part = False
                    state = 'BODY'
                    continue

                if state == 'BODY':
                    idx = buf.find(body_delim)
                    if idx != -1:
                        part_tail = bytes(buf[:idx])
                        del buf[: idx + len(body_delim)]
                        if is_file_part:
                            await _write_file_chunk(part_tail)
                        else:
                            _append_field_chunk(part_tail)
                        await _finish_part()
                        state = 'AFTER_BOUNDARY'
                        continue
                    flush_len = len(buf) - keep_tail
                    if flush_len > 0:
                        data = bytes(buf[:flush_len])
                        del buf[:flush_len]
                        if is_file_part:
                            await _write_file_chunk(data)
                        else:
                            _append_field_chunk(data)
                    break

                if state == 'DONE':
                    buf.clear()
                    break

        if state != 'DONE':
            raise UploadError(400, 'INVALID_MULTIPART', 'multipart 请求体未正常结束。')

        yield ParsedMultipart(fields=fields, file=staged_file)
    finally:
        if file_stream is not None:
            try:
                file_stream.close()
            except OSError:
                pass
        for path in temp_paths:
            path.unlink(missing_ok=True)


class UploadStorage:
    """Safe disk storage for uploaded QA source documents served via GET /files/{key}."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        max_total_bytes: int = DEFAULT_MAX_STORAGE_BYTES,
        max_files: int = DEFAULT_MAX_STORAGE_FILES,
    ):
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_upload_bytes = max(1, int(max_upload_bytes))
        self.max_total_bytes = max(1, int(max_total_bytes))
        self.max_files = max(1, int(max_files))
        self._quota_lock = Lock()

    def _current_usage_locked(self) -> tuple[int, int]:
        file_count = 0
        total_bytes = 0
        try:
            with os.scandir(self.root) as it:
                for entry in it:
                    if not STORAGE_KEY_RE.fullmatch(entry.name):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if S_ISREG(st.st_mode):
                        file_count += 1
                        total_bytes += st.st_size
        except OSError:
            pass
        return file_count, total_bytes

    def store_staged(self, staged: StagedUpload, *, allowed_extensions: frozenset[str] = ALLOWED_EXTENSIONS) -> StoredFile:
        ext = extract_extension(staged.filename)
        if ext not in allowed_extensions:
            raise UploadError(415, 'UNSUPPORTED_FILE_TYPE', '仅支持 .pdf、.docx、.doc、.txt、.md 格式文件。')
        if staged.size <= 0:
            raise UploadError(422, 'EMPTY_FILE', '上传文件不能为空。')
        if staged.size > self.max_upload_bytes:
            raise UploadError(413, 'UPLOAD_TOO_LARGE', f'上传文件超过上限（{self.max_upload_bytes} 字节）。')

        key = f'{uuid4().hex}-{staged.sha256_hex}{ext}'
        if not STORAGE_KEY_RE.fullmatch(key):
            raise UploadError(500, 'INVALID_STORAGE_KEY', '无法生成安全的文件存储键。')
        dest = (self.root / key).resolve()
        if dest.parent != self.root:
            raise UploadError(500, 'INVALID_STORAGE_PATH', '文件存储路径越界。')
        with self._quota_lock:
            existing_files, existing_bytes = self._current_usage_locked()
            if existing_files >= self.max_files:
                raise UploadError(507, 'STORAGE_QUOTA_EXCEEDED', f'临时上传文件数量已达上限（最多 {self.max_files} 个）。')
            if existing_bytes + staged.size > self.max_total_bytes:
                raise UploadError(507, 'STORAGE_QUOTA_EXCEEDED', f'临时上传存储容量已达上限（{self.max_total_bytes} 字节）。')
            os.replace(staged.temp_path, dest)
        return StoredFile(
            key=key,
            path=dest,
            size=staged.size,
            sha256_hex=staged.sha256_hex,
            ext=ext,
        )

    def resolve_key(self, key: str) -> tuple[Path, str]:
        if not isinstance(key, str) or not STORAGE_KEY_RE.fullmatch(key):
            raise UploadError(400, 'INVALID_FILE_KEY', '无效的文件标识。')
        candidate = self.root / key
        try:
            stat = candidate.lstat()
            resolved = candidate.resolve(strict=True)
        except OSError:
            raise UploadError(404, 'FILE_NOT_FOUND', '文件不存在。') from None
        if not S_ISREG(stat.st_mode) or resolved.parent != self.root or resolved != candidate:
            raise UploadError(404, 'FILE_NOT_FOUND', '文件不存在。')
        ext = '.' + key.rsplit('.', 1)[-1].lower()
        return resolved, MEDIA_TYPES.get(ext, 'application/octet-stream')

    def delete_key(self, key: str) -> bool:
        try:
            resolved, _ = self.resolve_key(key)
        except UploadError:
            return False
        try:
            resolved.unlink(missing_ok=True)
            return True
        except OSError:
            return False
