from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import paths
from app.db import init_db
from app.jobs import start_worker, stop_worker
from app.routes.ebay import router as ebay_router
from app.routes.items import router as items_router
from app.routes.queue import router as queue_router
from app.routes.lots import router as lots_router
from app.routes.plan import router as plan_router
from app.routes.vinted import router as vinted_router
from app.scheduler import start_scheduler, stop_scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    paths.photos_dir().mkdir(parents=True, exist_ok=True)
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    start_scheduler()
    start_worker()
    yield
    stop_scheduler()
    stop_worker()


def create_app() -> FastAPI:
    app = FastAPI(title="CrossLister", lifespan=lifespan)
    paths.photos_dir().mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=paths.PROJECT_ROOT / "app" / "static"), name="static")
    app.mount("/photos", StaticFiles(directory=paths.photos_dir()), name="photos")
    app.include_router(items_router)
    app.include_router(ebay_router)
    app.include_router(vinted_router)
    app.include_router(queue_router)
    app.include_router(lots_router)
    app.include_router(plan_router)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(paths.PROJECT_ROOT / "app" / "static" / "favicon.svg",
                            media_type="image/svg+xml")

    return app


app = create_app()
