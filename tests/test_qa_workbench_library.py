import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from preflight_ai.platform.qa_index_store import chunks, documents, metadata, versions
from tools.qa_workbench.server import create_app
from test_qa_knowledge import index  # isolated SQLite file or transient PostgreSQL schema


BROWSER = {'X-QA-Workbench': '1'}
LIBRARY = '/workbench/library'
CHUNKS = LIBRARY + '/chunks'


def browser(app):
    return TestClient(app, base_url='http://127.0.0.1')


@pytest.fixture
def library_db(index):
    engine = create_engine(index)
    metadata.create_all(engine)
    with engine.begin() as conn:
        for key, latest, enabled, deleted in [('a', 1, False, False), ('b', 3, True, False), ('c', 1, False, True)]:
            conn.execute(documents.insert().values(document_id=key, latest_version=latest, active_version=1 if enabled else None,
                                                   enabled=enabled, deleted=deleted, disabled_through=0))
            for number in sorted({1, latest}):
                conn.execute(versions.insert().values(
                    document_id=key, version=number, body={'file_name': 'original.txt', 'file_url': 'https://fixture.invalid/private'},
                    display_name='renamed.txt' if key == 'a' else None, category='合成资料',
                    status='pending' if number == 3 else 'completed', queued_at=0))
                if number == 1:
                    conn.execute(chunks.insert(), [
                        {'document_id': key, 'version': number, 'position': i, 'quote': f'synthetic {key} {i}',
                         'locator': {'format': 'txt', 'start_line': i + 1, 'end_line': i + 1}, 'terms': 'fixture'}
                        for i in range(21)])
    engine.dispose()
    return index


def test_lists_only_current_non_deleted_metadata_including_disabled_and_pending(library_db):
    with browser(create_app(library_url=library_db)) as client:
        state = client.get('/workbench/state', headers=BROWSER).json()
        assert state['library'] is True and state['mode'] == 'demo'
        response = client.get(LIBRARY, headers=BROWSER)
        assert response.status_code == 200
        assert response.json() == {'documents': [
            {'document_id': 'a', 'version': 'v1', 'file_name': 'renamed.txt', 'category': '合成资料',
             'status': 'completed', 'enabled': False, 'chunk_count': 21},
            {'document_id': 'b', 'version': 'v3', 'file_name': 'original.txt', 'category': '合成资料',
             'status': 'pending', 'enabled': True, 'chunk_count': 0}]}


@pytest.mark.parametrize('url', [
    'postgresql://synthetic-reader@external.invalid/qa',
    'postgresql+psycopg://reader@localhost/qa?hostaddr=192.0.2.1',
    'postgresql://localhost/qa?options=-csearch_path%3Dpublic%20-cwork_mem%3D1024',
    'postgresql://localhost/qa?options=-csearch_path%3Dpublic&options=-csearch_path%3Dother',
    'sqlite://remote.invalid/share/index.db', 'sqlite://///remote.invalid/share/index.db',
    'sqlite:///file:fixture?mode=memory', 'sqlite:///:memory:', 'sqlite+unknown:///fixture',
])
def test_config_refuses_nonlocal_or_overridable_connections_without_echoing_url(url):
    with pytest.raises(ValueError) as error:
        create_app(library_url=url)
    assert url not in str(error.value) and 'synthetic' not in str(error.value)


def test_cannot_combine_private_library_and_upstream(library_db):
    with pytest.raises(ValueError):
        create_app('https://fixture.invalid', 'synthetic', library_url=library_db)


def test_both_data_routes_require_local_browser_headers_and_configuration():
    with browser(create_app()) as client:
        assert 'library' not in client.get('/workbench/state', headers=BROWSER).json()
        for path in (LIBRARY, CHUNKS):
            assert client.get(path).status_code == 403
            assert client.get(path, headers=BROWSER | {'Origin': 'https://foreign.invalid'}).status_code == 403
            assert client.get(path, headers=BROWSER | {'Host': 'foreign.invalid'}).status_code == 400
            assert client.get(path, headers=BROWSER, params={'document_id': 'a', 'version': 'v1'}).status_code == 404


