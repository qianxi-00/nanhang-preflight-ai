"""Disposable, offline OpenAI and Dify substitutes for Compose acceptance."""
import argparse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Lock
from time import time
from uuid import uuid4


DIFY_WORKFLOW_ID = '00000000-0000-4000-8000-000000000008'
DIFY_PROFILE_ID = 'synthetic-offline-v1'
CONTRACT_VERSION = 'nanhang-model-v1'


def address(part):
    return {name: part[name] for name in ('phase', 'segment_id', 'seq')}


class Gateway:
    def __init__(self):
        self.lock = Lock()
        self.mode = 'healthy'
        self.counts = Counter()
        self.calls = []

    def reply(self, body):
        if body.get('model') != 'synthetic-offline':
            raise ValueError('Only the synthetic model is available')
        method = body.get('response_format', {}).get('type')
        if method != 'json_schema':
            raise ValueError('This substitute explicitly supports json_schema')
        payload = json.loads(next(item['content'] for item in reversed(body['messages']) if item['role'] == 'user'))
        cap = body.get('max_completion_tokens', body.get('max_tokens'))
        result, number = self.answer(payload, 'openai', cap)
        text = json.dumps(result, ensure_ascii=False)
        return dict(id=f'chatcmpl-synthetic-{number}', object='chat.completion', created=int(time()),
                    model='synthetic-offline', choices=[dict(index=0, finish_reason='stop' if cap >= 32 else 'length',
                    message=dict(role='assistant', content=text if cap >= 32 else text[:cap]))],
                    usage=dict(prompt_tokens=64, completion_tokens=min(32, cap), total_tokens=64 + min(32, cap)))

    def workflow(self, body):
        inputs = body['inputs']
        mode = body.get('response_mode')
        if (not isinstance(inputs, dict) or set(inputs) != {'system_prompt', 'user_content', 'output_tokens'}
                or not isinstance(inputs['system_prompt'], str) or not isinstance(inputs['user_content'], str)
                or mode not in ('blocking', 'streaming') or not isinstance(body.get('user'), str) or not body['user']):
            raise ValueError('Expected synthetic text workflow inputs')
        cap = inputs['output_tokens']
        result, _ = self.answer(json.loads(inputs['user_content']), 'dify_workflow', cap)
        text = json.dumps(result, ensure_ascii=False)
        payload = dict(task_id=str(uuid4()), workflow_run_id=str(uuid4()), data=dict(
            workflow_id=DIFY_WORKFLOW_ID, status='succeeded', outputs=dict(
                text=text if cap >= 32 else text[:cap], finish_reason='stop' if cap >= 32 else 'length',
                usage=dict(prompt_tokens=64, completion_tokens=min(32, cap), total_tokens=64 + min(32, cap)),
                profile_id=DIFY_PROFILE_ID, contract_version=CONTRACT_VERSION)))
        if mode == 'streaming':
            return ('streaming', payload)
        return payload

    def answer(self, payload, backend, output_tokens):
        if type(output_tokens) is not int or output_tokens <= 0:
            raise ValueError('A positive integer synthetic output budget is required')
        if 'sample' in payload:
            category, result = 'probe', {'items': [{'status': 'ok', 'quote': '合成'}]}
        elif payload.get('operation') in ('scan', 'reread'):
            op = payload['operation']
            category = 'coverage.' + op + '.' + payload['phase']
            rows = []
            for rule in payload['rules']:
                for point in rule['recognitionPoints']:
                    context = next((item for item in payload.get('point_context', [])
                                    if (item['rule_id'], item['point_name']) == (rule['id'], point['name'])), None)
                    parts = (context.get('segments', []) if context and 'segments' in context else
                             [payload['segments'][index] for index in context['segment_indexes']] if context else
                             payload.get('segments', []))
                    refs = [{**address(part), 'quote': part['text']} for part in parts if point['name'] in part['text']]
                    row = dict(status='covered' if refs else 'uncovered', explanation='合成逐字匹配。',
                               evidence=refs, counterevidence=[])
                    if 'point_code' in point:
                        row['point_code'] = point['point_code']
                    else:
                        row.update(rule_id=rule['id'], point_name=point['name'])
                    rows.append(row)
            result = {'points': rows}
        elif payload.get('operation') == 'final_conflict_recheck':
            category = 'coverage.final_conflict_recheck'
            point = payload['rules'][0]['recognitionPoints'][0]
            refs = [{**address(part), 'quote': part['text']} for part in payload['segments']
                    if point['name'] in part['text']]
            result = {'status': 'covered' if refs else 'uncovered', 'explanation': '合成复核。',
                      'evidence': refs, 'counterevidence': []}
        elif payload.get('operation') == 'minutes_route':
            category = 'minutes.route'
            result = {'routes': []}
        elif 'include_other' in payload:
            category = 'minutes.scan.repair' if 'problems' in payload else 'minutes.scan'
            with self.lock:
                invalid = self.mode == 'invalid_minutes'
            ident = payload['rules'][0]['id'] if payload['rules'] else None
            result = {'candidates': [dict(
                rule_id=ident, kind='question' if '？' in part['text'] else 'statement', hint='',
                evidence=[{**address(part), 'quote': '合成注入的不可定位引文' if invalid else part['text']}],
            ) for part in payload['segments'] if ident is not None or payload['include_other']]}
        elif 'coverage_evidence' in payload:
            category = 'minutes.draft.repair' if 'problems' in payload or payload.get('operation') == 'minutes_draft_retry' else 'minutes.draft'
            with self.lock:
                invalid = self.mode == 'invalid_minutes'
            routed = payload.get('routed_seqs') or {}
            routed_refs = [
                {**address(part), 'quote': part['text']}
                for part in payload.get('segments', [])
                if part['seq'] in routed.get(part['phase'], ())
            ]
            refs = payload['coverage_evidence'] + routed_refs + [
                ref for item in payload.get('candidates', []) for ref in item['evidence']
            ]
            seen, blocks = set(), []
            for ref in refs:
                identity = (ref['phase'], ref['segment_id'], ref['seq'])
                if identity in seen:
                    continue
                seen.add(identity)
                part = next(part for part in payload['segments'] if address(part) == address(ref))
                ev = [{**address(ref), 'segment_id': 'invalid-segment-id'}] if invalid else [address(ref)]
                blocks.append(dict(phase=ref['phase'], kind='paragraph', text=part['text'], evidence=ev))
            result = {'blocks': blocks}
        else:
            raise ValueError('Unexpected synthetic operation')
        with self.lock:
            self.counts[category] += 1
            self.counts['http_requests'] += 1
            number = self.counts['http_requests']
            self.calls.append(dict(backend=backend, category=category, output_tokens=output_tokens))
        return result, number


