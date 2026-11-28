"""The worked examples from the problem statement, verbatim."""
from hypothesis import given, strategies as st
from pricing.engine import quote
from pricing.money import spread
from pricing.rules import compile_rules

SHIRTS_CAP = {"lines": [{"sku": "shirt", "unit_price": 2000, "qty": 2},
                        {"sku": "cap", "unit_price": 1000, "qty": 1}]}
X = {"id": "X", "type": "bogo", "priority": 10, "buy": {"sku": "shirt", "qty": 2}, "get": {"sku": "cap", "qty": 1}}
Y = {"id": "Y", "type": "pct_off", "priority": 0, "percent": 40, "target": {"sku": "shirt"}}


def test_greedy_is_wrong_best_price_is_34_dollars():
    r = quote(compile_rules([X, Y]), SHIRTS_CAP)
    assert r["total"] == 3400
    t = r["trace"]
    assert [a["rule"] for a in t["applied"]] == ["Y"] and t["applied"][0]["saving"] == 1600
    assert t["rejected"] == [{"rule": "X", "reason": "worse_total"}]


def test_exclusivity_group_only_better_rule_applies():
    rules = [{"id": "P", "type": "pct_off", "percent": 10, "group": "g", "target": {"sku": "shirt"}},
             {"id": "Q", "type": "pct_off", "percent": 15, "group": "g", "target": {"sku": "shirt"}}]
    r = quote(compile_rules(rules), SHIRTS_CAP)
    assert [a["rule"] for a in r["trace"]["applied"]] == ["Q"]
    assert {"rule": "P", "reason": "exclusive_with:Q"} in r["trace"]["rejected"]


def test_tie_break_is_stable_over_1000_runs():
    rules = [{"id": "B", "type": "pct_off", "percent": 20, "priority": 1, "target": {"sku": "shirt"}, "group": "g"},
             {"id": "A", "type": "pct_off", "percent": 20, "priority": 1, "target": {"sku": "shirt"}, "group": "g"}]
    c = compile_rules(rules)
    first = quote(c, SHIRTS_CAP)["trace"]["applied"]
    assert first[0]["rule"] == "A"   # equal priority -> lower rule id
    for _ in range(1000):
        r = quote(c, SHIRTS_CAP)
        assert r["trace"]["applied"] == first


def test_exact_spread_and_partial_return():
    assert spread(1000, [1000, 1000, 1000]) == [333, 333, 334]
    rules = [{"id": "O", "type": "order_threshold", "min_spend": 0, "amount": 1000}]
    cart = {"lines": [{"sku": s, "unit_price": 1000, "qty": 1} for s in "abc"]}
    r = quote(compile_rules(rules), cart)
    assert [l["order_discount"] for l in r["lines"]] == [333, 333, 334]
    assert r["lines"][2]["net"] == 1000 - 334 == 666      # refund for the 334 line
    assert sum(l["order_discount"] for l in r["lines"]) == r["discount"] == 1000


@given(total=st.integers(0, 10**9), w=st.lists(st.integers(0, 10**6), min_size=1, max_size=40))
def test_spread_never_loses_a_cent(total, w):
    out = spread(total, w)
    if sum(w) == 0:
        assert out == [0] * len(w)
        return
    assert sum(out) == total and all(x >= 0 for x in out)
    assert all(o == 0 for o, x in zip(out, w) if x == 0)
    exact = [total * x / sum(w) for x in w]
    assert all(abs(o - e) < 1 for o, e in zip(out, exact))      # never off by a whole cent


def test_threshold_can_make_skipping_a_discount_optimal():
    """Item discount drops net below the order threshold: a correct solver
    must see that skipping the item promo gives the lower total."""
    rules = [{"id": "S", "type": "pct_off", "percent": 5, "target": {"sku": "a"}},
             {"id": "T", "type": "order_threshold", "min_spend": 10000, "percent": 20}]
    cart = {"lines": [{"sku": "a", "unit_price": 10000, "qty": 1}]}
    r = quote(compile_rules(rules), cart)
    assert r["total"] == 8000 and [a["rule"] for a in r["trace"]["applied"]] == []
    assert r["trace"]["order_level"][0]["rule"] == "T"


def test_safety_all_line_allocations_sum_exactly():
    rules = [{"id": "Y", "type": "pct_off", "percent": 33, "target": {"category": "c"}},
             {"id": "O", "type": "order_threshold", "min_spend": 1, "percent": 7}]
    cart = {"lines": [{"sku": "a", "category": "c", "unit_price": 333, "qty": 3},
                      {"sku": "b", "category": "d", "unit_price": 1001, "qty": 2}]}
    r = quote(compile_rules(rules), cart)
    assert sum(l["item_discount"] + l["order_discount"] for l in r["lines"]) == r["discount"]
    assert sum(l["net"] for l in r["lines"]) == r["total"]
