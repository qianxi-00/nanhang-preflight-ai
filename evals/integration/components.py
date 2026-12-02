"""Run checks against disposable loopback PostgreSQL and a patched PDF reader."""
import argparse
from contextlib import contextmanager, ExitStack
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx


ROOT = Path(__file__).resolve().parents[2]
WEKNORA_REVISION = '71c32af9273482e0dad013d0e3bea2f4d719516c'
PARSER = 'docreader/parser/opendataloader_parser.py'


def command(arguments, *, cwd=None, redact=()):
    result = subprocess.run(arguments, cwd=cwd, capture_output=True, encoding='utf-8', errors='replace', timeout=120)
    if result.returncode:
        output = result.stdout + result.stderr
        for value in redact:
            output = output.replace(value, '[redacted]')
        raise RuntimeError(f'Component command failed ({result.returncode}): {output[-2000:]}')
    return result.stdout.strip()


@contextmanager
def postgres():
    name, password = 'nanhang-abc-pg-' + uuid4().hex[:12], uuid4().hex
    try:
        command(['docker', 'run', '-d', '--rm', '--name', name, '-e', 'POSTGRES_USER=postgres',
                 '-e', 'POSTGRES_DB=integration', '-e', 'POSTGRES_PASSWORD=' + password,
                 '-p', '127.0.0.1::5432', 'postgres:16-alpine'], redact=(password,))
        deadline = monotonic() + 60
        while True:
            ready = subprocess.run(['docker', 'exec', name, 'pg_isready', '-U', 'postgres', '-d', 'integration'],
                                   capture_output=True, timeout=10)
            if ready.returncode == 0:
                break
            if monotonic() >= deadline:
                raise RuntimeError('Disposable PostgreSQL was not ready within 60 seconds')
            sleep(.25)
        mapping = command(['docker', 'port', name, '5432/tcp'])
        if not mapping.startswith('127.0.0.1:') or '\n' in mapping:
            raise RuntimeError('Disposable PostgreSQL must publish exactly one loopback port')
        port = int(mapping.rsplit(':', 1)[1])
        yield f'postgresql+psycopg://postgres:{password}@127.0.0.1:{port}/integration'
    finally:
        subprocess.run(['docker', 'rm', '-f', '-v', name], capture_output=True, timeout=30)


@contextmanager
def patched_reader(source, directory):
    import grpc

    directory.mkdir(parents=True, exist_ok=False)
    original = subprocess.run(['git', '-C', str(source), 'show', f'{WEKNORA_REVISION}:{PARSER}'],
                              capture_output=True, timeout=30)
    if original.returncode:
        raise RuntimeError('Pinned WeKnora source is unavailable')
    parser = directory / PARSER
    parser.parent.mkdir(parents=True)
    parser.write_bytes(original.stdout)
    command(['git', 'init', '-q', '-b', 'main', str(directory)])
    patch = directory / 'qa-pdf.patch'
    patch.write_bytes((ROOT / 'tools/weknora-v0.9.1-qa-pdf.patch').read_bytes().replace(b'\r\n', b'\n'))
    command(['git', '-c', 'core.autocrlf=false', 'apply', '--check', str(patch)], cwd=directory)
    command(['git', '-c', 'core.autocrlf=false', 'apply', str(patch)], cwd=directory)
    name = 'nanhang-abc-pdf-' + uuid4().hex[:12]
    try:
        command(['docker', 'run', '-d', '--rm', '--name', name,
                 '--mount', f'type=bind,source={parser.as_posix()},target=/app/{PARSER},readonly',
                 '-p', '127.0.0.1::50051', 'wechatopenai/weknora-docreader:v0.9.1'])
        mapping = command(['docker', 'port', name, '50051/tcp'])
        if not mapping.startswith('127.0.0.1:') or '\n' in mapping:
            raise RuntimeError('Disposable PDF reader must publish exactly one loopback port')
        channel = grpc.insecure_channel(mapping)
        try:
            grpc.channel_ready_future(channel).result(timeout=90)
        finally:
            channel.close()
        marker = command(['docker', 'exec', name, '/app/.venv/bin/python', '-c',
                          'import docreader.parser.opendataloader_parser as p; '
                          'assert hasattr(p, "_qa_visible_list_text"); print("patch-loaded")'])
        if marker != 'patch-loaded':
            raise RuntimeError('The isolated PDF reader did not load the repository patch')
        yield mapping, sha256(parser.read_bytes()).hexdigest()
    finally:
        subprocess.run(['docker', 'rm', '-f', '-v', name], capture_output=True, timeout=30)


