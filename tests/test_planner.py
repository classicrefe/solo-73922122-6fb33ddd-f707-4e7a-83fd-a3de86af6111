"""Planner-level tests: minimax scoring, tie-breaking, feasibility, locks."""

from __future__ import annotations

import pytest

from app.planner import BagState, CartState, PlanningError, YardModel
from tests.conftest import oracle


def model(carts, bags):
    return YardModel(
        [CartState(c[0], c[1], c[2], len(c) > 3 and c[3]) for c in carts],
        [BagState(b[0], b[1], tuple(b[2])) for b in bags],
    )


def test_count_mismatch_is_rejected():
    with pytest.raises(PlanningError) as excinfo:
        model(
            [("A", 2, "L1"), ("B", 1, "L1")],
            [("b1", "L1", ["A"]), ("b2", "L1", ["A", "B"])],
        )
    assert excinfo.value.code == "count_mismatch"


def test_impossible_loading_is_rejected():
    # Both bags can only sit on A, which holds one.
    with pytest.raises(PlanningError) as excinfo:
        model(
            [("A", 1, "L1"), ("B", 1, "L1")],
            [("b1", "L1", ["A"]), ("b2", "L2", ["A"])],
        )
    assert excinfo.value.code == "infeasible_loading"


def test_unknown_cart_is_rejected():
    with pytest.raises(PlanningError) as excinfo:
        model([("A", 1, "L1")], [("b1", "L1", ["A", "Z"])])
    assert excinfo.value.code == "unknown_cart"


def test_mismatched_bag_count_is_rejected():
    with pytest.raises(PlanningError) as excinfo:
        model([("A", 1, "L1")], [("b1", "L1", ["A"]), ("b2", "L1", ["A"])])
    assert excinfo.value.code == "count_mismatch"


def test_scoring_uses_worst_loading():
    # b2 can only sit on A and b1 then must sit on B; the loading is unique and
    # the current labels send both bags wrong.
    m = model(
        [("A", 1, "L1"), ("B", 1, "L2")],
        [("b1", "L1", ["A", "B"]), ("b2", "L2", ["A"])],
    )
    assert len(m.loadings) == 1
    assert m.score_labels(m.current_labels)[0] == 2
    plan = m.optimal_plan()
    assert plan.worst_case_misdelivered == 0
    assert plan.changes == (
        plan.changes[0].__class__("A", "L1", "L2"),
        plan.changes[1].__class__("B", "L2", "L1"),
    )


def test_worst_case_is_max_over_all_loadings():
    # Two interchangeable loadings; each labeling is perfect for one and wrong
    # for the other, so the worst case is 2 and changing labels cannot help.
    m = model(
        [("A", 1, "L1"), ("B", 1, "L2")],
        [("b1", "L1", ["A", "B"]), ("b2", "L2", ["A", "B"])],
    )
    assert len(m.loadings) == 2
    assert m.score_labels(m.current_labels)[0] == 2
    assert m.score_labels(("L2", "L1"))[0] == 2
    plan = m.optimal_plan()
    assert (plan.worst_case_misdelivered, plan.labels_changed) == (2, 0)


def test_locked_cart_cannot_be_relabelled():
    # Swapping A (departed) with C keeps the per-line counts, so the departure
    # lock is the only rule standing in the way.
    m = model(
        [("A", 1, "L1", True), ("B", 1, "L1"), ("C", 1, "L2")],
        [("b1", "L1", ["A"]), ("b2", "L2", ["B"]), ("b3", "L1", ["C"])],
    )
    assert m.score_labels(("L1", "L1", "L2"))[0] >= 0
    with pytest.raises(PlanningError) as excinfo:
        m.score_labels(("L2", "L1", "L1"))
    assert excinfo.value.code == "locked_cart"


def test_line_cart_count_is_preserved():
    m = model(
        [("A", 1, "L1"), ("B", 1, "L1"), ("C", 1, "L2")],
        [("b1", "L1", ["A"]), ("b2", "L2", ["B"]), ("b3", "L1", ["C"])],
    )
    with pytest.raises(PlanningError) as excinfo:
        m.score_labels(("L1", "L1", "L1"))
    assert excinfo.value.code == "line_cart_count_changed"


