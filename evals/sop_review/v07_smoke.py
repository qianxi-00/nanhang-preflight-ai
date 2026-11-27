"""Exercise the deployed V0.7 HTTPS API with two synthetic meetings."""

import argparse
import json
import os
import re
import ssl
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


BASE = '/api/v1/sop'
APPROVED_URL_ENV = 'SOP_REPLAY_APPROVED_URL'
_ORIGIN = re.compile(r'https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?/?')
_API_PATH = re.compile(
    rf'{BASE}/(?:meetings/start|transcripts|tasks/[A-Za-z0-9_-]+|'
    r'meetings/[A-Za-z0-9_-]+/(?:main/end|minutes/generate))'
)


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def rule(rule_id, name, stage, mode, points):
    return {
        'id': rule_id, 'name': name, 'sopStage': stage, 'itemCategory': '合成验测',
        'ruleType': 'base', 'slot': 'demo', 'riskLevel': '普通', 'coverageMode': mode,
        'recognitionPoints': [{'name': name, 'description': detail} for name, detail in points],
        'recognitionPrompt': '以明确确认已经完成为依据。问题、计划、否定都不能作为完成证据。',
        'source': 'synthetic-v07', 'schemaVersion': '1.0', 'enabled': True,
    }


def segment(phase, seq, speaker, text):
    return {'segment_id': f'{phase}-{seq}', 'seq': seq, 'speaker_id': speaker, 'text': text,
            'audio_start_ms': (seq - 1) * 5000, 'audio_end_ms': seq * 5000}


class Client:
    def __init__(self, url, ca, token, wait_seconds, *, local_synthetic=False):
        if not _ORIGIN.fullmatch(url):
            raise ValueError('Require a bare replay origin without credentials, path, query or fragment')
        origin = urlsplit(url)
        if origin.port == 0:
            raise ValueError('Invalid replay port')
        self._url = url.rstrip('/')
        handlers = [ProxyHandler({}), _RejectRedirects()]
        if local_synthetic:
            if origin.scheme != 'http' or origin.hostname not in ('127.0.0.1', '::1'):
                raise ValueError('Local synthetic mode requires a numeric loopback HTTP origin')
        else:
            approved = os.environ.get(APPROVED_URL_ENV, '').removesuffix('/')
            if origin.scheme != 'https' or self._url != approved or not ca:
                raise ValueError(f'Require HTTPS matching {APPROVED_URL_ENV} and an explicit CA bundle')
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cafile=ca)
            handlers.append(HTTPSHandler(context=context))
        self.token = token
        self.wait_seconds = wait_seconds
        self._opener = build_opener(*handlers)

    def request(self, method, path, expected, body=None, *, authorized=True):
        if path != '/healthz' and not _API_PATH.fullmatch(path):
            raise ValueError('Request path is outside the replay API')
        headers = {'Authorization': f'Bearer {self.token}'} if authorized else {}
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        request = Request(self._url + path, method=method, headers=headers, data=data)
        try:
            response = self._opener.open(request, timeout=10)
        except HTTPError as exc:
            response = exc
        with response:
            if 300 <= response.status < 400:
                raise RuntimeError(f'{method} {path} returned {response.status}; redirects are forbidden')
            value = json.load(response)
            if response.status != expected:
                raise RuntimeError(f'{method} {path} returned {response.status} {value.get("code", "")}; expected {expected}')
        return value

    def poll(self, task):
        task_id = task['task_id'] if isinstance(task, dict) else task
        deadline = time.monotonic() + self.wait_seconds
        while time.monotonic() < deadline:
            row = self.request('GET', f'{BASE}/tasks/{task_id}', 200)
            if row['status'] == 'succeeded':
                return row['result'], row['processing_duration_ms']
            if row['status'] == 'failed':
                raise RuntimeError(f'{row["kind"]} {task_id} failed with {row["error_code"]}')
            time.sleep(1)
        raise TimeoutError(f'timed out waiting for {task_id}')


def check_evidence(value, sources):
    if isinstance(value, list):
        return sum(check_evidence(item, sources) for item in value)
    if not isinstance(value, dict):
        return 0
    assert 'speaker_id' not in value and 'speaker_ref' not in value
    if {'phase', 'seq', 'segment_id', 'quote'} <= value.keys():
        source = sources[(value['phase'], value['seq'])]
        assert value['segment_id'] == source['segment_id'] and value['quote'] in source['text']
        assert value.get('audio_start_ms') == source['audio_start_ms']
        assert value.get('audio_end_ms') == source['audio_end_ms']
        return 1
    return sum(check_evidence(item, sources) for item in value.values())


