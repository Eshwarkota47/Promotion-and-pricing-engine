"""Data generator: realistic 500-rule ruleset and 30-line carts."""
import random

CATS = [f"cat{i}" for i in range(20)]
SKUS = [f"sku{i}" for i in range(200)]
SKU_CAT = {s: CATS[i % len(CATS)] for i, s in enumerate(SKUS)}


def ruleset(n=500, seed=1):
    rng, rules = random.Random(seed), []
    for i in range(n):
        k = rng.random()
        base = {"id": f"R{i:04d}", "priority": rng.randint(0, 9)}
        if rng.random() < 0.25:
            base["group"] = f"grp{rng.randint(0, 40)}"
        tgt = {"sku": rng.choice(SKUS)} if rng.random() < 0.6 else {"category": rng.choice(CATS)}
        if k < 0.35:
            rules.append({**base, "type": "pct_off", "target": tgt, "percent": rng.choice([5, 10, 15, 20, 30, 40])})
        elif k < 0.55:
            rules.append({**base, "type": "fixed_off", "target": tgt, "amount": rng.choice([100, 250, 500, 1000])})
        elif k < 0.75:
            rules.append({**base, "type": "bogo", "buy": {**tgt, "qty": rng.randint(1, 3)},
                          "get": {**({"sku": rng.choice(SKUS)} if rng.random() < .5 else tgt), "qty": 1}})
        elif k < 0.88:
            a, b = rng.sample(SKUS, 2)
            rules.append({**base, "type": "bundle", "items": [{"sku": a, "qty": 1}, {"sku": b, "qty": 1}],
                          "price": rng.choice([1500, 2500, 4000])})
        elif k < 0.95:
            rules.append({**base, "type": "order_threshold", "min_spend": rng.choice([5000, 10000, 20000]),
                          "percent": rng.choice([5, 10])})
        else:
            rules.append({**base, "type": "pct_off", "target": tgt, "percent": 25, "once_per_customer_days": 30})
    return rules


def cart(rng, lines=30, hot=True):
    """Cart with `lines` lines; some sharing categories so rules compete."""
    pool = rng.sample(SKUS, lines)
    return {"lines": [{"sku": s, "category": SKU_CAT[s], "unit_price": rng.choice([499, 999, 1999, 2999, 4999]),
                       "qty": rng.choice([1, 1, 1, 2, 3])} for s in pool]}
