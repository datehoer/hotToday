"""Private HotDay data plane. Bind only to loopback or a private service network."""

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Query
from fastapi.responses import JSONResponse, StreamingResponse
from psycopg2 import OperationalError
from pydantic import AwareDatetime

from collector import (
    articles,
    db,
    diagnostics,
    jobs,
    network,
    queries,
    registry,
    snapshots,
)

from .auth import authorize
from .schemas import Collection, Compare, NetworkSettings, Resolve, Schedule, Snapshot


@asynccontextmanager
async def lifespan(app):
    with db.transaction() as cur:
        db.sync_sources(cur, registry.catalog())
    yield


app = FastAPI(title="HotDay internal", openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
router = APIRouter(prefix="/internal/v1", dependencies=[Depends(authorize)])


@app.exception_handler(jobs.Missing)
def missing(_, exc):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(ValueError)
def invalid(_, exc):
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(OperationalError)
def unavailable(_, exc):
    return JSONResponse(status_code=503, content={"detail": "Data service temporarily unavailable"})


def keys(sources=None, category=None, language=None, country=None, source_type=None):
    catalog = registry.catalog()
    selected = (
        registry.select(sources.split(","), enabled=False) if sources is not None else list(catalog)
    )
    filters = {"category": category, "language": language, "country": country, "type": source_type}
    return [
        key for key in selected if all(v is None or catalog[key].get(k) == v for k, v in filters.items())
    ]


@router.get("/sources")
def sources(
    category: str | None = None,
    language: str | None = None,
    country: str | None = None,
    source_type: str | None = None,
):
    with db.transaction() as cur:
        return {"items": queries.sources(cur, keys(None, category, language, country, source_type))}


@router.get("/sources/{source}")
@router.get("/sources/{source}/status")
def source_info(source: str):
    with db.transaction() as cur:
        return queries.source(cur, source)


@router.get("/sources/{source}/history")
def history(source: str, limit: int = Query(24, ge=1, le=200), offset: int = Query(0, ge=0)):
    with db.transaction() as cur:
        return {"items": queries.history(cur, source, limit, offset)}


@router.get("/sources/{source}/latest")
def latest(source: str, include: Literal["content", "metadata"] = "content"):
    with db.transaction() as cur:
        return queries.latest(cur, source, include == "content")


@router.patch("/sources/{source}/schedule")
def schedule(source: str, config: Schedule):
    with db.transaction() as cur:
        queries.source(cur, source)
        cur.execute(
            "UPDATE content.source SET interval_override=%s,next_due=now() WHERE source=%s",
            (config.interval_seconds, source),
        )
        return queries.source(cur, source)


@router.get("/sources/{source}/network")
def network_info(source: str):
    with db.transaction() as cur:
        return diagnostics.read(cur, source)


@router.patch("/sources/{source}/network")
def network_settings(source: str, config: NetworkSettings):
    with db.transaction() as cur:
        cur.execute("SELECT source FROM content.source WHERE source=%s FOR UPDATE", (source,))
        current = diagnostics.read(cur, source)["policy"]
        return diagnostics.save(
            cur, source, network.Policy(**{**current, **config.model_dump(exclude_unset=True)})
        )


@router.post("/sources/{source}/network/compare", status_code=202)
def compare_network(source: str, request: Compare | None = None):
    with db.transaction() as cur:
        return diagnostics.enqueue(cur, source)


@router.get("/quality")
def quality(sources: str | None = None, days: int = Query(7, ge=1, le=90)):
    with db.transaction() as cur:
        return {"items": queries.quality(cur, keys(sources), days)}


@router.get("/boards")
def boards(sources: str | None = None):
    with db.transaction() as cur:
        return {"items": queries.board_list(cur, keys(sources))}


@router.post("/collections", status_code=202)
def create_collection(request: Collection):
    with db.transaction() as cur:
        return jobs.describe(cur, jobs.submit(cur, **request.model_dump()))


@router.get("/collections/{job}")
def status(job: UUID):
    with db.transaction() as cur:
        return jobs.describe(cur, job)


@router.get("/collections/{job}/results")
def results(job: UUID, include: Literal["content", "metadata"] = "content"):
    with db.transaction() as cur:
        return queries.results(cur, job, include == "content")


@router.post("/collections/{job}/retry", status_code=202)
def retry(job: UUID):
    with db.transaction() as cur:
        return jobs.describe(cur, jobs.retry(cur, job))


@router.post("/articles/resolve", status_code=202)
def resolve(request: Resolve):
    with db.transaction() as cur:
        return jobs.describe(
            cur, jobs.submit(cur, sources=[request.source], **request.model_dump(exclude={"source"}))
        )


def boundary(value):
    if not value or isinstance(value, datetime):
        return value
    return datetime.combine(value, time.min, UTC)


@router.get("/articles")
def find(
    sources: str | None = None,
    category: str | None = None,
    language: str | None = None,
    country: str | None = None,
    source_type: str | None = None,
    since: AwareDatetime | date | None = None,
    until: AwareDatetime | date | None = None,
    content_status: Literal["complete", "abstract", "dataset", "lead", "preprint", "accepted_manuscript"] | None = None,
    include: Literal["metadata", "content"] = "metadata",
    limit: int = Query(50, ge=1, le=250),
    offset: int = Query(0, ge=0),
):
    selected = keys(sources, category, language, country, source_type)
    with db.transaction() as cur:
        return {
            "items": articles.search(
                cur,
                selected,
                since=boundary(since),
                until=boundary(until),
                kind=content_status,
                include=include == "content",
                limit=limit,
                offset=offset,
            )
        }


@router.get("/datasets")
def datasets(
    sources: str | None = None,
    since: AwareDatetime | date | None = None,
    until: AwareDatetime | date | None = None,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    with db.transaction() as cur:
        return {
            "items": articles.search(
                cur,
                keys(sources),
                since=boundary(since),
                until=boundary(until),
                datasets=True,
                limit=limit,
                offset=offset,
            )
        }


@router.get("/articles/{article}")
def detail(article: int):
    with db.transaction() as cur:
        return articles.versions(cur, article, 1)[0]


@router.get("/articles/{article}/versions")
def versions(article: int, limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0)):
    with db.transaction() as cur:
        return {"items": articles.versions(cur, article, limit, offset)}


@router.post("/articles/{article}/refresh", status_code=202)
def refresh(article: int):
    with db.transaction() as cur:
        row = articles.versions(cur, article, 1)[0]
        if row.get("event_key"):
            raise ValueError("Shared release page. Refresh the source to collect all events.")
        return jobs.describe(
            cur, jobs.submit(cur, sources=[row["source"]], url=row["hot_url"], mode="force")
        )


@router.post("/snapshots", status_code=201)
def create_snapshot(request: Snapshot):
    with db.transaction() as cur:
        return snapshots.create(cur, **request.model_dump())


@router.get("/snapshots/{identifier}")
def info(identifier: UUID):
    with db.transaction() as cur:
        return snapshots.info(cur, identifier)


@router.get("/snapshots/{identifier}/export")
def export(identifier: UUID, format: Literal["jsonl"] = "jsonl"):
    with db.transaction() as cur:
        options = snapshots.info(cur, identifier)["options"]
    return StreamingResponse(
        snapshots.export(identifier, options),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="{identifier}.jsonl"'},
    )


app.include_router(router)