def test_accepts_loopback_postgres_and_single_schema_without_startup_connection():
    for url in ('postgresql://localhost/fixture', 'postgresql+psycopg://[::1]:5432/fixture?options=-csearch_path%3Dtest_qa'):
        with browser(create_app(library_url=url)) as client:
            assert client.get('/workbench/state', headers=BROWSER).json()['library'] is True


@pytest.mark.parametrize('writable', [False, True])
@pytest.mark.parametrize('port', [None, 5544])
def test_workbench_postgres_port_cannot_be_redirected_by_environment(monkeypatch, writable, port):
    from tools.qa_workbench.library import read_engine
    from tools.qa_workbench.uploads import _write_engine

    monkeypatch.setenv('PGPORT', '9999')
    suffix = f':{port}' if port else ''
    engine = (_write_engine if writable else read_engine)(
        f'postgresql://localhost{suffix}/fixture?options=-csearch_path%3Dqa_workbench_test')
    try:
        assert engine.url.port == (port or 5432)
    finally:
        engine.dispose()


def test_db_read_error_is_sanitized_and_does_not_initialize_or_create_database(tmp_path):
    path = tmp_path / 'private-location.db'
    for existing in (False, True):
        if existing:
            path.touch()
        with browser(create_app(library_url='sqlite:///' + path.as_posix())) as client:
            result = client.get(LIBRARY, headers=BROWSER)
            assert result.status_code == 503
            assert path.name not in result.text and 'SELECT' not in result.text
        assert path.exists() == existing
        if existing:
            assert path.read_bytes() == b''


def test_paginated_chunks_show_only_the_requested_current_document_and_version(library_db):
    def chunk(i):
        return {'chunk_id': f'a/v1/{i}', 'quote': f'synthetic a {i - 1}',
                'locator': {'format': 'txt', 'start_line': i, 'end_line': i}}

    with browser(create_app(library_url=library_db)) as client:
        def get(key='a', version='v1', page=1):
            return client.get(CHUNKS, headers=BROWSER,
                              params={'document_id': key, 'version': version, 'page': page})

        for page, expected in [(1, list(range(1, 21))), (2, [21]), (3, [])]:
            response = get(page=page)
            assert response.status_code == 200
            assert response.json() == {'items': [chunk(i) for i in expected], 'total': 21, 'page': page, 'page_size': 20}
        assert get('b', 'v3').json() == {'items': [], 'total': 0, 'page': 1, 'page_size': 20}
        # While the replacement v3 is pending, answers can still cite the active v1.
        active = get('b', 'v1')
        assert active.status_code == 200 and active.json()['items'][0]['chunk_id'] == 'b/v1/1'
        assert get('b', 'v2').status_code == 404
        for key in ('c', 'absent'):
            assert get(key).status_code == 404
        assert get(version='1').status_code == get(page=0).status_code == 422
        for path in (LIBRARY, CHUNKS):
            assert client.get(path).status_code == 403
            assert client.post(path, headers=BROWSER).status_code == 405


def test_library_page_and_module_are_static_and_available_without_configuration():
    with browser(create_app()) as client:
        page = client.get('/library')
        assert page.status_code == 200 and page.headers['content-type'].startswith('text/html')
        assert '/assets/library.mjs' in page.text
        module = client.get('/assets/library.mjs')
        assert module.status_code == 200 and module.headers['content-type'].startswith('text/javascript')


def test_cli_uses_server_only_library_environment(monkeypatch, library_db):
    from tools.qa_workbench import __main__ as cli

    def serve(app, **kwargs):
        with browser(app) as client:
            assert client.get(LIBRARY, headers=BROWSER).status_code == 200

    monkeypatch.setattr(cli.uvicorn, 'run', serve)
    monkeypatch.setattr('sys.argv', ['qa_workbench'])
    monkeypatch.setenv('QA_SERVICE_TOKEN', 'fixture')
    monkeypatch.setenv('QA_WORKBENCH_LIBRARY_URL', library_db)
    cli.main()
