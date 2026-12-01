"""Pure planning logic for transfer-yard relabeling.

The state space is deliberately tiny (at most four carts and ten bags), so the
planner exhaustively enumerates every physically possible loading and every
admissible relabeling.  That keeps the minimax definition direct and auditable:

* a *loading* assigns every bag to exactly one of its possible carts while
  matching each cart's reported loaded count;
* a *labeling* gives every cart a line label while preserving the number of
  carts per line and any labels already locked by a departure;
* a labeling is scored by the worst loading for it, i.e. the loading with the
  largest number of bags sent to a cart whose line differs from the bag's
  destination line;
* the chosen plan minimizes that worst-case count, then the number of changed
  cart labels, then compares labels lexicographically for deterministic output.

Nothing in this module touches FastAPI or SQLite.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from itertools import permutations
from typing import Sequence


class PlanningError(ValueError):
    """Raised when the recorded loading facts are inconsistent."""

    def __init__(self, message: str, code: str = "invalid_loading") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CartState:
    cart_id: str
    loaded_count: int
    label: str
    departed: bool = False


@dataclass(frozen=True)
class BagState:
    bag_id: str
    destination_line: str
    possible_cart_ids: tuple[str, ...]


@dataclass(frozen=True)
class Loading:
    """One feasible bag-to-cart assignment.

    ``assignment[i]`` is the cart index for ``bags[i]``.
    ``destinations_by_cart[cart_index][line_index]`` counts how many bags
    assigned to that cart are destined for that line.
    """

    assignment: tuple[int, ...]
    destinations_by_cart: tuple[tuple[int, ...], ...]


@dataclass(frozen=True)
class Change:
    cart_id: str
    from_label: str
    to_label: str


@dataclass(frozen=True)
class Plan:
    labels: tuple[str, ...]
    changes: tuple[Change, ...]
    labels_changed: int
    worst_case_misdelivered: int
    current_worst_case_misdelivered: int
    loading: Loading
    misdelivered_bag_indexes: tuple[int, ...]
    feasible_loading_count: int
    label_scheme_count: int


@dataclass(frozen=True)
class RecoveryAnalysis:
    """Result of a baggage-recovery request.

    ``pins`` maps bag index to the cart index fixed by the accepted rescan.
    ``loadings`` holds every complete loading that simultaneously respects the
    reported loaded counts, the original candidate carts and those pins.
    ``candidate_cart_indexes`` lists the carts that carry the target bag in at
    least one of those loadings.
    """

    target_bag_index: int
    pins: tuple[tuple[int, int], ...]
    loadings: tuple[Loading, ...]
    feasible_loading_count: int
    candidate_cart_indexes: tuple[int, ...]


class YardModel:
    """Immutable view of one transfer batch plus all derived possibilities."""

    def __init__(self, carts: Sequence[CartState], bags: Sequence[BagState]) -> None:
        self.carts = tuple(carts)
        self.bags = tuple(bags)
        if not self.carts:
            raise PlanningError("at least one cart is required", "no_carts")
        if not self.bags:
            raise PlanningError("at least one bag is required", "no_bags")

        cart_ids = [c.cart_id for c in self.carts]
        if len(set(cart_ids)) != len(cart_ids):
            raise PlanningError("cart ids must be unique", "duplicate_cart_id")
        bag_ids = [b.bag_id for b in self.bags]
        if len(set(bag_ids)) != len(bag_ids):
            raise PlanningError("bag ids must be unique", "duplicate_bag_id")

        self.cart_index = {cart_id: i for i, cart_id in enumerate(cart_ids)}
        self.bag_index = {bag_id: i for i, bag_id in enumerate(bag_ids)}

        if any(c.loaded_count < 0 for c in self.carts):
            raise PlanningError("loaded counts cannot be negative", "negative_loaded_count")
        total_loaded = sum(c.loaded_count for c in self.carts)
        if total_loaded != len(self.bags):
            raise PlanningError(
                f"loaded counts total {total_loaded}, but {len(self.bags)} bags were recorded",
                "count_mismatch",
            )

        options: list[tuple[int, ...]] = []
        for bag in self.bags:
            indexes: list[int] = []
            for cart_id in bag.possible_cart_ids:
                if cart_id not in self.cart_index:
                    raise PlanningError(
                        f"bag {bag.bag_id!r} lists unknown cart {cart_id!r}",
                        "unknown_cart",
                    )
                indexes.append(self.cart_index[cart_id])
            if not indexes:
                raise PlanningError(
                    f"bag {bag.bag_id!r} has no possible cart",
                    "empty_possible_carts",
                )
            options.append(tuple(sorted(set(indexes))))
        self._options = tuple(options)

        self.lines = tuple(
            sorted(
                {c.label for c in self.carts}
                | {b.destination_line for b in self.bags}
            )
        )
        self.line_index = {line: i for i, line in enumerate(self.lines)}
        self.current_labels = tuple(c.label for c in self.carts)

        self._loadings = self._enumerate_loadings()
        if not self._loadings:
            raise PlanningError(
                "the reported loaded counts cannot be matched by any assignment of bags "
                "to their possible carts",
                "infeasible_loading",
            )
        self._loading_by_assignment = {loading.assignment: loading for loading in self._loadings}

    # ------------------------------------------------------------------ loadings

    @property
    def loadings(self) -> tuple[Loading, ...]:
        return self._loadings

    def _enumerate_loadings(
        self, pins: dict[int, int] | None = None
    ) -> tuple[Loading, ...]:
        """Enumerate every count-matching bag-to-cart assignment.

        ``pins`` optionally fixes ``bag_index -> cart_index`` (the verified
        rescan pairings).  A pinned bag has no other option and pins are
        validated by the caller before being handed here.
        """

        pins = pins or {}
        cart_count = len(self.carts)
        line_count = len(self.lines)
        remaining = [cart.loaded_count for cart in self.carts]
        # Pre-consume the pinned slots so the free bags fill what is left.
        for bag_index, cart_index in pins.items():
            if remaining[cart_index] <= 0:
                return ()
            remaining[cart_index] -= 1
        assignment = [0] * len(self.bags)
        loadings: list[Loading] = []

        def visit(bag_index: int) -> None:
            if bag_index == len(self.bags):
                counts = [[0] * line_count for _ in range(cart_count)]
                for i, bag in enumerate(self.bags):
                    ci = assignment[i]
                    counts[ci][self.line_index[bag.destination_line]] += 1
                loadings.append(
                    Loading(
                        assignment=tuple(assignment),
                        destinations_by_cart=tuple(tuple(row) for row in counts),
                    )
                )
                return
            if bag_index in pins:
                cart_index = pins[bag_index]
                assignment[bag_index] = cart_index
                visit(bag_index + 1)
                return
            for cart_index in self._options[bag_index]:
                if remaining[cart_index] > 0:
                    remaining[cart_index] -= 1
                    assignment[bag_index] = cart_index
                    visit(bag_index + 1)
                    remaining[cart_index] += 1

        visit(0)
        return tuple(loadings)

    # --------------------------------------------------------------- recovery

    def analyze_recovery(
        self,
        target_bag_id: str,
        rescan_pairs: dict[str, str] | None = None,
    ) -> RecoveryAnalysis:
        """Find the carts that may carry ``target_bag_id`` after a rescan.

        Only complete loadings are considered: each cart must end with exactly
        its reported ``loaded_count``, every bag must stay on one of its
        originally possible carts, and every verified rescan pair is honored.
        The candidate carts are precisely the carts carrying the target bag in
        at least one such complete loading.  Raises ``PlanningError`` with code
        ``rescan_infeasible`` when no complete loading exists.
        """

        if target_bag_id not in self.bag_index:
            raise PlanningError(
                f"unknown bag {target_bag_id!r}", "unknown_bag"
            )

        pins: dict[int, int] = {}
        for bag_id, cart_id in (rescan_pairs or {}).items():
            if bag_id not in self.bag_index:
                raise PlanningError(
                    f"rescan lists unknown bag {bag_id!r}", "unknown_bag"
                )
            if cart_id not in self.cart_index:
                raise PlanningError(
                    f"rescan lists unknown cart {cart_id!r}", "unknown_cart"
                )
            bag_index = self.bag_index[bag_id]
            cart_index = self.cart_index[cart_id]
            if cart_index not in self._options[bag_index]:
                raise PlanningError(
                    f"rescan puts bag {bag_id!r} on cart {cart_id!r}, which is "
                    "not among its originally recorded candidate carts",
                    "rescan_pair_not_possible",
                )
            pins[bag_index] = cart_index

        loadings = self._enumerate_loadings(pins)
        if not loadings:
            raise PlanningError(
                "the rescan pairings cannot be completed into a loading that "
                "matches every reported loaded count using the bags' original "
                "candidate carts",
                "rescan_infeasible",
            )

        target_index = self.bag_index[target_bag_id]
        candidates = sorted(
            {loading.assignment[target_index] for loading in loadings}
        )
        return RecoveryAnalysis(
            target_bag_index=target_index,
            pins=tuple(sorted(pins.items())),
            loadings=loadings,
            feasible_loading_count=len(loadings),
            candidate_cart_indexes=tuple(candidates),
        )

    def loading_for_assignment(self, assignment: Sequence[int]) -> Loading | None:
        return self._loading_by_assignment.get(tuple(assignment))

    # ------------------------------------------------------------------ scoring

    def score_labels(self, labels: Sequence[str]) -> tuple[int, Loading]:
        """Return ``(worst-case misdelivered bags, one loading attaining it)``.

        The loading returned is the first one (in enumeration order) attaining
        the maximum, which keeps the quoted arrangement deterministic.
        """

        labels = tuple(labels)
        if len(labels) != len(self.carts):
            raise PlanningError("a label is required for every cart", "missing_label")
        if Counter(labels) != Counter(self.current_labels):
            raise PlanningError(
                "relabeling must keep the number of carts on each line unchanged",
                "line_cart_count_changed",
            )
        for i, cart in enumerate(self.carts):
            if cart.departed and labels[i] != cart.label:
                raise PlanningError(
                    f"cart {cart.cart_id!r} has already departed; its label is locked",
                    "locked_cart",
                )

        worst = -1
        worst_loading: Loading | None = None
        bag_count = len(self.bags)
        for loading in self._loadings:
            correct = 0
            for cart_index, label in enumerate(labels):
                correct += loading.destinations_by_cart[cart_index][self.line_index[label]]
            misdelivered = bag_count - correct
            if misdelivered > worst:
                worst = misdelivered
                worst_loading = loading
        # There is always at least one loading and at least one bag.
        assert worst_loading is not None
        return worst, worst_loading

    # ------------------------------------------------------------------ labeling

    def candidate_labelings(self) -> tuple[tuple[str, ...], ...]:
        """All labelings that keep per-line cart counts and respect departures."""

        required = Counter(self.current_labels)
        locked_positions = [
            i for i, cart in enumerate(self.carts) if cart.departed
        ]
        free_positions = [
            i for i, cart in enumerate(self.carts) if not cart.departed
        ]

        pool_counts = required.copy()
        for i in locked_positions:
            pool_counts[self.current_labels[i]] -= 1
        if any(count < 0 for count in pool_counts.values()):
            raise PlanningError(
                "departed carts hold more labels than the recorded line counts",
                "inconsistent_locks",
            )

        pool: list[str] = []
        for label, count in pool_counts.items():
            pool.extend([label] * count)

        labelings: set[tuple[str, ...]] = set()
        for permutation in set(permutations(pool)):
            labels: list[str] = [""] * len(self.carts)
            for i in locked_positions:
                labels[i] = self.current_labels[i]
            for position, label in zip(free_positions, permutation):
                labels[position] = label
            labelings.add(tuple(labels))
        return tuple(sorted(labelings))

    def optimal_plan(self) -> Plan:
        current_worst, _ = self.score_labels(self.current_labels)
        best_key: tuple[int, int, tuple[str, ...]] | None = None
        best_labels: tuple[str, ...] | None = None
        best_loading: Loading | None = None
        best_worst = -1
        labelings = self.candidate_labelings()

        for labels in labelings:
            worst, loading = self.score_labels(labels)
            changes = sum(1 for i, label in enumerate(labels) if label != self.current_labels[i])
            key = (worst, changes, labels)
            if best_key is None or key < best_key:
                best_key = key
                best_labels = labels
                best_loading = loading
                best_worst = worst

        assert best_labels is not None and best_loading is not None
        changes_tuple = tuple(
            Change(
                cart_id=self.carts[i].cart_id,
                from_label=self.current_labels[i],
                to_label=best_labels[i],
            )
            for i in range(len(self.carts))
            if best_labels[i] != self.current_labels[i]
        )
        misdelivered = tuple(
            i
            for i, bag in enumerate(self.bags)
            if best_labels[best_loading.assignment[i]] != bag.destination_line
        )
        assert len(misdelivered) == best_worst

        return Plan(
            labels=best_labels,
            changes=changes_tuple,
            labels_changed=len(changes_tuple),
            worst_case_misdelivered=best_worst,
            current_worst_case_misdelivered=current_worst,
            loading=best_loading,
            misdelivered_bag_indexes=misdelivered,
            feasible_loading_count=len(self._loadings),
            label_scheme_count=len(labelings),
        )
