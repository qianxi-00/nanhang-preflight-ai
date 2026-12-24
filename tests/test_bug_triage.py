"""Offline unit tests for tools.bug_triage (models, GitLab client, SSH diag, and CLI)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import types
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from tools.bug_triage import cli
from tools.bug_triage.gitlab_client import GitLabAPIError, GitLabClient
from tools.bug_triage.models import (
    BugItem,
    STANDARD_LABELS,
    assert_no_secrets,
    format_issue_description,
    format_issue_title,
    infer_module_label,
    infer_priority_label,
    should_import_bug,
    validate_label_transition,
)
from tools.bug_triage.server_diag import (
    ServerDiagError,
    collect_diagnostics,
    export_business_transcript,
    normalize_business_transcript_rows,
)


def _sample_bug(**overrides: Any) -> BugItem:
    base = {
        'bug_id': '20261211_03',
        'module': 'SOP核查',
        'severity': '严重',
        'status': '打开',
        'priority': 'P0',
        'issue_type': '算法问题',
        'description': '航前会结束后未收到SOP校验结果回调',
        'tester': '测试甲',
        'assignee': '曹科',
        'version': 'v2.0.2',
        'attachment_screenshot': 'screen_03.png',
        'attachment_audio': 'meeting_03.wav',
        'source_url': 'https://docs.qq.com/sheet/example',
        'row_number': 12,
        'screenshot_summary': '航班 CZ3128 09:10-09:30 页面一直显示校验中',
    }
    base.update(overrides)
    return BugItem.from_dict(base)


# ---------------------------------------------------------------------------
# models.py tests
# ---------------------------------------------------------------------------


def test_bug_item_roundtrip_and_chinese_aliases() -> None:
    item = BugItem.from_dict({
        '问题编号': '20261211_09',
        '所属模块': '会议纪要',
        '严重程度': '一般',
        'bug状态': '打开',
        '优先级': 'P1',
        '问题类型': '功能缺陷',
        '问题描述': '纪要缺少安全提示章节',
        '测试人员': '测试乙',
        '研发人员': '曹科',
        '行号': '18',
    })
    assert item.bug_id == '20261211_09'
    assert item.module == '会议纪要'
    assert item.row_number == 18
    roundtripped = BugItem.from_dict(item.to_dict())
    assert roundtripped == item

    with pytest.raises(ValueError, match='bug_id'):
        BugItem.from_dict({'module': 'SOP'})


@pytest.mark.parametrize(
    ('overrides', 'expected'),
    [
        ({'status': '打开', 'assignee': '曹科', 'issue_type': '功能缺陷'}, (True, 'assigned_to_caoke')),
        ({'status': '打开', 'assignee': '', 'issue_type': '前端问题'}, (True, 'unassigned')),
        ({'status': '打开', 'assignee': '王聪', 'issue_type': '算法策略'}, (True, 'algo_issue_type')),
        ({'status': '打开', 'assignee': '王聪', 'issue_type': '前端展示'}, (False, 'assigned_to_other')),
        ({'status': '已关闭', 'assignee': '曹科', 'issue_type': '算法问题'}, (False, 'not_open')),
        ({'status': '已解决', 'assignee': '', 'issue_type': '算法问题'}, (False, 'not_open')),
    ],
)
def test_should_import_bug_rules(overrides: dict[str, Any], expected: tuple[bool, str]) -> None:
    item = _sample_bug(**overrides)
    assert should_import_bug(item) == expected


def test_standard_labels_catalog_complete() -> None:
    names = [name for name, _color, _desc in STANDARD_LABELS]
    assert len(STANDARD_LABELS) == 17
    assert len(set(names)) == 17
    for _name, color, desc in STANDARD_LABELS:
        assert color.startswith('#') and len(color) == 7
        assert desc.strip()


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('P0', 'P0'),
        ('p1', 'P1'),
        ('高(P2)', 'P2'),
        ('P3', None),
        ('', None),
    ],
)
def test_infer_priority_label(raw: str, expected: str | None) -> None:
    assert infer_priority_label(raw) == expected


@pytest.mark.parametrize(
    ('module', 'desc', 'expected'),
    [
        ('会议纪要', '转写后没有生成结果', 'module:minutes'),
        ('Minutes', '', 'module:minutes'),
        ('智能问答', '', 'module:qa'),
        ('', '知识库召回为空', 'module:qa'),
        ('AI风险解读', '', 'module:risk'),
        ('测试台', '', 'module:console'),
        ('SOP核查', '', 'module:sop'),
        ('', '补录校验未触发', 'module:sop'),
        ('通用模块', 'equal value mismatch', None),
    ],
)
def test_infer_module_label(module: str, desc: str, expected: str | None) -> None:
    assert infer_module_label(module, desc) == expected


def test_validate_label_transition_happy_and_errors() -> None:
    # triage:new -> triage:env-config
    assert validate_label_transition(
        ['triage:new', 'P0', 'module:sop'],
        add_labels=['triage:env-config'],
        remove_labels=['triage:new'],
    ) == ['P0', 'module:sop', 'triage:env-config']

    # triage:new -> triage:algo-bug + fix:ready
    assert validate_label_transition(
        ['triage:new', 'P1'],
        add_labels=['triage:algo-bug', 'fix:ready'],
        remove_labels=['triage:new'],
    ) == ['P1', 'triage:algo-bug', 'fix:ready']

    # fix:ready -> fix:in-progress -> fix:mr-ready
    assert validate_label_transition(
        ['P1', 'triage:algo-bug', 'fix:ready'],
        add_labels=['fix:in-progress'],
        remove_labels=['fix:ready'],
    ) == ['P1', 'triage:algo-bug', 'fix:in-progress']

    # Error: mutually exclusive triage without explicit removal
    with pytest.raises(ValueError, match='Mutually exclusive triage'):
        validate_label_transition(
            ['triage:new', 'P0'],
            add_labels=['triage:env-config'],
            remove_labels=[],
        )

    # Error: mutually exclusive fix without explicit removal
    with pytest.raises(ValueError, match='Mutually exclusive fix'):
        validate_label_transition(
            ['triage:algo-bug', 'fix:ready'],
            add_labels=['fix:in-progress'],
            remove_labels=[],
        )

    # Error: fix:* without triage:algo-bug
    with pytest.raises(ValueError, match='require triage:algo-bug'):
        validate_label_transition(
            ['triage:env-config', 'P0'],
            add_labels=['fix:ready'],
            remove_labels=[],
        )


def test_assert_no_secrets_blocks_leaks_and_allows_clean_triage_markdown() -> None:
    clean_md = (
        '## 结论\n'
        '定性：`triage:env-config`。\n\n'
        '## 证据链\n'
        '- `nanhang-sop-v07-api-1` 返回 `401 invalid_token`。\n'
        '- `api.env` 中 `AUTH_DISABLED=false`，`SERVICE_TOKEN` 与 `api.env.bak-20261207` 不一致。\n'
        '- 请业务后端核对请求头 `Authorization: Bearer <SERVICE_TOKEN>`（或 `Bearer ***`）。\n'
    )
    assert_no_secrets(clean_md)

    leaks = [
        'Authorization: Bearer secretToken12345678',
        'PRIVATE-TOKEN: somevalue',
        'token is glpat-AbCdEf123456',
        'key sk-proj1234567890abcd',
        'dsn mysql+pymysql://preflight:S3cr3tPass@192.168.16.69:2881/db',
        'default token NH-Preflight-AI-2026 leaked',
        'SERVICE_TOKEN=MyRealSecret999',
        '-----BEGIN RSA PRIVATE KEY-----\nMIIE...',
    ]
    for sample in leaks:
        with pytest.raises(ValueError, match='Potential secret detected') as exc_info:
            assert_no_secrets(sample)
        # Error message must not echo raw secret payload
        assert 'secretToken12345678' not in str(exc_info.value)
        assert 'S3cr3tPass' not in str(exc_info.value)
        assert 'NH-Preflight-AI-2026' not in str(exc_info.value)


def test_format_issue_title_and_description() -> None:
    item = _sample_bug(description='第一行' + '非常' * 35 + '长\n第二行详情')
    title = format_issue_title(item)
    assert title.startswith('[20261211_03] [SOP核查] ')
    assert '\n' not in title
    assert title.endswith('...')
    assert len(title) <= len('[20261211_03] [SOP核查] ') + 60

    desc = format_issue_description(item)
    assert '<!-- bug-id:20261211_03 -->' in desc
    assert '| 问题编号 | 20261211_03 |' in desc
    assert '## 问题描述' in desc
    assert '## 截图要点' in desc
    assert 'CZ3128' in desc
    assert 'screen_03.png' in desc
    assert 'meeting_03.wav' in desc
    assert 'https://docs.qq.com/sheet/example' in desc


# ---------------------------------------------------------------------------
# gitlab_client.py tests
# ---------------------------------------------------------------------------


class FakeGitLabServer:
    """In-memory mock GitLab v4 REST server wired to httpx.MockTransport."""

    def __init__(self, expected_token: str = 'mock-gl-tok') -> None:
        self.expected_token = expected_token
        self.labels: dict[str, dict[str, Any]] = {}
        self.issues: list[dict[str, Any]] = []
        self.notes: dict[int, list[dict[str, Any]]] = {}
        self.merge_requests: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str]] = []
        self._next_issue_iid = 1
        self._next_note_id = 100
        self._next_mr_iid = 1

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, str(request.url.path)))
        if request.headers.get('PRIVATE-TOKEN') != self.expected_token:
            return httpx.Response(401, json={'message': '401 Unauthorized'})

        prefix = '/api/v4/projects/caoke%2Fnanhang-preflight-ai'
        raw_path = request.url.raw_path.decode('ascii').split('?', 1)[0]
        if not raw_path.startswith(prefix):
            return httpx.Response(404, json={'message': f'Unknown project path: {raw_path}'})

        subpath = raw_path[len(prefix):]
        qs = parse_qs(request.url.query.decode('utf-8'))
        body = json.loads(request.content.decode('utf-8')) if request.content else {}

        # Labels
        if subpath == '/labels' and request.method == 'GET':
            return httpx.Response(200, json=list(self.labels.values()))
        if subpath == '/labels' and request.method == 'POST':
            name = body['name']
            self.labels[name] = dict(body)
            return httpx.Response(201, json=self.labels[name])

        # Issues list/create (supports pagination via per_page/page)
        if subpath == '/issues' and request.method == 'GET':
            state = (qs.get('state') or ['all'])[0]
            label_filter = set()
            if 'labels' in qs:
                label_filter = {x.strip() for x in qs['labels'][0].split(',') if x.strip()}
            matched = []
            for issue in self.issues:
                if state != 'all' and issue['state'] != state:
                    continue
                if label_filter and not label_filter.issubset(set(issue['labels'])):
                    continue
                matched.append(issue)
            page = int((qs.get('page') or ['1'])[0])
            per_page = int((qs.get('per_page') or ['100'])[0])
            start = (page - 1) * per_page
            chunk = matched[start : start + per_page]
            headers = {'X-Next-Page': str(page + 1)} if start + per_page < len(matched) else {'X-Next-Page': ''}
            return httpx.Response(200, json=chunk, headers=headers)

        if subpath == '/issues' and request.method == 'POST':
            iid = self._next_issue_iid
            self._next_issue_iid += 1
            raw_labels = body.get('labels', '')
            labels = [x.strip() for x in raw_labels.split(',') if x.strip()] if isinstance(raw_labels, str) else list(raw_labels)
            issue = {
                'iid': iid,
                'title': body['title'],
                'description': body.get('description', ''),
                'labels': labels,
                'state': 'opened',
                'web_url': f'http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/issues/{iid}',
            }
            self.issues.append(issue)
            self.notes[iid] = []
            return httpx.Response(201, json=issue)

        # Single issue GET/PUT
        if subpath.startswith('/issues/') and subpath.count('/') == 2:
            iid = int(subpath.split('/')[2])
            issue = next((i for i in self.issues if i['iid'] == iid), None)
            if issue is None:
                return httpx.Response(404, json={'message': 'Issue not found'})
            if request.method == 'GET':
                return httpx.Response(200, json=issue)
            if request.method == 'PUT':
                if 'labels' in body:
                    raw_labels = body['labels']
                    issue['labels'] = (
                        [x.strip() for x in raw_labels.split(',') if x.strip()]
                        if isinstance(raw_labels, str)
                        else list(raw_labels)
                    )
                return httpx.Response(200, json=issue)

        # Issue notes GET/POST
        if subpath.startswith('/issues/') and subpath.endswith('/notes'):
            iid = int(subpath.split('/')[2])
            if iid not in self.notes:
                return httpx.Response(404, json={'message': 'Issue not found'})
            if request.method == 'GET':
                return httpx.Response(200, json=list(self.notes[iid]))
            if request.method == 'POST':
                note_id = self._next_note_id
                self._next_note_id += 1
                note = {'id': note_id, 'body': body['body']}
                self.notes[iid].append(note)
                return httpx.Response(201, json=note)

        # Merge requests GET/POST
        if subpath == '/merge_requests' and request.method == 'GET':
            state = (qs.get('state') or ['opened'])[0]
            src = (qs.get('source_branch') or [None])[0]
            dst = (qs.get('target_branch') or [None])[0]
            matched = [
                mr
                for mr in self.merge_requests
                if (state == 'all' or mr['state'] == state)
                and (src is None or mr['source_branch'] == src)
                and (dst is None or mr['target_branch'] == dst)
            ]
            return httpx.Response(200, json=matched)

        if subpath == '/merge_requests' and request.method == 'POST':
            iid = self._next_mr_iid
            self._next_mr_iid += 1
            mr = {
                'iid': iid,
                'source_branch': body['source_branch'],
                'target_branch': body['target_branch'],
                'title': body['title'],
                'description': body.get('description', ''),
                'state': 'opened',
                'web_url': f'http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/merge_requests/{iid}',
            }
            self.merge_requests.append(mr)
            return httpx.Response(201, json=mr)

        return httpx.Response(404, json={'message': f'Unhandled {request.method} {subpath}'})


def _make_mock_client(server: FakeGitLabServer) -> GitLabClient:
    http_client = httpx.Client(transport=httpx.MockTransport(server.handler), trust_env=False)
    return GitLabClient(
        host='http://192.168.16.90:8888',
        token=server.expected_token,
        project='caoke/nanhang-preflight-ai',
        client=http_client,
    )


def test_gitlab_client_init_guards_and_no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('GITLAB_TOKEN', raising=False)
    with pytest.raises(ValueError, match='GITLAB_TOKEN'):
        GitLabClient()

    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:7897')
    monkeypatch.setenv('GITLAB_TOKEN', 'super-secret-value-xyz')
    with GitLabClient() as client:
        assert 'super-secret-value-xyz' not in repr(client)
        assert client._client._trust_env is False  # noqa: SLF001


def test_gitlab_ensure_labels_and_upsert_idempotency() -> None:
    server = FakeGitLabServer()
    server.labels['triage:new'] = {'name': 'triage:new', 'color': '#428BCA'}
    client = _make_mock_client(server)

    res1 = client.ensure_labels()
    assert 'triage:new' in res1['existing']
    assert len(res1['created']) == 16
    assert len(server.labels) == 17

    res2 = client.ensure_labels()
    assert res2['created'] == []
    assert len(res2['existing']) == 17

    # Filter out other assignee
    other_bug = _sample_bug(bug_id='20261211_01', assignee='王聪', issue_type='前端问题')
    assert client.upsert_bug_issue(other_bug)['action'] == 'filtered'

    # Dry run does not create
    bug3 = _sample_bug(bug_id='20261211_03')
    dry = client.upsert_bug_issue(bug3, dry_run=True)
    assert dry['action'] == 'would_create'
    assert set(dry['labels']) == {'triage:new', 'P0', 'module:sop'}
    assert len(server.issues) == 0

    # Real create + idempotent second call
    created = client.upsert_bug_issue(bug3)
    assert created['action'] == 'created'
    assert created['iid'] == 1
    assert set(created['labels']) == {'triage:new', 'P0', 'module:sop'}

    skipped = client.upsert_bug_issue(bug3)
    assert skipped['action'] == 'skipped'
    assert skipped['iid'] == 1
    assert len(server.issues) == 1

    # Similar prefix bug_id does NOT collide with 20261211_03
    bug30 = _sample_bug(bug_id='20261211_030')
    created30 = client.upsert_bug_issue(bug30)
    assert created30['action'] == 'created'
    assert created30['iid'] == 2


def test_gitlab_pagination_and_comment_transition_idempotency() -> None:
    server = FakeGitLabServer()
    client = _make_mock_client(server)

    for idx in range(3):
        client.upsert_bug_issue(_sample_bug(bug_id=f'20261211_1{idx}'))

    paged = client.list_issues(state='all', per_page=2)
    assert len(paged) == 3

    # Invalid transition must fail BEFORE posting any note
    with pytest.raises(ValueError, match='Mutually exclusive triage'):
        client.post_comment_and_transition(1, '分析完成', add_labels=['triage:env-config'])
    assert server.notes[1] == []

    # Secret leak must fail BEFORE making any note
    with pytest.raises(ValueError, match='Potential secret'):
        client.post_comment_and_transition(
            1,
            'token=NH-Preflight-AI-2026',
            add_labels=['triage:env-config'],
            remove_labels=['triage:new'],
        )
    assert server.notes[1] == []

    # Valid transition with idempotency key
    r1 = client.post_comment_and_transition(
        1,
        '## 结论\n401 鉴权失败，属环境配置问题。',
        add_labels=['triage:env-config'],
        remove_labels=['triage:new'],
        idempotency_key='triage:20261211_10:v1',
    )
    assert r1['note_created'] is True
    assert r1['labels_updated'] is True
    assert 'triage:env-config' in r1['labels']
    assert 'triage:new' not in r1['labels']
    assert len(server.notes[1]) == 1

    # Re-running same idempotency key skips duplicate note AND skips redundant PUT
    r2 = client.post_comment_and_transition(
        1,
        '## 结论\n401 鉴权失败，属环境配置问题。',
        add_labels=['triage:env-config'],
        remove_labels=['triage:new'],
        idempotency_key='triage:20261211_10:v1',
    )
    assert r2['note_created'] is False
    assert r2['labels_updated'] is False
    assert len(server.notes[1]) == 1

    # Recovery case: note already exists, label reverted -> skips note but fixes label
    server.issues[0]['labels'] = ['triage:new', 'P0', 'module:sop']
    r3 = client.post_comment_and_transition(
        1,
        '## 结论\n401 鉴权失败，属环境配置问题。',
        add_labels=['triage:env-config'],
        remove_labels=['triage:new'],
        idempotency_key='triage:20261211_10:v1',
    )
    assert r3['note_created'] is False
    assert r3['labels_updated'] is True
    assert 'triage:env-config' in r3['labels']


def test_gitlab_list_ready_for_fix_sorting_and_notes() -> None:
    server = FakeGitLabServer()
    client = _make_mock_client(server)

    # Create P2, P0, P1, and env-config issues
    i_p2 = client.upsert_bug_issue(_sample_bug(bug_id='B1', priority='P2'))['iid']
    i_env = client.upsert_bug_issue(_sample_bug(bug_id='B2', priority='P0'))['iid']
    i_p0 = client.upsert_bug_issue(_sample_bug(bug_id='B3', priority='P0'))['iid']
    i_p1 = client.upsert_bug_issue(_sample_bug(bug_id='B4', priority='P1'))['iid']

    client.post_comment_and_transition(
        i_p2, 'P2 根因说明', add_labels=['triage:algo-bug', 'fix:ready'], remove_labels=['triage:new']
    )
    client.post_comment_and_transition(
        i_env, '环境问题', add_labels=['triage:env-config'], remove_labels=['triage:new']
    )
    client.post_comment_and_transition(
        i_p0, 'P0 根因说明', add_labels=['triage:algo-bug', 'fix:ready'], remove_labels=['triage:new']
    )
    client.post_comment_and_transition(
        i_p1, 'P1 根因说明', add_labels=['triage:algo-bug', 'fix:ready'], remove_labels=['triage:new']
    )

    ready = client.list_ready_for_fix()
    assert [item['iid'] for item in ready] == [i_p0, i_p1, i_p2]
    assert ready[0]['notes'][0]['body'] == 'P0 根因说明'


def test_gitlab_create_merge_request_guards_and_idempotency() -> None:
    server = FakeGitLabServer()
    client = _make_mock_client(server)

    with pytest.raises(ValueError, match='Target branch must be "dev"'):
        client.create_merge_request('agent/fix-issue-1', 'Fix', 'desc', target_branch='main')

    with pytest.raises(ValueError, match='Target branch must be "dev"'):
        client.create_merge_request('agent/fix-issue-1', 'Fix', 'desc', target_branch='prod')

    with pytest.raises(ValueError, match='Source branch must start with "agent/"'):
        client.create_merge_request('feat/fix-issue-1', 'Fix', 'desc', target_branch='dev')

    with pytest.raises(ValueError, match='Potential secret'):
        client.create_merge_request('agent/fix-issue-1', 'Fix', 'glpat-leaked12345', target_branch='dev')

    created = client.create_merge_request(
        'agent/fix-issue-7',
        'fix(sop): handle empty supplement batch',
        '最小回归修复',
        issue_iid=7,
    )
    assert created['action'] == 'created'
    assert created['iid'] == 1
    assert 'Refs #7' in server.merge_requests[0]['description']

    existing = client.create_merge_request(
        'agent/fix-issue-7',
        'fix(sop): handle empty supplement batch',
        '最小回归修复',
        issue_iid=7,
    )
    assert existing['action'] == 'existing'
    assert existing['iid'] == 1
    assert len(server.merge_requests) == 1


def test_gitlab_api_error_never_leaks_token() -> None:
    server = FakeGitLabServer(expected_token='real-token-999')
    bad_http = httpx.Client(transport=httpx.MockTransport(server.handler), trust_env=False)
    client = GitLabClient(
        host='http://192.168.16.90:8888',
        token='wrong-token-777',
        project='caoke/nanhang-preflight-ai',
        client=bad_http,
    )
    with pytest.raises(GitLabAPIError) as exc_info:
        client.ensure_labels()
    assert exc_info.value.status_code == 401
    assert 'wrong-token-777' not in str(exc_info.value)


# ---------------------------------------------------------------------------
# server_diag.py tests
# ---------------------------------------------------------------------------


def test_collect_diagnostics_ssh_invocation_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    sample_diag = {
        'window': {'start_utc': '2026-12-11T01:00:00Z', 'end_utc': '2026-12-11T02:00:00Z'},
        'api_logs': {'auth_rejected': {'count': 5, 'reasons': {'invalid_token': 5}}},
        'ingress_logs': {'client_ip_counts': {'192.168.16.89': 5}},
        'env_metadata': {'token_consistency': {'api_service_token_matches_bak_20261207': False}},
        'oceanbase': {'sop_v08_outbox': {'status_counts': {'pending': 0}}},
    }

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured['cmd'] = cmd
        captured['kwargs'] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(sample_diag), stderr='')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    res = collect_diagnostics(
        '2026-12-11T09:00:00+08:00',
        '2026-12-11T10:00:00+08:00',
        flight_no='cz3128',
        record_id=953,
    )
    assert captured['cmd'] == ['ssh', '--', '192.168.16.69', "tr -d '\\r' | bash"]
    assert captured['kwargs']['encoding'] == 'utf-8'
    assert res['api_logs']['auth_rejected']['count'] == 5

    for bad_host in ('bad;rm -rf', '-oProxyCommand=evil', '-Jjump', '-v', '.leadingdot', ''):
        with pytest.raises(ValueError, match='Invalid SSH host'):
            collect_diagnostics('2026-12-11T01:00:00Z', '2026-12-11T02:00:00Z', host=bad_host)
    with pytest.raises(ValueError, match='Invalid UTC ISO'):
        collect_diagnostics('not-a-ts', '2026-12-11T02:00:00Z')
    with pytest.raises(ValueError, match='record_id'):
        collect_diagnostics('2026-12-11T01:00:00Z', '2026-12-11T02:00:00Z', record_id=0)


def test_export_business_transcript_writes_file_and_returns_metadata_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    raw_rows = [
        {
            'text': '主会第一句敏感业务转写',
            'speaker_id': 0,
            'audio_start_ms': 0,
            'audio_end_ms': 1500,
            'audio_id': 11,
            'audio_type': 'NORMAL',
        },
        {
            'text': '补录第二句敏感业务转写',
            'speaker_id': '乘务长',
            'audio_start_ms': 2000,
            'audio_end_ms': 4200,
            'audio_id': 12,
            'audio_type': 'SUPPLEMENT',
        },
    ]

    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({'record_id': 953, 'rows': raw_rows}, ensure_ascii=True),
            stderr='',
        )

    monkeypatch.setattr(subprocess, 'run', fake_run)
    meta = export_business_transcript(953, tmp_path)
    assert captured_cmds == [['ssh', '--', '192.168.16.69', "tr -d '\\r' | bash"]]

    assert meta['record_id'] == 953
    assert meta['segment_count'] == 2
    assert meta['main_count'] == 1
    assert meta['supplement_count'] == 1
    # Metadata dict must NEVER include raw transcript text
    assert '敏感业务转写' not in json.dumps(meta, ensure_ascii=False)

    written = json.loads(Path(meta['path']).read_text(encoding='utf-8'))
    assert written['main_segments'][0]['speaker_id'] == 'Speaker0'
    assert written['supplement_segments'][0]['speaker_id'] == '乘务长'
    assert written['segments'][1]['phase'] == 'supplement'

    with pytest.raises(ValueError, match='Invalid SSH host'):
        export_business_transcript(953, tmp_path, host='-oProxyCommand=id')


def test_export_business_transcript_tightens_posix_permissions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os as _os
    from tools.bug_triage import server_diag

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({'record_id': 77, 'rows': [{'text': '转写内容'}]}, ensure_ascii=True),
            stderr='',
        )

    chmod_calls: list[tuple[Path, int]] = []
    open_modes: list[int] = []
    real_open = _os.open

    def fake_os_open(path: Any, flags: int, mode: int = 0o777) -> int:
        open_modes.append(mode)
        return real_open(path, flags, mode)

    def fake_chmod(path: Any, mode: int) -> None:
        chmod_calls.append((Path(path), mode))

    monkeypatch.setattr(subprocess, 'run', fake_run)
    monkeypatch.setattr(server_diag, '_is_posix', lambda: True)
    monkeypatch.setattr(server_diag.os, 'open', fake_os_open)
    monkeypatch.setattr(server_diag.os, 'chmod', fake_chmod)

    meta = export_business_transcript(77, tmp_path)
    out_file = Path(meta['path'])
    assert out_file.is_file()
    assert open_modes == [0o600]
    assert chmod_calls == [(out_file, 0o600)]


def test_export_business_transcript_ssh_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 255, stdout='', stderr='ssh connect timeout')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    with pytest.raises(ServerDiagError, match='exited with code 255'):
        export_business_transcript(953, tmp_path)


def test_normalize_business_transcript_skips_blank_rows() -> None:
    normalized = normalize_business_transcript_rows(
        10,
        [{'text': '   '}, {'text': '有效语句', 'audio_type': 'NORMAL', 'audio_start_ms': 10, 'audio_end_ms': 20}],
    )
    assert normalized['segment_count'] == 1
    assert normalized['main_count'] == 1
    assert normalized['supplement_count'] == 0


def test_remote_diag_scripts_compile_cleanly() -> None:
    from tools.bug_triage import server_diag

    compile(server_diag._REMOTE_COLLECT_SCRIPT, '<remote_collect>', 'exec')  # noqa: SLF001
    compile(server_diag._REMOTE_EXPORT_TRANSCRIPT_SCRIPT, '<remote_export>', 'exec')  # noqa: SLF001

    # Also compile inner OceanBase Python scripts embedded inside the remote payloads.
    for src in (server_diag._REMOTE_COLLECT_SCRIPT, server_diag._REMOTE_EXPORT_TRANSCRIPT_SCRIPT):  # noqa: SLF001
        marker = 'r"""\n'
        start = src.index(marker) + len(marker)
        end = src.index('\n"""', start)
        compile(src[start:end], '<remote_db_script>', 'exec')


