"""Shared fixtures and an independent brute-force oracle."""

from __future__ import annotations

import itertools
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "yard.db"))
    with TestClient(app) as test_client:
        yield test_client


def make_batch(client, carts, bags):
    response = client.post(
        "/batches",
        json={
            "carts": [
                {"cart_id": c[0], "loaded_count": c[1], "label": c[2]} for c in carts
            ],
            "bags": [
                {
                    "bag_id": b[0],
                    "destination_line": b[1],
                    "possible_cart_ids": list(b[2]),
                }
                for b in bags
            ],
        },
    )
    return response


def oracle(carts, bags):
    """Brute-force reference: returns (worst, changed, labels).

    ``carts`` is a list of (cart_id, loaded_count, label, departed).
    ``bags`` is a list of (bag_id, destination_line, possible_cart_ids).
    """

    cart_ids = [c[0] for c in carts]
    cart_index = {cart_id: i for i, cart_id in enumerate(cart_ids)}
    loaded = {c[0]: c[1] for c in carts}
    current = tuple(c[2] for c in carts)
    locked = {i for i, c in enumerate(carts) if c[3]}

    loadings = []
    for choice in itertools.product(*[b[2] for b in bags]):
        counts = Counter(choice)
        if all(counts.get(cart_id, 0) == loaded[cart_id] for cart_id in cart_ids):
            loadings.append(tuple(cart_index[cart_id] for cart_id in choice))
    assert loadings, "oracle case must be feasible"

    best = None
    for labels in set(itertools.permutations(current)):
        if any(labels[i] != current[i] for i in locked):
            continue
        worst = max(
            sum(
                1
                for bag, cart in zip(bags, choice)
                if labels[cart] != bag[1]
            )
            for choice in loadings
        )
        changes = sum(1 for a, b in zip(labels, current) if a != b)
        key = (worst, changes, labels)
        if best is None or key < best:
            best = key
    return best
