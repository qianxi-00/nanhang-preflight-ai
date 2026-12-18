"""Command-line interface for NanHang bug triage and fix workflow."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import sys
from typing import Any

from .gitlab_client import GitLabClient
from .models import BugItem
from .server_diag import DEFAULT_DIAG_HOST, collect_diagnostics, export_business_transcript


def _parse_csv_labels(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(',') if part.strip()]


def _load_bug_rows(input_path: Path) -> list[dict[str, Any]]:
    decoded = json.loads(input_path.read_text(encoding='utf-8'))
    if isinstance(decoded, list):
        return decoded
    if isinstance(decoded, dict):
        for key in ('bugs', 'items', 'rows', 'data'):
            candidate = decoded.get(key)
            if isinstance(candidate, list):
                return candidate
    raise ValueError(f'Expected JSON array or object with bugs/items/rows list in {input_path}')


def _make_gitlab_client(args: argparse.Namespace) -> GitLabClient:
    return GitLabClient(
        host=getattr(args, 'gitlab_host', None),
        project=getattr(args, 'project', None),
    )


def _cmd_labels_ensure(args: argparse.Namespace) -> dict[str, Any]:
    with _make_gitlab_client(args) as client:
        return client.ensure_labels()


def _cmd_sync(args: argparse.Namespace) -> dict[str, Any]:
    rows = _load_bug_rows(Path(args.input))
    items = [BugItem.from_dict(row) for row in rows]
    results: list[dict[str, Any]] = []
    counts = {'created': 0, 'would_create': 0, 'skipped': 0, 'filtered': 0}

    with _make_gitlab_client(args) as client:
        for item in items:
            outcome = client.upsert_bug_issue(item, dry_run=bool(args.dry_run))
            results.append(outcome)
            action = outcome.get('action')
            if action in counts:
                counts[action] += 1

    return {
        'dry_run': bool(args.dry_run),
        'total': len(items),
        **counts,
        'results': results,
    }


def _cmd_diag(args: argparse.Namespace) -> dict[str, Any]:
    report = collect_diagnostics(
        args.start,
        args.end,
        host=args.host,
        flight_no=args.flight_no,
        record_id=args.record_id,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        report = {**report, 'out_path': str(out_path)}
    return report


def _cmd_export_transcript(args: argparse.Namespace) -> dict[str, Any]:
    return export_business_transcript(
        args.record_id,
        args.out_dir,
        host=args.host,
    )


def _cmd_asr_transcribe(args: argparse.Namespace) -> dict[str, Any]:
    asr_url = (
        args.asr_url
        or os.environ.get('YUYI_ASR_BASE_URL')
        or os.environ.get('CONSOLE_ASR_BASE_URL')
        or ''
    ).strip()
    if not asr_url:
        raise ValueError('ASR base URL is required via --asr-url or YUYI_ASR_BASE_URL')

    audio_path = Path(args.audio)
    if not audio_path.is_file():
        raise FileNotFoundError(f'Audio file not found: {audio_path}')

    # Lazy import so tools.bug_triage works even without test_console ASR dependencies loaded.
    from tools.test_console.asr_client import transcribe_audio_file_sync

    result = transcribe_audio_file_sync(
        asr_url,
        audio_path,
        hotword_id=args.hotword_id or '',
        timeout_seconds=float(args.timeout),
    )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'{audio_path.stem}-asr.json'
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')

    # Emit metadata only; never print raw transcript text to stdout.
    return {
        'path': str(out_path),
        'audio': str(audio_path),
        'task_id': result.get('task_id'),
        'status': result.get('status'),
        'format': result.get('format'),
        'count': result.get('count', len(result.get('segments') or [])),
        'audio_duration': result.get('audio_duration'),
    }


def _cmd_comment(args: argparse.Namespace) -> dict[str, Any]:
    if args.file:
        body = Path(args.file).read_text(encoding='utf-8')
    else:
        body = args.body
    with _make_gitlab_client(args) as client:
        return client.post_comment_and_transition(
            args.iid,
            body,
            add_labels=_parse_csv_labels(args.add_labels),
            remove_labels=_parse_csv_labels(args.remove_labels),
            idempotency_key=args.idempotency_key,
        )


def _cmd_list_ready(args: argparse.Namespace) -> dict[str, Any]:
    with _make_gitlab_client(args) as client:
        issues = client.list_ready_for_fix()
    return {'count': len(issues), 'issues': issues}


def _cmd_create_mr(args: argparse.Namespace) -> dict[str, Any]:
    if args.description_file:
        description = Path(args.description_file).read_text(encoding='utf-8')
    else:
        description = args.description
    with _make_gitlab_client(args) as client:
        return client.create_merge_request(
            args.source_branch,
            args.title,
            description,
            target_branch=args.target_branch,
            issue_iid=args.iid,
        )


def _add_gitlab_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--gitlab-host', default=None, help='Override GITLAB_HOST')
    parser.add_argument('--project', default=None, help='Override GITLAB_PROJECT')


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m tools.bug_triage',
        description='NanHang preflight bug triage, diagnostics, and MR handoff CLI.',
    )
    subparsers = parser.add_subparsers(dest='command', required=True)

    # labels ensure
    labels_parser = subparsers.add_parser('labels', help='Manage GitLab project labels')
    labels_sub = labels_parser.add_subparsers(dest='labels_action', required=True)
    labels_ensure = labels_sub.add_parser('ensure', help='Idempotently create standard triage labels')
    _add_gitlab_args(labels_ensure)
    labels_ensure.set_defaults(handler=_cmd_labels_ensure)

    # sync
    sync_parser = subparsers.add_parser('sync', help='Sync filtered bugs JSON into GitLab Issues')
    sync_parser.add_argument('--input', required=True, help='Path to bugs JSON file')
    sync_parser.add_argument('--dry-run', action='store_true', help='Preview without creating issues')
    _add_gitlab_args(sync_parser)
    sync_parser.set_defaults(handler=_cmd_sync)

    # diag
    diag_parser = subparsers.add_parser('diag', help='Collect read-only diagnostics from 192.168.16.69')
    diag_parser.add_argument('--start', required=True, help='Window start UTC ISO-8601 timestamp')
    diag_parser.add_argument('--end', required=True, help='Window end UTC ISO-8601 timestamp')
    diag_parser.add_argument('--host', default=DEFAULT_DIAG_HOST, help='SSH host (default: 192.168.16.69)')
    diag_parser.add_argument('--flight-no', default=None, help='Optional flight number filter')
    diag_parser.add_argument('--record-id', type=int, default=None, help='Optional icc_collab_record ID')
    diag_parser.add_argument('--out', default=None, help='Optional output JSON file path')
    diag_parser.set_defaults(handler=_cmd_diag)

    # export-transcript
    export_parser = subparsers.add_parser(
        'export-transcript',
        help='Export icc_collab_transcript rows for local reproduction (metadata-only stdout)',
    )
    export_parser.add_argument('--record-id', type=int, required=True, help='icc_collab_record ID')
    export_parser.add_argument(
        '--out-dir',
        '--out',
        dest='out_dir',
        default='.runtime/bug-repro',
        help='Local output directory (default: .runtime/bug-repro)',
    )
    export_parser.add_argument('--host', default=DEFAULT_DIAG_HOST, help='SSH host (default: 192.168.16.69)')
    export_parser.set_defaults(handler=_cmd_export_transcript)

    # asr-transcribe
    asr_parser = subparsers.add_parser(
        'asr-transcribe',
        help='Transcribe local meeting audio via gz-yuyi-asr (metadata-only stdout)',
    )
    asr_parser.add_argument('--audio', required=True, help='Path to local audio file')
    asr_parser.add_argument(
        '--asr-url',
        default=None,
        help='ASR service base URL (default: env YUYI_ASR_BASE_URL)',
    )
    asr_parser.add_argument('--hotword-id', default='', help='Optional ASR hotword table ID')
    asr_parser.add_argument('--timeout', type=float, default=600.0, help='Polling timeout in seconds')
    asr_parser.add_argument(
        '--out-dir',
        '--out',
        dest='out_dir',
        required=True,
        help='Output directory for transcript JSON',
    )
    asr_parser.set_defaults(handler=_cmd_asr_transcribe)

    # comment
    comment_parser = subparsers.add_parser('comment', help='Post issue comment and transition labels')
    comment_parser.add_argument('--iid', type=int, required=True, help='GitLab issue IID')
    comment_body_group = comment_parser.add_mutually_exclusive_group(required=True)
    comment_body_group.add_argument('--file', default=None, help='Markdown comment file path')
    comment_body_group.add_argument('--body', default=None, help='Inline markdown comment body')
    comment_parser.add_argument('--add-labels', default='', help='Comma-separated labels to add')
    comment_parser.add_argument('--remove-labels', default='', help='Comma-separated labels to remove')
    comment_parser.add_argument('--idempotency-key', default=None, help='Idempotency marker key')
    _add_gitlab_args(comment_parser)
    comment_parser.set_defaults(handler=_cmd_comment)

    # list-ready
    ready_parser = subparsers.add_parser('list-ready', help='List issues ready for automated fix')
    _add_gitlab_args(ready_parser)
    ready_parser.set_defaults(handler=_cmd_list_ready)

    # create-mr
    mr_parser = subparsers.add_parser('create-mr', help='Create agent/* -> dev Merge Request')
    mr_parser.add_argument('--iid', type=int, default=None, help='Related GitLab issue IID')
    mr_parser.add_argument('--source-branch', required=True, help='Source branch (must start with agent/)')
    mr_parser.add_argument('--title', required=True, help='Merge request title')
    mr_desc_group = mr_parser.add_mutually_exclusive_group(required=True)
    mr_desc_group.add_argument('--description-file', default=None, help='MR description markdown file')
    mr_desc_group.add_argument('--description', default=None, help='Inline MR description markdown')
    mr_parser.add_argument('--target-branch', default='dev', help='Target branch (must be dev)')
    _add_gitlab_args(mr_parser)
    mr_parser.set_defaults(handler=_cmd_create_mr)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    if hasattr(sys.stderr, 'reconfigure'):
        try:
            sys.stderr.reconfigure(encoding='utf-8')
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        payload = args.handler(args)
    except Exception as exc:
        err_payload = {'error': type(exc).__name__, 'message': str(exc)}
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
