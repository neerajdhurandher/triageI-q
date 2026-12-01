from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .store import Store


def create_app(store: Store) -> FastAPI:
    app = FastAPI(title="TriageIQ", version="0.1.0")
    base = Path(__file__).parent
    templates = Jinja2Templates(directory=base / "templates")
    app.mount("/static", StaticFiles(directory=base / "static"), name="static")

    def missing(what: str) -> JSONResponse:
        return JSONResponse({"error": {"code": "not_found", "message": f"{what} not found",
                                       "request_id": uuid4().hex}}, status_code=404)

    @app.get("/api/v1/health")
    @app.get("/health", include_in_schema=False)
    def health():
        return store.health()

    @app.get("/api/v1/services")
    def services():
        return store.catalog.services

    @app.get("/api/v1/clusters")
    def clusters(classification: Annotated[str | None, Query(alias="class")] = None,
                 service: str | None = None, state: str | None = None):
        return store.clusters(classification, service, state)

    @app.get("/api/v1/clusters/{cid}")
    def cluster(cid: str):
        return store.detail(cid) or missing("Cluster")

    @app.get("/api/v1/clusters/{cid}/rca")
    def rca(cid: str):
        detail = store.detail(cid)
        return (detail and detail["rca"]) or missing("RCA report")

    @app.get("/api/v1/noise/ledger")
    def ledger(decision: str | None = None):
        return store.ledger(decision)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        rows = store.clusters()
        return templates.TemplateResponse(request, "board.html", {
            "clusters": rows, "health": store.health(), "count": sum(r["event_count"] for r in rows),
            "urgent": sum(r["class"] in ("Critical", "Blocker") and r["state"] == "open" for r in rows),
        })

    @app.get("/clusters/{cid}", response_class=HTMLResponse)
    def incident(request: Request, cid: str):
        detail = store.detail(cid)
        if not detail:
            return missing("Cluster")
        return templates.TemplateResponse(request, "detail.html", {"c": detail})

    @app.get("/noise", response_class=HTMLResponse)
    def noise(request: Request):
        return templates.TemplateResponse(request, "ledger.html", {"rows": store.ledger()})

    return app
