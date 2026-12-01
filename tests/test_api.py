"""End-to-end API tests for the record → depart → quote → confirm workflow."""

from __future__ import annotations

from collections import Counter

from tests.conftest import make_batch, oracle

CARTS = [("A", 2, "L1"), ("B", 1, "L1"), ("C", 1, "L2")]
BAGS = [
    ("x", "L1", ["A", "B"]),
    ("y", "L2", ["B", "C"]),
    ("z", "L1", ["A", "C"]),
    ("w", "L2", ["A", "B"]),
]


def create_ok(client, carts=CARTS, bags=BAGS):
    response = make_batch(client, carts, bags)
    assert response.status_code == 201, response.text
    return response.json()


def test_create_and_read_batch(client):
    body = create_ok(client)
    assert body["relabel_count"] == 0
    assert body["relabeled_at"] is None
    assert [c["cart_id"] for c in body["carts"]] == ["A", "B", "C"]
    assert all(not c["departed"] for c in body["carts"])
    assert body["feasible_loading_count"] > 0

    fetched = client.get(f"/batches/{body['batch_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["carts"] == body["carts"]

    listed = client.get("/batches").json()
    assert [b["batch_id"] for b in listed] == [body["batch_id"]]


def test_loaded_count_mismatch_is_rejected(client):
    # Two bags can only go on A, which reports one; B's slot cannot be filled.
    response = make_batch(
        client,
        [("A", 1, "L1"), ("B", 1, "L1")],
        [("x", "L1", ["A"]), ("y", "L1", ["A"])],
    )
    assert response.status_code == 422
    assert response.json()["error"] == "infeasible_loading"

    mismatched_total = make_batch(
        client,
        [("A", 1, "L1")],
        [("x", "L1", ["A"]), ("y", "L1", ["A"])],
    )
    assert mismatched_total.status_code == 422
    assert mismatched_total.json()["error"] == "count_mismatch"


def test_unknown_cart_in_bag_options_is_rejected(client):
    response = make_batch(
        client,
        [("A", 1, "L1")],
        [("x", "L1", ["A", "B"])],
    )
    assert response.status_code == 422
    assert response.json()["error"] == "unknown_cart"


def test_third_line_is_rejected(client):
    response = make_batch(
        client,
        [("A", 1, "L1"), ("B", 1, "L2")],
        [("x", "L1", ["A"]), ("y", "L3", ["B"])],
    )
    assert response.status_code == 422
    assert response.json()["error"] == "too_many_lines"


def test_limits_are_enforced(client):
    too_many_carts = make_batch(
        client,
        [(f"C{i}", 0, "L1") for i in range(4)] + [("C4", 1, "L1")],
        [("b1", "L1", ["C0"])],
    )
    assert too_many_carts.status_code == 422

    too_many_bags = make_batch(
        client,
        [("A", 11, "L1")],
        [(f"b{i}", "L1", ["A"]) for i in range(11)],
    )
    assert too_many_bags.status_code == 422


def test_quote_reports_changes_worst_case_and_one_loading(client):
    body = create_ok(client)
    response = client.post(f"/batches/{body['batch_id']}/plan")
    assert response.status_code == 200, response.text
    plan = response.json()

    worst, changes, labels = oracle(
        [(c["cart_id"], c["loaded_count"], c["label"], False) for c in body["carts"]],
        [(b["bag_id"], b["destination_line"], b["possible_cart_ids"]) for b in body["bags"]],
    )
    assert plan["worst_case_misdelivered"] == worst
    assert len(plan["changes"]) == changes
    assert [entry["label"] for entry in plan["labels_after"]] == list(labels)

    # The quoted loading is complete, respects possibilities and counts, and
    # indeed yields the quoted number of misdeliveries.
    loading = plan["loading"]
    assert sorted(entry["bag_id"] for entry in loading) == sorted(
        b["bag_id"] for b in body["bags"]
    )
    counts = Counter(entry["cart_id"] for entry in loading)
    assert counts == Counter({c["cart_id"]: c["loaded_count"] for c in body["carts"]})
    bags_by_id = {b["bag_id"]: b for b in body["bags"]}
    for entry in loading:
        assert entry["cart_id"] in bags_by_id[entry["bag_id"]]["possible_cart_ids"]
    assert sum(1 for entry in loading if entry["misdelivered"]) == worst
    assert sorted(e["bag_id"] for e in loading if e["misdelivered"]) == sorted(
        plan["misdelivered_bag_ids"]
    )


def test_quote_is_deterministic(client):
    body = create_ok(client)
    first = client.post(f"/batches/{body['batch_id']}/plan").json()
    second = client.post(f"/batches/{body['batch_id']}/plan").json()
    assert first["plan_digest"] == second["plan_digest"]
    assert first["changes"] == second["changes"]
    assert first["loading"] == second["loading"]


def test_departure_requires_matching_observed_label(client):
    body = create_ok(client)
    bid = body["batch_id"]

    mismatch = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L9"}
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error"] == "label_mismatch"
    assert client.get(f"/batches/{bid}").json()["carts"][0]["departed"] is False

    ok = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["departed"] is True
    assert ok.json()["label"] == "L1"

    unknown = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "Z", "observed_label": "L1"}
    )
    assert unknown.status_code == 404


