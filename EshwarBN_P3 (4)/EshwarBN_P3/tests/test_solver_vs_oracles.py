import random
import pytest
from pricing.rules import compile_rules
from pricing.solver import Solver
from pricing.engine import expand_units
from .oracles import brute_total_saving, unit_level_total_saving

SKUS = ["a", "b", "c"]
CATS = {"a": "x", "b": "x", "c": "y"}


def rand_cart(rng, max_qty=3):
    lines = []
    for s in rng.sample(SKUS, rng.randint(1, 3)):
        lines.append({"sku": s, "category": CATS[s], "unit_price": rng.choice([300, 500, 1000, 1999, 2500]),
                      "qty": rng.randint(1, max_qty)})
    return {"lines": lines}


def rand_item_rule(rng, i, kinds):
    t = rng.choice(kinds)
    base = {"id": f"R{i}", "priority": rng.randint(0, 3)}
    if rng.random() < 0.4:
        base["group"] = rng.choice(["g1", "g2"])
    tgt = rng.choice([{"sku": rng.choice(SKUS)}, {"category": rng.choice(["x", "y"])}])
    if t == "pct_off":
        return {**base, "type": t, "target": tgt, "percent": rng.choice([10, 15, 25, 40, 50])}
    if t == "fixed_off":
        return {**base, "type": t, "target": tgt, "amount": rng.choice([100, 400, 900])}
    if t == "bogo":
        b = {"sku": rng.choice(SKUS)}
        g = b if rng.random() < 0.5 else {"sku": rng.choice(SKUS)}
        return {**base, "type": t, "buy": {**b, "qty": rng.randint(1, 2)}, "get": {**g, "qty": 1}}
    s1, s2 = rng.sample(SKUS, 2)
    return {**base, "type": "bundle", "items": [{"sku": s1, "qty": 1}, {"sku": s2, "qty": 1}],
            "price": rng.choice([800, 1500, 2500])}


def setup(rules_raw, cart, visits=None):
    c = compile_rules(rules_raw)
    units, _, _ = expand_units(cart)
    items = [r for r in c.item_rules if any(True for _ in [0])]
    return c, units, c.item_rules, c.order_rules


@pytest.mark.parametrize("seed", range(250))
def test_bnb_matches_exhaustive_search(seed):
    rng = random.Random(seed)
    cart = rand_cart(rng)
    raw = [rand_item_rule(rng, i, ["pct_off", "fixed_off", "bogo", "bundle"]) for i in range(rng.randint(1, 5))]
    if rng.random() < 0.6:
        raw.append({"id": "T1", "type": "order_threshold", "min_spend": rng.choice([0, 2000, 4000]),
                    "percent": 10, **({"group": "o"} if rng.random() < .5 else {})})
    if rng.random() < 0.3:
        raw.append({"id": "T2", "type": "order_threshold", "min_spend": 3000, "amount": 500, "group": "o"})
    c, units, items, orders = setup(raw, cart)
    got = Solver(units, items, orders).solve()["saving"]
    assert got == brute_total_saving(units, items, orders)


@pytest.mark.parametrize("seed", range(120))
def test_option_policy_loses_nothing_vs_per_unit_assignment(seed):
    """pct/fixed-only: the (count, end) canonical options must reach the true
    per-unit optimum."""
    rng = random.Random(1000 + seed)
    cart = rand_cart(rng, max_qty=2)
    raw = [rand_item_rule(rng, i, ["pct_off", "fixed_off"]) for i in range(rng.randint(1, 3))]
    c, units, items, orders = setup(raw, cart)
    if len(units) > 6:
        return
    got = Solver(units, items, orders).solve()["saving"]
    assert got == unit_level_total_saving(units, items, orders)
