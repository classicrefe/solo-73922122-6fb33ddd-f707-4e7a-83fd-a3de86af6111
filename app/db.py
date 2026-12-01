"""SQLite persistence and the transactional relabeling workflow."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from .planner import BagState, CartState, Change, Loading, Plan, PlanningError, YardModel
from .schemas import BatchCreateIn, ConfirmIn, DomainError

DEFAULT_DB_PATH = os.environ.get("DATABASE_PATH", os.path.join("data", "yard.db"))
MAX_LINES = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id      TEXT PRIMARY KEY,
    created_at    TEXT NOT NULL,
    relabel_count INTEGER NOT NULL DEFAULT 0,
    relabeled_at  TEXT
);

CREATE TABLE IF NOT EXISTS carts (
    batch_id      TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    ordinal       INTEGER NOT NULL,
    cart_id       TEXT NOT NULL,
    loaded_count  INTEGER NOT NULL,
    label         TEXT NOT NULL,
    departed      INTEGER NOT NULL DEFAULT 0,
    departed_at   TEXT,
    PRIMARY KEY (batch_id, cart_id),
    UNIQUE (batch_id, ordinal)
);

CREATE TABLE IF NOT EXISTS bags (
    batch_id         TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    ordinal          INTEGER NOT NULL,
    bag_id           TEXT NOT NULL,
    destination_line TEXT NOT NULL,
    PRIMARY KEY (batch_id, bag_id),
    UNIQUE (batch_id, ordinal)
);

CREATE TABLE IF NOT EXISTS bag_possible_carts (
    batch_id TEXT NOT NULL,
    bag_id   TEXT NOT NULL,
    ordinal  INTEGER NOT NULL,
    cart_id  TEXT NOT NULL,
    PRIMARY KEY (batch_id, bag_id, ordinal),
    FOREIGN KEY (batch_id, bag_id) REFERENCES bags(batch_id, bag_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS departures (
    batch_id    TEXT NOT NULL,
    cart_id     TEXT NOT NULL,
    label       TEXT NOT NULL,
    departed_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, cart_id),
    FOREIGN KEY (batch_id, cart_id) REFERENCES carts(batch_id, cart_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS plans (
    plan_digest   TEXT PRIMARY KEY,
    batch_id      TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    created_at    TEXT NOT NULL,
    state_digest  TEXT NOT NULL,
    target_labels TEXT NOT NULL,
    worst_case    INTEGER NOT NULL,
    labels_changed INTEGER NOT NULL,
    applied_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_batches_created ON batches(created_at);
CREATE INDEX IF NOT EXISTS idx_plans_batch ON plans(batch_id);
"""

_WRITE_LOCK = threading.RLock()
_SCHEMA_READY: set[str] = set()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _connect(path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(path: str) -> None:
    with _WRITE_LOCK:
        conn = _connect(path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA)
        finally:
            conn.close()
        _SCHEMA_READY.add(os.path.abspath(path))


@contextmanager
def _transaction(path: str) -> Iterator[sqlite3.Connection]:
    """Serialized ``BEGIN IMMEDIATE`` transaction shared by reads and writes."""

    with _WRITE_LOCK:
        conn = _connect(path)
        try:
            if os.path.abspath(path) not in _SCHEMA_READY:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.executescript(_SCHEMA)
                _SCHEMA_READY.add(os.path.abspath(path))
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


# --------------------------------------------------------------- row mapping


def _fetch_batch(conn: sqlite3.Connection, batch_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "batch_not_found", f"batch {batch_id!r} does not exist")
    return row


def _fetch_carts(conn: sqlite3.Connection, batch_id: str) -> list[CartState]:
    rows = conn.execute(
        "SELECT * FROM carts WHERE batch_id = ? ORDER BY ordinal", (batch_id,)
    ).fetchall()
    return [
        CartState(
            cart_id=row["cart_id"],
            loaded_count=row["loaded_count"],
            label=row["label"],
            departed=bool(row["departed"]),
        )
        for row in rows
    ]


def _fetch_bags(conn: sqlite3.Connection, batch_id: str) -> list[BagState]:
    rows = conn.execute(
        "SELECT * FROM bags WHERE batch_id = ? ORDER BY ordinal", (batch_id,)
    ).fetchall()
    possible: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT bag_id, cart_id FROM bag_possible_carts WHERE batch_id = ? "
        "ORDER BY bag_id, ordinal",
        (batch_id,),
    ):
        possible.setdefault(row["bag_id"], []).append(row["cart_id"])
    return [
        BagState(
            bag_id=row["bag_id"],
            destination_line=row["destination_line"],
            possible_cart_ids=tuple(possible.get(row["bag_id"], [])),
        )
        for row in rows
    ]


