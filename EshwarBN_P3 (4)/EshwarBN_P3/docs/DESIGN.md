# Design: promotion & pricing engine (P3)

## 0. The hard core, named before coding
1. **Best-price stacking is set-packing, not a sort.** Each unit may be consumed by one non-stackable rule; greedy fails (spec example: greedy $40 vs optimal $34).
2. **Quote is pure, redeem is stateful.** The once-per-30-days claim must be atomic across replicas and must not leak when an order is abandoned.
3. **Exact money.** Discounts split with no lost cent; replay must reproduce a months-old price byte-for-byte.

## 1. Components
```
 client ──► replica A ─┐                   ┌─ rulesets (immutable, content-hashed)
 client ──► replica B ─┼─► SQLite (WAL) ───┼─ quotes   (cart + ctx + result + version)
                       │   shared volume   └─ claims   (HELD|COMMITTED|RELEASED|EXPIRED)
 each replica:  compiled-ruleset cache (version→index)  ──►  pricing/ (pure functions)
 pricing/: rules.py (parse+index) · solver.py (exact search) · engine.py (quote+trace) · money.py · greedy.py (baseline)
 service/: app.py (HTTP) · store.py (SQLite) · static/index.html (web console)
```
Pricing never queries the DB to find rules: a version is compiled once into `by_sku / by_category` indexes; a quote touches only rules that share a SKU/category with the cart.

## 2. Algorithm (solver.py)
* **Semantics (decided, documented, deterministic).** Item rules: `pct_off`, `fixed_off`, `bogo` (buy X get Y, cheapest free), `bundle`. Order rules (`order_threshold`, `nth_visit`) are the *stackable* class: applied to what remains, one per exclusivity group; ungrouped order rules share one implicit group. Which physical units a rule consumes is a search choice among canonical options (priciest-first / cheapest-first, counts 1..max), deduplicated by unit *class* (sku, category, price) so “qty 3” does not multiply the search space.
* **Baseline + marginal gain.** Ungrouped single-unit rules need no search: each unit takes its best one (its *baseline*). Only coupled rules (bogo, bundle, grouped rules) are searched, scored by *marginal* gain over the baseline of the units they consume; options with gain ≤ 0 are dominated and dropped. This is what collapses 500 rules to a small search.
* **Exact search.** Rules split into independent components (shared units or group); each is solved by memoised depth-first branch-and-bound over `(rule position, visible consumed units, groups used)`. The bound must be **admissible**: for "buy X get Y" with different pools it is *not* the untouched-cart gain, since consuming cheap units elsewhere makes the "cheapest free" ones pricier (`solo_bound` uses the priciest units it could ever free, net of what they forfeit). An earlier version got this wrong and pruned true optima while reporting `exact:true`; fuzzing found it. The memo of failed sub-searches ("nothing reaches X") applies only to queries needing at least X, and options with zero net gain are kept when they feed another bogo's free pool (consuming cheap units makes its free units pricier). Ties → smallest `(rank, count, end)`, so 1,000 runs give identical traces.
* **Unit selection.** Canonical options (head/tail windows by price). Units are *not* interchangeable once some carry their own discount, so ties are broken by what a unit forfeits, and a bogo may *withhold* the cheapest discounted units from its free pool. `exact` means optimal **within this policy**.
* **Thresholds break additivity** (saving less on items can keep you above a spend threshold). The fast path assumes monotonicity and *checks* it: only if a threshold lies in `(gross − S*, gross]` does a banded, capped full search run.
* **Latency guard.** Node budget 10,000, a *count* not a clock, so results stay deterministic. If hit, greedy-by-gain fallback and the trace says `"exact": false`; replay re-uses the stored budget. Dense generated ruleset: 5k → p95 18 ms / 20% inexact; **10k → 25 ms / 12.5%**; 20k → 40 ms / 8% (realistic ruleset: 0.2% at ≥10k).
* **Why-not explanations.** `explain=true` re-solves with each rejected rule forced in and reports `worse_by` (counterfactual regret).

## 3. Data model & consistency
* `rulesets(version, hash, body)` — **publish is one INSERT**: atomic by construction, no pointer to flip. A request reads `(version, compiled)` once; a quote can never mix versions. Rulesets are validated *before* insert; an invalid one never goes live.
* `quotes` store cart, context (visits, blocked rules) and result; `GET /quotes/{id}/replay` reprices with the stored version+context and compares total, lines and trace.
* `claims`: partial `UNIQUE(customer_id, rule_id) WHERE status IN ('HELD','COMMITTED')`; every mutation runs in `BEGIN IMMEDIATE`, which also expires stale holds in the same transaction. Quote (read-only) only *advises* eligibility; **`/redeem` is the reservation** (HELD, 10-min TTL). Loser of a race is repriced without the offer and the trace says `once_per_customer_window_used`. `/confirm` → COMMITTED (blocks 30 days); `/abandon` or TTL expiry → offer returns, nobody has to call anything. Re-claiming an offer already held by the *same* quote succeeds (so a retried `/redeem` keeps the discount instead of repricing it away).
* Consistency choice: **serializable writes for claims/publish, lock-free reads for pricing.** Replicas only ever disagree for ≤100 ms about *which version is latest*, and every quote records the version it used.

## 4. Failure modes
| Failure | Handling |
|---|---|
| Replica killed mid-redeem | Transaction rolls back; HELD rows expire by TTL |
| Two orders claim same offer | Unique index + IMMEDIATE tx; exactly one wins, loser repriced |
| Order abandoned | `/abandon` or TTL; no sweeper needed (expiry is evaluated at claim time) |
| Publish during load | Single INSERT; per-request snapshot; replay uses stored version |
| Pathological cart | Node budget → flagged greedy fallback, never a timeout |
| Client retries `/redeem` | Same quote re-claims its own live hold: same result, no repricing |
| Malformed JSON (bad line, non-int price, bad visits) | 422 with a reason, never a 500 |
| Rounding | Integer bps, round-half-up; largest-remainder spread (ties to last line) with a hard accounting assertion |
| Stacked order-level discounts exceed what is left | Clipped pick by pick in rank order (they always sum to the total); previously tripped the assertion → 500 |

## 5. Deliberately left out (and the risk)
* **SQLite on a shared volume instead of Postgres/Redis.** Fine for two replicas on one host; not a multi-host design. The claim logic is one atomic INSERT guarded by a unique index, so it ports to Postgres directly.
* Currency, tax, rule authoring UI, authentication, rule-conflict linting.
* `nth_visit` takes the visit count from the request; we do not track visits.
* Stackable *item-level* promotions; “stackable” is modelled as order-level only.
* Optimality is proven only when `exact: true`; on dense carts the fallback is a heuristic.
* **Latency target not demonstrated end-to-end.** Engine p95 8 ms (realistic) to 25 ms (dense); HTTP ~7 ms mean per quote on one core. 2 replicas x 2 workers passed the harness at 30 rps (p95 33 ms, one shared core); 200 rps needs about two cores of workers (`WEB_CONCURRENCY`).
* **Quote write stays synchronous (write-behind rejected).** The quote is the audit record and replay/redeem may hit the other replica at once; a lossy queue breaks both. Past this, use Postgres.
