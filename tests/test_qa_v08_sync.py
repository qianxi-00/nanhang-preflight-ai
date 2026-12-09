from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from preflight_ai.app.qa_worker import api_services
from preflight_ai.app.v07_api import create_app
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_turn_store import faq_snapshots


@pytest.fixture
def api(tmp_path):
    settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "sync.db"}', qa_enabled=True,
                        qa_service_token='sync-api', qa_provider_token='sync-provider', qa_file_origin='https://file.example')
    turns, knowledge = api_services(settings)
    turns.store.initialize()
    knowledge.store.initialize()
    turns.store.complete_faq_sync()  # The business has confirmed an empty initial inventory.
    try:
        with TestClient(create_app(settings, qa=(turns, knowledge)), headers={'Authorization': 'Bearer sync-api'}) as client:
            yield client
    finally:
        turns.store.close()
        knowledge.store.close()


def test_batch_validation_is_per_item_and_invalid_envelopes_are_http_errors(api):
    path = '/api/v1/qa/sync/documents'
    doc = {'document_id': 'brief', 'operation': 'create', 'version': 'v1', 'file_url': 'https://file.example/1',
           'file_name': 'brief.txt', 'category': '演示'}
    for body in ({}, {'items': []}, {'items': [doc], 'extra': True}):
        assert api.post(path, json=body).status_code == 422
    response = api.post(path, json={'items': [None, doc | {'operation': 'unknown'}, doc | {'category': '  '},
                                              doc | {'file_url': 'https://other.example/x'}, doc | {'sha256': 'a' * 64}, doc]})
    assert response.status_code == 200
    results = response.json()['items']
    assert [r['result'] for r in results] == ['error'] * 5 + ['ok']
    assert set(results[0]) == {'result', 'message'}
    assert set(results[1]) == {'document_id', 'version', 'result', 'message'}
    assert results[-1] == {'document_id': 'brief', 'version': 'v1', 'result': 'ok'}


def test_faq_receipts_serialize_retries_and_survive_delete(api):
    path = '/api/v1/qa/sync/faqs'
    faq = {'faq_id': 'a', 'version': 'v1', 'operation': 'create', 'question': '演示？', 'answer': '原答案'}
    def send(item):
        response = api.post(path, json={'items': [item]})
        assert response.status_code == 200
        return response.json()['items'][0]
    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(send, [faq, faq]))
    assert results == [{'faq_id': 'a', 'version': 'v1', 'result': 'ok'}] * 2
    state = {'faq_id': 'a', 'operation': 'enable', 'version': 'v3'}
    assert send(state) == {'faq_id': 'a', 'version': 'v3', 'result': 'retry', 'expected_version': 'v2'}
    assert send(faq | {'answer': '冲突'})['result'] == 'error'
    assert send(state | {'version': 'v2'})['result'] == 'ok'
    assert send(state | {'operation': 'delete'})['result'] == 'ok'
    assert send(faq) == results[0]
    assert send(state | {'version': 'v4'})['result'] == 'error'
    assert api.post('/api/v1/qa/suggestions', json={'query': '演示'}).json() == {'items': []}


def test_accepted_receipt_survives_file_origin_change_and_invalid_item_cannot_block_disable(tmp_path):
    settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "rotation.db"}', qa_enabled=True,
                        qa_service_token='sync-api', qa_provider_token='sync-provider', qa_file_origin='https://file.example')
    turns, knowledge = api_services(settings)
    turns.store.initialize()
    knowledge.store.initialize()
    path = '/api/v1/qa/sync/documents'
    doc = {'document_id': 'brief', 'operation': 'create', 'version': 'v1', 'file_url': 'https://file.example/a',
           'file_name': 'brief.txt', 'category': '演示'}
    try:
        with TestClient(create_app(settings, qa=(turns, knowledge)), headers={'Authorization': 'Bearer sync-api'}) as client:
            def send(*items):
                response = client.post(path, json={'items': items})
                assert response.status_code == 200, response.text
                return [r['result'] for r in response.json()['items']]
            assert send(doc, {'document_id': 'brief', 'version': 'v2', 'operation': 'enable'}) == ['ok', 'ok']
            settings.qa_file_origin = 'https://new.example'
            assert send(doc, doc | {'category': '其他'}, doc | {'document_id': 'other'}) == ['ok', 'error', 'error']
            settings.qa_file_origin = ''
            assert send({'operation': 'create'}, {'document_id': 'brief', 'version': 'v3', 'operation': 'disable'}) == ['error', 'ok']
            assert send(doc) == ['ok']
            assert client.post(path, json={'items': [doc | {'document_id': 'other'}]}).status_code == 503
    finally:
        turns.store.close()
        knowledge.store.close()


def test_sync_accepts_recommended_chinese_batch_and_rejects_oversize_before_writes(api):
    item = {'operation': 'create', 'version': 'v1', 'question': '演示？', 'answer': '答' * 100}
    batch = {'items': [dict(item, faq_id=f'faq-{i}') for i in range(100)]}
    path = '/api/v1/qa/sync/faqs'
    received = api.post(path, json=batch)
    assert received.status_code == 200 and all(r['result'] == 'ok' for r in received.json()['items'])
    # Padding a valid envelope keeps request validation independent of the byte threshold.
    boundary = b'{"items":[null]}'.ljust(1_048_576)
    assert api.post(path, content=boundary).status_code == 200
    over = api.post(path, content=boundary + b' ')
    assert over.status_code == 422 and over.json()['code'] == 'INVALID_REQUEST'
    assert '1048576' in over.json()['message']


