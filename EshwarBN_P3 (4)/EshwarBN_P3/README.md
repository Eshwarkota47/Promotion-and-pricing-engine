# Promotion & pricing engine — Aptos coding round, Problem P3

Best-price stacking with exact money, versioned rule sets, replayable quotes and
once-per-customer offers that are safe across replicas. Read `docs/DESIGN.md` first.

## Web console
Open **http://localhost:8001** (or `:8002`) after `docker compose up`. Pick a preset (greedy trap, exclusivity, spend-threshold trap, bundle, once-per-customer, exact spread), publish it, price a cart, and see the total, the greedy comparison, per-line allocation, the applied/rejected trace with why-not costs, replay, redeem/confirm/abandon, partial-return refunds and draft-rule simulation. It is one static file (`service/static/index.html`) served by the API: no build step, no CDN.

## Run
`make up` / `make harness` / `make test` wrap the commands below. CI (`.github/workflows/ci.yml`) runs the tests, then the live harness against two containers (the latency check is informational on shared runners).

```bash
docker compose up --build            # app1 :8001, app2 :8002 (shared volume)
docker compose run --rm harness      # live checks against both replicas
# without Docker:
pip install -r requirements-dev.txt
pytest -q                            # ~1,900 tests incl. differential tests vs exhaustive oracles (or: make test)
DB_PATH=/tmp/p.db uvicorn service.app:app --port 8001 &   # second replica: --port 8002, same DB_PATH
                                                          # (WEB_CONCURRENCY=N = worker processes per replica; Docker default 2, override with `WEB_CONCURRENCY=4 docker compose up --build`)
python harness/run_harness.py http://localhost:8001 http://localhost:8002 12 200
python harness/bench.py              # engine-only latency, 500 rules / 30-line carts
```

## API (JSON)
| Call | Purpose |
|---|---|
| `POST /rulesets {"rules":[...]}` | validate + publish (atomic), returns `version`, `hash` |
| `POST /quotes {customer_id?, cart:{lines:[{sku,category,unit_price,qty}]}, visits_this_month?, explain?, compare?}` | price; returns total, per-line allocations, trace (`compare` adds `greedy_total`) |
| `POST /quotes/{id}/redeem` · `/confirm` · `/abandon` | reserve / commit / release once-per-customer offers |
| `GET /quotes/{id}/replay` | reprice under the stored version; `match` must be true |
| `GET /quotes/{id}/lines/{i}/refund` | exact refund for a returned line |
| `POST /simulate {"rules":[draft], "limit":500}` | what recent quotes would have cost under a draft |

Rule examples: see `harness/gen.py` and `tests/`. Money is integer minor units; `percent` is stored as basis points.

## What the tests prove
* `tests/test_regressions.py` — **bugs found by fuzzing the solver against the exhaustive oracle** (5 hand-verified minimal repros, the stacked-order-discount crash, and a 1,500-seed differential test over a wider rule mix incl. category-targeted bogo, groups, thresholds, `nth_visit`: the engine must never be priced above a valid combination the oracle finds, and must never raise). Run against the pre-fix code these fail (9 failures).
* `tests/test_solver_vs_oracles.py` — fast solver == exhaustive search on 250 random carts, and == a **per-unit** brute force on 120 pct/fixed carts (so the option policy itself loses nothing). A mutation check confirmed these catch a broken option policy.
* `tests/test_spec_examples.py` — every worked example in the brief ($34 vs greedy $40, 333/333/334, refund 666, thresholds, exclusivity, 1,000-run determinism), plus property tests for the exact-sum spread.
* `tests/test_golden.py` — 40 golden carts (8 adversarial + 32 seeded, expected totals from the exhaustive oracle); greedy is wrong on 22 of them.
* `tests/test_handchecked.py` — 7 carts whose totals were computed by hand (bogo vs pct, bundle + pct, exclusivity, cheapest-free, threshold band, order-rule stacking, no-op), each with the exact total a greedy would reach.
* `tests/test_service.py` — 200 concurrent redemptions → exactly one wins; abandon / TTL expiry / 30-day expiry; replay survives a newer publish; retried `/redeem` keeps the offer; malformed input is 422 not 500; replay re-uses the recorded node budget.
* `harness/run_harness.py` — two replicas, publish mid-load, replay of 200 old quotes, exact-sum invariant, cross-replica redemption race.