def test_remote_env_metadata_falls_back_to_v08_candidate_sender_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import base64
    from tools.bug_triage import server_diag

    v07_dir = tmp_path / '.nanhang-sop-v07'
    v08_dir = tmp_path / '.nanhang-sop-v08-candidate'
    v07_dir.mkdir()
    v08_dir.mkdir()

    (v07_dir / 'api.env').write_text(
        'AUTH_DISABLED=false\nSERVICE_TOKEN=ApiSecretToken123456\n',
        encoding='utf-8',
    )
    (v07_dir / 'api.env.bak-20261207').write_text(
        'SERVICE_TOKEN=OldBackupToken999999\n',
        encoding='utf-8',
    )
    fallback_sender = v08_dir / 'sender.env'
    fallback_sender.write_text(
        'SOP_RESULT_URL=http://user:pass@192.168.16.102:8088/api/v1/sop-provider/task-results\n'
        'SOP_RESULT_ALLOW_HTTP_URLS=http://192.168.16.102:8088/api/v1/sop-provider/task-results\n'
        'SOP_RESULT_TOKEN=SenderSecretToken987654\n',
        encoding='utf-8',
    )

    # Execute only the helper definitions in _REMOTE_COLLECT_SCRIPT (before final `result = {`).
    helper_src = server_diag._REMOTE_COLLECT_SCRIPT.split('\nresult = {', 1)[0]  # noqa: SLF001
    params = {
        'start_utc': '2026-12-11T07:43:00Z',
        'end_utc': '2026-12-11T08:06:00Z',
        'flight_no': 'CZ3128',
        'record_id': 953,
        'env_dir': str(v07_dir),
        'fallback_sender_env': str(fallback_sender),
        'api_container': 'nanhang-sop-v07-api-1',
        'ingress_container': 'nanhang-sop-v07-ingress-1',
        'background_containers': [],
    }
    monkeypatch.setenv(
        'PARAMS_B64',
        base64.b64encode(json.dumps(params).encode('utf-8')).decode('ascii'),
    )
    ns: dict[str, Any] = {}
    exec(compile(helper_src, '<remote_collect_helpers>', 'exec'), ns)
    meta = ns['collect_env_metadata']()

    sender_meta = meta['files']['sender.env']
    assert sender_meta['exists'] is True
    assert sender_meta['path'] == str(fallback_sender)
    assert sender_meta['key_names'] == [
        'SOP_RESULT_ALLOW_HTTP_URLS',
        'SOP_RESULT_TOKEN',
        'SOP_RESULT_URL',
    ]
    assert meta['callback_urls']['sender.env']['SOP_RESULT_URL'] == (
        'http://192.168.16.102:8088/api/v1/sop-provider/task-results'
    )
    assert meta['token_consistency']['api_service_token_matches_bak_20261207'] is False
    assert meta['token_consistency']['sender_result_token_equals_api_service_token'] is False

    # Verify zero secrets appear anywhere in emitted metadata.
    serialized = json.dumps(meta, ensure_ascii=False)
    for secret in ('ApiSecretToken123456', 'OldBackupToken999999', 'SenderSecretToken987654', 'user:pass'):
        assert secret not in serialized
    assert_no_secrets(serialized)

    # When primary v07 sender.env exists, it takes precedence over fallback.
    primary_sender = v07_dir / 'sender.env'
    primary_sender.write_text(
        'SOP_RESULT_URL=http://192.168.16.89:18080/callback\n'
        'SOP_RESULT_TOKEN=ApiSecretToken123456\n',
        encoding='utf-8',
    )
    meta_primary = ns['collect_env_metadata']()
    assert meta_primary['files']['sender.env']['path'] == str(primary_sender)
    assert meta_primary['callback_urls']['sender.env']['SOP_RESULT_URL'] == 'http://192.168.16.89:18080/callback'
    assert meta_primary['token_consistency']['sender_result_token_equals_api_service_token'] is True