def test_departure_that_breaks_the_quoted_plan_is_rejected_at_confirm(client):
    # Optimal plan moves B from L1 to L2 and C from L2 to L1.
    carts = [("A", 1, "L1"), ("B", 1, "L1"), ("C", 1, "L2")]
    bags = [("x", "L1", ["A"]), ("y", "L2", ["B"]), ("z", "L1", ["C"])]
    body = create_ok(client, carts, bags)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert {c["cart_id"] for c in plan["changes"]} == {"B", "C"}

    # B leaves while still wearing L1, so the quoted move B→L2 is now illegal.
    departed = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "B", "observed_label": "L1"}
    )
    assert departed.status_code == 200

    stale = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
    )
    assert stale.status_code == 409
    assert stale.json()["error"] == "plan_infeasible"
    # Nothing was relabeled: every cart still wears its pre-entry label.
    after = client.get(f"/batches/{bid}").json()
    assert {c["cart_id"]: c["label"] for c in after["carts"]} == {
        c["cart_id"]: c["label"] for c in body["carts"]
    }
    assert after["relabel_count"] == 0


def test_departure_that_leaves_the_quoted_plan_valid_is_applied(client):
    # The default batch's optimal plan changes nothing, so a departure that
    # matches the observed label does not invalidate it.
    body = create_ok(client)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert plan["changes"] == []

    departed = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"}
    )
    assert departed.status_code == 200

    confirmed = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert [(e["cart_id"], e["label"]) for e in confirmed.json()["labels"]] == [
        (e["cart_id"], e["label"]) for e in plan["labels_after"]
    ]
    assert confirmed.json()["labels"][0]["departed"] is True
    # Labels are unchanged, the departure is preserved, and the entry is counted.
    stored = client.get(f"/batches/{bid}").json()
    assert stored["carts"][0]["departed"] is True
    assert stored["relabel_count"] == 1

    # Confirming the same plan again is idempotent: no second entry is counted.
    again = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
    )
    assert again.status_code == 200
    assert again.json()["changes"] == []
    assert again.json()["relabel_count"] == 1


def test_confirm_applies_optimal_plan_after_departure(client):
    body = create_ok(client)
    bid = body["batch_id"]
    client.post(f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"})

    plan = client.post(f"/batches/{bid}/plan").json()
    assert all(
        entry["label"] == "L1"
        for entry in plan["labels_after"]
        if entry["cart_id"] == "A"
    )

    confirmed = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
    )
    assert confirmed.status_code == 200, confirmed.text
    result = confirmed.json()
    assert result["applied"] is True
    assert result["relabel_count"] == 1
    assert result["worst_case_misdelivered"] == plan["worst_case_misdelivered"]
    assert result["labels"] == plan["labels_after"]
    assert result["changes"] == plan["changes"]

    stored = client.get(f"/batches/{bid}").json()
    assert {c["cart_id"]: c["label"] for c in stored["carts"]} == {
        entry["cart_id"]: entry["label"] for entry in plan["labels_after"]
    }
    assert stored["relabel_count"] == 1


