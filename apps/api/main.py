import logging

import anyio.to_thread
import uvicorn
from fastapi import FastAPI
from fastapi.security import HTTPBearer
from requests import ReadTimeout
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.status import (
    HTTP_204_NO_CONTENT,
    HTTP_400_BAD_REQUEST,
    HTTP_404_NOT_FOUND,
    HTTP_500_INTERNAL_SERVER_ERROR,
    HTTP_503_SERVICE_UNAVAILABLE,
)

from app import api
from app.config import config
from app.cors import setup_cors
from app.exceptions import (
    InvalidSeasonError,
    NotPremiumError,
    SeasonNotFoundError,
    ServerOverloadError,
    UserNotFoundError,
)

__VERSION__ = "0.3.1"

stage = config.stage

security = HTTPBearer()

app = FastAPI(
    title="Nine Chronicles Season Pass Service",
    description="",
    version=__VERSION__,
    debug=config.debug,
)


@app.on_event("startup")
async def _limit_threadpool() -> None:
    # Cap the anyio threadpool that runs sync route handlers so the number of
    # concurrent DB-backed requests can never exceed the SQLAlchemy pool
    # (dependencies.py: 10 + 20 = 30). Default is 40, so a traffic burst spawns
    # more sync handlers than there are connections; the excess block on
    # checkout and 500 with "QueuePool limit ... timed out", which trips the
    # block-status/invalid-claim monitors together. Capping below the pool makes
    # bursts queue briefly instead of failing.
    anyio.to_thread.current_default_thread_limiter().total_tokens = config.thread_limit


@app.middleware("http")
def log_incoming_url(request: Request, call_next):
    logging.info(f"[{request.method}] {request.url}")
    return call_next(request)


# Added after the logging middleware so CORS is the outermost user middleware:
# preflight (OPTIONS) is answered before routing. Empty env: nothing added.
setup_cors(app, config.cors_allow_origins)


@app.exception_handler(Exception)
def handle_exceptions(request: Request, e: Exception):
    log_context = getattr(e, "log_context", None)
    if log_context:
        logging.error("%s %s", e, " ".join(f"{k}={v}" for k, v in log_context.items()))
    else:
        logging.error(e)
    if type(e) in (SeasonNotFoundError, UserNotFoundError):
        status_code = HTTP_404_NOT_FOUND
    elif type(e) in (InvalidSeasonError, NotPremiumError):
        status_code = HTTP_400_BAD_REQUEST
    elif type(e) == ServerOverloadError:
        status_code = HTTP_503_SERVICE_UNAVAILABLE
    elif type(e) == ReadTimeout:
        status_code = HTTP_204_NO_CONTENT
    else:
        status_code = HTTP_500_INTERNAL_SERVER_ERROR

    return JSONResponse(status_code=status_code, content=str(e))


@app.get("/ping", tags=["Default"])
async def ping():
    # Async on purpose: served on the event loop so the k8s liveness/readiness
    # probe stays responsive even when the sync-handler threadpool is saturated
    # by DB-bound requests (e.g. a postgres stall). A *sync* /ping shares that
    # threadpool and times out under load, triggering spurious liveness restarts.
    return "pong"


@app.get(
    "/robots.txt",
    response_class=FileResponse,
    tags=["Default"],
    summary="Return robots.txt",
)
def robots():
    return "season_pass/robots.txt"


app.include_router(api.router)

if __name__ == "__main__":
    workers = config.workers
    timeout_keep_alive = config.timeout_keep_alive
    host = config.host
    port = config.port

    uvicorn.run(
        "main:app",
        reload=config.debug,
        host=host,
        port=port,
        workers=workers,
        timeout_keep_alive=timeout_keep_alive,
    )
