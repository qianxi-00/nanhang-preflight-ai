import ssl
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.background import BackgroundTask
from starlette.middleware.trustedhost import TrustedHostMiddleware

from preflight_ai.app.qa_api import PREFIX

from . import demo, library


WEB = Path(__file__).with_name('web')
HOSTS = ('127.0.0.1', 'localhost')
ASK, SUGGEST = PREFIX + '/ask', PREFIX + '/suggestions'
SYNC = (PREFIX + '/sync/faqs', PREFIX + '/sync/documents')
STATE, CHUNKS = '/workbench/state', '/workbench/chunks'
LIBRARY, LIBRARY_CHUNKS = '/workbench/library', '/workbench/library/chunks'
VERSION_PATTERN = r'^v[1-9][0-9]{0,8}$'
ASSETS = {'app.mjs': 'text/javascript', 'sse.mjs': 'text/javascript', 'library.mjs': 'text/javascript',
          'manage.mjs': 'text/javascript', 'style.css': 'text/css', 'manage.css': 'text/css'}
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


def origin(value):
    try:
        url = httpx.URL(value)
        secure = url.scheme == 'https' or (url.scheme == 'http' and url.host in HOSTS)
        if secure and url.host and url.path == '/' and not (url.userinfo or url.query or url.fragment):
            return str(url).rstrip('/')
    except httpx.InvalidURL:
        pass
    raise ValueError('联调目标须为 HTTPS 源地址。回环地址也可使用 HTTP。')


def problem(status, code, message):
    return JSONResponse({'code': code, 'message': message}, status_code=status)


async def relay(request, client, target, token):
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > 32_768:
            return problem(422, 'INVALID_REQUEST', '请求体超过调试台转发限制。')
        body.extend(part)
    ask = request.url.path == ASK
    outgoing = client.build_request('POST', target + request.url.path, content=bytes(body), headers={
        'Authorization': 'Bearer ' + token,
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream' if ask else 'application/json',
    })
    try:
        response = await client.send(outgoing, stream=True)
    except httpx.HTTPError:
        return problem(502, 'WORKBENCH_UPSTREAM_UNAVAILABLE', '无法连接联调目标，请检查地址、TLS 和服务状态。')
    mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
    expected = 'text/event-stream' if ask and response.is_success else 'application/json'
    if mime != expected or response.is_redirect:
        await response.aclose()
        return problem(502, 'WORKBENCH_UNEXPECTED_RESPONSE', f'联调目标返回 HTTP {response.status_code}，响应类型与 QA 契约不符。')

    async def stream():
        try:
            async for part in response.aiter_bytes():
                yield part
        except httpx.HTTPError:
            # The browser interprets EOF before a complete done frame as a dropped stream.
            return
        finally:
            await response.aclose()

    return StreamingResponse(stream(), status_code=response.status_code, media_type=mime,
                             headers={'X-Accel-Buffering': 'no'}, background=BackgroundTask(response.aclose))