def run_meeting(client, supplement_used):
    meeting_id = f'smoke-v07-{uuid4().hex[:12]}'
    duty = rule('duty', '演练岗位核对', '号位职责', 'any', [
        ('岗位已核对', '已经核对本次演练的岗位安排'), ('职责表已张贴', '已经张贴职责表'),
    ])
    checklist = rule('checklist', '演练清单复核', '安全必讲', 'all', [
        ('内容已复核', '已经复核演练清单内容'), ('清单已签字', '已经签字确认演练清单'),
    ])
    initial = {'meeting_id': meeting_id, 'rules': [duty, checklist] if supplement_used else [duty]}
    start = client.request('POST', f'{BASE}/meetings/start', 201, initial)
    assert start['ready'] and client.request('POST', f'{BASE}/meetings/start', 200, initial) == start

    main_sources = [
        segment('main', 1, 'synthetic-lead', '今天的演练岗位安排已经核对了吗？'),
        segment('main', 2, 'synthetic-crew', '是的，本次演练的岗位安排已经全部核对完毕。'),
    ]
    if supplement_used:
        main_sources.append(segment('main', 3, 'synthetic-lead', '演练清单的内容已经复核。签字尚未完成。'))
    main_body = {'meeting_id': meeting_id, 'phase': 'main', 'batch_id': 'main-b1',
                 'is_final': False, 'segments': main_sources}
    receipt = client.request('POST', f'{BASE}/transcripts', 200, main_body)
    replay = client.request('POST', f'{BASE}/transcripts', 200, main_body)
    assert receipt['ack'] == 'accepted' and replay == {**receipt, 'ack': 'duplicate'}
    end_path = f'{BASE}/meetings/{meeting_id}/main/end'
    main, main_ms = client.poll(client.request('POST', end_path, 202, {'last_seq': len(main_sources)}))
    assert main['phase_final'] and main['coverage_rate'] == (0.5 if supplement_used else 1)
    assert main['omitted_rule_ids'] == (['checklist'] if supplement_used else [])
    assert [p['status'] for p in main['rules'][0]['point_results']] == ['covered', 'uncovered']
    sources = {('main', item['seq']): item for item in main_sources}
    assert check_evidence(main, sources) > 0
    durations = {'main_ms': main_ms}

    if supplement_used:
        extra = [segment('supplement', 1, 'synthetic-lead', '补录确认：演练清单已经签字，签字确认已完成。')]
        extra.extend(segment('supplement', seq, 'synthetic-crew', '收到。') for seq in range(2, 6))
        sources.update({('supplement', item['seq']): item for item in extra})
        live_receipt = client.request('POST', f'{BASE}/transcripts', 200, {
            'meeting_id': meeting_id, 'phase': 'supplement', 'batch_id': 'supplement-b1',
            'is_final': False, 'segments': extra,
        })
        live, durations['supplement_live_ms'] = client.poll(live_receipt['review_task_id'])
        assert not live['phase_final'] and live['coverage_rate'] == 1 and live['through_seq'] == 5
        final_receipt = client.request('POST', f'{BASE}/transcripts', 200, {
            'meeting_id': meeting_id, 'phase': 'supplement', 'batch_id': 'supplement-end',
            'is_final': True, 'segments': [],
        })
        assert final_receipt['review_task_id'] != live_receipt['review_task_id']
        supplement, durations['supplement_end_ms'] = client.poll(final_receipt['review_task_id'])
        assert supplement['phase_final'] and supplement['coverage_rate'] == 1
        assert check_evidence(supplement, sources) > 0

    minutes_path = f'{BASE}/meetings/{meeting_id}/minutes/generate'
    minutes_body = {'meeting_info': {'flight_no': 'DEMO001', 'flight_date': '2026-11-25',
                                     'supplement_used': supplement_used}}
    task = client.request('POST', minutes_path, 202, minutes_body)
    result, durations['minutes_ms'] = client.poll(task)
    assert client.request('POST', minutes_path, 200, minutes_body)['task_id'] == task['task_id']
    final = result['final_sop_coverage']
    minutes = result['minutes']
    assert final['phase_scope'] == 'final' and final['coverage_rate'] == 1
    assert result['main_omitted_rule_ids'] == main['omitted_rule_ids']
    assert minutes['sections'] and bool(minutes['supplement_sections']) is supplement_used
    evidence_count = check_evidence(result, sources)
    assert evidence_count > 0
    dialogue_count = sum(block.get('source_mode') == 'dialogue' for group in minutes['sections']
                         for topic in group['topics'] for block in topic['blocks'])
    return {'meeting_id': meeting_id, 'supplement_used': supplement_used,
            'main_coverage': main['coverage_rate'], 'final_coverage': final['coverage_rate'],
            'evidence_refs': evidence_count, 'dialogues': dialogue_count, **durations}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help=f'HTTPS origin configured in {APPROVED_URL_ENV}')
    parser.add_argument('--ca', help='CA bundle required for HTTPS')
    parser.add_argument('--local-synthetic', action='store_true', help='Send synthetic meetings over loopback HTTP')
    parser.add_argument('--wait-seconds', type=int, default=660)
    parser.add_argument('--meeting', choices=('both', 'main', 'supplement'), default='both')
    args = parser.parse_args()
    token = os.environ.get('SERVICE_TOKEN')
    if not token:
        parser.error('the SERVICE_TOKEN environment variable is required')
    try:
        client = Client(args.url, args.ca, token, args.wait_seconds, local_synthetic=args.local_synthetic)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    client.request('GET', '/healthz', 200)
    client.request('GET', f'{BASE}/tasks/unauthorized-check', 401, authorized=False)
    for value in {'both': [False, True], 'main': [False], 'supplement': [True]}[args.meeting]:
        print(json.dumps(run_meeting(client, value)), flush=True)


if __name__ == '__main__':
    main()
