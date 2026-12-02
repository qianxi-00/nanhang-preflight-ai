"""Plan, apply and reconcile QA migration 003 on an explicitly named target."""
import argparse
import json
import os
import re
import socket
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from preflight_ai.platform import qa_migration
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_provider import ProviderError, file_url


def target_engine(*, sqlite_copy=None, postgres_schema=None):
    connect_args = {}
    if (sqlite_copy is None) == (postgres_schema is None):
        raise ValueError('specify exactly one target')
    if sqlite_copy is not None:
        path = Path(sqlite_copy).resolve()
        if not path.is_file():
            raise ValueError('SQLite copy must already exist')
        url = URL.create('sqlite', database=path.as_uri(), query={'mode': 'rw', 'uri': 'true'})
    else:
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,62}', postgres_schema) or postgres_schema.startswith('pg_') or postgres_schema == 'information_schema':
            raise ValueError('invalid target schema')
        try:
            url = make_url(os.environ.get('QA_MIGRATION_DATABASE_URL', ''))
        except ArgumentError:
            raise ValueError('QA_MIGRATION_DATABASE_URL must identify the target PostgreSQL database') from None
        if url.get_backend_name() != 'postgresql' or not url.host or not url.database:
            raise ValueError('explicit PostgreSQL host and database required')
        if set(url.query) - {'sslmode', 'sslrootcert', 'sslcert', 'sslkey', 'connect_timeout'}:
            raise ValueError('connection overrides must not redirect the target or search path')
        url = url.set(drivername='postgresql+psycopg', port=url.port or 5432).update_query_dict(
            {'options': '-csearch_path=' + postgres_schema})
        try:
            address = socket.getaddrinfo(url.host, url.port, type=socket.SOCK_STREAM)[0][4][0]
        except OSError:
            raise ValueError('cannot resolve the explicit PostgreSQL target host') from None
        connect_args = {'hostaddr': address}
    return create_engine(url, hide_parameters=True, connect_args=connect_args)


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError('duplicate JSON object keys in manifest')
    return values


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['inventory', 'plan', 'apply', 'reconcile'])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--sqlite-copy', type=Path)
    target.add_argument('--postgres-schema')
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--confirm', help='target, baseline and manifest digest from plan')
    parser.add_argument('--confirm-empty', action='store_true')
    parser.add_argument('--writers-stopped', action='store_true', help='both sides have stopped all QA writers')
    args = parser.parse_args(argv)
    if args.action != 'inventory' and not args.manifest:
        parser.error('--manifest is required')
    if args.action != 'apply' and (args.confirm or args.confirm_empty or args.writers_stopped):
        parser.error('confirmation flags are valid only for apply')
    engine = None
    try:
        engine = target_engine(sqlite_copy=args.sqlite_copy, postgres_schema=args.postgres_schema)
        if args.action == 'inventory':
            result = qa_migration.inventory(engine)
        else:
            manifest = json.loads(args.manifest.read_text(encoding='utf-8-sig'), object_pairs_hook=_unique)
            origin = Settings().qa_file_origin
            if not origin or not isinstance(manifest, dict) or not isinstance(manifest.get('file_origin'), str):
                raise ValueError('QA_FILE_ORIGIN and manifest file_origin must identify the deployed file service')
            try:
                file_url(manifest['file_origin'], origin)
            except ProviderError:
                raise ValueError('manifest file_origin differs from deployed QA_FILE_ORIGIN or is invalid') from None
            if args.action == 'apply':
                result = qa_migration.apply(engine, manifest, confirm=args.confirm, confirm_empty=args.confirm_empty,
                                            writers_stopped=args.writers_stopped)
            elif args.action == 'plan':
                result = qa_migration.plan(engine, manifest)
            else:
                result = qa_migration.reconcile(engine, manifest)
        print(json.dumps(result, ensure_ascii=True, indent=2))
    except (ValueError, OSError) as exc:
        parser.exit(2, str(exc) + '\n')
    except SQLAlchemyError as exc:
        parser.exit(2, f'database operation failed ({type(exc).__name__}); check target and schema\n')
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == '__main__':
    main()
