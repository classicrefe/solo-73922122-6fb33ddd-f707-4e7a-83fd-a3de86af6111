"""Pydantic request/response models and API-level exceptions."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, model_validator


class DomainError(Exception):
    """A business-rule failure mapped to a structured JSON response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = context or {}


# --------------------------------------------------------------------- input


class CartIn(BaseModel):
    cart_id: str = Field(..., min_length=1, max_length=64, description="拖车号")
    loaded_count: int = Field(..., ge=0, le=10, description="实装件数")
    label: str = Field(..., min_length=1, max_length=64, description="当前线路标签")


class BagIn(BaseModel):
    bag_id: str = Field(..., min_length=1, max_length=64, description="行李号")
    destination_line: str = Field(
        ..., min_length=1, max_length=64, description="应到线路"
    )
    possible_cart_ids: list[str] = Field(
        ...,
        min_length=1,
        max_length=4,
        description="可能所在的拖车号列表（真实位置只能是其中一辆）",
    )


class BatchCreateIn(BaseModel):
    carts: list[CartIn] = Field(
        ..., min_length=1, max_length=4, description="至多 4 辆拖车"
    )
    bags: list[BagIn] = Field(
        ..., min_length=1, max_length=10, description="至多 10 件行李"
    )


class DepartureIn(BaseModel):
    cart_id: str = Field(..., min_length=1, max_length=64, description="发车拖车号")
    observed_label: str = Field(
        ..., min_length=1, max_length=64, description="现场看到的线路标签"
    )


class ExpectedChangeIn(BaseModel):
    cart_id: str = Field(..., min_length=1, max_length=64)
    to_label: str = Field(..., min_length=1, max_length=64)
    from_label: str | None = Field(
        None, min_length=1, max_length=64, description="可选；若填写则一并核对"
    )


class ConfirmIn(BaseModel):
    plan_digest: str | None = Field(
        None, min_length=8, max_length=128, description="算单返回的 plan_digest"
    )
    changes: list[ExpectedChangeIn] | None = Field(
        None, description="可选；把算单上的换签清单原样带回核对"
    )
    worst_case_misdelivered: int | None = Field(
        None, ge=0, le=10, description="可选；把算单上的最坏件数原样带回核对"
    )

    @model_validator(mode="after")
    def require_some_expectation(self) -> "ConfirmIn":
        if self.plan_digest is None and self.changes is None:
            raise ValueError("plan_digest or changes is required to confirm a plan")
        return self


# ------------------------------------------------------------- recovery input


class RecoveryIn(BaseModel):
    bag_id: str = Field(..., min_length=1, max_length=64, description="待追回的漏扫行李号")


class RescanPairIn(BaseModel):
    bag_id: str = Field(..., min_length=1, max_length=64, description="已核实的行李号")
    cart_id: str = Field(..., min_length=1, max_length=64, description="该车号实际装此件")


class RescanIn(BaseModel):
    pairs: list[RescanPairIn] = Field(
        ...,
        min_length=1,
        max_length=10,
        description="整份已核实的行李号—车号配对表；提交后更正前一份",
    )


# -------------------------------------------------------------------- output


class CartOut(BaseModel):
    cart_id: str
    loaded_count: int
    label: str
    departed: bool
    departed_at: str | None


class BagOut(BaseModel):
    bag_id: str
    destination_line: str
    possible_cart_ids: list[str]


class BatchOut(BaseModel):
    batch_id: str
    created_at: str
    relabel_count: int
    relabeled_at: str | None
    carts: list[CartOut]
    bags: list[BagOut]
    feasible_loading_count: int
    current_worst_case_misdelivered: int
    latest_plan_digest: str | None = None
    active_recovery: "ActiveRecoveryOut | None" = None


class DepartureOut(BaseModel):
    batch_id: str
    cart_id: str
    label: str
    departed: bool
    departed_at: str


class ChangeOut(BaseModel):
    cart_id: str
    from_label: str
    to_label: str


class LabelStateOut(BaseModel):
    cart_id: str
    label: str
    departed: bool


class LoadingEntryOut(BaseModel):
    bag_id: str
    cart_id: str
    destination_line: str
    cart_label: str
    misdelivered: bool


class PlanOut(BaseModel):
    batch_id: str
    generated_at: str
    plan_digest: str
    changes: list[ChangeOut]
    labels_after: list[LabelStateOut]
    worst_case_misdelivered: int
    current_worst_case_misdelivered: int
    misdelivered_bag_ids: list[str]
    loading: list[LoadingEntryOut]
    feasible_loading_count: int
    label_scheme_count: int


class ConfirmOut(BaseModel):
    batch_id: str
    applied: bool
    relabeled_at: str
    relabel_count: int
    plan_digest: str
    previous_labels: list[LabelStateOut]
    labels: list[LabelStateOut]
    changes: list[ChangeOut]
    worst_case_misdelivered: int
    misdelivered_bag_ids: list[str]
    loading: list[LoadingEntryOut]


class HealthOut(BaseModel):
    status: str


# ------------------------------------------------------------ recovery output


class ActiveRecoveryOut(BaseModel):
    recovery_id: str
    target_bag_id: str
    status: str
    held_cart_ids: list[str]


class RescanPairOut(BaseModel):
    bag_id: str
    cart_id: str


class CandidateCartOut(BaseModel):
    cart_id: str
    label: str
    departed: bool
    departed_at: str | None
    held: bool
    actual_line: str | None = Field(
        None, description="已发车候选车的实发线路（即发车时锁定的标签）；未发车为 null"
    )


class RejectedRescanOut(BaseModel):
    rescan_id: str
    submitted_at: str
    reason: str


class RecoveryOut(BaseModel):
    recovery_id: str
    batch_id: str
    target_bag_id: str
    status: str
    created_at: str
    canceled_at: str | None
    active_rescan_id: str | None
    rescan_versions: list[str]
    rescan_pairs: list[RescanPairOut]
    feasible_loading_count: int | None
    candidate_carts: list[CandidateCartOut]
    held_cart_ids: list[str]
    last_rejected_rescan: RejectedRescanOut | None = None


class RecoveryCancelOut(BaseModel):
    recovery_id: str
    batch_id: str
    status: str
    canceled_at: str
    released_cart_ids: list[str]


# BatchOut references ActiveRecoveryOut, which is declared below.
BatchOut.model_rebuild()
