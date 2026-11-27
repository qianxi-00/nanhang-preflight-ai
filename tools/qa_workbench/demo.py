from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select

from preflight_ai.app.qa_api import create_qa_app
from preflight_ai.app.qa_worker import api_services, serve
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.sync import receive_item
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import chunks, documents, outbox, versions
from preflight_ai.platform.qa_provider import QaProvider
from preflight_ai.platform.qa_sync_ledger import receipts


TOKEN = 'local-workbench-demo'
ORIGIN = 'https://files.qa-workbench.test'
FAQ_ID = 'demo-manual'
FAQ = {'question': '在哪里查看演示手册？', 'answer': '请在资料页打开演示手册。',
       'category': '资料使用', 'keywords': ['演示手册']}
QUOTE = '核验记录由值班员签字，并在演示资料页留存。'
FILE = f'合成测试手册\n本文件为联调使用的样例。\n{QUOTE}\n'.encode()
DOCUMENT_ID = 'demo-handbook'
SUBMISSION = {'file_name': '演示核验手册.txt', 'file_url': ORIGIN + '/demo-handbook/v1.txt', 'category': '演示资料'}
EXAMPLES = {'faq': FAQ['question'], 'document': '核验记录如何留存？能导出吗？', 'unsupported': '这份资料描述了行李托运吗？'}


def answer(operation, payload, schema):
    if operation == 'faq_match':
        return schema(faq_id=None)
    if operation == 'rewrite':
        return schema(query=payload['question'])
    sleep(0.65)  # Leave a visible interval between progress and the validated answer.
    evidence = next((entry for entry in payload['evidence'] if QUOTE in entry['quote']), None)
    if evidence is None or '核验记录' not in payload['question']:
        return schema(paragraphs=[], uncovered=[])
    return schema(paragraphs=[{'text': '请由值班员签字，并在演示资料页留存核验记录。',
                              'citations': [{'chunk_id': evidence['chunk_id'], 'quote': QUOTE}]}],
                  uncovered=['核验记录能否导出'] if '导出' in payload['question'] else [])


def chunk_count():
    return select(func.count()).where(chunks.c.document_id == versions.c.document_id,
                                      chunks.c.version == versions.c.version).scalar_subquery()


def seed(kind, resource_id, content, service):
    identity = {kind + '_id': resource_id}
    for operation in ({'operation': 'create', 'version': 'v1', **content}, {'operation': 'enable', 'version': 'v2'}):
        receipt = receive_item(kind, identity | operation, service, ORIGIN)
        if receipt['result'] != 'ok':
            raise RuntimeError(f'合成数据初始化失败：{receipt}')


def last_receipt(conn, kind, resource_id):
    version = conn.scalar(select(receipts.c.version).filter_by(kind=kind, resource_id=resource_id)
                          .order_by(receipts.c.version.desc()).limit(1))
    return {kind + '_id': resource_id, 'version': f'v{version}', 'result': 'ok'}


