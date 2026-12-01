"""Planner-level tests for the recovery/rescan candidate analysis."""

from __future__ import annotations

import pytest

from app.planner import BagState, CartState, PlanningError, YardModel


def build():
    # A holds 2, B holds 1, C holds 1.  x is pinned to A and z to C, so the
    # two remaining slots (one on A, one on B) are filled by t and y in
    # either order.
    carts = [
        CartState("A", 2, "L1"),
        CartState("B", 1, "L1"),
        CartState("C", 1, "L2"),
    ]
    bags = [
        BagState("t", "L1", ("A", "B")),
        BagState("x", "L1", ("A",)),
        BagState("y", "L2", ("A", "B")),
        BagState("z", "L2", ("C",)),
    ]
    return YardModel(carts, bags)


def cart_names(model, indexes):
    return {model.carts[i].cart_id for i in indexes}


def test_candidates_without_rescan_span_every_compatible_loading():
    model = build()
    analysis = model.analyze_recovery("t")
    assert cart_names(model, analysis.candidate_cart_indexes) == {"A", "B"}
    assert analysis.feasible_loading_count == 2
    assert analysis.pins == ()
    # Every retained loading really carries t on one of the candidates and
    # still matches each cart's loaded count.
    for loading in analysis.loadings:
        ti = model.bag_index["t"]
        assert model.carts[loading.assignment[ti]].cart_id in {"A", "B"}
        counts = [0] * len(model.carts)
        for cart_index in loading.assignment:
            counts[cart_index] += 1
        assert counts == [2, 1, 1]


def test_rescan_pins_narrow_the_candidates():
    model = build()
    # Without pins both A and B can carry t, depending on how t and y swap.
    assert cart_names(model, model.analyze_recovery("t").candidate_cart_indexes) == {
        "A",
        "B",
    }

    # Pinning y onto B fills B's single slot, so t must end up on A.
    pinned_a = model.analyze_recovery("t", {"y": "B", "z": "C"})
    assert cart_names(model, pinned_a.candidate_cart_indexes) == {"A"}
    assert pinned_a.feasible_loading_count == 1

    # Pinning y onto A (together with the A-only x) fills A, leaving B for t.
    pinned_b = model.analyze_recovery("t", {"y": "A", "x": "A", "z": "C"})
    assert cart_names(model, pinned_b.candidate_cart_indexes) == {"B"}
    assert pinned_b.feasible_loading_count == 1


def test_rescan_pins_are_part_of_every_retained_loading():
    model = build()
    analysis = model.analyze_recovery("t", {"y": "B", "z": "C"})
    yi, zi = model.bag_index["y"], model.bag_index["z"]
    for loading in analysis.loadings:
        assert model.carts[loading.assignment[yi]].cart_id == "B"
        assert model.carts[loading.assignment[zi]].cart_id == "C"


def test_rescan_that_overfills_a_cart_is_infeasible():
    model = build()
    # B reports one slot but both t and y are pinned onto it.
    with pytest.raises(PlanningError) as excinfo:
        model.analyze_recovery("t", {"t": "B", "y": "B", "x": "A", "z": "C"})
    assert excinfo.value.code == "rescan_infeasible"


def test_rescan_pair_outside_original_candidates_is_rejected():
    model = build()
    with pytest.raises(PlanningError) as excinfo:
        model.analyze_recovery("t", {"x": "B"})
    assert excinfo.value.code == "rescan_pair_not_possible"


def test_rescan_unknown_bag_and_cart():
    model = build()
    with pytest.raises(PlanningError) as excinfo:
        model.analyze_recovery("t", {"nope": "A"})
    assert excinfo.value.code == "unknown_bag"
    with pytest.raises(PlanningError) as excinfo:
        model.analyze_recovery("t", {"x": "Z"})
    assert excinfo.value.code == "unknown_cart"
    with pytest.raises(PlanningError) as excinfo:
        model.analyze_recovery("ghost")
    assert excinfo.value.code == "unknown_bag"


def test_rescan_that_leaves_no_way_to_fill_counts_is_infeasible():
    # Every pair stays inside the original candidate carts, but the pins put
    # three bags on A which only reports two slots, and leave C impossible to
    # fill (z is the only bag that can go there).
    model = build()
    with pytest.raises(PlanningError) as excinfo:
        model.analyze_recovery(
            "t", {"t": "A", "x": "A", "y": "A", "z": "C"}
        )
    assert excinfo.value.code == "rescan_infeasible"
