"""FastAPI application exposing the transfer-yard relabeling workflow."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import db
from .schemas import (
    BatchCreateIn,
    BatchOut,
    ConfirmIn,
    ConfirmOut,
    DepartureIn,
    DepartureOut,
    DomainError,
    HealthOut,
    PlanOut,
)

DB_PATH = os.environ.get("DATABASE_PATH", db.DEFAULT_DB_PATH)


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DB_PATH

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        db.init_db(path)
        yield

    app = FastAPI(
        title="转运区换签服务",
        version="1.0.0",
        description=(
            "转运区漏扫行李的整车换签接口。\n\n"
            "录入 → 登记发车 → 算单 → 确认 四步。\n\n"
            "**算单**会对每一种可能的实际装车方式穷举，按每种标签方案下错送最多的装法计分，"
            "选出最坏错送件数最少、平手时换签最少且字典序最小的方案。"
            "算单后仍可登记发车；发车使用现场所见标签核对，对不上退回。"
            "**确认**时以入账前的标签和发车记录重新核对：方案仍可行且最优才整单换签，"
            "否则整单退回且所有标签保持原样。"
        ),
        lifespan=lifespan,
    )
    app.state.db_path = path

    @app.exception_handler(DomainError)
    async def _domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
        body = {"error": exc.code, "message": exc.message}
        if exc.context:
            body["detail"] = exc.context
        return JSONResponse(status_code=exc.status_code, content=body)

    @app.get("/health", response_model=HealthOut, tags=["运维"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/batches",
        response_model=BatchOut,
        status_code=201,
        tags=["录入"],
        summary="录入一批转运记录",
    )
    def create_batch(payload: BatchCreateIn) -> dict:
        return db.create_batch(app.state.db_path, payload)

    @app.get(
        "/batches",
        response_model=list[BatchOut],
        tags=["录入"],
        summary="列出最近的转运批次",
    )
    def list_batches(limit: int = Query(50, ge=1, le=200)) -> list[dict]:
        return db.list_batches(app.state.db_path, limit)

    @app.get(
        "/batches/{batch_id}",
        response_model=BatchOut,
        tags=["录入"],
        summary="查看批次当前状态",
    )
    def get_batch(batch_id: str) -> dict:
        return db.get_batch(app.state.db_path, batch_id)

    @app.post(
        "/batches/{batch_id}/departures",
        response_model=DepartureOut,
        tags=["发车"],
        summary="登记拖车发车",
    )
    def record_departure(batch_id: str, payload: DepartureIn) -> dict:
        return db.record_departure(
            app.state.db_path, batch_id, payload.cart_id, payload.observed_label
        )

    @app.post(
        "/batches/{batch_id}/plan",
        response_model=PlanOut,
        tags=["算单"],
        summary="算出一套换签方案",
    )
    def quote_plan(batch_id: str) -> dict:
        return db.quote_plan(app.state.db_path, batch_id)

    @app.post(
        "/batches/{batch_id}/confirm",
        response_model=ConfirmOut,
        tags=["确认"],
        summary="确认并整单换签",
    )
    def confirm_plan(batch_id: str, payload: ConfirmIn) -> dict:
        return db.confirm_plan(app.state.db_path, batch_id, payload)

    return app


app = create_app()