def test_confirm_selects_a_labeling_directly_and_validates_it(client):
    # Keeping the labels sends three L2 bags down L1 and the L1 bag down L2;
    # moving one L1 cart to L2 and D to L1 limits the worst case to 2.
    carts = [("A", 1, "L1"), ("B", 1, "L1"), ("C", 1, "L1"), ("D", 1, "L2")]
    bags = [
        ("b1", "L2", ["A"]),
        ("b2", "L2", ["B"]),
        ("b3", "L2", ["C"]),
        ("b4", "L1", ["D"]),
    ]
    body = create_ok(client, carts, bags)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert plan["worst_case_misdelivered"] == 2
    assert len(plan["changes"]) == 2

    # Re-submitting the quoted changes is accepted and revalidated.
    confirmed = client.post(
        f"/batches/{bid}/confirm",
        json={"changes": plan["changes"], "worst_case_misdelivered": 2},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["relabel_count"] == 1

    # A second batch: a suboptimal labeling is rejected and nothing changes.
    body2 = create_ok(client, carts, bags)
    bid2 = body2["batch_id"]
    rejected = client.post(
        f"/batches/{bid2}/confirm",
        json={"changes": []},
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"] == "plan_stale"
    unchanged = client.get(f"/batches/{bid2}").json()
    assert {c["cart_id"]: c["label"] for c in unchanged["carts"]} == {
        c["cart_id"]: c["label"] for c in body2["carts"]
    }
    assert unchanged["relabel_count"] == 0


def test_confirm_rejects_wrong_from_label_and_unknown_cart(client):
    # A batch whose optimal plan really moves a cart.
    carts = [("A", 1, "L1"), ("B", 1, "L1"), ("C", 1, "L2")]
    bags = [("x", "L1", ["A"]), ("y", "L2", ["B"]), ("z", "L1", ["C"])]
    body = create_ok(client, carts, bags)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert plan["worst_case_misdelivered"] == 0
    change = plan["changes"][0]

    wrong_from = client.post(
        f"/batches/{bid}/confirm",
        json={"changes": [{"cart_id": change["cart_id"], "from_label": "nope", "to_label": change["to_label"]}]},
    )
    assert wrong_from.status_code == 409
    assert wrong_from.json()["error"] == "label_mismatch"

    unknown = client.post(
        f"/batches/{bid}/confirm",
        json={"changes": [{"cart_id": "Z", "to_label": "L1"}]},
    )
    assert unknown.status_code == 422
    assert unknown.json()["error"] == "unknown_cart"


def test_confirm_rejects_wrong_worst_case_without_partial_changes(client):
    body = create_ok(client)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    response = client.post(
        f"/batches/{bid}/confirm",
        json={"plan_digest": plan["plan_digest"], "worst_case_misdelivered": 0},
    )
    assert response.status_code == 409
    unchanged = client.get(f"/batches/{bid}").json()
    assert {c["cart_id"]: c["label"] for c in unchanged["carts"]} == {
        c["cart_id"]: c["label"] for c in body["carts"]
    }


def test_confirm_requires_an_expectation(client):
    body = create_ok(client)
    response = client.post(f"/batches/{body['batch_id']}/confirm", json={})
    assert response.status_code == 422


def test_departed_cart_label_is_frozen_in_new_plan(client):
    carts = [("A", 1, "L1"), ("B", 1, "L1"), ("C", 1, "L1"), ("D", 1, "L2")]
    bags = [
        ("b1", "L2", ["A"]),
        ("b2", "L2", ["B"]),
        ("b3", "L2", ["C"]),
        ("b4", "L1", ["D"]),
    ]
    body = create_ok(client, carts, bags)
    bid = body["batch_id"]
    client.post(f"/batches/{bid}/departures", json={"cart_id": "D", "observed_label": "L2"})

    plan = client.post(f"/batches/{bid}/plan").json()
    labels = {entry["cart_id"]: entry["label"] for entry in plan["labels_after"]}
    assert labels["D"] == "L2"
    # The three free carts keep the three L1 labels among themselves; D's L2 is
    # locked.  Every bag is pinned to one cart, so no relabeling is possible and
    # all three L2 bags on L1 carts plus the L1 bag on D are wrong.
    assert Counter(labels.values())["L1"] == 3
    assert plan["worst_case_misdelivered"] == 4
    assert plan["changes"] == []


def test_unknown_batch_returns_404(client):
    assert client.get("/batches/nope").status_code == 404
    assert client.post("/batches/nope/plan").status_code == 404
    assert (
        client.post("/batches/nope/departures", json={"cart_id": "A", "observed_label": "L1"}).status_code
        == 404
    )
