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

CREATE TABLE IF NOT EXISTS recoveries (
    recovery_id        TEXT PRIMARY KEY,
    batch_id           TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    target_bag_id      TEXT NOT NULL,
    status             TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    canceled_at        TEXT,
    candidate_cart_ids TEXT NOT NULL,
    held_cart_ids      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rescans (
    rescan_id               TEXT PRIMARY KEY,
    batch_id                TEXT NOT NULL,
    recovery_id             TEXT NOT NULL REFERENCES recoveries(recovery_id) ON DELETE CASCADE,
    version                 INTEGER NOT NULL,
    status                  TEXT NOT NULL,
    submitted_at            TEXT NOT NULL,
    pairs_json              TEXT NOT NULL,
    reject_reason           TEXT,
    feasible_loading_count  INTEGER,
    UNIQUE (recovery_id, version)
);

CREATE INDEX IF NOT EXISTS idx_batches_created ON batches(created_at);
CREATE INDEX IF NOT EXISTS idx_plans_batch ON plans(batch_id);
CREATE INDEX IF NOT EXISTS idx_recoveries_batch ON recoveries(batch_id);
CREATE INDEX IF NOT EXISTS idx_rescans_recovery ON rescans(recovery_id);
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
    payload = {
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
    recovery = _fetch_active_recovery(conn, batch_id)
    if recovery is not None:
        payload["active_recovery"] = {
            "recovery_id": recovery["recovery_id"],
            "target_bag_id": recovery["target_bag_id"],
            "status": recovery["status"],
            "held_cart_ids": json.loads(recovery["held_cart_ids"]),
        }
    return payload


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
        held = _held_carts(conn, batch_id)
        if cart_id in held:
            recovery = conn.execute(
                "SELECT * FROM recoveries WHERE batch_id = ? AND status = 'active'",
                (batch_id,),
            ).fetchone()
            raise DomainError(
                409,
                "cart_held",
                f"cart {cart_id!r} is held for recovery of bag "
                f"{recovery['target_bag_id']!r} and cannot depart yet; "
                "cancel the recovery or submit an accepted rescan that "
                "excludes this cart",
                {
                    "cart_id": cart_id,
                    "recovery_id": recovery["recovery_id"],
                    "target_bag_id": recovery["target_bag_id"],
                },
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


# =============================================================== recovery
#
# Ground staff designate one missed bag for recovery.  The service computes
# which carts may physically carry that bag and *holds* (stops) the candidate
# carts that have not departed yet.  Rescans submit a complete verified
# bag/cart pairing table; a rescan is accepted only when it can be completed
# into a loading matching every reported loaded count using each bag's
# original candidate carts.  An accepted rescan replaces the previous table
# and synchronizes the hold list.  A rejected rescan changes nothing: the
# previous table and the previous hold scope stay in force.  Already departed
# candidate carts cannot be held; they are traced through their actual
# departure line instead.


def _fetch_active_recovery(
    conn: sqlite3.Connection, batch_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM recoveries WHERE batch_id = ? AND status = 'active'",
        (batch_id,),
    ).fetchone()


def _fetch_recovery_or_404(
    conn: sqlite3.Connection, batch_id: str
) -> sqlite3.Row:
    recovery = _fetch_active_recovery(conn, batch_id)
    if recovery is None:
        raise DomainError(
            404,
            "recovery_not_found",
            f"batch {batch_id!r} has no active recovery",
        )
    return recovery


def _held_carts(conn: sqlite3.Connection, batch_id: str) -> set[str]:
    recovery = _fetch_active_recovery(conn, batch_id)
    if recovery is None:
        return set()
    return set(json.loads(recovery["held_cart_ids"]))


def _active_rescan_pairs(
    conn: sqlite3.Connection, recovery_id: str
) -> dict[str, str]:
    row = conn.execute(
        "SELECT pairs_json FROM rescans WHERE recovery_id = ? AND status = 'active' "
        "ORDER BY version DESC LIMIT 1",
        (recovery_id,),
    ).fetchone()
    if row is None:
        return {}
    return {pair["bag_id"]: pair["cart_id"] for pair in json.loads(row["pairs_json"])}


def _next_rescan_version(conn: sqlite3.Connection, recovery_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS max_version FROM rescans "
        "WHERE recovery_id = ?",
        (recovery_id,),
    ).fetchone()
    return int(row["max_version"]) + 1


def _insert_rejected_rescan(
    conn: sqlite3.Connection,
    batch_id: str,
    recovery_id: str,
    pairs: list[dict[str, str]],
    reason: str,
) -> None:
    """Record a rejected rescan inside the caller's open transaction.

    Only the new ``rescans`` row is written; the active recovery row and its
    hold scope are untouched, so after commit the previous table and holds
    remain in force while the rejection stays auditable.
    """

    submitted_at = utc_now()
    version = _next_rescan_version(conn, recovery_id)
    rescan_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO rescans (rescan_id, batch_id, recovery_id, version, "
        "status, submitted_at, pairs_json, reject_reason) "
        "VALUES (?, ?, ?, ?, 'rejected', ?, ?, ?)",
        (
            rescan_id,
            batch_id,
            recovery_id,
            version,
            submitted_at,
            json.dumps(pairs, ensure_ascii=False),
            reason,
        ),
    )


def start_recovery(path: str, batch_id: str, bag_id: str) -> dict[str, Any]:
    with _transaction(path) as conn:
        _fetch_batch(conn, batch_id)
        bag_row = conn.execute(
            "SELECT 1 FROM bags WHERE batch_id = ? AND bag_id = ?",
            (batch_id, bag_id),
        ).fetchone()
        if bag_row is None:
            raise DomainError(
                404,
                "bag_not_found",
                f"bag {bag_id!r} is not part of batch {batch_id!r}",
            )
        if _fetch_active_recovery(conn, batch_id) is not None:
            raise DomainError(
                409,
                "recovery_already_active",
                "this batch already has an active recovery; cancel it first",
            )

        model = _build_model(conn, batch_id)
        try:
            analysis = model.analyze_recovery(bag_id)
        except PlanningError as exc:  # defensive: original batch was validated
            raise DomainError(409, exc.code, str(exc)) from exc

        candidate_ids = [
            model.carts[index].cart_id for index in analysis.candidate_cart_indexes
        ]
        departed_ids = {
            cart.cart_id for cart in model.carts if cart.departed
        }
        held_ids = [cart_id for cart_id in candidate_ids if cart_id not in departed_ids]

        recovery_id = uuid.uuid4().hex
        created_at = utc_now()
        conn.execute(
            "INSERT INTO recoveries (recovery_id, batch_id, target_bag_id, status, "
            "created_at, candidate_cart_ids, held_cart_ids) "
            "VALUES (?, ?, ?, 'active', ?, ?, ?)",
            (
                recovery_id,
                batch_id,
                bag_id,
                created_at,
                json.dumps(candidate_ids, ensure_ascii=False),
                json.dumps(held_ids, ensure_ascii=False),
            ),
        )
        return _recovery_payload(conn, recovery_id)


def submit_rescan(
    path: str, batch_id: str, pairs: list[dict[str, str]]
) -> dict[str, Any]:
    bag_ids = [pair["bag_id"] for pair in pairs]
    if len(bag_ids) != len(set(bag_ids)):
        raise DomainError(
            422,
            "duplicate_rescan_bag",
            "each bag may appear at most once in the rescan table",
        )

    pending_error: DomainError | None = None
    result: dict[str, Any] | None = None
    with _transaction(path) as conn:
        _fetch_batch(conn, batch_id)
        recovery = _fetch_recovery_or_404(conn, batch_id)
        recovery_id = recovery["recovery_id"]
        known_bags = {
            row["bag_id"]
            for row in conn.execute(
                "SELECT bag_id FROM bags WHERE batch_id = ?", (batch_id,)
            )
        }
        known_carts = {
            row["cart_id"]
            for row in conn.execute(
                "SELECT cart_id FROM carts WHERE batch_id = ?", (batch_id,)
            )
        }
        unknown_bags = sorted(set(bag_ids) - known_bags)
        if unknown_bags:
            raise DomainError(
                422,
                "unknown_bag",
                f"rescan lists bags not in this batch: {unknown_bags}",
                {"bag_ids": unknown_bags},
            )
        unknown_carts = sorted(
            {pair["cart_id"] for pair in pairs} - known_carts
        )
        if unknown_carts:
            raise DomainError(
                422,
                "unknown_cart",
                f"rescan lists carts not in this batch: {unknown_carts}",
                {"cart_ids": unknown_carts},
            )

        model = _build_model(conn, batch_id)
        pairs_map = {pair["bag_id"]: pair["cart_id"] for pair in pairs}
        if set(bag_ids) != known_bags:
            reason = "rescan_incomplete"
            _insert_rejected_rescan(conn, batch_id, recovery_id, pairs, reason)
            pending_error = DomainError(
                409,
                reason,
                "the rescan must be a complete table covering every bag of "
                "the batch; the previous rescan table and hold scope remain "
                "in force",
                {
                    "missing_bag_ids": sorted(known_bags - set(bag_ids)),
                    "extra_bag_ids": sorted(set(bag_ids) - known_bags),
                },
            )
        else:
            try:
                analysis = model.analyze_recovery(
                    recovery["target_bag_id"], pairs_map
                )
            except PlanningError as exc:
                _insert_rejected_rescan(
                    conn, batch_id, recovery_id, pairs, exc.code
                )
                pending_error = DomainError(
                    409,
                    exc.code,
                    f"rescan rejected: {exc}; the previous rescan table and "
                    "hold scope remain in force",
                )

        if pending_error is not None:
            # Leaving the block normally commits just the audit row; nothing
            # else changes, so the previous table and hold scope stay in force.
            pass
        else:
            # Accepted rescan: supersede the previous active table and
            # recompute the hold scope in the same transaction.
            conn.execute(
                "UPDATE rescans SET status = 'superseded' WHERE recovery_id = ? "
                "AND status = 'active'",
                (recovery_id,),
            )
            candidate_ids = [
                model.carts[index].cart_id
                for index in analysis.candidate_cart_indexes
            ]
            departed_ids = {cart.cart_id for cart in model.carts if cart.departed}
            held_ids = [
                cart_id for cart_id in candidate_ids if cart_id not in departed_ids
            ]

            rescan_id = uuid.uuid4().hex
            submitted_at = utc_now()
            version = _next_rescan_version(conn, recovery_id)
            conn.execute(
                "INSERT INTO rescans (rescan_id, batch_id, recovery_id, version, "
                "status, submitted_at, pairs_json, feasible_loading_count) "
                "VALUES (?, ?, ?, ?, 'active', ?, ?, ?)",
                (
                    rescan_id,
                    batch_id,
                    recovery_id,
                    version,
                    submitted_at,
                    json.dumps(pairs, ensure_ascii=False),
                    analysis.feasible_loading_count,
                ),
            )
            conn.execute(
                "UPDATE recoveries SET candidate_cart_ids = ?, held_cart_ids = ? "
                "WHERE recovery_id = ?",
                (
                    json.dumps(candidate_ids, ensure_ascii=False),
                    json.dumps(held_ids, ensure_ascii=False),
                    recovery_id,
                ),
            )
            result = _recovery_payload(conn, recovery_id)

    if pending_error is not None:
        raise pending_error
    assert result is not None
    return result


def cancel_recovery(path: str, batch_id: str) -> dict[str, Any]:
    with _transaction(path) as conn:
        _fetch_batch(conn, batch_id)
        recovery = _fetch_recovery_or_404(conn, batch_id)
        recovery_id = recovery["recovery_id"]
        released = json.loads(recovery["held_cart_ids"])
        canceled_at = utc_now()
        conn.execute(
            "UPDATE recoveries SET status = 'canceled', canceled_at = ? "
            "WHERE recovery_id = ?",
            (canceled_at, recovery_id),
        )
        conn.execute(
            "UPDATE rescans SET status = CASE status WHEN 'active' THEN 'superseded' "
            "ELSE status END WHERE recovery_id = ?",
            (recovery_id,),
        )
        return {
            "recovery_id": recovery_id,
            "batch_id": batch_id,
            "status": "canceled",
            "canceled_at": canceled_at,
            "released_cart_ids": released,
        }


def get_recovery(path: str, batch_id: str) -> dict[str, Any]:
    with _transaction(path) as conn:
        _fetch_batch(conn, batch_id)
        recovery = _fetch_recovery_or_404(conn, batch_id)
        return _recovery_payload(conn, recovery["recovery_id"])


def _recovery_payload(
    conn: sqlite3.Connection, recovery_id: str
) -> dict[str, Any]:
    recovery = conn.execute(
        "SELECT * FROM recoveries WHERE recovery_id = ?", (recovery_id,)
    ).fetchone()
    if recovery is None:  # pragma: no cover - defensive
        raise DomainError(404, "recovery_not_found", "recovery does not exist")

    active_rescan = conn.execute(
        "SELECT * FROM rescans WHERE recovery_id = ? AND status = 'active' "
        "ORDER BY version DESC LIMIT 1",
        (recovery_id,),
    ).fetchone()
    version_rows = conn.execute(
        "SELECT rescan_id FROM rescans WHERE recovery_id = ? ORDER BY version",
        (recovery_id,),
    ).fetchall()
    rejected = conn.execute(
        "SELECT * FROM rescans WHERE recovery_id = ? AND status = 'rejected' "
        "ORDER BY version DESC LIMIT 1",
        (recovery_id,),
    ).fetchone()

    pairs: list[dict[str, str]] = []
    if active_rescan is not None:
        pairs = [
            {"bag_id": pair["bag_id"], "cart_id": pair["cart_id"]}
            for pair in json.loads(active_rescan["pairs_json"])
        ]

    candidate_ids = json.loads(recovery["candidate_cart_ids"])
    held_ids = set(json.loads(recovery["held_cart_ids"]))
    cart_rows = {
        row["cart_id"]: row
        for row in conn.execute(
            "SELECT * FROM carts WHERE batch_id = ?", (recovery["batch_id"],)
        )
    }
    candidate_carts: list[dict[str, Any]] = []
    for cart_id in candidate_ids:
        row = cart_rows[cart_id]
        departed = bool(row["departed"])
        candidate_carts.append(
            {
                "cart_id": cart_id,
                "label": row["label"],
                "departed": departed,
                "departed_at": row["departed_at"],
                "held": cart_id in held_ids,
                # Departed candidate carts are traced via the line label that
                # was locked in at departure time.
                "actual_line": row["label"] if departed else None,
            }
        )

    return {
        "recovery_id": recovery_id,
        "batch_id": recovery["batch_id"],
        "target_bag_id": recovery["target_bag_id"],
        "status": recovery["status"],
        "created_at": recovery["created_at"],
        "canceled_at": recovery["canceled_at"],
        "active_rescan_id": active_rescan["rescan_id"] if active_rescan else None,
        "rescan_versions": [row["rescan_id"] for row in version_rows],
        "rescan_pairs": pairs,
        "feasible_loading_count": (
            active_rescan["feasible_loading_count"]
            if active_rescan is not None
            else None
        ),
        "candidate_carts": candidate_carts,
        "held_cart_ids": [
            cart_id for cart_id in candidate_ids if cart_id in held_ids
        ],
        "last_rejected_rescan": (
            None
            if rejected is None
            else {
                "rescan_id": rejected["rescan_id"],
                "submitted_at": rejected["submitted_at"],
                "reason": rejected["reject_reason"],
            }
        ),
    }
