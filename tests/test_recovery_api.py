"""End-to-end API tests for the baggage-recovery workflow."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import make_batch

CARTS = [("A", 2, "L1"), ("B", 1, "L1"), ("C", 1, "L2")]
BAGS = [
    ("t", "L1", ["A", "B"]),
    ("x", "L1", ["A"]),
    ("y", "L2", ["A", "B"]),
    ("z", "L2", ["C"]),
]


def create_batch(client):
    response = make_batch(client, CARTS, BAGS)
    assert response.status_code == 201, response.text
    return response.json()["batch_id"]


def start(client, bid, bag="t"):
    return client.post(f"/batches/{bid}/recoveries", json={"bag_id": bag})


def rescan(client, bid, pairs):
    return client.post(
        f"/batches/{bid}/rescans", json={"pairs": [{"bag_id": b, "cart_id": c} for b, c in pairs]}
    )


def candidates_by_id(body):
    return {c["cart_id"]: c for c in body["candidate_carts"]}


# ------------------------------------------------------------- basic lifecycle


def test_start_recovery_holds_not_yet_departed_candidate_carts(client):
    bid = create_batch(client)
    response = start(client, bid)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "active"
    assert body["target_bag_id"] == "t"
    assert set(body["held_cart_ids"]) == {"A", "B"}
    assert body["active_rescan_id"] is None
    assert body["rescan_pairs"] == []
    assert body["feasible_loading_count"] is None
    carts = candidates_by_id(body)
    assert set(carts) == {"A", "B"}
    assert all(carts[name]["held"] is True for name in ("A", "B"))
    assert all(carts[name]["actual_line"] is None for name in ("A", "B"))

    # The batch summary exposes the active recovery.
    batch = client.get(f"/batches/{bid}").json()
    assert batch["active_recovery"]["target_bag_id"] == "t"
    assert set(batch["active_recovery"]["held_cart_ids"]) == {"A", "B"}


def test_unknown_bag_and_double_start_are_rejected(client):
    bid = create_batch(client)
    missing = start(client, bid, "ghost")
    assert missing.status_code == 404
    assert missing.json()["error"] == "bag_not_found"

    assert start(client, bid).status_code == 201
    again = start(client, bid)
    assert again.status_code == 409
    assert again.json()["error"] == "recovery_already_active"

    assert client.get(f"/batches/unknown/recoveries").status_code == 404


def test_cancel_releases_the_held_carts(client):
    bid = create_batch(client)
    recovery = start(client, bid).json()
    canceled = client.post(f"/batches/{bid}/recoveries/cancel")
    assert canceled.status_code == 200
    assert set(canceled.json()["released_cart_ids"]) == {"A", "B"}
    assert canceled.json()["status"] == "canceled"

    # No active recovery remains: reading it 404s and the batch summary clears.
    assert client.get(f"/batches/{bid}/recoveries").status_code == 404
    assert client.get(f"/batches/{bid}").json()["active_recovery"] is None

    # A fresh recovery can be opened after cancellation.
    assert start(client, bid).status_code == 201


def test_cancel_without_active_recovery_404s(client):
    bid = create_batch(client)
    response = client.post(f"/batches/{bid}/recoveries/cancel")
    assert response.status_code == 404
    assert response.json()["error"] == "recovery_not_found"


# -------------------------------------------------- holds interact with departures


def test_held_carts_cannot_depart_but_unheld_carts_can(client):
    bid = create_batch(client)
    start(client, bid)

    # C is not a candidate for t, so it stays free to depart.
    free = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "C", "observed_label": "L2"}
    )
    assert free.status_code == 200, free.text

    # A is held: the departure interface stops it before it leaves.
    blocked = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"}
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "cart_held"
    assert blocked.json()["detail"]["recovery_id"]

    body = client.get(f"/batches/{bid}/recoveries").json()
    assert set(body["held_cart_ids"]) == {"A", "B"}
    assert client.get(f"/batches/{bid}").json()["carts"][0]["departed"] is False


def test_departed_candidate_at_start_is_traced_by_actual_line(client):
    bid = create_batch(client)
    # B departs before the recovery is opened.
    departed = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "B", "observed_label": "L1"}
    )
    assert departed.status_code == 200

    body = start(client, bid).json()
    carts = candidates_by_id(body)
    # B can no longer be physically held; A is the only cart stopped.
    assert body["held_cart_ids"] == ["A"]
    assert carts["B"]["held"] is False
    assert carts["B"]["departed"] is True
    assert carts["B"]["actual_line"] == "L1"
    assert carts["A"]["held"] is True

    # The held cart still cannot leave; the already-departed one is reported
    # again idempotently through the ordinary departure interface.
    blocked = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"}
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "cart_held"


# ----------------------------------------------------------------- rescans


def test_infeasible_rescan_is_rejected_and_keeps_previous_state(client):
    bid = create_batch(client)
    start(client, bid)

    # B reports a single slot, but this table pins both t and y onto B: no
    # complete loading exists.
    bad = rescan(client, bid, [("t", "B"), ("x", "A"), ("y", "B"), ("z", "C")])
    assert bad.status_code == 409
    assert bad.json()["error"] == "rescan_infeasible"

    body = client.get(f"/batches/{bid}/recoveries").json()
    # Rejected: no active table, original candidate/hold scope unchanged.
    assert body["active_rescan_id"] is None
    assert set(body["held_cart_ids"]) == {"A", "B"}
    assert body["rescan_pairs"] == []
    assert body["last_rejected_rescan"]["reason"] == "rescan_infeasible"

    # An incomplete table is rejected as well, without touching the scope.
    incomplete = rescan(client, bid, [("t", "A"), ("x", "A"), ("y", "B")])
    assert incomplete.status_code == 409
    assert incomplete.json()["error"] == "rescan_incomplete"
    body = client.get(f"/batches/{bid}/recoveries").json()
    assert set(body["held_cart_ids"]) == {"A", "B"}
    assert body["last_rejected_rescan"]["reason"] == "rescan_incomplete"


def test_rescan_requires_known_bags_and_carts(client):
    bid = create_batch(client)
    start(client, bid)
    unknown_cart = rescan(
        client,
        bid,
        [("t", "Z"), ("x", "A"), ("y", "A"), ("z", "C")],
    )
    assert unknown_cart.status_code == 422
    assert unknown_cart.json()["error"] == "unknown_cart"

    unknown_bag = rescan(
        client,
        bid,
        [("t", "A"), ("x", "A"), ("y", "B"), ("ghost", "C")],
    )
    assert unknown_bag.status_code == 422
    assert unknown_bag.json()["error"] == "unknown_bag"

    duplicate = client.post(
        f"/batches/{bid}/rescans",
        json={
            "pairs": [
                {"bag_id": "t", "cart_id": "A"},
                {"bag_id": "t", "cart_id": "B"},
                {"bag_id": "x", "cart_id": "A"},
                {"bag_id": "y", "cart_id": "B"},
            ]
        },
    )
    assert duplicate.status_code == 422
    assert duplicate.json()["error"] == "duplicate_rescan_bag"


def test_accepted_rescan_adjusts_holds_and_releases_excluded_carts(client):
    bid = create_batch(client)
    start(client, bid)

    # Version 1 pins y to B, so t must be on A: B drops out of the candidates.
    first = rescan(client, bid, [("t", "A"), ("x", "A"), ("y", "B"), ("z", "C")])
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["held_cart_ids"] == ["A"]
    assert [c["cart_id"] for c in body["candidate_carts"]] == ["A"]
    assert body["feasible_loading_count"] == 1
    assert {p["bag_id"]: p["cart_id"] for p in body["rescan_pairs"]} == {
        "t": "A",
        "x": "A",
        "y": "B",
        "z": "C",
    }
    assert len(body["rescan_versions"]) == 1

    # B has been excluded and released: it may now register a departure while
    # the rescan-derived recovery stays active.
    departed = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "B", "observed_label": "L1"}
    )
    assert departed.status_code == 200

    # Version 2 corrects the table: t is now pinned to B (already departed),
    # so A is released and B is traced through its actual departure line.
    second = rescan(client, bid, [("t", "B"), ("x", "A"), ("y", "A"), ("z", "C")])
    assert second.status_code == 200, second.text
    updated = second.json()
    assert updated["held_cart_ids"] == []
    carts = candidates_by_id(updated)
    assert list(carts) == ["B"]
    assert carts["B"]["departed"] is True
    assert carts["B"]["actual_line"] == "L1"
    assert {p["bag_id"]: p["cart_id"] for p in updated["rescan_pairs"]} == {
        "t": "B",
        "x": "A",
        "y": "A",
        "z": "C",
    }
    # The first table was superseded; only the second is active.
    assert len(updated["rescan_versions"]) == 2

    # A is no longer held either.
    a_departure = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"}
    )
    assert a_departure.status_code == 200


def test_rescan_rejected_after_accepted_table_keeps_the_active_table(client):
    bid = create_batch(client)
    start(client, bid)
    good = rescan(client, bid, [("t", "A"), ("x", "A"), ("y", "B"), ("z", "C")])
    assert good.status_code == 200
    active_id = good.json()["active_rescan_id"]

    bad = rescan(client, bid, [("t", "B"), ("x", "A"), ("y", "B"), ("z", "C")])
    assert bad.status_code == 409
    assert bad.json()["error"] == "rescan_infeasible"

    body = client.get(f"/batches/{bid}/recoveries").json()
    assert body["active_rescan_id"] == active_id
    assert body["held_cart_ids"] == ["A"]
    assert {p["bag_id"]: p["cart_id"] for p in body["rescan_pairs"]} == {
        "t": "A",
        "x": "A",
        "y": "B",
        "z": "C",
    }
    assert body["last_rejected_rescan"]["reason"] == "rescan_infeasible"
    assert len(body["rescan_versions"]) == 2


def test_rescan_without_active_recovery_404s(client):
    bid = create_batch(client)
    response = rescan(client, bid, [("t", "A"), ("x", "A"), ("y", "B"), ("z", "C")])
    assert response.status_code == 404
    assert response.json()["error"] == "recovery_not_found"


def test_rescan_pair_outside_original_candidates_is_rejected(client):
    bid = create_batch(client)
    start(client, bid)
    # z's only original candidate is C; pinning it to A can never be completed.
    response = rescan(client, bid, [("t", "A"), ("x", "A"), ("y", "B"), ("z", "A")])
    assert response.status_code == 409
    assert response.json()["error"] == "rescan_pair_not_possible"

    body = client.get(f"/batches/{bid}/recoveries").json()
    assert body["active_rescan_id"] is None
    assert set(body["held_cart_ids"]) == {"A", "B"}
    assert body["last_rejected_rescan"]["reason"] == "rescan_pair_not_possible"


# ------------------------------------------------------------- persistence


def test_recovery_state_survives_an_application_restart(client, tmp_path):
    db_path = str(tmp_path / "yard.db")
    first = create_app(db_path)
    with TestClient(first) as first_client:
        response = make_batch(
            first_client,
            CARTS,
            BAGS,
        )
        bid = response.json()["batch_id"]
        first_client.post(f"/batches/{bid}/recoveries", json={"bag_id": "t"})
        first_client.post(
            f"/batches/{bid}/rescans",
            json={
                "pairs": [
                    {"bag_id": "t", "cart_id": "A"},
                    {"bag_id": "x", "cart_id": "A"},
                    {"bag_id": "y", "cart_id": "B"},
                    {"bag_id": "z", "cart_id": "C"},
                ]
            },
        )
        # C departs while the recovery is active; it is not held.
        first_client.post(
            f"/batches/{bid}/departures",
            json={"cart_id": "C", "observed_label": "L2"},
        )

    # Restart: a brand-new application process opens the same database file.
    second = create_app(db_path)
    with TestClient(second) as second_client:
        body = second_client.get(f"/batches/{bid}/recoveries").json()
        assert body["status"] == "active"
        assert body["target_bag_id"] == "t"
        assert body["held_cart_ids"] == ["A"]
        assert body["active_rescan_id"] is not None
        assert {p["bag_id"]: p["cart_id"] for p in body["rescan_pairs"]} == {
            "t": "A",
            "x": "A",
            "y": "B",
            "z": "C",
        }
        # The hold requirement is still enforced after the restart.
        blocked = second_client.post(
            f"/batches/{bid}/departures",
            json={"cart_id": "A", "observed_label": "L1"},
        )
        assert blocked.status_code == 409
        assert blocked.json()["error"] == "cart_held"

        canceled = second_client.post(f"/batches/{bid}/recoveries/cancel")
        assert canceled.status_code == 200
        assert canceled.json()["released_cart_ids"] == ["A"]
