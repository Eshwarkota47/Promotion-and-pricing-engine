"""Golden carts whose expected totals were worked out BY HAND (not produced by the
oracle), one per hard family. If the solver and a human disagree, the human is right.
Each case also shows the total a priority-order greedy would reach."""
import pytest
from harness.greedy import greedy_total
from pricing.engine import expand_units, quote
from pricing.rules import compile_rules


def L(sku, price, qty=1, cat=""):
    return {"sku": sku, "category": cat, "unit_price": price, "qty": qty}


CASES = {
    # 2 shirts@2000 + cap@1000 = 5000. X (prio 9): buy 2 shirts, cap free = -1000 -> 4000 (greedy).
    # Y: 40% off shirts = -800 each = -1600 -> 3400 (best; X and Y compete for the shirts).
    "shirts_vs_bogo": dict(
        rules=[{"id": "X", "type": "bogo", "priority": 9, "buy": {"sku": "shirt", "qty": 2}, "get": {"sku": "cap", "qty": 1}},
               {"id": "Y", "type": "pct_off", "priority": 1, "percent": 40, "target": {"sku": "shirt"}}],
        cart=[L("shirt", 2000, 2), L("cap", 1000)], total=3400, greedy=4000),
    # a,a,b @1000. Bundle(a+b)=1500 (-500). pct 30% on a (-300 each). Priority makes greedy take pct first (-600).
    # Best: bundle(a1,b) -500 + pct on a2 -300 = -800 -> 2200.
    "bundle_plus_pct": dict(
        rules=[{"id": "P", "type": "pct_off", "priority": 9, "percent": 30, "target": {"sku": "a"}},
               {"id": "B", "type": "bundle", "priority": 1, "items": [{"sku": "a", "qty": 1}, {"sku": "b", "qty": 1}], "price": 1500}],
        cart=[L("a", 1000, 2), L("b", 1000)], total=2200, greedy=2400),
    # Same exclusivity group: only one of 10% / 15% may apply -> 15% -> 1700.
    # Equal priority, so greedy takes P (id order) and stops at 1800.
    "exclusive_group": dict(
        rules=[{"id": "P", "type": "pct_off", "percent": 10, "group": "g", "target": {"sku": "s"}},
               {"id": "Q", "type": "pct_off", "percent": 15, "group": "g", "target": {"sku": "s"}}],
        cart=[L("s", 2000)], total=1700, greedy=1800),
    # Buy 2 get 1 (cheapest free) across a category: 1000,2000,3000 -> the 1000 is free -> 5000.
    "bogo_cheapest_free": dict(
        rules=[{"id": "B", "type": "bogo", "buy": {"category": "tee", "qty": 2}, "get": {"category": "tee", "qty": 1}}],
        cart=[L("t1", 1000, cat="tee"), L("t2", 2000, cat="tee"), L("t3", 3000, cat="tee")], total=5000, greedy=5000),
    # Threshold band: 6000 cart. Item rule -1100 drops net to 4900 (<5000, loses 25% order discount).
    # Skip the item rule: 6000 * 75% = 4500 < 4900. Greedy keeps the item rule -> 4900.
    "skip_item_to_keep_threshold": dict(
        rules=[{"id": "I", "type": "fixed_off", "amount": 1100, "target": {"sku": "a"}},
               {"id": "T", "type": "order_threshold", "min_spend": 5000, "percent": 25}],
        cart=[L("a", 6000)], total=4500, greedy=4900),
    # Two ungrouped order rules share one implicit group: 3000 cart, -500 flat vs 10% (-300) -> only -500.
    "order_rules_do_not_over_stack": dict(
        rules=[{"id": "F", "type": "order_threshold", "min_spend": 2000, "amount": 500},
               {"id": "N", "type": "nth_visit", "n": 3, "percent": 10}],
        cart=[L("a", 3000)], total=2500, greedy=2500, visits=3),
    # No rule can apply: total is gross.
    "nothing_applies": dict(
        rules=[{"id": "P", "type": "pct_off", "percent": 50, "target": {"sku": "zzz"}}],
        cart=[L("a", 1234, 3)], total=3702, greedy=3702),
}


@pytest.mark.parametrize("name", CASES)
def test_hand_computed_total(name):
    c = CASES[name]
    comp = compile_rules(c["rules"])
    r = quote(comp, {"lines": c["cart"]}, {"visits_this_month": c.get("visits")})
    assert r["total"] == c["total"]
    assert r["trace"]["exact"] is True
    units, _, _ = expand_units({"lines": c["cart"]})
    assert greedy_total(units, comp.item_rules, comp.order_rules, c.get("visits")) == c["greedy"]