def serve(host, port):
    gateway = Gateway()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def send_json(self, status, value):
            raw = json.dumps(value, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == '/v1/info':
                self.send_json(200, {'mode': 'workflow', 'name': 'Synthetic offline workflow'})
                return
            if self.path == '/v1/parameters':
                self.send_json(200, {'user_input_form': [
                    {kind: dict(variable=name, label=name, required=True)} for kind, name in (
                        ('paragraph', 'system_prompt'), ('paragraph', 'user_content'), ('number', 'output_tokens'))]})
                return
            if self.path not in ('/healthz', '/metrics'):
                self.send_json(404, {'error': 'Unknown synthetic route'})
                return
            with gateway.lock:
                method = 'workflow_json' if gateway.calls and gateway.calls[-1]['backend'] == 'dify_workflow' else 'json_schema'
                value = dict(status='ok', mode=gateway.mode, counts=dict(gateway.counts),
                             method=method, calls=list(gateway.calls))
            self.send_json(200, value)

        def do_POST(self):
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2 * 1024 * 1024:
                    self.send_json(413, {'error': 'Synthetic request limit'})
                    return
                body = json.loads(self.rfile.read(length))
                if self.path == '/control':
                    if body.get('mode') not in ('healthy', 'invalid_minutes'):
                        raise ValueError('Unknown synthetic mode')
                    with gateway.lock:
                        gateway.mode = body['mode']
                    self.send_json(200, {'mode': body['mode']})
                elif self.path == '/v1/chat/completions':
                    self.send_json(200, gateway.reply(body))
                elif self.path == f'/v1/workflows/{DIFY_WORKFLOW_ID}/run':
                    out = gateway.workflow(body)
                    if isinstance(out, tuple) and out[0] == 'streaming':
                        payload = out[1]
                        chunk = f"data: {json.dumps({'event': 'workflow_finished', **payload}, ensure_ascii=False)}\n\n".encode('utf-8')
                        self.send_response(200)
                        self.send_header('Content-Type', 'text/event-stream')
                        self.send_header('Content-Length', str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                    else:
                        self.send_json(200, out)
                else:
                    self.send_json(404, {'error': 'Unknown synthetic route'})
            except Exception as exc:
                self.send_json(400, {'error': {'type': type(exc).__name__, 'code': 'SYNTHETIC_GATEWAY_ERROR',
                                              'message': str(exc)}})

    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8080)
    arguments = parser.parse_args()
    serve(arguments.host, arguments.port)