def test_collect_diagnostics_passes_fallback_sender_env_param(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64
    from tools.bug_triage import server_diag

    captured_input = ''

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal captured_input
        captured_input = kwargs['input']
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'ok': True}), stderr='')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    collect_diagnostics('2026-12-11T07:43:00Z', '2026-12-11T08:06:00Z')
    prefix = "PARAMS_B64='"
    b64 = captured_input.split(prefix, 1)[1].split("'", 1)[0]
    decoded = json.loads(base64.b64decode(b64).decode('utf-8'))
    assert decoded['fallback_sender_env'] == server_diag.FALLBACK_SENDER_ENV
    assert decoded['fallback_sender_env'] == '/data/caoke/.nanhang-sop-v08-candidate/sender.env'


# ---------------------------------------------------------------------------
# cli.py tests
# ---------------------------------------------------------------------------


def test_cli_all_subcommands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = FakeGitLabServer()

    def _patched_make_client(_args: Any) -> GitLabClient:
        return _make_mock_client(server)

    monkeypatch.setattr(cli, '_make_gitlab_client', _patched_make_client)

    # 1. labels ensure
    assert cli.main(['labels', 'ensure']) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out['created']) == 17

    # 2. sync (dry-run + real)
    bugs_file = tmp_path / 'bugs.json'
    bugs_file.write_text(
        json.dumps(
            [
                _sample_bug(bug_id='20261211_03').to_dict(),
                _sample_bug(bug_id='20261211_01', assignee='王聪', issue_type='前端问题').to_dict(),
            ],
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    assert cli.main(['sync', '--input', str(bugs_file), '--dry-run']) == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry['dry_run'] is True
    assert out_dry['would_create'] == 1
    assert out_dry['filtered'] == 1

    assert cli.main(['sync', '--input', str(bugs_file)]) == 0
    out_sync = json.loads(capsys.readouterr().out)
    assert out_sync['created'] == 1
    assert out_sync['filtered'] == 1

    # 3. comment (--file) -> move to algo-bug + fix:ready
    comment_md = tmp_path / 'triage.md'
    comment_md.write_text('## 结论\n确认算法缺陷，待修复。', encoding='utf-8')
    assert cli.main([
        'comment',
        '--iid', '1',
        '--file', str(comment_md),
        '--add-labels', 'triage:algo-bug,fix:ready',
        '--remove-labels', 'triage:new',
        '--idempotency-key', 'run-1',
    ]) == 0
    out_comment = json.loads(capsys.readouterr().out)
    assert out_comment['note_created'] is True
    assert 'fix:ready' in out_comment['labels']

    # 4. list-ready
    assert cli.main(['list-ready']) == 0
    out_ready = json.loads(capsys.readouterr().out)
    assert out_ready['count'] == 1
    assert out_ready['issues'][0]['iid'] == 1

    # 5. create-mr (valid + invalid target error)
    mr_desc = tmp_path / 'mr.md'
    mr_desc.write_text('修复说明与测试结果', encoding='utf-8')
    assert cli.main([
        'create-mr',
        '--iid', '1',
        '--source-branch', 'agent/fix-issue-1',
        '--title', 'fix(sop): regression fix',
        '--description-file', str(mr_desc),
        '--target-branch', 'dev',
    ]) == 0
    out_mr = json.loads(capsys.readouterr().out)
    assert out_mr['action'] == 'created'
    assert out_mr['iid'] == 1

    assert cli.main([
        'create-mr',
        '--iid', '1',
        '--source-branch', 'agent/fix-issue-1',
        '--title', 'bad mr',
        '--description', 'should fail',
        '--target-branch', 'main',
    ]) == 1
    err_mr = json.loads(capsys.readouterr().err)
    assert err_mr['error'] == 'ValueError'

    # 6. diag (mocked collect_diagnostics)
    monkeypatch.setattr(
        cli,
        'collect_diagnostics',
        lambda start, end, **_kw: {'window': {'start_utc': start, 'end_utc': end}, 'ok': True},
    )
    diag_out = tmp_path / 'diag.json'
    assert cli.main([
        'diag',
        '--start', '2026-12-11T01:00:00Z',
        '--end', '2026-12-11T02:00:00Z',
        '--flight-no', 'CZ3128',
        '--record-id', '953',
        '--out', str(diag_out),
    ]) == 0
    out_diag = json.loads(capsys.readouterr().out)
    assert out_diag['ok'] is True
    assert diag_out.is_file()

    # 7. export-transcript (mocked)
    monkeypatch.setattr(
        cli,
        'export_business_transcript',
        lambda record_id, out_dir, **_kw: {
            'path': str(Path(out_dir) / f'record-{record_id}-transcript.json'),
            'record_id': record_id,
            'segment_count': 42,
            'main_count': 30,
            'supplement_count': 12,
        },
    )
    assert cli.main(['export-transcript', '--record-id', '953', '--out-dir', str(tmp_path)]) == 0
    out_exp = json.loads(capsys.readouterr().out)
    assert out_exp['segment_count'] == 42

    # 8. asr-transcribe (lazy import mocked via sys.modules)
    audio_file = tmp_path / 'sample.wav'
    audio_file.write_bytes(b'RIFFdemo')

    fake_asr_mod = types.ModuleType('tools.test_console.asr_client')

    def _fake_transcribe(
        base_url: str,
        audio_path: Path,
        *,
        hotword_id: str = '',
        timeout_seconds: float = 600.0,
    ) -> dict[str, Any]:
        assert base_url == 'http://192.168.16.105:18080'
        assert audio_path == audio_file
        assert hotword_id == 'hw-1'
        assert timeout_seconds == 120.0
        return {
            'task_id': 77,
            'status': 'succeeded',
            'format': 'yuyi_asr',
            'count': 1,
            'audio_duration': 12.5,
            'segments': [{'segment_id': 'seg-0001', 'seq': 1, 'text': '机密语音内容不应打印', 'speaker_id': 'Speaker0'}],
            'transcript_text': '[00:00:00.00-00:00:02.00] Speaker0: 机密语音内容不应打印',
        }

    fake_asr_mod.transcribe_audio_file_sync = _fake_transcribe  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'tools.test_console.asr_client', fake_asr_mod)

    asr_out_dir = tmp_path / 'asr_out'
    assert cli.main([
        'asr-transcribe',
        '--audio', str(audio_file),
        '--asr-url', 'http://192.168.16.105:18080',
        '--hotword-id', 'hw-1',
        '--timeout', '120',
        '--out-dir', str(asr_out_dir),
    ]) == 0
    raw_stdout = capsys.readouterr().out
    assert '机密语音内容不应打印' not in raw_stdout
    out_asr = json.loads(raw_stdout)
    assert out_asr['task_id'] == 77
    assert out_asr['count'] == 1
    assert Path(out_asr['path']).is_file()
