"""Local-only evidence and report adapted from runtime/dify-local recording tools."""
import argparse
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from html import escape
import json
from pathlib import Path
import re
from threading import RLock
from time import perf_counter
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx


active_call = ContextVar('unified_replay_call', default=None)
PRIVATE_KEYS = {'headers', 'request_headers', 'response_headers', 'authorization', 'cookie', 'set_cookie',
                'pass' + 'word', 'api_key', 'token', 'secret', 'access_token', 'refresh_token', 'private_key'}


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def private_key(name):
    name = name.lower().replace('-', '_')
    return name in PRIVATE_KEYS or name.endswith(('_api_key', '_pass' + 'word', '_secret', '_token'))


def clean(value, secrets=()):
    if isinstance(value, dict):
        return {str(name): clean(item, secrets) for name, item in value.items() if not private_key(str(name))}
    if isinstance(value, (list, tuple)):
        return [clean(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, '[REDACTED]')
        if re.match(r'^[a-z][a-z0-9+.-]*://', value, re.I):
            try:
                parsed = urlsplit(value)
                host = parsed.netloc.rsplit('@', 1)[-1]
                query = urlencode([(name, item) for name, item in parse_qsl(parsed.query)
                                   if not private_key(name)])
                value = urlunsplit((parsed.scheme, host, parsed.path, query, ''))
            except ValueError:
                value = '[INVALID URL]'
        return value
    return value


class Evidence:
    def __init__(self, folder, *, secrets=(), metadata=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=False)
        self.secrets = tuple(sorted({item for item in secrets if item}, key=len, reverse=True))
        self.lock = RLock()
        self.data = {'metadata': metadata or {}, 'calls': [], 'http': [], 'operations': [], 'checks': [],
                     'telemetry': [], 'outcome': {'passed': False, 'completed': False}, 'journal_revision': 0}
        self.persist()

    @classmethod
    def load(cls, folder):
        evidence = cls.__new__(cls)
        evidence.folder, evidence.secrets, evidence.lock = Path(folder), (), RLock()
        evidence.data = json.loads((evidence.folder / 'evidence.json').read_text(encoding='utf-8'))
        journal = evidence.folder / 'events.jsonl'
        if journal.exists():
            with journal.open(encoding='utf-8') as stream:
                for line in stream:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        evidence.data['outcome'].update(passed=False, completed=False, journal_incomplete=True)
                        break
                    if entry['revision'] <= evidence.data.get('journal_revision', 0):
                        continue
                    if entry['action'] == 'add':
                        evidence.data[entry['name']].append(entry['value'])
                    elif entry['action'] == 'update':
                        evidence.data[entry['name']][entry['id'] - 1].update(entry['value'])
                    else:
                        evidence.data[entry['name']] = entry['value']
                    evidence.data['journal_revision'] = entry['revision']
        return evidence

    def record(self, action, name, value, ident=None):
        self.data['journal_revision'] += 1
        entry = {'revision': self.data['journal_revision'], 'action': action, 'name': name,
                 'id': ident, 'value': value}
        with (self.folder / 'events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(entry, ensure_ascii=False, default=str) + '\n')

    def protect(self, secrets):
        with self.lock:
            self.secrets = tuple(sorted(set(self.secrets).union(item for item in secrets if item),
                                        key=len, reverse=True))

    def persist(self):
        with self.lock:
            destination = self.folder / 'evidence.json'
            temporary = self.folder / 'evidence.json.tmp'
            temporary.write_text(json.dumps(clean(self.data, self.secrets), ensure_ascii=False, indent=2,
                                            default=str), encoding='utf-8')
            temporary.replace(destination)

    def add(self, collection, row):
        with self.lock:
            ident = len(self.data[collection]) + 1
            if collection == 'http':
                row = {**row, 'http_id': ident}
            value = clean({'id': ident, **deepcopy(row)}, self.secrets)
            self.data[collection].append(value)
            self.record('add', collection, value, ident)
            return ident

    def update(self, collection, ident, **values):
        with self.lock:
            value = clean(deepcopy(values), self.secrets)
            self.data[collection][ident - 1].update(value)
            self.record('update', collection, value, ident)

    def set(self, name, value):
        with self.lock:
            self.data[name] = clean(deepcopy(value), self.secrets)
            self.record('set', name, self.data[name])

    def snapshot(self):
        with self.lock:
            return deepcopy(clean(self.data, self.secrets))

    def write(self, name, value):
        with self.lock:
            (self.folder / name).write_text(json.dumps(clean(value, self.secrets), ensure_ascii=False,
                                                     indent=2, default=str), encoding='utf-8')


def decoded(content):
    try:
        return json.loads(content)
    except (ValueError, UnicodeDecodeError):
        return content.decode('utf-8', errors='replace') if content else None


def _parse_sse_dify(raw: bytes):
    text = raw.decode('utf-8', errors='replace')
    finished = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith('data:'):
            continue
        chunk = line[5:].strip()
        if not chunk or chunk == '[DONE]':
            continue
        try:
            event = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get('event') == 'workflow_finished':
            finished = event
    if finished is not None:
        return {**finished, 'transport': 'streaming'}
    return decoded(raw)


class TeeSyncStream(httpx.SyncByteStream):
    def __init__(self, stream, on_close):
        self.stream, self.on_close, self.buffer = stream, on_close, bytearray()

    def __iter__(self):
        for chunk in self.stream:
            self.buffer.extend(chunk)
            yield chunk

    def close(self):
        try:
            self.stream.close()
        finally:
            self.on_close(bytes(self.buffer))


class RecordingTransport(httpx.BaseTransport):
    def __init__(self, transport, evidence, *, role, read_response=True):
        self.transport, self.evidence = transport, evidence
        self.role, self.read_response = role, read_response

    def begin(self, request):
        started = perf_counter()
        ident = self.evidence.add('http', {
            'call_id': active_call.get(),
            'role': self.role, 'method': request.method, 'url': str(request.url),
            'started_at': timestamp(), 'request': decoded(request.content),
            'response': None, 'http_status': None, 'http_elapsed_seconds': None, 'error_type': None,
            'response_body_read': self.read_response,
        })
        return ident, started

    def finish(self, ident, started, **values):
        self.evidence.update('http', ident, finished_at=timestamp(),
                             http_elapsed_seconds=perf_counter() - started, **values)

    def handle_request(self, request):
        request.read()
        ident, started = self.begin(request)
        try:
            response = self.transport.handle_request(request)
            self.evidence.update('http', ident, http_status=response.status_code,
                                 headers_elapsed_seconds=perf_counter() - started)
            if self.read_response:
                content_type = (response.headers.get('content-type') or '').lower()
                if 'text/event-stream' in content_type:
                    response.stream = TeeSyncStream(
                        response.stream,
                        lambda raw: self.finish(ident, started, response=_parse_sse_dify(raw)),
                    )
                else:
                    response.read()
                    self.finish(ident, started, response=decoded(response.content))
            else:
                response.stream = ClosingStream(response.stream, lambda: self.finish(ident, started))
            return response
        except BaseException as error:
            self.finish(ident, started, error_type=type(error).__name__)
            raise

    def close(self):
        self.transport.close()


class ClosingStream(httpx.SyncByteStream):
    def __init__(self, stream, finish):
        self.stream, self.finish = stream, finish

    def __iter__(self):
        yield from self.stream

    def close(self):
        try:
            self.stream.close()
        finally:
            self.finish()


class RecordingAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self, transport, evidence, *, role):
        self.transport = transport
        self.recorder = RecordingTransport(None, evidence, role=role)

    async def handle_async_request(self, request):
        await request.aread()
        ident, started = self.recorder.begin(request)
        try:
            response = await self.transport.handle_async_request(request)
            self.recorder.evidence.update('http', ident, http_status=response.status_code,
                                         headers_elapsed_seconds=perf_counter() - started)
            await response.aread()
            self.recorder.finish(ident, started, response=decoded(response.content))
            return response
        except BaseException as error:
            self.recorder.finish(ident, started, error_type=type(error).__name__)
            raise

    async def aclose(self):
        await self.transport.aclose()


def http_metrics(row):
    request, response = row.get('request') or {}, row.get('response')
    request = request if isinstance(request, dict) else {}
    result = {'http_id': row['http_id'], 'system': None, 'user': None, 'raw_model_output': None,
              'usage': None, 'finish_reason': None, 'platform_elapsed_seconds': None,
              'workflow_run_id': None, 'completion_id': None, 'actual_model': None}
    if 'inputs' in request:
        inputs = request['inputs'] if isinstance(request['inputs'], dict) else {}
        result.update(system=inputs.get('system_prompt'), user=inputs.get('user_content'))
        if isinstance(response, dict):
            platform = response.get('data') if isinstance(response.get('data'), dict) else {}
            outputs = platform.get('outputs') if isinstance(platform.get('outputs'), dict) else {}
            result.update(raw_model_output=outputs.get('text'), usage=outputs.get('usage'),
                          finish_reason=outputs.get('finish_reason'),
                          workflow_run_id=response.get('workflow_run_id'),
                          platform_elapsed_seconds=platform.get('elapsed_time'))
    else:
        messages = request.get('messages') if isinstance(request.get('messages'), list) else []
        messages = [item for item in messages if isinstance(item, dict)]
        result.update(system=[item for item in messages if item.get('role') == 'system'] or None,
                      user=[item for item in messages if item.get('role') == 'user'] or None)
        if isinstance(response, dict):
            choices = response.get('choices')
            choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
            message = choice.get('message') if isinstance(choice.get('message'), dict) else {}
            output = message.get('content')
            if output is None and message.get('tool_calls'):
                output = [item.get('function', {}).get('arguments') for item in message['tool_calls']]
            result.update(raw_model_output=output, usage=response.get('usage'),
                          finish_reason=choice.get('finish_reason'), completion_id=response.get('id'),
                          actual_model=response.get('model'))
    return result


def write_report(evidence):
    if (evidence.folder / 'report.json').exists() or (evidence.folder / 'report.html').exists():
        raise FileExistsError('Report already exists; refusing to overwrite historical artifacts')
    evidence.persist()
    snapshot = evidence.snapshot()
    calls = []
    for call in snapshot['calls']:
        requests = [row for row in snapshot['http'] if row['call_id'] == call['id'] and row['role'] == 'model']
        wire = [http_metrics(row) for row in requests if row['method'] == 'POST']
        last = wire[-1] if wire else {}
        calls.append({**call, **{name: last.get(name) for name in (
            'system', 'user', 'raw_model_output', 'usage', 'finish_reason', 'workflow_run_id', 'completion_id',
            'actual_model', 'platform_elapsed_seconds')}, 'http': requests,
            'wire_attempts': wire, 'task_context': snapshot.get('task_context', {}).get(call.get('task_id'))})
    usages = [http_metrics(row)['usage'] for row in snapshot['http']
              if row['role'] == 'model' and row['method'] == 'POST']
    observed = [usage for usage in usages if isinstance(usage, dict) and type(usage.get('total_tokens')) is int]
    summary = {
        'business_calls': len(calls), 'business_failed_attempts': sum(row['status'] == 'failed' for row in calls),
        'model_http_requests': sum(row['role'] == 'model' for row in snapshot['http']),
        'probe_http_requests': sum(row['role'] == 'model' and row['call_id'] is None for row in snapshot['http']),
        'operations': len(snapshot['operations']), 'checks': len(snapshot['checks']),
        'known_total_tokens': sum(usage.get('total_tokens') or 0 for usage in observed) if observed else None,
        'usage_is_complete': len(observed) == len(usages),
        'usage_scope': 'Only recorded usage; timeouts and missing usage remain unknown. Includes probes.',
    }
    report = {**snapshot, 'calls': calls, 'summary': summary, 'generated_at': timestamp()}
    evidence.write('report.json', report)

    def pretty(value):
        return '<pre>' + escape(json.dumps(value, ensure_ascii=False, indent=2, default=str)) + '</pre>'

    def expanded(title, value):
        return '<details><summary>' + escape(title) + '</summary>' + pretty(value) + '</details>'

    page = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            '<title>双后端真实主会回放</title><style>',
            'body{font:16px/1.6 system-ui;margin:24px auto;padding:0 20px;max-width:1180px;color:#172b3a}',
            'details{border:1px solid #ccd5de;padding:12px;margin:10px 0}summary{cursor:pointer;font-weight:600}',
            'pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:600px;overflow:auto;background:#f3f5f7;padding:12px}',
            '</style><h1>双后端真实主会回放与逐调用记录</h1>',
            '<p>原文与完整 I/O 仅供本地查看。覆盖率不等于准确率；未执行人工金标评审。</p>',
            '<p>客户端总耗时、HTTP 全响应耗时和平台耗时分别保留；未知值为 null。失败尝试不被后续恢复覆盖。</p>',
            '<h2>执行结果与来源</h2>', pretty(snapshot['outcome']), pretty(summary),
            expanded('候选代码、素材摘要、共同参数及数据库目的地', snapshot['metadata']),
            expanded('全部检查', snapshot['checks']),
            expanded('完整业务操作与各次 GET 观察', snapshot['operations']),
            expanded('最终任务、尝试/恢复/缓存及回调快照', snapshot.get('database_snapshot')),
            expanded('接收器持久化回调', snapshot.get('events')), '<h2>逐次业务模型调用</h2>']
    for call in calls:
        page.append(expanded(f"{call['id']} · {call.get('phase')} / {call.get('operation') or call['key']} · "
                             f"{call['status']} · {call.get('client_elapsed_seconds')} s", call))
    page.extend([expanded('探测及全部底层请求、原始响应和实测耗时', snapshot['http']),
                 expanded('安全遥测', snapshot['telemetry']), '</html>'])
    html = ''.join(page)
    if any(secret in html for secret in evidence.secrets):
        raise ValueError('Credential scan failed')
    (evidence.folder / 'report.html').write_text(html, encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    args = parser.parse_args()
    evidence = Evidence.load(args.folder)
    if (args.folder / 'report.html').exists() or (args.folder / 'report.json').exists():
        parser.error('Report already exists; refusing to overwrite historical artifacts')
    report = write_report(evidence)
    print(json.dumps({'passed': report['outcome']['passed'], 'calls': report['summary']['business_calls']}))


if __name__ == '__main__':
    main()
