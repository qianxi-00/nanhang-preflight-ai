"""Intranet GitLab v4 REST API client for bug triage and MR creation."""

from __future__ import annotations

from collections.abc import Sequence
import os
import re
from typing import Any
from urllib.parse import quote

import httpx

from .models import (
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

DEFAULT_GITLAB_HOST = 'http://192.168.16.90:8888'
DEFAULT_GITLAB_PROJECT = 'caoke/nanhang-preflight-ai'
_PRIORITY_ORDER = {'P0': 0, 'P1': 1, 'P2': 2}


class GitLabAPIError(RuntimeError):
    """Raised when GitLab API returns a non-success HTTP status."""

    def __init__(self, status_code: int, method: str, path: str, detail: str) -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.detail = detail
        super().__init__(f'GitLab API {method} {path} failed ({status_code}): {detail}')


def _priority_rank(labels: Sequence[str]) -> int:
    ranks = [_PRIORITY_ORDER[label] for label in labels if label in _PRIORITY_ORDER]
    return min(ranks) if ranks else 3


class GitLabClient:
    """Thin, proxy-bypassing GitLab v4 API client."""

    def __init__(
        self,
        host: str | None = None,
        token: str | None = None,
        project: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        resolved_host = (
            host if host is not None else (os.environ.get('GITLAB_HOST') or DEFAULT_GITLAB_HOST)
        ).strip().rstrip('/')
        if not resolved_host:
            raise ValueError('GITLAB_HOST must not be empty')

        resolved_token = (
            token if token is not None else (os.environ.get('GITLAB_TOKEN') or '')
        ).strip()
        if not resolved_token:
            raise ValueError('GITLAB_TOKEN is required')

        resolved_project = (
            project
            if project is not None
            else (os.environ.get('GITLAB_PROJECT') or DEFAULT_GITLAB_PROJECT)
        ).strip()
        if not resolved_project:
            raise ValueError('GITLAB_PROJECT must not be empty')

        self.host = resolved_host
        self.project = resolved_project
        self._token = resolved_token
        self._project_encoded = quote(resolved_project, safe='')
        self._api_base = f'{resolved_host}/api/v4/projects/{self._project_encoded}'
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(trust_env=False, timeout=20.0)

    def __repr__(self) -> str:
        return f'GitLabClient(host={self.host!r}, project={self.project!r})'

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> GitLabClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = f'{self._api_base}{path}'
        resp = self._client.request(
            method,
            url,
            headers={'PRIVATE-TOKEN': self._token},
            params=params,
            json=json_body,
        )
        if resp.status_code >= 400:
            detail = ''
            try:
                payload = resp.json()
                if isinstance(payload, dict):
                    detail = str(payload.get('message') or payload.get('error') or payload)
                else:
                    detail = str(payload)
            except Exception:
                detail = resp.text[:300]
            raise GitLabAPIError(resp.status_code, method, path, detail)
        return resp

    def _get_paginated(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        page = 1
        base_params = dict(params or {})
        base_params['per_page'] = per_page

        while True:
            page_params = dict(base_params)
            page_params['page'] = page
            resp = self._request('GET', path, params=page_params)
            batch = resp.json()
            if not isinstance(batch, list):
                raise GitLabAPIError(resp.status_code, 'GET', path, 'Expected JSON list response')
            results.extend(batch)

            next_page_raw = (resp.headers.get('X-Next-Page') or '').strip()
            if next_page_raw:
                try:
                    next_page = int(next_page_raw)
                except ValueError:
                    break
                if next_page <= page:
                    break
                page = next_page
                continue
            if len(batch) < per_page or not batch:
                break
            page += 1
        return results

    def ensure_labels(self) -> dict[str, list[str]]:
        """Idempotently ensure all standard triage/fix/priority/module labels exist."""
        existing_rows = self._get_paginated('/labels', per_page=100)
        existing_names = {
            str(row.get('name')).strip()
            for row in existing_rows
            if isinstance(row, dict) and row.get('name')
        }
        created: list[str] = []
        existing: list[str] = []

        for name, color, description in STANDARD_LABELS:
            if name in existing_names:
                existing.append(name)
                continue
            self._request(
                'POST',
                '/labels',
                json_body={'name': name, 'color': color, 'description': description},
            )
            created.append(name)
            existing_names.add(name)

        return {'created': created, 'existing': existing}

    def list_issues(
        self,
        state: str = 'all',
        labels: Sequence[str] | str | None = None,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        """List project issues across all pages."""
        params: dict[str, Any] = {'state': state}
        if isinstance(labels, str):
            cleaned = labels.strip()
            if cleaned:
                params['labels'] = cleaned
        elif labels:
            joined = ','.join(str(item).strip() for item in labels if str(item).strip())
            if joined:
                params['labels'] = joined
        return self._get_paginated('/issues', params=params, per_page=per_page)

    def find_issue_by_bug_id(self, bug_id: str) -> dict[str, Any] | None:
        """Locate an existing issue by hidden dedup anchor or `[bug_id]` title prefix."""
        target = bug_id.strip()
        if not target:
            return None
        anchor = f'<!-- bug-id:{target} -->'
        prefix = f'[{target}]'
        for issue in self.list_issues(state='all'):
            description = str(issue.get('description') or '')
            title = str(issue.get('title') or '')
            if anchor in description or title.startswith(prefix):
                return issue
        return None

    def upsert_bug_issue(self, item: BugItem, *, dry_run: bool = False) -> dict[str, Any]:
        """Filter, deduplicate, and create a GitLab issue for a Tencent Docs bug item."""
        allowed, reason = should_import_bug(item)
        if not allowed:
            return {'action': 'filtered', 'bug_id': item.bug_id, 'reason': reason}

        existing = self.find_issue_by_bug_id(item.bug_id)
        if existing is not None:
            return {
                'action': 'skipped',
                'bug_id': item.bug_id,
                'iid': existing['iid'],
                'web_url': existing.get('web_url', ''),
            }

        title = format_issue_title(item)
        description = format_issue_description(item)
        assert_no_secrets(title)
        assert_no_secrets(description)

        labels = ['triage:new']
        priority_label = infer_priority_label(item.priority)
        if priority_label:
            labels.append(priority_label)
        module_label = infer_module_label(item.module, item.description)
        if module_label:
            labels.append(module_label)

        if dry_run:
            return {
                'action': 'would_create',
                'bug_id': item.bug_id,
                'title': title,
                'labels': labels,
                'reason': reason,
            }

        resp = self._request(
            'POST',
            '/issues',
            json_body={
                'title': title,
                'description': description,
                'labels': ','.join(labels),
            },
        )
        created = resp.json()
        return {
            'action': 'created',
            'bug_id': item.bug_id,
            'iid': created['iid'],
            'web_url': created.get('web_url', ''),
            'labels': created.get('labels', labels),
        }

    def get_issue(self, iid: int) -> dict[str, Any]:
        """Fetch a single issue by project IID."""
        return self._request('GET', f'/issues/{int(iid)}').json()

    def list_issue_notes(self, iid: int, per_page: int = 100) -> list[dict[str, Any]]:
        """List all notes/comments on an issue."""
        return self._get_paginated(f'/issues/{int(iid)}/notes', per_page=per_page)

    def post_comment_and_transition(
        self,
        iid: int,
        body: str,
        *,
        add_labels: Sequence[str] = (),
        remove_labels: Sequence[str] = (),
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Post a secret-checked comment (with optional idempotency) and transition labels."""
        issue_iid = int(iid)
        assert_no_secrets(body)
        if idempotency_key:
            assert_no_secrets(idempotency_key)

        issue = self.get_issue(issue_iid)
        current_labels = [str(label).strip() for label in (issue.get('labels') or []) if str(label).strip()]
        final_labels = validate_label_transition(current_labels, add_labels, remove_labels)

        note_created = False
        note_id: int | None = None
        note_body = body

        if idempotency_key:
            marker = f'<!-- idempotency:{idempotency_key.strip()} -->'
            existing_notes = self.list_issue_notes(issue_iid)
            matched = next(
                (note for note in existing_notes if marker in str(note.get('body') or '')),
                None,
            )
            if matched is not None:
                note_id = matched.get('id')
            else:
                if marker not in note_body:
                    note_body = f'{note_body.rstrip()}\n\n{marker}'
                created_note = self._request(
                    'POST',
                    f'/issues/{issue_iid}/notes',
                    json_body={'body': note_body},
                ).json()
                note_created = True
                note_id = created_note.get('id')
        else:
            created_note = self._request(
                'POST',
                f'/issues/{issue_iid}/notes',
                json_body={'body': note_body},
            ).json()
            note_created = True
            note_id = created_note.get('id')

        labels_updated = False
        if set(final_labels) != set(current_labels):
            self._request(
                'PUT',
                f'/issues/{issue_iid}',
                json_body={'labels': ','.join(final_labels)},
            )
            labels_updated = True

        return {
            'iid': issue_iid,
            'web_url': issue.get('web_url', ''),
            'note_created': note_created,
            'note_id': note_id,
            'labels_updated': labels_updated,
            'labels': final_labels,
        }

    def list_ready_for_fix(self) -> list[dict[str, Any]]:
        """List opened `triage:algo-bug` + `fix:ready` issues sorted by priority, enriched with notes."""
        issues = self.list_issues(state='opened', labels=['triage:algo-bug', 'fix:ready'])
        eligible: list[dict[str, Any]] = []
        for issue in issues:
            labels = set(issue.get('labels') or [])
            if issue.get('state', 'opened') != 'opened':
                continue
            if 'triage:algo-bug' not in labels or 'fix:ready' not in labels:
                continue
            enriched = dict(issue)
            enriched['notes'] = self.list_issue_notes(int(issue['iid']))
            eligible.append(enriched)

        eligible.sort(key=lambda item: (_priority_rank(item.get('labels') or []), int(item.get('iid', 0))))
        return eligible

    def create_merge_request(
        self,
        source_branch: str,
        title: str,
        description: str,
        *,
        target_branch: str = 'dev',
        issue_iid: int | None = None,
    ) -> dict[str, Any]:
        """Idempotently create a Merge Request with strict `agent/* -> dev` safety guards."""
        src = source_branch.strip()
        dst = target_branch.strip()
        if dst != 'dev':
            raise ValueError(f'Target branch must be "dev", got {dst!r}')
        if not src.startswith('agent/'):
            raise ValueError(f'Source branch must start with "agent/", got {src!r}')

        assert_no_secrets(title)
        assert_no_secrets(description)

        final_description = description
        if issue_iid is not None:
            ref_pattern = re.compile(rf'(?:Refs|Closes|Fixes)\s+#{int(issue_iid)}\b', re.IGNORECASE)
            if not ref_pattern.search(final_description):
                final_description = f'{final_description.rstrip()}\n\nRefs #{int(issue_iid)}'

        existing_mrs = self._get_paginated(
            '/merge_requests',
            params={'state': 'opened', 'source_branch': src, 'target_branch': dst},
            per_page=50,
        )
        for mr in existing_mrs:
            if mr.get('source_branch') == src and mr.get('target_branch') == dst:
                return {
                    'action': 'existing',
                    'iid': mr['iid'],
                    'web_url': mr.get('web_url', ''),
                    'source_branch': src,
                    'target_branch': dst,
                }

        created = self._request(
            'POST',
            '/merge_requests',
            json_body={
                'source_branch': src,
                'target_branch': dst,
                'title': title.strip(),
                'description': final_description,
            },
        ).json()
        return {
            'action': 'created',
            'iid': created['iid'],
            'web_url': created.get('web_url', ''),
            'source_branch': src,
            'target_branch': dst,
        }
