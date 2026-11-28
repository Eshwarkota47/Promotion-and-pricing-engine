"""Live harness against two running replicas.
usage: python harness/run_harness.py http://localhost:8001 http://localhost:8002 [seconds] [rps=200]
Checks (exit code 1 on any failure):
  1. same cart x1000 -> identical total + trace
  2. RPS (default 200) for N s across both replicas; publishes a NEW ruleset version mid-load
     -> p95 < 50 ms, every quote's trace hash matches the ruleset of its version
  3. replay of 200 old quotes matches (after the publish)
  4. line discounts sum exactly to total discount for every quote
  5. 200 concurrent redemptions of a once-per-30-days offer by ONE customer across
     BOTH replicas -> exactly one wins
"""
import concurrent.futures as cf
import json, random, sys, threading, time, uuid
import httpx

sys.path.insert(0, ".")
from harness import gen

A, B = sys.argv[1], sys.argv[2]
SECS = float(sys.argv[3]) if len(sys.argv) > 3 else 10
RPS = float(sys.argv[4]) if len(sys.argv) > 4 else 200
clients = [httpx.Client(base_url=u, timeout=30, limits=httpx.Limits(max_connections=200)) for u in (A, B)]
fails = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        fails.append(name)


def publish(rules):
    r = clients[0].post("/rulesets", json={"rules": rules})
    r.raise_for_status()
    return r.json()


def main():
    rules1 = gen.ruleset(500, seed=1)
    v1 = publish(rules1)
    time.sleep(0.3)
    rng = random.Random(42)

    # 1. determinism
    cart = gen.cart(rng, 30)
    outs = set()
    for i in range(1000):
        r = clients[i % 2].post("/quotes", json={"cart": cart}).json()
        outs.add(json.dumps([r["total"], r["lines"], {k: v for k, v in r["trace"].items() if k != "search_nodes"}],
                            sort_keys=True))
    check("same cart priced 1000x (both replicas) -> identical total+trace", len(outs) == 1)

    # 2. load with a mid-run publish
    lat, quotes, errors = [], [], []
    lock = threading.Lock()
    stop_at = time.time() + SECS
    rules2 = gen.ruleset(500, seed=2)
    published = {}

    def fire(i):
        c = gen.cart(random.Random(i), 30)
        t = time.perf_counter()
        try:
            r = clients[i % 2].post("/quotes", json={"cart": c})
            dt = (time.perf_counter() - t) * 1000
            j = r.json()
            with lock:
                lat.append(dt)
                quotes.append(j)
        except Exception as e:  # noqa
            with lock:
                errors.append(repr(e))

    def publisher():
        time.sleep(SECS / 2)
        published.update(publish(rules2))

    pt = threading.Thread(target=publisher)
    pt.start()
    ex = cf.ThreadPoolExecutor(64)
    i, t0 = 0, time.time()
    while time.time() < stop_at:                      # open-loop 200 rps
        ex.submit(fire, i)
        i += 1
        time.sleep(max(0, t0 + i / RPS - time.time()))
    ex.shutdown(wait=True)
    pt.join()
    lat.sort()
    p95 = lat[int(len(lat) * .95) - 1]
    check(f"{len(lat)} quotes @{RPS:.0f}rps, no errors", not errors and len(lat) > SECS * RPS * 0.75, f"errors={errors[:2]}")
    check("HTTP p95 < 50 ms (end to end, both replicas)", p95 < 50, f"p50={lat[len(lat)//2]:.1f} p95={p95:.1f} p99={lat[int(len(lat)*.99)-1]:.1f}")
    hashes = {}
    for q in quotes:
        hashes.setdefault(q["version"], set()).add(q["trace"]["hash"])
    check("two versions seen, each quote carries exactly one", set(hashes) == {v1["version"], published["version"]}
          and all(len(h) == 1 for h in hashes.values()), f"versions={sorted(hashes)}")
    # 4. exact sums
    bad = [q["quote_id"] for q in quotes
           if sum(l["item_discount"] + l["order_discount"] for l in q["lines"]) != q["discount"]
           or sum(l["net"] for l in q["lines"]) != q["total"]
           or q["subtotal"] - q["discount"] != q["total"]]
    check("line allocations sum exactly to discount for every quote", not bad, f"bad={len(bad)}")
    inexact = sum(not q["trace"]["exact"] for q in quotes)
    check("search proved optimal on >=90% of quotes (rest used the flagged greedy fallback)",
          inexact <= 0.10 * len(quotes), f"inexact={inexact}/{len(quotes)}")
    # 3. replay
    sample = random.Random(1).sample(quotes, min(200, len(quotes)))
    rep = [clients[k % 2].get(f"/quotes/{q['quote_id']}/replay").json()["match"] for k, q in enumerate(sample)]
    check("replay of 200 old quotes matches (post-publish)", all(rep), f"{sum(rep)}/{len(rep)}")

    # 5. once per 30 days across replicas
    cust = "cust-" + uuid.uuid4().hex[:6]
    once = [r for r in rules2 if r.get("once_per_customer_days")]
    target = next(r for r in once if "sku" in r["target"])["target"]["sku"] if once else None
    if target is None:
        check("once-per-30-days (needs a once rule in ruleset)", False)
    else:
        oc = {"lines": [{"sku": target, "category": gen.SKU_CAT[target], "unit_price": 100000, "qty": 1}]}
        qids = [clients[k % 2].post("/quotes", json={"customer_id": cust, "cart": oc}).json()["quote_id"] for k in range(200)]
        with cf.ThreadPoolExecutor(200) as ex2:
            res = list(ex2.map(lambda a: clients[a[0] % 2].post(f"/quotes/{a[1]}/redeem").json(), enumerate(qids)))
        once_ids = {r["id"] for r in once}
        wins = [r for r in res if set(r["claimed"]) & once_ids]
        winners_by_rule = {}
        for r in wins:
            for rid in set(r["claimed"]) & once_ids:
                winners_by_rule[rid] = winners_by_rule.get(rid, 0) + 1
        check("200 concurrent redemptions, 2 replicas: at most one winner per once-rule",
              winners_by_rule and max(winners_by_rule.values()) == 1, f"winners_by_rule={winners_by_rule}")
    print("\nRESULT:", "ALL PASS" if not fails else f"FAILED: {fails}")
    sys.exit(1 if fails else 0)


main()