def _build_model(conn: sqlite3.Connection, batch_id: str) -> YardModel:
    carts = _fetch_carts(conn, batch_id)
    bags = _fetch_bags(conn, batch_id)
    try:
        return YardModel(carts, bags)
    except PlanningError as exc:
        # Persisted batches passed validation when created; this is defensive.
        raise DomainError(
            409, exc.code, f"stored batch is inconsistent: {exc}"
        ) from exc


# ------------------------------------------------------------------- digests


def _state_digest(
    batch_id: str, carts: list[CartState], bags: list[BagState]
) -> str:
    payload = {
        "batch_id": batch_id,
        "carts": [
            {
                "cart_id": cart.cart_id,
                "loaded_count": cart.loaded_count,
                "label": cart.label,
                "departed": cart.departed,
            }
            for cart in carts
        ],
        "bags": [
            {
                "bag_id": bag.bag_id,
                "destination_line": bag.destination_line,
                "possible_cart_ids": sorted(set(bag.possible_cart_ids)),
            }
            for bag in bags
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# --------------------------------------------------------------- serializers


def _cart_rows(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    return [
        {
            "cart_id": row["cart_id"],
            "loaded_count": row["loaded_count"],
            "label": row["label"],
            "departed": bool(row["departed"]),
            "departed_at": row["departed_at"],
        }
        for row in conn.execute(
            "SELECT * FROM carts WHERE batch_id = ? ORDER BY ordinal", (batch_id,)
        )
    ]


def _bag_rows(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    possible: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT bag_id, cart_id FROM bag_possible_carts WHERE batch_id = ? "
        "ORDER BY bag_id, ordinal",
        (batch_id,),
    ):
        possible.setdefault(row["bag_id"], []).append(row["cart_id"])
    return [
        {
            "bag_id": row["bag_id"],
            "destination_line": row["destination_line"],
            "possible_cart_ids": possible.get(row["bag_id"], []),
        }
        for row in conn.execute(
            "SELECT * FROM bags WHERE batch_id = ? ORDER BY ordinal", (batch_id,)
        )
    ]


def _batch_payload(conn: sqlite3.Connection, batch_id: str) -> dict[str, Any]:
    row = _fetch_batch(conn, batch_id)
    carts = _fetch_carts(conn, batch_id)
    bags = _fetch_bags(conn, batch_id)
    try:
        model = YardModel(carts, bags)
    except PlanningError as exc:
        raise DomainError(409, exc.code, f"stored batch is inconsistent: {exc}") from exc
    current_worst, _ = model.score_labels(model.current_labels)
    latest_plan = conn.execute(
        "SELECT plan_digest FROM plans WHERE batch_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (batch_id,),
    ).fetchone()
    return {
        "batch_id": row["batch_id"],
        "created_at": row["created_at"],
        "relabel_count": row["relabel_count"],
        "relabeled_at": row["relabeled_at"],
        "carts": _cart_rows(conn, batch_id),
        "bags": _bag_rows(conn, batch_id),
        "feasible_loading_count": len(model.loadings),
        "current_worst_case_misdelivered": current_worst,
        "latest_plan_digest": latest_plan["plan_digest"] if latest_plan else None,
    }


def _loading_entries(
    model: YardModel, labels: tuple[str, ...], loading: Loading
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for bag_index, bag in enumerate(model.bags):
        cart_index = loading.assignment[bag_index]
        cart = model.carts[cart_index]
        cart_label = labels[cart_index]
        entries.append(
            {
                "bag_id": bag.bag_id,
                "cart_id": cart.cart_id,
                "destination_line": bag.destination_line,
                "cart_label": cart_label,
                "misdelivered": cart_label != bag.destination_line,
            }
        )
    return entries


def _plan_payload(
    batch_id: str, model: YardModel, plan: Plan, digest: str, generated_at: str
) -> dict[str, Any]:
    return {
        "batch_id": batch_id,
        "generated_at": generated_at,
        "plan_digest": digest,
        "changes": [
            {
                "cart_id": change.cart_id,
                "from_label": change.from_label,
                "to_label": change.to_label,
            }
            for change in plan.changes
        ],
        "labels_after": [
            {
                "cart_id": cart.cart_id,
                "label": plan.labels[i],
                "departed": cart.departed,
            }
            for i, cart in enumerate(model.carts)
        ],
        "worst_case_misdelivered": plan.worst_case_misdelivered,
        "current_worst_case_misdelivered": plan.current_worst_case_misdelivered,
        "misdelivered_bag_ids": [
            model.bags[i].bag_id for i in plan.misdelivered_bag_indexes
        ],
        "loading": _loading_entries(model, plan.labels, plan.loading),
        "feasible_loading_count": plan.feasible_loading_count,
        "label_scheme_count": plan.label_scheme_count,
    }


# ---------------------------------------------------------------- operations


def create_batch(path: str, payload: BatchCreateIn) -> dict[str, Any]:
    cart_ids = [cart.cart_id for cart in payload.carts]
    if len(set(cart_ids)) != len(cart_ids):
        raise DomainError(422, "duplicate_cart_id", "cart ids must be unique")
    bag_ids = [bag.bag_id for bag in payload.bags]
    if len(set(bag_ids)) != len(bag_ids):
        raise DomainError(422, "duplicate_bag_id", "bag ids must be unique")

    carts = [
        CartState(
            cart_id=cart.cart_id,
            loaded_count=cart.loaded_count,
            label=cart.label,
            departed=False,
        )
        for cart in payload.carts
    ]
    bags = [
        BagState(
            bag_id=bag.bag_id,
            destination_line=bag.destination_line,
            possible_cart_ids=tuple(dict.fromkeys(bag.possible_cart_ids)),
        )
        for bag in payload.bags
    ]
    lines = {cart.label for cart in carts} | {bag.destination_line for bag in bags}
    if len(lines) > MAX_LINES:
        raise DomainError(
            422,
            "too_many_lines",
            f"this yard only has {MAX_LINES} connecting lines, but "
            f"{len(lines)} appear: {sorted(lines)}",
        )
    try:
        YardModel(carts, bags)
    except PlanningError as exc:
        raise DomainError(422, exc.code, str(exc)) from exc

    batch_id = uuid.uuid4().hex
    created_at = utc_now()
    with _transaction(path) as conn:
        conn.execute(
            "INSERT INTO batches (batch_id, created_at) VALUES (?, ?)",
            (batch_id, created_at),
        )
        for ordinal, cart in enumerate(carts):
            conn.execute(
                "INSERT INTO carts (batch_id, ordinal, cart_id, loaded_count, label) "
                "VALUES (?, ?, ?, ?, ?)",
                (batch_id, ordinal, cart.cart_id, cart.loaded_count, cart.label),
            )
        for ordinal, bag in enumerate(bags):
            conn.execute(
                "INSERT INTO bags (batch_id, ordinal, bag_id, destination_line) "
                "VALUES (?, ?, ?, ?)",
                (batch_id, ordinal, bag.bag_id, bag.destination_line),
            )
            for possible_ordinal, cart_id in enumerate(bag.possible_cart_ids):
                conn.execute(
                    "INSERT INTO bag_possible_carts (batch_id, bag_id, ordinal, cart_id) "
                    "VALUES (?, ?, ?, ?)",
                    (batch_id, bag.bag_id, possible_ordinal, cart_id),
                )
        return _batch_payload(conn, batch_id)


def get_batch(path: str, batch_id: str) -> dict[str, Any]:
    with _transaction(path) as conn:
        return _batch_payload(conn, batch_id)


def list_batches(path: str, limit: int = 50) -> list[dict[str, Any]]:
    with _transaction(path) as conn:
        rows = conn.execute(
            "SELECT batch_id FROM batches ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_batch_payload(conn, row["batch_id"]) for row in rows]


def record_departure(
    path: str, batch_id: str, cart_id: str, observed_label: str
) -> dict[str, Any]:
    with _transaction(path) as conn:
        _fetch_batch(conn, batch_id)
        row = conn.execute(
            "SELECT * FROM carts WHERE batch_id = ? AND cart_id = ?",
            (batch_id, cart_id),
        ).fetchone()
        if row is None:
            raise DomainError(
                404,
                "cart_not_found",
                f"cart {cart_id!r} is not part of batch {batch_id!r}",
            )
        if observed_label != row["label"]:
            raise DomainError(
                409,
                "label_mismatch",
                f"cart {cart_id!r} currently carries label {row['label']!r}, "
                f"not the reported {observed_label!r}",
                {"cart_id": cart_id, "current_label": row["label"]},
            )
        if not row["departed"]:
            departed_at = utc_now()
            conn.execute(
                "UPDATE carts SET departed = 1, departed_at = ? "
                "WHERE batch_id = ? AND cart_id = ?",
                (departed_at, batch_id, cart_id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO departures (batch_id, cart_id, label, departed_at) "
                "VALUES (?, ?, ?, ?)",
                (batch_id, cart_id, row["label"], departed_at),
            )
        updated = conn.execute(
            "SELECT * FROM carts WHERE batch_id = ? AND cart_id = ?",
            (batch_id, cart_id),
        ).fetchone()
        return {
            "batch_id": batch_id,
            "cart_id": cart_id,
            "label": updated["label"],
            "departed": bool(updated["departed"]),
            "departed_at": updated["departed_at"],
        }


def _plan_digest(
    batch_id: str,
    state_digest: str,
    labels: tuple[str, ...],
    worst_case: int,
    changes_count: int,
) -> str:
    payload = {
        "batch_id": batch_id,
        "state": state_digest,
        "labels": list(labels),
        "worst_case": worst_case,
        "changes": changes_count,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def quote_plan(path: str, batch_id: str) -> dict[str, Any]:
    with _transaction(path) as conn:
        _fetch_batch(conn, batch_id)
        carts = _fetch_carts(conn, batch_id)
        bags = _fetch_bags(conn, batch_id)
        model = _build_model(conn, batch_id)
        state_digest = _state_digest(batch_id, carts, bags)
        plan = model.optimal_plan()
        digest = _plan_digest(
            batch_id,
            state_digest,
            plan.labels,
            plan.worst_case_misdelivered,
            plan.labels_changed,
        )
        generated_at = utc_now()
        conn.execute(
            "INSERT OR IGNORE INTO plans "
            "(plan_digest, batch_id, created_at, state_digest, target_labels, "
            " worst_case, labels_changed) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                digest,
                batch_id,
                generated_at,
                state_digest,
                json.dumps(list(plan.labels), ensure_ascii=False),
                plan.worst_case_misdelivered,
                plan.labels_changed,
            ),
        )
        return _plan_payload(batch_id, model, plan, digest, generated_at)


def _target_labels_from_changes(
    model: YardModel, changes: list[Any]
) -> tuple[str, ...]:
    by_cart = {cart.cart_id: i for i, cart in enumerate(model.carts)}
    targets = list(model.current_labels)
    seen: set[str] = set()
    for change in changes:
        if change.cart_id not in by_cart:
            raise DomainError(
                422,
                "unknown_cart",
                f"cart {change.cart_id!r} is not part of this batch",
            )
        if change.cart_id in seen:
            raise DomainError(
                422,
                "duplicate_change",
                f"cart {change.cart_id!r} appears more than once in the change list",
            )
        seen.add(change.cart_id)
        index = by_cart[change.cart_id]
        if change.from_label is not None and change.from_label != model.current_labels[index]:
            raise DomainError(
                409,
                "label_mismatch",
                f"cart {change.cart_id!r} currently carries label "
                f"{model.current_labels[index]!r}, not the reported {change.from_label!r}",
                {
                    "cart_id": change.cart_id,
                    "current_label": model.current_labels[index],
                },
            )
        targets[index] = change.to_label
    return tuple(targets)


def _validate_target_as_optimal(
    model: YardModel, target: tuple[str, ...]
) -> Plan:
    """Ensure ``target`` is feasible and optimal under the current state."""

    try:
        worst, loading = model.score_labels(target)
    except PlanningError as exc:
        raise DomainError(
            409,
            "plan_infeasible",
            f"the quoted plan can no longer be applied: {exc}",
            {"reason": exc.code},
        ) from exc

    optimal = model.optimal_plan()
    changes = tuple(
        i for i, label in enumerate(target) if label != model.current_labels[i]
    )
    if (
        worst != optimal.worst_case_misdelivered
        or len(changes) != optimal.labels_changed
    ):
        raise DomainError(
            409,
            "plan_stale",
            "the quoted plan is no longer feasible-and-optimal for the current "
            "labels and departure records; please request a fresh plan",
            {
                "quoted_worst_case_misdelivered": worst,
                "current_optimal_worst_case_misdelivered": optimal.worst_case_misdelivered,
                "quoted_labels_changed": len(changes),
                "current_optimal_labels_changed": optimal.labels_changed,
            },
        )

    misdelivered = tuple(
        i
        for i, bag in enumerate(model.bags)
        if target[loading.assignment[i]] != bag.destination_line
    )
    return Plan(
        labels=target,
        changes=tuple(
            Change(
                cart_id=model.carts[i].cart_id,
                from_label=model.current_labels[i],
                to_label=target[i],
            )
            for i in range(len(model.carts))
            if target[i] != model.current_labels[i]
        ),
        labels_changed=len(changes),
        worst_case_misdelivered=worst,
        current_worst_case_misdelivered=optimal.current_worst_case_misdelivered,
        loading=loading,
        misdelivered_bag_indexes=misdelivered,
        feasible_loading_count=optimal.feasible_loading_count,
        label_scheme_count=optimal.label_scheme_count,
    )


def confirm_plan(path: str, batch_id: str, payload: ConfirmIn) -> dict[str, Any]:
    with _transaction(path) as conn:
        _fetch_batch(conn, batch_id)
        carts = _fetch_carts(conn, batch_id)
        bags = _fetch_bags(conn, batch_id)
        model = _build_model(conn, batch_id)
        state_digest = _state_digest(batch_id, carts, bags)

        if payload.changes is not None:
            target = _target_labels_from_changes(model, payload.changes)
            plan = _validate_target_as_optimal(model, target)
        else:
            row = conn.execute(
                "SELECT * FROM plans WHERE plan_digest = ?", (payload.plan_digest,)
            ).fetchone()
            if row is None or row["batch_id"] != batch_id:
                raise DomainError(
                    409,
                    "plan_stale",
                    "this plan digest is not known for the batch; please request a "
                    "fresh plan",
                )
            target = tuple(json.loads(row["target_labels"]))
            # Revalidate against the labels and departures recorded immediately
            # before this entry, not against the state at quotation time.
            plan = _validate_target_as_optimal(model, target)

        if (
            payload.worst_case_misdelivered is not None
            and payload.worst_case_misdelivered != plan.worst_case_misdelivered
        ):
            raise DomainError(
                409,
                "plan_stale",
                "the reported worst-case misdelivery count does not match the "
                "revalidated plan",
                {
                    "reported": payload.worst_case_misdelivered,
                    "revalidated": plan.worst_case_misdelivered,
                },
            )

        plan_digest = _plan_digest(
            batch_id,
            state_digest,
            plan.labels,
            plan.worst_case_misdelivered,
            plan.labels_changed,
        )
        applied_row = conn.execute(
            "SELECT applied_at FROM plans WHERE plan_digest = ?", (plan_digest,)
        ).fetchone()
        if applied_row is not None and applied_row["applied_at"] is not None:
            # The same labels are already in place and revalidation above still
            # holds: answer idempotently instead of double-counting an entry.
            return {
                "batch_id": batch_id,
                "applied": True,
                "relabeled_at": _fetch_batch(conn, batch_id)["relabeled_at"],
                "relabel_count": _fetch_batch(conn, batch_id)["relabel_count"],
                "plan_digest": plan_digest,
                "previous_labels": _cart_rows(conn, batch_id),
                "labels": _cart_rows(conn, batch_id),
                "changes": [],
                "worst_case_misdelivered": plan.worst_case_misdelivered,
                "misdelivered_bag_ids": [
                    model.bags[i].bag_id for i in plan.misdelivered_bag_indexes
                ],
                "loading": _loading_entries(model, plan.labels, plan.loading),
            }
        previous = [
            {
                "cart_id": cart.cart_id,
                "label": model.current_labels[i],
                "departed": cart.departed,
            }
            for i, cart in enumerate(model.carts)
        ]
        relabeled_at = utc_now()
        # The whole plan is applied in one transaction; any failure above has
        # already returned without touching a single label.
        for i, cart in enumerate(model.carts):
            if plan.labels[i] != model.current_labels[i]:
                conn.execute(
                    "UPDATE carts SET label = ? WHERE batch_id = ? AND cart_id = ?",
                    (plan.labels[i], batch_id, cart.cart_id),
                )
        conn.execute(
            "UPDATE batches SET relabel_count = relabel_count + 1, relabeled_at = ? "
            "WHERE batch_id = ?",
            (relabeled_at, batch_id),
        )
        conn.execute(
            "INSERT OR REPLACE INTO plans "
            "(plan_digest, batch_id, created_at, state_digest, target_labels, "
            " worst_case, labels_changed, applied_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                plan_digest,
                batch_id,
                relabeled_at,
                state_digest,
                json.dumps(list(plan.labels), ensure_ascii=False),
                plan.worst_case_misdelivered,
                plan.labels_changed,
                relabeled_at,
            ),
        )
        batch_row = _fetch_batch(conn, batch_id)

        return {
            "batch_id": batch_id,
            "applied": True,
            "relabeled_at": batch_row["relabeled_at"],
            "relabel_count": batch_row["relabel_count"],
            "plan_digest": plan_digest,
            "previous_labels": previous,
            "labels": [
                {
                    "cart_id": cart.cart_id,
                    "label": plan.labels[i],
                    "departed": cart.departed,
                }
                for i, cart in enumerate(model.carts)
            ],
            "changes": [
                {
                    "cart_id": change.cart_id,
                    "from_label": change.from_label,
                    "to_label": change.to_label,
                }
                for change in plan.changes
            ],
            "worst_case_misdelivered": plan.worst_case_misdelivered,
            "misdelivered_bag_ids": [
                model.bags[i].bag_id for i in plan.misdelivered_bag_indexes
            ],
            "loading": _loading_entries(model, plan.labels, plan.loading),
        }