def test_faq_batch_publishes_once_and_keeps_only_referenced_snapshots(tmp_path):
    settings = Settings(_env_file=None, database_url=f'sqlite:///{tmp_path / "faq.db"}', qa_enabled=True,
                        qa_service_token='sync-api', qa_provider_token='sync-provider', qa_file_origin='https://file.example')
    turns, knowledge = api_services(settings)
    turns.store.initialize()
    knowledge.store.initialize()
    turns.store.complete_faq_sync()
    empty = turns.store.faq_head()[0]

    def stored():
        with turns.store.engine.connect() as conn:
            return set(conn.scalars(select(faq_snapshots.c.etag)))

    def change(i, operation, version, **fields):
        return dict(faq_id=f'faq-{i}', operation=operation, version=version, **fields)

    try:
        with TestClient(create_app(settings, qa=(turns, knowledge)), headers={'Authorization': 'Bearer sync-api'}) as api:
            def push(*items):
                response = api.post('/api/v1/qa/sync/faqs', json={'items': list(items)})
                assert [r['result'] for r in response.json()['items']] == ['ok'] * len(items)
                return turns.store.faq_head()[0]

            first = push(*[change(i, 'create', 'v1', question=f'合成问题{i}？', answer='合成答案。') for i in range(3)],
                         *[change(i, 'enable', 'v2') for i in range(3)])
            # One publish for the whole batch: the snapshot it replaced is still the previous one.
            assert stored() == {empty, first}
            items = turns.store.current_faq()
            assert [item['faq_id'] for item in items] == ['faq-0', 'faq-1', 'faq-2']
            assert turns.store.current_faq() is items
            assert len(api.post('/api/v1/qa/suggestions', json={'query': '合成问题'}).json()['items']) == 3

            turns.submit({'session_id': 'c2dabdf0-42fb-4e77-8edf-31100da5d800', 'request_id': 'pins-first',
                          'question': '合成问题？'})
            second = push(change(0, 'disable', 'v3'))
            # Keeps unfinished-turn-pinned snapshot plus latest N=5 recent snapshots.
            assert {first, second} <= stored() and len(stored()) <= 5
            assert [item['faq_id'] for item in turns.store.current_faq()] == ['faq-1', 'faq-2']
            third = push(change(1, 'disable', 'v3'))
            assert {first, second, third} <= stored()
            # Push 4 more distinct snapshots to verify GC trims beyond latest 5 while keeping unfinished-turn `first`.
            v = 3
            recent_etags = []
            for _ in range(4):
                recent_etags.append(push(change(2, 'update', f'v{v}', question=f'更新问题{v}？', answer=f'答{v}')))
                v += 1
            after_gc = stored()
            assert first in after_gc  # Still pinned by unfinished turn!
            assert empty not in after_gc  # Evicted once older than latest 5 and unreferenced!
            assert second not in after_gc
            assert set(recent_etags) <= after_gc
            # Emptying inventory produces the original empty ETag again.
            assert push(change(2, 'disable', f'v{v}')) == empty
            assert first in stored() and empty in stored()
            assert turns.store.current_faq() == []
    finally:
        turns.store.close()
        knowledge.store.close()


def test_document_sync_supports_multi_origin_allowlist_and_rejects_unlisted_or_bad_config(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite:///{tmp_path / "multi_origin.db"}',
        qa_enabled=True,
        qa_service_token='sync-api',
        qa_provider_token='sync-provider',
        qa_file_origin='http://192.168.16.102:8088,http://test-console:18118',
    )
    turns, knowledge = api_services(settings)
    turns.store.initialize()
    knowledge.store.initialize()
    path = '/api/v1/qa/sync/documents'
    try:
        with TestClient(create_app(settings, qa=(turns, knowledge)), headers={'Authorization': 'Bearer sync-api'}) as client:
            batch = {
                'items': [
                    {
                        'document_id': 'doc-biz',
                        'operation': 'create',
                        'version': 'v1',
                        'file_url': 'http://192.168.16.102:8088/manuals/a.pdf',
                        'file_name': 'a.pdf',
                        'category': '手册',
                    },
                    {
                        'document_id': 'doc-console',
                        'operation': 'create',
                        'version': 'v1',
                        'file_url': 'http://test-console:18118/files/b.docx',
                        'file_name': 'b.docx',
                        'category': '手册',
                    },
                    {
                        'document_id': 'doc-ssrf',
                        'operation': 'create',
                        'version': 'v1',
                        'file_url': 'http://169.254.169.254/secret.txt',
                        'file_name': 'secret.txt',
                        'category': '手册',
                    },
                    {
                        'document_id': 'doc-wrong-port',
                        'operation': 'create',
                        'version': 'v1',
                        'file_url': 'http://test-console:18119/files/c.txt',
                        'file_name': 'c.txt',
                        'category': '手册',
                    },
                ]
            }
            resp = client.post(path, json=batch)
            assert resp.status_code == 200
            results = resp.json()['items']
            assert [r['result'] for r in results] == ['ok', 'ok', 'error', 'error']

            # Misconfigured allowlist (e.g., wildcard or trailing comma) fails closed as 503.
            for bad_origin in (
                'http://192.168.16.102:8088,http://*.example',
                'http://192.168.16.102:8088,',
                'http://192.168.16.102:8088/path,http://test-console:18118',
            ):
                settings.qa_file_origin = bad_origin
                bad_resp = client.post(path, json={'items': [{
                    'document_id': 'doc-bad-cfg',
                    'operation': 'create',
                    'version': 'v1',
                    'file_url': 'http://192.168.16.102:8088/manuals/d.pdf',
                    'file_name': 'd.pdf',
                    'category': '手册',
                }]})
                assert bad_resp.status_code == 503
    finally:
        turns.store.close()
        knowledge.store.close()