class Demo:
    def business(self, request):
        if request.url == SUBMISSION['file_url'] and request.method == 'GET':
            return httpx.Response(200, content=FILE)
        if (request.headers.get('authorization') == 'Bearer local-workbench-provider'
                and request.url.path == '/api/v1/qa-provider/document-status' and request.method == 'POST'):
            return httpx.Response(204)
        return httpx.Response(404)

    def state(self):
        faqs = self.turns.store.current_faq() or []
        with self.engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            faq_receipt = last_receipt(conn, 'faq', FAQ_ID)
            receipt = last_receipt(conn, 'document', DOCUMENT_ID)
            head = conn.execute(select(documents).filter_by(document_id=DOCUMENT_ID)).mappings().one()
            # Processing and terminal notices coexist. Show delivery for the current parse state.
            notice = ((outbox.c.document_id == versions.c.document_id) & (outbox.c.version == versions.c.version)
                      & (outbox.c.status == versions.c.status))
            rows = conn.execute(select(versions, chunk_count().label('chunk_count'), outbox.c.attempts, outbox.c.ready_at)
                                .outerjoin(outbox, notice).where(versions.c.document_id == DOCUMENT_ID)
                                .order_by(versions.c.version.desc())).mappings().all()
        active = head['active_version']
        history = []
        for row in rows:
            availability = 'inactive' if head['enabled'] else 'disabled'
            if row['version'] == active:
                availability = 'searchable'
            callback = None
            if row['attempts'] is not None:
                callback = 'delivered' if row['ready_at'] is None else 'pending'
            history.append({'version': f'v{row["version"]}', 'file_name': row['display_name'] or row['body']['file_name'],
                            'category': row['category'], 'file_url': row['body']['file_url'], 'format': row['actual_format'],
                            'status': row['status'], 'availability': availability, 'error': row['error'],
                            'chunk_count': row['chunk_count'], 'callback': callback})
        next_number = int(receipt['version'][1:]) + 1
        return {'mode': 'demo', 'faq': {'receipt': faq_receipt, 'count': len(faqs), 'items': faqs},
                'document': {'document_id': DOCUMENT_ID, 'enabled': head['enabled'], 'deleted': head['deleted'],
                             'operation_version': receipt['version'], 'receipt': receipt,
                             'active_version': f'v{active}' if active else None,
                             'next_version': f'v{next_number}' if next_number <= 999_999_999 else None,
                             'submission': {k: history[0][k] for k in SUBMISSION}, 'versions': history},
                'examples': EXAMPLES, 'preview_url': SUBMISSION['file_url']}

    def chunk_page(self, version, page):
        number, page_size = int(version[1:]), 20
        with self.engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            total = conn.scalar(select(chunk_count()).select_from(versions)
                                .where(versions.c.document_id == DOCUMENT_ID, versions.c.version == number))
            if total is None:
                return None
            rows = conn.execute(select(chunks.c.position, chunks.c.quote, chunks.c.locator, chunks.c.embedding)
                                .where(chunks.c.document_id == DOCUMENT_ID, chunks.c.version == number)
                                .order_by(chunks.c.position).offset((page - 1) * page_size)
                                .limit(page_size)).mappings().all()
        items = [{'chunk_id': f'{DOCUMENT_ID}/{version}/{row["position"] + 1}',
                  'quote': row['quote'], 'locator': row['locator'], 'has_embedding': row['embedding'] is not None}
                 for row in rows]
        return {'version': version, 'page': page, 'page_size': page_size, 'total': total, 'items': items}


@contextmanager
def runtime():
    with TemporaryDirectory(prefix='qa-workbench-') as tmp, ThreadPoolExecutor(max_workers=1) as pool, \
            httpx.Client(transport=httpx.MockTransport((demo := Demo()).business)) as business:
        settings = Settings.model_construct(
            database_url=f'sqlite:///{(Path(tmp) / "qa.db").as_posix()}',
            qa_service_token=SecretStr(TOKEN), qa_provider_token=SecretStr('local-workbench-provider'),
            qa_provider_base_url='https://provider.qa-workbench.test', qa_file_origin=ORIGIN,
            qa_poll_seconds=0.05, qa_turn_timeout_seconds=15,
        )
        demo.turns, knowledge = api_services(settings)
        demo.engine = knowledge.store.engine
        demo.qa = create_qa_app(settings, demo.turns, knowledge)
        reader = DocReader('')
        stop = Event()
        try:
            demo.turns.store.initialize()
            knowledge.store.initialize()
            provider = QaProvider(settings, client=business)
            worker_knowledge = Knowledge(knowledge.store, provider=provider, parser=reader)
            worker_turns = Turns(demo.turns.store, knowledge=worker_knowledge, model=answer, turn_timeout_seconds=15)
            seed('faq', FAQ_ID, FAQ, demo.turns)
            demo.turns.store.complete_faq_sync()
            seed('document', DOCUMENT_ID, SUBMISSION, knowledge)
            task = pool.submit(serve, stop, turns=worker_turns, knowledge=worker_knowledge,
                               poll_seconds=settings.qa_poll_seconds)
            try:
                deadline = monotonic() + 10
                while True:
                    version = demo.state()['document']['versions'][0]
                    if version['availability'] == 'searchable' and version['callback'] == 'delivered':
                        break
                    if version['status'] == 'failed' or monotonic() >= deadline:
                        raise RuntimeError(f'合成文档初始化未完成：{version["status"]} / {version["error"]}')
                    sleep(settings.qa_poll_seconds)
                yield demo
            finally:
                stop.set()
                task.result(timeout=4)
        finally:
            reader.close()
            demo.turns.store.close()
            knowledge.store.close()
