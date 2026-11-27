"""User entry points share one selected library and gate writes separately."""
import pytest

from preflight_ai.platform.qa_turn_store import TurnStore
from test_qa_workbench import BROWSER, workbench
from tools.qa_workbench.server import create_app


def test_local_question_titles_use_selected_library_and_can_be_empty(tmp_path):
    url = 'sqlite:///' + (tmp_path / 'qa.db').as_posix()
    store = TurnStore(url, initialize=True)
    try:
        with workbench(create_app(library_url=url)) as client:
            def titles():
                return client.get('/workbench/state', headers=BROWSER).json()['question_titles']
            assert titles() == []
            question = '何处领取绘图纸？'
            store.replace_faq(0, '"draw"', [{'faq_id':'draw', 'version':'v1', 'question':question,
                                              'answer':'请到绘图室领取。', 'category':'绘图', 'keywords':[]}])
            assert titles() == [question]
    finally:
        store.close()
    with workbench(create_app()) as client:
        state = client.get('/workbench/state', headers=BROWSER).json()
        assert state['question_titles'] == [x['question'] for x in state['faq']['items']]


def test_management_requires_a_local_library_and_explicit_directory(tmp_path):
    with pytest.raises(ValueError):
        create_app(upload_dir=tmp_path)
    with pytest.raises(ValueError):
        create_app('https://fixture.invalid', 'fixture', upload_dir=tmp_path)
    with workbench(create_app()) as client:
        endpoint = '/workbench/manage/documents'
        assert client.get(endpoint, headers=BROWSER).status_code == 404
        assert client.post(endpoint, headers={'Origin': 'https://foreign.invalid', **BROWSER}).status_code == 403