def create_app(upstream=None, token=None, ca_file=None, *, transport=None, library_url=None,
               upload_dir=None, docreader_address=None):
    if upload_dir and (not library_url or upstream):
        raise ValueError('文件管理需要本机持久知识库。')
    if upstream and library_url:
        raise ValueError('持久知识库不能与联调转发模式同时启用。')
    library_engine = library.read_engine(library_url) if library_url else None
    target = origin(upstream) if upstream else None
    if target and not token:
        raise ValueError('联调模式需要通过本机环境变量设置 QA_SERVICE_TOKEN。')

    @asynccontextmanager
    async def lifespan(app):
        if target:
            tls = ssl.create_default_context(cafile=ca_file)
            async with httpx.AsyncClient(verify=tls, trust_env=False, follow_redirects=False,
                                         timeout=httpx.Timeout(30, connect=5), transport=transport) as client:
                app.state.client = client
                yield
        else:
            with ExitStack() as stack:
                app.state.demo = stack.enter_context(demo.runtime())
                if library_engine is not None:
                    from . import library_chat
                    app.state.library_qa = stack.enter_context(library_chat.runtime(library_engine, demo.TOKEN))
                    if upload_dir:
                        app.state.upload_manager = stack.enter_context(uploads.runtime(
                            library_url, upload_dir, docreader_address=docreader_address, docreader_engine='opendataloader'))
                yield

    app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)
    if upload_dir:
        from . import uploads
        app.include_router(uploads.router)

    @app.middleware('http')
    async def local_browser(request, call_next):
        path = request.url.path
        if path.startswith(PREFIX + '/'):
            allowed = request.method == 'POST' and (path in (ASK, SUGGEST) or (target is None and path in SYNC))
            if not allowed:
                return problem(404, 'WORKBENCH_UNKNOWN_ROUTE', '调试台未开放此接口。')
        if path.startswith((PREFIX + '/', '/workbench/manage/')) or path.rstrip('/') in (STATE, CHUNKS, LIBRARY, LIBRARY_CHUNKS):
            page_origin = request.headers.get('origin')
            if request.headers.get('x-qa-workbench') != '1' or (
                    page_origin and page_origin != str(request.base_url).rstrip('/')):
                return problem(403, 'WORKBENCH_FORBIDDEN', '请从本机调试台页面发起请求。')
        response = await call_next(request)
        response.headers.update({'Cache-Control': 'no-store', 'Content-Security-Policy': CSP,
                                 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'})
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(HOSTS))

    @app.get('/')
    def index():
        return FileResponse(WEB / 'index.html', media_type='text/html')

    @app.get('/library')
    def library_page():
        return FileResponse(WEB / 'library.html', media_type='text/html')

    @app.get('/assets/{name}')
    def asset(name: str):
        if name not in ASSETS:
            return Response(status_code=404)
        return FileResponse(WEB / name, media_type=ASSETS[name])

    @app.get(STATE)
    def state():
        data = {'mode': 'live', 'target': target} if target else app.state.demo.state()
        if library_engine is not None:
            from .library_chat import published_faq
            data.update(library=True, library_chat=True, library_manage=bool(upload_dir))
            try:
                with library_engine.connect() as conn:
                    items = published_faq(conn)[1]
            except SQLAlchemyError:
                # Suggestions are optional. Leave the normal ask path to report availability.
                items = []
            data['question_titles'] = [item['question'] for item in items]
        elif not target:
            data['question_titles'] = [item['question'] for item in data['faq']['items']]
        return data

    if library_engine is not None:
        def read_library(query, *args):
            try:
                return query(library_engine, *args)
            except (SQLAlchemyError, ValueError):
                return problem(503, 'WORKBENCH_LIBRARY_UNAVAILABLE', '无法读取持久知识库，请检查本机配置。')

        @app.get(LIBRARY)
        def library_documents():
            return read_library(library.list_documents)

        @app.get(LIBRARY_CHUNKS)
        def library_chunks(document_id: str = Query(min_length=1, max_length=128),
                           version: str = Query(pattern=VERSION_PATTERN), page: int = Query(1, ge=1, le=1_000_000)):
            data = read_library(library.chunk_page, document_id, version, page)
            if data is None:
                return problem(404, 'WORKBENCH_UNKNOWN_VERSION', '持久知识库没有此文档或内容版本。')
            return data

    @app.get(CHUNKS)
    def chunk_page(version: str = Query(pattern=VERSION_PATTERN), page: int = Query(1, ge=1, le=1_000_000)):
        data = app.state.demo.chunk_page(version, page) if target is None else None
        if data is None:
            return problem(404, 'WORKBENCH_UNKNOWN_VERSION', '当前调试台没有此文档版本的切片。')
        return data

    @app.get('/workbench/preview.txt')
    def preview():
        return Response(status_code=404) if target else Response(demo.FILE, media_type='text/plain')

    if target:
        @app.post(ASK)
        @app.post(SUGGEST)
        async def forward(request: Request):
            return await relay(request, app.state.client, target, token)
    else:
        async def local_qa(scope, receive, send):
            headers = [(key, value) for key, value in scope['headers'] if key != b'authorization']
            headers.append((b'authorization', b'Bearer ' + demo.TOKEN.encode()))
            qa = app.state.demo.qa
            if (library_engine is not None and scope['path'] in (ASK, SUGGEST)
                    and (b'x-qa-source', b'demo') not in headers):
                qa = app.state.library_qa
            await qa({**scope, 'headers': headers}, receive, send)

        app.mount(PREFIX, local_qa)

    return app
