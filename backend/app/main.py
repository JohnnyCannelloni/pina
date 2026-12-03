"""the fastapi app. run with `uvicorn app.main:app --reload`.

in production (see the Dockerfile) it also serves the built frontend, so the
app and the api share one origin.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import update
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import Scope

from app import guests
from app.config import settings
from app.db import SessionLocal
from app.models import Destination, SyncState
from app.routes import router

# without this, python only prints warnings, and the app's own info messages
# (new guests, cache hits, syncs) never reach the logs. uvicorn's loggers
# have their own handlers, so nothing is printed twice.
logging.basicConfig(
    level=settings.LOG_LEVEL,
    format="%(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    """on startup, reset destinations left in `syncing` by a previous run,
    and delete idle guests.

    nothing can be syncing before the app has started, so those rows are
    leftovers from a crash or reload. moving them back to `pending` makes them
    retryable instead of spinning forever in the ui.
    """
    with SessionLocal() as db:
        recovered = db.execute(
            update(Destination)
            .where(Destination.sync_state == SyncState.SYNCING)
            .values(
                sync_state=SyncState.PENDING,
                sync_error="The previous sync was interrupted. Retry to resume.",
            )
        ).rowcount
        db.commit()

    if recovered:
        logger.warning(
            "reset %s destination(s) left mid-sync by a previous run", recovered
        )

    # guests idle for GUEST_INACTIVE_DAYS go, with their trips, plus expired
    # rate events and cache entries. also `python -m app.guests cleanup`.
    with SessionLocal() as db:
        removed = guests.cleanup_all(db)
    if removed:
        logger.info("cleanup: %s", removed)

    yield


app = FastAPI(
    title="Pina",
    description="A travel planner. Each browser is a guest with its own trips.",
    version="0.1.0",
    lifespan=lifespan,
)

# vite proxies /api in dev and production is one origin, so this only matters
# if the frontend runs somewhere else.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)


@app.get("/health")
def health() -> dict[str, str]:
    """liveness check that doesn't touch the database."""
    return {"status": "ok"}


class FrontendFiles(StaticFiles):
    """the built frontend, with caching that suits vite's output, and
    index.html for the app's own routes.

    files under assets/ have a content hash in their names, so browsers and
    cloudflare can keep them for a year. index.html is checked every time, so
    a deploy shows up straight away.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # a page of the app, like /trips/3: the frontend's router draws
            # it, so a reload or a shared link gets index.html.
            if exc.status_code != 404 or not _is_app_route(path):
                raise
            response = await super().get_response("index.html", scope)
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable"
            if path.startswith("assets/")
            else "no-cache"
        )
        return response


def _is_app_route(path: str) -> bool:
    """a client-side route: not the api, and not a missing file like a.js."""
    first, _, _ = path.partition("/")
    last = path.rsplit("/", 1)[-1]
    return first != "api" and "." not in last


def mount_frontend(target: FastAPI, directory: Path) -> bool:
    """serve the built frontend at /, if it has been built.

    mounted last, so /api, /health and /docs are matched first. returns
    whether it was mounted.
    """
    if not (directory / "index.html").is_file():
        return False
    target.mount("/", FrontendFiles(directory=directory, html=True), name="frontend")
    return True


# in dev the folder is usually missing and vite serves the frontend instead.
if mount_frontend(app, settings.FRONTEND_DIST_DIR):
    logger.info("serving the frontend from %s", settings.FRONTEND_DIST_DIR)