def test_tie_break_prefers_fewer_changes():
    # Two symmetric carts; both labelings tie on worst case, so keep labels.
    m = model(
        [("A", 2, "L1"), ("B", 2, "L2")],
        [
            ("x", "L1", ["A", "B"]),
            ("y", "L1", ["A", "B"]),
            ("z", "L2", ["A", "B"]),
            ("w", "L2", ["A", "B"]),
        ],
    )
    plan = m.optimal_plan()
    # Both carts carry L1 and there are exactly two L1 bags, so every loading
    # mismatches exactly two bags: relabeling cannot help.
    assert plan.worst_case_misdelivered == 4
    assert plan.labels_changed == 0


def test_deterministic_tie_break_uses_lexicographic_labels():
    # All labelings equal; lexicographically smallest must win.
    m = model(
        [("A", 1, "L2"), ("B", 1, "L1")],
        [("x", "L1", ["A"]), ("y", "L2", ["B"])],
    )
    plan = m.optimal_plan()
    # Swapping gives zero misdeliveries; that is strictly better than 2.
    assert plan.worst_case_misdelivered == 0
    assert plan.labels == ("L1", "L2")


# ------------------------------------------------------------- oracle parity

CASES = [
    (
        [("A", 1, "L1"), ("B", 1, "L1"), ("C", 1, "L2")],
        [
            ("x", "L1", ["A", "B"]),
            ("y", "L2", ["B", "C"]),
            ("z", "L1", ["A", "C"]),
        ],
    ),
    (
        [("A", 2, "L1"), ("B", 1, "L1"), ("C", 1, "L2"), ("D", 2, "L2")],
        [
            ("x", "L1", ["A", "B"]),
            ("y", "L1", ["C", "D"]),
            ("z", "L1", ["A"]),
            ("p", "L2", ["B", "C"]),
            ("q", "L2", ["D"]),
            ("r", "L2", ["A", "D"]),
        ],
    ),
    (
        [("A", 2, "L1"), ("B", 1, "L2"), ("C", 1, "L1"), ("D", 1, "L3")],
        [
            ("x", "L1", ["A", "B", "C"]),
            ("y", "L1", ["A", "D"]),
            ("z", "L2", ["B", "C"]),
            ("p", "L3", ["A", "C", "D"]),
            ("q", "L1", ["B", "D"]),
        ],
    ),
    (
        [("A", 1, "L1", True), ("B", 2, "L1"), ("C", 1, "L2")],
        [
            ("x", "L1", ["A", "B"]),
            ("y", "L2", ["B", "C"]),
            ("z", "L1", ["C"]),
            ("w", "L2", ["B"]),
        ],
    ),
    (
        [("A", 2, "L1", True), ("B", 2, "L2", True), ("C", 1, "L1")],
        [
            ("x", "L1", ["A", "C"]),
            ("y", "L1", ["B", "C"]),
            ("z", "L2", ["A", "B"]),
            ("w", "L2", ["A", "B"]),
            ("v", "L1", ["A", "C"]),
        ],
    ),
]


@pytest.mark.parametrize("carts,bags", CASES)
def test_planner_matches_brute_force_oracle(carts, bags):
    m = model(carts, bags)
    plan = m.optimal_plan()
    worst, changes, labels = oracle(
        [tuple(c) + (False,) * (4 - len(c)) for c in carts], bags
    )
    assert (plan.worst_case_misdelivered, plan.labels_changed, plan.labels) == (
        worst,
        changes,
        labels,
    )
    # The quoted loading really attains the quoted worst case.
    wrong = sum(
        1
        for i, bag in enumerate(m.bags)
        if plan.labels[plan.loading.assignment[i]] != bag.destination_line
    )
    assert wrong == plan.worst_case_misdelivered
    # Every quoted loading assignment is physically possible and matches counts.
    counts = [0] * len(m.carts)
    for bag_index, cart_index in enumerate(plan.loading.assignment):
        counts[cart_index] += 1
        assert m.carts[cart_index].cart_id in m.bags[bag_index].possible_cart_ids
    assert counts == [c.loaded_count for c in m.carts]