@contextmanager
def local_model_tls(base, directory, *, timeout=180):
    upstream = urlsplit(base)
    if (upstream.scheme != 'http' or upstream.hostname not in ('127.0.0.1', 'localhost', '::1')
            or upstream.username is not None or upstream.password is not None
            or upstream.path.rstrip('/') != '/v1' or upstream.query or upstream.fragment):
        raise ValueError('TLS relay requires the exact approved loopback HTTP model base')
    directory.mkdir(parents=True, exist_ok=False)
    certificate, key = directory / 'relay.crt', directory / 'relay.key'
    openssl = shutil.which('openssl') or 'C:/Program Files/Git/usr/bin/openssl.exe'
    command([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
             '-keyout', str(key), '-out', str(certificate), '-subj', '/CN=localhost',
             '-addext', 'subjectAltName=IP:127.0.0.1'])

    class Relay(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != '/v1/chat/completions':
                self.send_error(404)
                return
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 4 * 1024 * 1024:
                self.send_error(413)
                return
            content = self.rfile.read(length)
            headers = {'Content-Type': 'application/json'}
            if self.headers.get('Authorization'):
                headers['Authorization'] = self.headers['Authorization']
            try:
                with httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout) as client:
                    response = client.post(base.rstrip('/') + '/chat/completions', content=content, headers=headers)
                status, payload = response.status_code, response.content
                response_headers = {name: response.headers[name] for name in ('Content-Type', 'Retry-After')
                                    if name in response.headers}
            except httpx.HTTPError:
                status, payload, response_headers = 502, b'{"error":{"code":"LOCAL_RELAY_TRANSPORT"}}', {}
            self.send_response(status)
            for name, value in response_headers.items():
                self.send_header(name, value)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Relay)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {'base': f'https://127.0.0.1:{server.server_port}/v1', 'ca_file': str(certificate),
               'upstream_base': base.rstrip('/')}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--weknora-source', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    environment = os.environ.copy()
    environment['PYTHONIOENCODING'] = 'utf-8'
    report = {'postgres': 'disposable-loopback', 'reader': None, 'command': args.command, 'returncode': None}
    with ExitStack() as stack:
        url = stack.enter_context(postgres())
        environment.update(SOP_V07_TEST_POSTGRES=url, QA_TEST_INDEX_DATABASE_URL=url)
        if args.weknora_source:
            address, digest = stack.enter_context(patched_reader(args.weknora_source, args.output / 'reader-source'))
            environment['QA_TEST_DOCREADER_ADDRESS'] = address
            report['reader'] = {'source_revision': WEKNORA_REVISION, 'parser_sha256': digest}
        arguments = args.command[1:] if args.command[:1] == ['--'] else args.command
        if not arguments:
            arguments = [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-rs', '--tb=short']
        with (args.output / 'run.log').open('w', encoding='utf-8') as log:
            result = subprocess.run(arguments, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
        contents = (args.output / 'run.log').read_text(encoding='utf-8', errors='replace').replace(url, '[test-database]')
        contents = contents.replace(url.split(':', 2)[2].split('@', 1)[0].lstrip('/'), '[redacted]')
        (args.output / 'run.log').write_text(contents, encoding='utf-8')
        report['returncode'] = result.returncode
    (args.output / 'components.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(report['returncode'])


if __name__ == '__main__':
    main()
