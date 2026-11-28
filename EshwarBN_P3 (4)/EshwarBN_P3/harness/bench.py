"""In-process engine latency: 30-line carts, 500 active rules."""
import random, statistics, sys, time
sys.path.insert(0, ".")
from pricing.engine import quote
from pricing.rules import compile_rules
from harness import gen

def main(n=400):
    comp = compile_rules(gen.ruleset(500))
    rng = random.Random(7)
    carts = [gen.cart(rng, 30) for _ in range(n)]
    lat, nodes = [], []
    for c in carts:
        t = time.perf_counter()
        r = quote(comp, c, {"blocked_rules": [x.id for x in comp.item_rules if x.once_days]})
        lat.append((time.perf_counter() - t) * 1000)
        nodes.append(r["trace"]["search_nodes"])
    lat.sort()
    p = lambda q: lat[int(len(lat) * q) - 1]
    print(f"n={n} p50={p(.5):.2f}ms p95={p(.95):.2f}ms p99={p(.99):.2f}ms max={lat[-1]:.2f}ms "
          f"nodes mean={statistics.mean(nodes):.0f} max={max(nodes)}")
    return p(.95)

if __name__ == "__main__":
    main()
