"""Domain models, triage label state machine, formatting, and secret guards."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
import re
from typing import Any

STANDARD_LABELS: tuple[tuple[str, str, str], ...] = (
    # Triage (mutually exclusive)
    ('triage:new', '#428BCA', '刚从在线文档搬入，尚未排查'),
    ('triage:algo-bug', '#D9534F', '已确认为算法代码/提示词/策略缺陷'),
    ('triage:env-config', '#F0AD4E', '测试环境配置/鉴权/回调/部署问题'),
    ('triage:non-algo', '#7F8C8D', '已确认属前端/业务后端/ASR/数据侧问题'),
    ('triage:cannot-repro', '#9B59B6', '信息不足或按条件无法复现'),
    # Fix (mutually exclusive; requires triage:algo-bug)
    ('fix:ready', '#1AAA55', '根因与修复方向已写入评论，可供下游 Fix Agent 认领'),
    ('fix:in-progress', '#1F75CB', '已有 Agent 认领处理中'),
    ('fix:mr-ready', '#2ECC71', '已提交指向 dev 的 MR 且自动化测试全绿，待人工 Review'),
    ('fix:verified', '#009966', '已合并且测试环境复测通过'),
    # Priority
    ('P0', '#CC0033', '最高优先级 P0'),
    ('P1', '#E67E22', '高优先级 P1'),
    ('P2', '#3498DB', '常规优先级 P2'),
    # Module
    ('module:sop', '#5843AD', 'SOP 核查/补录/转写模块'),
    ('module:minutes', '#5843AD', '会议纪要模块'),
    ('module:qa', '#5843AD', '智能问答/知识库模块'),
    ('module:risk', '#5843AD', 'AI 风险解读模块'),
    ('module:console', '#5843AD', '统一测试控制台模块'),
)

_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    'bug_id': ('bug_id', '问题编号', '编号', 'id'),
    'module': ('module', '所属模块', '系统模块', '模块'),
    'severity': ('severity', '严重程度', '严重级别'),
    'status': ('status', 'bug状态', 'Bug状态', '状态'),
    'priority': ('priority', '优先级'),
    'issue_type': ('issue_type', '问题类型', '类型'),
    'description': ('description', '问题描述', '描述'),
    'tester': ('tester', '测试人员', '提出人'),
    'assignee': ('assignee', '研发人员', '指派给', '处理人'),
    'version': ('version', '发现版本', '版本'),
    'attachment_screenshot': ('attachment_screenshot', '截图', '附件截图', '截图附件'),
    'attachment_audio': ('attachment_audio', '音频', '附件音频', '音频附件'),
    'dev_opinion': ('dev_opinion', '研发意见', '开发意见'),
    'verification': ('verification', '验证情况', '复测情况'),
    'remark': ('remark', '备注'),
    'source_url': ('source_url', '来源链接', '来源文档'),
    'row_number': ('row_number', '行号'),
    'screenshot_summary': ('screenshot_summary', '截图要点', '截图摘要'),
}

_PRIORITY_RE = re.compile(r'P([012])')
_MINUTES_RE = re.compile(r'\bminutes?\b')
_QA_RE = re.compile(r'\bqa\b')
_RISK_RE = re.compile(r'\brisk\b')
_CONSOLE_RE = re.compile(r'\bconsole\b')
_SOP_RE = re.compile(r'\bsop\b')

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        'bearer_token',
        re.compile(
            r'Bearer\s+(?!<[^>]+>|\*{3,}|REDACTED\b|YOUR_[A-Z0-9_]+|REPLACE_[A-Z0-9_]+)'
            r'[A-Za-z0-9._\-+/=]{8,}',
            re.IGNORECASE,
        ),
    ),
    ('private_token_header', re.compile(r'PRIVATE-TOKEN', re.IGNORECASE)),
    ('gitlab_pat', re.compile(r'glpat-[A-Za-z0-9_\-]{4,}')),
    ('api_secret_key', re.compile(r'\bsk-[A-Za-z0-9_\-]{8,}')),
    ('github_token', re.compile(r'\bgh[pousr]_[A-Za-z0-9]{16,}')),
    ('private_key_block', re.compile(r'-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+)?PRIVATE KEY-----')),
    (
        'database_dsn_credentials',
        re.compile(
            r'(?:mysql(?:\+pymysql)?|postgres(?:ql)?(?:\+psycopg)?|redis)://[^/\s:@]+:[^/\s@]+@',
            re.IGNORECASE,
        ),
    ),
    ('known_service_token', re.compile(r'NH-Preflight-AI-2026')),
    (
        'secret_env_assignment',
        re.compile(
            r'\b(?:GITLAB_TOKEN|SERVICE_TOKEN|SOP_RESULT_TOKEN|HIAGENT_API_KEY|'
            r'OPENAI_API_KEY|DB_PASSWORD|MYSQL_PASSWORD|POSTGRES_PASSWORD)'
            r'\s*=\s*(?!<[^>]+>|\*{3,}|REDACTED\b|YOUR_|REPLACE_|true\b|false\b)\S{6,}',
            re.IGNORECASE,
        ),
    ),
)


def _clean_str(value: Any) -> str:
    if value is None:
        return ''
    return str(value).strip()


def _pick(mapping: dict[str, Any], field: str) -> Any:
    for key in _FIELD_ALIASES[field]:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


@dataclass
class BugItem:
    """Single row normalized from the Tencent Docs bug tracking sheet."""

    bug_id: str
    module: str
    severity: str
    status: str
    priority: str
    issue_type: str
    description: str
    tester: str
    assignee: str
    version: str = ''
    attachment_screenshot: str = ''
    attachment_audio: str = ''
    dev_opinion: str = ''
    verification: str = ''
    remark: str = ''
    source_url: str = ''
    row_number: int | None = None
    screenshot_summary: str = ''

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BugItem:
        if not isinstance(data, dict):
            raise ValueError('BugItem data must be a mapping')
        bug_id = _clean_str(_pick(data, 'bug_id'))
        if not bug_id:
            raise ValueError('bug_id is required')

        raw_row = _pick(data, 'row_number')
        row_number: int | None
        if raw_row is None or str(raw_row).strip() == '':
            row_number = None
        else:
            row_number = int(raw_row)

        return cls(
            bug_id=bug_id,
            module=_clean_str(_pick(data, 'module')),
            severity=_clean_str(_pick(data, 'severity')),
            status=_clean_str(_pick(data, 'status')),
            priority=_clean_str(_pick(data, 'priority')),
            issue_type=_clean_str(_pick(data, 'issue_type')),
            description=_clean_str(_pick(data, 'description')),
            tester=_clean_str(_pick(data, 'tester')),
            assignee=_clean_str(_pick(data, 'assignee')),
            version=_clean_str(_pick(data, 'version')),
            attachment_screenshot=_clean_str(_pick(data, 'attachment_screenshot')),
            attachment_audio=_clean_str(_pick(data, 'attachment_audio')),
            dev_opinion=_clean_str(_pick(data, 'dev_opinion')),
            verification=_clean_str(_pick(data, 'verification')),
            remark=_clean_str(_pick(data, 'remark')),
            source_url=_clean_str(_pick(data, 'source_url')),
            row_number=row_number,
            screenshot_summary=_clean_str(_pick(data, 'screenshot_summary')),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def should_import_bug(item: BugItem) -> tuple[bool, str]:
    """Decide whether a sheet bug row should be synced into GitLab Issues."""
    if item.status.strip() != '打开':
        return False, 'not_open'
    assignee = item.assignee.strip()
    if assignee == '曹科':
        return True, 'assigned_to_caoke'
    if assignee == '':
        return True, 'unassigned'
    if '算法' in item.issue_type:
        return True, 'algo_issue_type'
    return False, 'assigned_to_other'


def infer_priority_label(priority: str) -> str | None:
    """Infer standard priority label (`P0`/`P1`/`P2`) from sheet text."""
    text = (priority or '').strip().upper()
    if not text:
        return None
    match = _PRIORITY_RE.search(text)
    if not match:
        return None
    return f'P{match.group(1)}'


def _match_module_text(text: str) -> str | None:
    cleaned = (text or '').strip()
    if not cleaned:
        return None
    low = cleaned.lower()
    if '纪要' in cleaned or _MINUTES_RE.search(low):
        return 'module:minutes'
    if '问答' in cleaned or '知识库' in cleaned or _QA_RE.search(low):
        return 'module:qa'
    if '风险' in cleaned or _RISK_RE.search(low):
        return 'module:risk'
    if '控制台' in cleaned or '测试台' in cleaned or _CONSOLE_RE.search(low):
        return 'module:console'
    if (
        '补录' in cleaned
        or '校验' in cleaned
        or '核查' in cleaned
        or '转写' in cleaned
        or _SOP_RE.search(low)
    ):
        return 'module:sop'
    return None


def infer_module_label(module: str, description: str = '') -> str | None:
    """Infer standard `module:*` label, prioritizing explicit module text over description."""
    return _match_module_text(module) or _match_module_text(description)


def _normalize_labels(labels: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in labels:
        label = str(raw).strip()
        if label and label not in seen:
            seen.add(label)
            result.append(label)
    return result


def validate_label_transition(
    current_labels: Iterable[str],
    add_labels: Iterable[str] = (),
    remove_labels: Iterable[str] = (),
) -> list[str]:
    """Compute final labels and enforce triage/fix mutual exclusion and dependency invariants."""
    to_remove = set(_normalize_labels(remove_labels))
    to_add = _normalize_labels(add_labels)

    final = [label for label in _normalize_labels(current_labels) if label not in to_remove]
    seen = set(final)
    for label in to_add:
        if label not in seen:
            seen.add(label)
            final.append(label)

    triage_labels = [label for label in final if label.startswith('triage:')]
    if len(triage_labels) > 1:
        raise ValueError(
            f'Mutually exclusive triage labels present: {", ".join(triage_labels)}. '
            'Explicitly remove the previous triage:* label before adding a new one.'
        )

    fix_labels = [label for label in final if label.startswith('fix:')]
    if len(fix_labels) > 1:
        raise ValueError(
            f'Mutually exclusive fix labels present: {", ".join(fix_labels)}. '
            'Explicitly remove the previous fix:* label before adding a new one.'
        )

    if fix_labels and 'triage:algo-bug' not in seen:
        raise ValueError(
            f'Fix label(s) ({", ".join(fix_labels)}) require triage:algo-bug.'
        )

    return final


def assert_no_secrets(text: str) -> None:
    """Reject text containing obvious tokens, credentials, or DSN passwords."""
    if not text:
        return
    for rule_name, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise ValueError(
                f'Potential secret detected ({rule_name}); refusing to emit content.'
            )


def _escape_md_cell(value: str) -> str:
    return ' '.join(value.replace('|', '\\|').splitlines()).strip() or '-'


def format_issue_title(item: BugItem) -> str:
    """Format canonical GitLab issue title `[{bug_id}] [{module}] {short_summary}`."""
    module = item.module.strip() or '未分类'
    lines = [line.strip() for line in item.description.splitlines() if line.strip()]
    summary = re.sub(r'\s+', ' ', lines[0]) if lines else '未填写问题描述'
    if len(summary) > 60:
        summary = summary[:57].rstrip() + '...'
    return f'[{item.bug_id}] [{module}] {summary}'


def format_issue_description(item: BugItem) -> str:
    """Render structured GitLab issue body with hidden dedup anchor."""
    rows: list[tuple[str, str]] = [
        ('问题编号', item.bug_id),
        ('所属模块', item.module),
        ('严重程度', item.severity),
        ('优先级', item.priority),
        ('问题类型', item.issue_type),
        ('Bug状态', item.status),
        ('发现版本', item.version),
        ('测试人员', item.tester),
        ('研发人员', item.assignee or '未分配'),
    ]
    if item.row_number is not None:
        rows.append(('表格行号', str(item.row_number)))
    if item.source_url:
        rows.append(('来源文档', item.source_url))

    lines: list[str] = [
        f'<!-- bug-id:{item.bug_id} -->',
        '',
        '## 元信息',
        '',
        '| 字段 | 内容 |',
        '| --- | --- |',
    ]
    for label, value in rows:
        lines.append(f'| {label} | {_escape_md_cell(value)} |')

    lines.extend([
        '',
        '## 问题描述',
        '',
        item.description.strip() or '（未填写）',
    ])

    if item.screenshot_summary:
        lines.extend([
            '',
            '## 截图要点',
            '',
            item.screenshot_summary.strip(),
        ])

    if item.attachment_screenshot or item.attachment_audio:
        lines.extend(['', '## 附件清单', ''])
        if item.attachment_screenshot:
            lines.append(f'- 截图附件：{item.attachment_screenshot}')
        if item.attachment_audio:
            lines.append(f'- 音频附件：{item.attachment_audio}')

    extra_notes: list[tuple[str, str]] = [
        ('研发意见', item.dev_opinion),
        ('验证情况', item.verification),
        ('备注', item.remark),
    ]
    present_extra = [(title, val) for title, val in extra_notes if val]
    if present_extra:
        lines.extend(['', '## 补充记录', ''])
        for title, val in present_extra:
            lines.append(f'- **{title}**：{val}')

    if item.source_url:
        lines.extend(['', f'来源文档：{item.source_url}'])

    return '\n'.join(lines).strip() + '\n'
