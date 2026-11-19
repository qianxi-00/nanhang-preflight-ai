from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from preflight_ai.contracts.meeting import Batch, Event, Snapshot
from preflight_ai.modules.sop_review.service import ReviewService
from preflight_ai.platform.config import Settings
from preflight_ai.platform.store import Conflict, Missing, Store


def create_app(settings=None):
    settings = settings or Settings()
    service = ReviewService(Store(settings.database_url), settings)
    app = FastAPI(title='南航航前协作算法', version='0.1.0')
    app.state.service = service

    def authorize(authorization: Annotated[str, Header()] = ''):
        token = settings.service_token.get_secret_value()
        if not token:
            raise HTTPException(503, 'service credential not configured')
        if not compare_digest(authorization.encode(), ('Bearer ' + token).encode()):
            raise HTTPException(401, 'invalid credential')

    @app.exception_handler(Conflict)
    async def conflict(request: Request, exc: Conflict):
        return JSONResponse({'detail': str(exc)}, status_code=409)

    @app.exception_handler(Missing)
    async def missing(request: Request, exc: Missing):
        return JSONResponse({'detail': 'not found'}, status_code=404)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        return JSONResponse({'detail': [{'loc': error['loc'], 'type': error['type']} for error in exc.errors()]}, status_code=422)

    router = APIRouter(prefix='/api/v1/sop', dependencies=[Depends(authorize)])

    @router.post('/sessions', status_code=201)
    def create(snapshot: Snapshot):
        return service.create(snapshot)

    @router.post('/sessions/{ident}/segments')
    def ingest(ident: str, batch: Batch):
        return service.segments(ident, batch)

    @router.post('/sessions/{ident}/events', status_code=202)
    def event(ident: str, event: Event):
        return service.event(ident, event)

    @router.get('/sessions/{ident}/results')
    def results(ident: str, after_version: int = Query(0, ge=0)):
        return service.results(ident, after_version)

    @router.get('/tasks/{task_id}')
    def status(task_id: str):
        return service.task(task_id)

    @router.post('/tasks/{task_id}/retry', status_code=202)
    def retry(task_id: str):
        return service.task(task_id, retry=True)

    app.include_router(router)
    return app
