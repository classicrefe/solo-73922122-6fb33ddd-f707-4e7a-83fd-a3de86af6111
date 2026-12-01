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
    RecoveryCancelOut,
    RecoveryIn,
    RecoveryOut,
    RescanIn,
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
            "转运区漏扫行李的整车换签与追回接口。\n\n"
            "录入 → 登记发车 → 算单 → 确认 四步；地勤发现漏扫件需要追回时，"
            "可另行走 **追回** 流程：指定待追回行李后，服务在满足实装件数、"
            "原候选车和补扫记录的完整装法中计算候选车，拦下尚未发车的候选车；"
            "补扫提交整份已核实的行李—车号配对表，凑不出完整装法则整份退回，"
            "沿用原表和拦车范围；已发车候选车按实发线路追查。"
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

    @app.post(
        "/batches/{batch_id}/recoveries",
        response_model=RecoveryOut,
        status_code=201,
        tags=["追回"],
        summary="指定一件待追回的漏扫行李并拦下候选车",
    )
    def start_recovery(batch_id: str, payload: RecoveryIn) -> dict:
        return db.start_recovery(app.state.db_path, batch_id, payload.bag_id)

    @app.get(
        "/batches/{batch_id}/recoveries",
        response_model=RecoveryOut,
        tags=["追回"],
        summary="查询追回结果：拦车名单与已发车候选车的实发线路",
    )
    def get_recovery(batch_id: str) -> dict:
        return db.get_recovery(app.state.db_path, batch_id)

    @app.post(
        "/batches/{batch_id}/recoveries/cancel",
        response_model=RecoveryCancelOut,
        tags=["追回"],
        summary="取消拦车",
    )
    def cancel_recovery(batch_id: str) -> dict:
        return db.cancel_recovery(app.state.db_path, batch_id)

    @app.post(
        "/batches/{batch_id}/rescans",
        response_model=RecoveryOut,
        tags=["追回"],
        summary="提交整份补扫配对表（可更正前一份）",
    )
    def submit_rescan(batch_id: str, payload: RescanIn) -> dict:
        pairs = [
            {"bag_id": pair.bag_id, "cart_id": pair.cart_id}
            for pair in payload.pairs
        ]
        return db.submit_rescan(app.state.db_path, batch_id, pairs)

    return app


app = create_app()
