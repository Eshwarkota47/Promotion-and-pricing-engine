"""Builds harness/golden_pack.json: 40 carts with expected totals.
 * 8 adversarial carts where greedy is provably wrong (hand-designed families)
 * 32 seeded random carts
Expected totals come from tests/oracles.py (exhaustive search, independent of the
fast solver's bounds/DP). The spec's own worked examples are asserted by hand in
tests/test_spec_examples.py."""
import json, random, sys
sys.path.insert(0, ".")
from pricing.engine import expand_units
from pricing.rules import compile_rules
from tests.oracles import brute_total_saving
from tests.test_solver_vs_oracles import rand_cart, rand_item_rule


def adversarial(k):
    p = 1000 + 250 * k
    cart = {"lines": [{"sku": "shirt", "category": "top", "unit_price": 2 * p, "qty": 2},
                      {"sku": "cap", "category": "hat", "unit_price": p, "qty": 1}]}
    rules = [{"id": "X", "type": "bogo", "priority": 9, "buy": {"sku": "shirt", "qty": 2}, "get": {"sku": "cap", "qty": 1}},
             {"id": "Y", "type": "pct_off", "priority": 1, "percent": 40, "target": {"sku": "shirt"}}]
    return rules, cart


def main():
    pack = []
    for k in range(8):
        rules, cart = adversarial(k)
        pack.append({"name": f"adversarial-{k}", "rules": rules, "cart": cart})
    for seed in range(32):
        rng = random.Random(777 + seed)
        cart = rand_cart(rng, 3)
        rules = [rand_item_rule(rng, i, ["pct_off", "fixed_off", "bogo", "bundle"]) for i in range(rng.randint(2, 5))]
        if seed % 3 == 0:
            rules.append({"id": "T", "type": "order_threshold", "min_spend": 3000, "percent": 10})
        pack.append({"name": f"random-{seed}", "rules": rules, "cart": cart})
    for g in pack:
        c = compile_rules(g["rules"])
        units, _, _ = expand_units(g["cart"])
        gross = sum(u[3] for u in units)
        g["expected_total"] = gross - brute_total_saving(units, c.item_rules, c.order_rules)
    json.dump(pack, open("harness/golden_pack.json", "w"), indent=1)
    print(len(pack), "golden carts written")


if __name__ == "__main__":
    main()
