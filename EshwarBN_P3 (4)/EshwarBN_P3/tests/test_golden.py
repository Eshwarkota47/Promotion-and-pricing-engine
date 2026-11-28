import json, os
from harness.greedy import greedy_total
from pricing.engine import expand_units, quote
from pricing.rules import compile_rules

PACK = json.load(open(os.path.join(os.path.dirname(__file__), "..", "harness", "golden_pack.json")))


def test_all_40_golden_carts_match_and_greedy_loses_on_at_least_eight():
    assert len(PACK) == 40
    greedy_wrong = 0
    for g in PACK:
        c = compile_rules(g["rules"])
        r = quote(c, g["cart"])
        assert r["total"] == g["expected_total"], g["name"]
        assert sum(l["net"] for l in r["lines"]) == r["total"]
        units, _, _ = expand_units(g["cart"])
        gt = greedy_total(units, c.item_rules, c.order_rules)
        assert gt >= r["total"]                      # greedy can never beat the optimum
        greedy_wrong += gt > r["total"]
    assert greedy_wrong >= 8, greedy_wrong