## Measured here (honest numbers)
Sandbox had **1 CPU core** shared by the servers and the load generator, so absolute latency is pessimistic and **multi-core scaling is not measured**.
* Engine only (500 rules, 30-line carts, node budget 10k): realistic ruleset (seed 1) p50 4 ms, p95 8 ms, 0.2% of quotes use the flagged greedy fallback; deliberately dense ruleset (seed 2) p50 5 ms, p95 25 ms, **12.5%** fallback.
* One request over HTTP, one worker, no contention, 6 interleaved A/B runs: mean 8.6 → 6.8 ms, p50 7.8 → 5.8 ms after the changes below; the p95 tail (~12 ms) did not move.
* Two replicas x 2 worker processes sharing one SQLite file, 30 rps, one shared core: all harness checks passed, p95 33 ms, no server-side errors. At 100 rps on this one core the box saturates (p95 in seconds) - **the 200 rps / p95 < 50 ms target is not demonstrated here**. Capacity arithmetic: ~7 ms wall per quote sequentially => at best ~140 rps per core, so 200 rps needs about 2 cores of workers plus the load generator; set `WEB_CONCURRENCY` to the core count.
* **Container path, simulated (Docker itself was not available):** a clean environment was built from `requirements.txt` alone using only the files the Dockerfile copies; two replicas ran as an unprivileged user on a fresh data directory with `WEB_CONCURRENCY=2`; the exact compose healthcheck command returned OK; the full harness gave `ALL PASS`. **`docker compose up --build` itself has not been run: do that once from a fresh unzip.**
* **Console:** zero browser console errors on first load; checked in Chromium at 320/360/390 px with no horizontal overflow. Not tried on physical devices or other browsers.

## What changed after fuzzing (bugs found and fixed)
Differential fuzzing (20-30k random rule/cart mixes vs the exhaustive oracle) found real defects that the original 404 tests missed because their generator only used SKU-targeted bogo:
1. **Wrong "optimal" price with `exact:true`.** Three causes: (a) among equal-priced units, a bogo/bundle picked by index and could consume units that carried their own discount; (b) a unit that keeps its own per-unit discount could not be *withheld* from a bogo's "cheapest free" pool, so a pricier free unit was never considered; (c) the branch-and-bound upper bound for "buy X get Y" with different pools was **not admissible** (cheap units consumed elsewhere make the free ones pricier), so the true optimum was pruned. Fixed in `pricing/solver.py` (`_rem` loss-aware tie-break, withholding variants in `gen_options`, `solo_bound`).
2. **HTTP 500** when stacked order-level discounts exceeded what was left to pay (the engine's own accounting assertion fired). `order_saving` now clips pick by pick, so the picks always sum to the total.
3. Throughput: one reusable SQLite connection per thread, plain `json.dumps` on the hot endpoints, `WEB_CONCURRENCY=2` worker processes per replica.
4. **Memo bug in the DP (found by a 40,000-seed sweep).** A cached "no completion reaches X" entry was compared the wrong way round, so a later query that needed *less* than X was told "impossible" and the optimum was silently dropped (`exact:true` but too expensive). Fixed in `_fast_component`.
5. **Zero-gain moves are not dominated for "buy X get Y".** The marginal-gain filter dropped options with gain <= 0, but consuming cheap units can make another bogo's "cheapest free" units pricier (a category-bogo case left 1,299 on the table). Such options are now kept when they touch another cross-pool bogo's free pool; `solo_bound` is clamped at 0 so the bound stays admissible. Latency unchanged (realistic p95 8.3 ms, dense p95 26.8 ms, fallback 11.7%).
Cost of correctness: the search explores more options, so on the dense ruleset the greedy-fallback rate rose from 9.5% to 12.5% at the same 10k-node budget (realistic ruleset unchanged at 0.2%).

## Known limits
* SQLite on a shared volume (single host). Quote persistence is a synchronous write after pricing. **Write-behind was considered and rejected on purpose**: a quote is the audit record and `/replay` and `/redeem` may hit the *other* replica immediately, so a lost or delayed write would break auditability and read-your-writes. Throughput is scaled with worker processes (`WEB_CONCURRENCY`, passed through docker-compose) rather than by deferring writes. Past ~1 write-heavy core, move to Postgres.
* `trace.exact:true` means optimal **within the canonical unit-selection policy** (see DESIGN §2), not over every conceivable assignment of physical units. Residual gap vs the exhaustive oracle: 3 per 40,000 random rule mixes (seeds 398, 33552, 33753: bogo/bundle rules competing for equal-priced units of different SKUs, where the canonical head/tail window of the earlier rule hides the split the later rule needs). `exact:false` means the node budget was hit and a greedy fallback was used.
* Unit-selection policy (which units a rule consumes) is canonical and documented, not an exhaustive per-unit search for bogo/bundle.
* Visit counts come from the request; no authentication.

## With another week
Postgres + advisory locks for claims; a sweeper metric for expired holds; per-rule linting (conflicts, dead rules); a tighter admissible bound (LP relaxation) to raise the exact-proof rate; ruleset diff + canary publish; profile-driven speedups of option generation.
