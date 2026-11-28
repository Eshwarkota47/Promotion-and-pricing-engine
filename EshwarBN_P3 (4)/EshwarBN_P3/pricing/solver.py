"""Exact best-price stacking.

Problem: choose, for every non-stackable item-level rule, how many units it
consumes (each unit is consumed by at most one rule; each exclusivity group
contributes at most one rule), then at most one order-level discount per group
on what is left, minimising the final total.

Method: depth-first branch-and-bound over rules in (priority, id) order.
  * Option generation per rule is canonical (see `gen_options`), so the
    search space is finite and deterministic.
  * Admissible bound: sum over exclusivity groups of the best standalone
    saving of the remaining rules, plus the best order-level saving at gross.
  * Options are explored best-saving-first, so the first leaf is the greedy
    answer and becomes the incumbent; the bound then prunes the rest.
  * Without threshold-style order rules the objective is additive across rule
    components (rules linked by shared units or shared group), so each
    component is solved independently: cost = sum of small searches, not their
    product.
Scaling trick (what makes 500 rules / 30 lines fit in the latency budget):
ungrouped single-unit rules (pct_off / fixed_off) never need search - each
unit simply takes the best one, its "baseline". Only coupled rules (bogo,
bundle, grouped rules) are searched, and their value is the MARGINAL gain
over the baseline of the units they consume; options with gain <= 0 are
dominated and dropped. A node budget (a count, so results stay replayable) guards worst-case carts and the trace
says when the answer was cut off (`exact: false`).
Ties are broken by the smallest decision key (rank, count, end), so the same
cart always yields the same combination.
"""
from __future__ import annotations
from dataclasses import dataclass
from .money import pct
from .rules import Rule

# unit: (idx, sku, category, price)
Unit = tuple


@dataclass(frozen=True)
class Option:
    saving: int
    mask: int          # bitmask of consumed units
    count: int         # groups / units consumed (G)
    end: int           # 0 = priciest units consumed, 1 = cheapest
    free: tuple = ()   # unit idxs that are free (bogo) - for the trace
    gain: int = 0      # marginal gain over the per-unit baseline (fast path only)


def _matches(unit, target):
    return unit[1] == target[1] if target[0] == "sku" else unit[2] == target[1]


def pool_mask(rule: Rule, units) -> int:
    m = 0
    s = rule.spec
    for u in units:
        if rule.type in ("pct_off", "fixed_off"):
            hit = _matches(u, s["target"])
        elif rule.type == "bogo":
            hit = _matches(u, s["buy"][0]) or _matches(u, s["get"][0])
        else:  # bundle
            hit = any(u[1] == sku for sku, _ in s["items"])
        if hit:
            m |= 1 << u[0]
    return m


def _rem(units, mask, pred, loss=None, end=0):
    """Unconsumed units matching `pred`, priciest first.

    Equal-priced units are NOT interchangeable once some of them already carry a
    per-unit discount (their "baseline"): consuming a unit forfeits that baseline.
    When `loss` (per-unit forfeited baseline) is given, ties are broken so that the
    units a rule will actually consume - the head for end=0, the tail for end=1 - are
    the ones that forfeit the least. Without `loss` the order is the plain
    (price desc, index asc) one, so exhaustive oracles are unaffected."""
    r = [u for u in units if pred(u) and not (mask >> u[0]) & 1]
    if loss is None:
        r.sort(key=lambda u: (-u[3], u[0]))
    else:
        sgn = 1 if end == 0 else -1
        r.sort(key=lambda u: (-u[3], sgn * loss[u[0]], u[0]))
    return r


def _take(rem, c, end):
    return rem[:c] if end == 0 else rem[len(rem) - c:]


def _sig(units, mask):
    """Multiset of (sku, category, price) classes in `mask`. Units of one class are
    interchangeable for every rule, so options with equal signatures are the same
    option - this removes the factorial symmetry of 'qty 3' lines."""
    return tuple(sorted((u[1], u[2], u[3]) for u in units if (mask >> u[0]) & 1))


def _mask(us):
    m = 0
    for u in us:
        m |= 1 << u[0]
    return m


def gen_options(rule: Rule, units, mask: int, loss=None) -> list[Option]:
    """All canonical ways `rule` can be applied given units already consumed.
    `loss` (optional, per-unit forfeited baseline) only steers tie-breaks among
    equal-priced units - see `_rem`."""
    s, out = rule.spec, []
    if rule.type in ("pct_off", "fixed_off"):
        rem = _rem(units, mask, lambda u: _matches(u, s["target"]))
        sv = (lambda u: pct(u[3], s["bps"])) if rule.type == "pct_off" \
            else (lambda u: min(s["amount"], u[3]))
        seen = set()
        for c in range(1, len(rem) + 1):
            for end in (0, 1):
                sel = _take(rem, c, end)
                m = _mask(sel)
                saving = sum(sv(u) for u in sel)
                if m in seen or saving <= 0:
                    continue
                seen.add(m)
                out.append(Option(saving, m, c, end))
    elif rule.type == "bogo":
        (bt, bq), (gt, gq) = s["buy"], s["get"]
        if bt == gt:  # shared pool: groups of bq+gq, cheapest gq of each group free
            n = bq + gq
            rems = [_rem(units, mask, lambda u: _matches(u, bt), loss, e) for e in (0, 1)]
            for g in range(1, len(rems[0]) // n + 1):
                for end in (0, 1):
                    sel = _take(rems[end], g * n, end)
                    free = [u for k in range(g) for u in sel[k * n + bq:(k + 1) * n]]
                    saving = sum(u[3] for u in free)
                    if saving > 0:
                        out.append(Option(saving, _mask(sel), g, end, tuple(u[0] for u in free)))
        else:         # free units are the cheapest eligible 'get' units
            grem0 = _rem(units, mask, lambda u: _matches(u, gt), loss, 1)   # free = cheapest, tail
            # "Cheapest free" is relative to the units still AVAILABLE to this rule. A unit that
            # keeps its own per-unit discount (loss > 0) can be left with that discount, i.e.
            # withheld from this rule, which pushes the free window up to pricier units. Only a
            # prefix of the cheapest units can be withheld (a cheaper available unit would
            # otherwise be the free one), so one variant per prefix length covers every case.
            asc = grem0[::-1]
            kmax = 0
            while loss is not None and kmax < min(len(asc), WITHHOLD_MAX) and loss[asc[kmax][0]] > 0:
                kmax += 1
            for k in range(kmax + 1):
                held = _mask(asc[:k])
                grem = grem0[:len(grem0) - k]
                for g in range(1, len(grem) // gq + 1):
                    free = _take(grem, g * gq, 1)
                    fm = _mask(free)
                    brems = [_rem(units, mask | fm | held, lambda u: _matches(u, bt), loss, e)
                             for e in (0, 1)]
                    if len(brems[0]) < g * bq:
                        break
                    saving = sum(u[3] for u in free)
                    if saving <= 0:
                        continue
                    for end in (0, 1):
                        brem = brems[end]
                        sel = _take(brem, g * bq, end)
                        if end == 1 and len(brem) == g * bq:
                            continue
                        out.append(Option(saving, fm | _mask(sel), g, end, tuple(u[0] for u in free)))
    else:  # bundle
        reqs = s["items"]
        rems = [{sku: _rem(units, mask, lambda u, sku=sku: u[1] == sku, loss, e) for sku, _ in reqs}
                for e in (0, 1)]
        gmax = min(len(rems[0][sku]) // q for sku, q in reqs)
        for g in range(1, gmax + 1):
            for end in (0, 1):
                sel = [u for sku, q in reqs for u in _take(rems[end][sku], g * q, end)]
                saving = sum(u[3] for u in sel) - g * s["price"]
                if saving > 0:
                    out.append(Option(saving, _mask(sel), g, end))
    # dedupe options that consume the same classes of units for the same saving
    uniq, seen = [], set()
    for o in out:
        k = (o.saving, _sig(units, o.mask), _sig(units, _mask([units[i] for i in o.free])))
        if k not in seen:
            seen.add(k)
            uniq.append(o)
    return uniq


def order_saving(order_rules, base: int, visits, thresholds: bool = True):
    """Order-level savings on `base` (net after item discounts).
    One rule per exclusivity group (best saving, lowest rank on ties);
    ungrouped order rules share one implicit group, so they never over-stack.
    Returns (total, [(rank, saving)])."""
    best_by_group, picks = {}, []
    for r in order_rules:
        sp = r.spec
        if r.type == "order_threshold" and thresholds and base < sp["min_spend"]:
            continue
        if r.type == "nth_visit" and visits != sp["n"]:
            continue
        sav = min(base, sp["amount"]) if "amount" in sp else pct(base, sp["bps"])
        if sav <= 0:
            continue
        g = r.group or "__order__"      # ungrouped order rules share one implicit group
        if g not in best_by_group or sav > best_by_group[g][1]:
            best_by_group[g] = (r.rank, sav)
    picks += list(best_by_group.values())
    picks.sort()
    # Stacked order-level discounts can never take more than what is left to pay.
    # Clip pick by pick (rank order) so the individual savings add up exactly to the
    # returned total - the engine spreads each pick across lines and asserts this.
    left, clipped = base, []
    for rank, sav in picks:
        sav = min(sav, left)
        if sav > 0:
            clipped.append((rank, sav))
            left -= sav
    return base - left, clipped


def solo_bound(rule: Rule, units, options, loss=None) -> int:
    """Upper bound on the value of ANY option `rule` can ever get, whatever the other
    rules have consumed. `options` are the rule's options on an untouched cart.

    For most rules the best option on the untouched cart already is that bound (fewer
    available units never help). "Buy X get Y" with different pools is the exception:
    the free units are the CHEAPEST available ones, so when other rules consume the cheap
    units the free ones get pricier. Bound it by the priciest units it could ever free."""
    best = max((o.gain for o in options), default=0)
    best = max(best, 0)            # not applying the rule is always allowed: a bound is never negative
    if rule.type == "bogo":
        (bt, bq), (gt, gq) = rule.spec["buy"], rule.spec["get"]
        if bt != gt:
            # A freed unit is worth its price minus the per-unit discount it forfeits (`loss`).
            gp = sorted((u[3] - (loss[u[0]] if loss else 0) for u in units if _matches(u, gt)),
                        reverse=True)
            bn = sum(1 for u in units if _matches(u, bt))
            n = min(len(gp) // gq, bn // bq) * gq
            best = max(best, sum(v for v in gp[:n] if v > 0))
    return best


class _Budget(Exception):
    pass


# How many of the cheapest discounted units a 'buy X get Y' may leave with their own discount
# (see gen_options). Each extra step adds a variant to the search; 2 recovers the optimum on
# every fuzz case found so far at a fraction of the search cost.
WITHHOLD_MAX = 3
DEFAULT_NODE_BUDGET = 10_000   # ~15-20 ms of search; deterministic (a node count, never a clock)


class Solver:
    def __init__(self, units, rules, order_rules, visits=None, node_budget=DEFAULT_NODE_BUDGET):
        self.units, self.rules, self.order_rules, self.visits = units, rules, order_rules, visits
        self.budget = node_budget
        self.gross = sum(u[3] for u in units)
        self.pools = [pool_mask(r, units) for r in rules]
        self.thresholds = sorted({r.spec["min_spend"] for r in order_rules
                                  if r.type == "order_threshold" and r.spec["min_spend"] > 0})
        self.nodes = 0
        self.exact = True

    # ---- public -----------------------------------------------------------------
    def solve(self, forced: int | None = None):
        """dict(saving, chosen=[(rule_idx, Option)], order=[(rank,sav)]) or None."""
        n = len(self.rules)
        if forced is not None:
            return self._search(list(range(n)), forced=forced)
        fast = self._fast()
        item_s = fast["saving"]
        # A threshold in (gross - S*, gross] means "save less on items to keep the
        # order-level discount" might win. Only then do we pay for the banded search.
        net = self.gross - item_s
        risky = [t for t in self.thresholds if net < t <= self.gross]
        osv, picks = order_saving(self.order_rules, net, self.visits)
        best = {"saving": item_s + osv, "chosen": fast["chosen"], "order": picks}
        for t in risky:
            alt = self._search(list(range(n)), cap=self.gross - t)
            if alt and alt["saving"] > best["saving"]:
                best = alt
        return best

    # ---- fast path: baseline + marginal search over coupled rules ---------------
    def _fast(self):
        units, rules = self.units, self.rules
        base, base_rule = [0] * len(units), [-1] * len(units)
        single = [i for i, r in enumerate(rules)
                  if r.type in ("pct_off", "fixed_off") and r.group is None]
        for i in single:                      # rank order: first best wins ties
            r = rules[i]
            for u in units:
                if (self.pools[i] >> u[0]) & 1:
                    sv = pct(u[3], r.spec["bps"]) if r.type == "pct_off" else min(r.spec["amount"], u[3])
                    if sv > base[u[0]]:
                        base[u[0]], base_rule[u[0]] = sv, i
        sset = set(single)
        coupled = [i for i in range(len(rules)) if i not in sset]

        # free pools of cross-pool bogos (buy and get differ): the only rules whose value rises when
        # OTHER rules consume units (see gen). xfree[i] = those pools, excluding rule i's own.
        free_pool = {j: sum(1 << u[0] for u in units if _matches(u, rules[j].spec["get"][0]))
                     for j in coupled if rules[j].type == "bogo"
                     and rules[j].spec["buy"][0] != rules[j].spec["get"][0]}
        xfree = {i: sum(m for j, m in free_pool.items() if j != i) for i in coupled}

        def gen(i, mask):
            r = rules[i]
            if r.type in ("pct_off", "fixed_off"):       # grouped single-unit rule
                gains = []
                for u in _rem(units, mask, lambda u: (self.pools[i] >> u[0]) & 1):
                    sv = pct(u[3], r.spec["bps"]) if r.type == "pct_off" else min(r.spec["amount"], u[3])
                    if sv - base[u[0]] > 0:
                        gains.append((sv - base[u[0]], u, sv))
                # Which units to give the rule matters when others compete for them:
                # try four canonical orders (best gain first / last, priciest / cheapest).
                orders = [(0, lambda t: (-t[0], t[1][0])), (1, lambda t: (t[0], -t[1][0])),
                          (2, lambda t: (-t[1][3], t[1][0])), (3, lambda t: (t[1][3], -t[1][0]))]
                out, seen = [], set()
                for code, key in orders:
                    gs = sorted(gains, key=key)
                    g = sv_tot = m = 0
                    for c, (gn, u, sv) in enumerate(gs, 1):
                        g, sv_tot, m = g + gn, sv_tot + sv, m | (1 << u[0])
                        k = (g, _sig(units, m))
                        if k not in seen:
                            seen.add(k)
                            out.append(Option(sv_tot, m, c, code, (), g))
                return out
            out = []
            for o in gen_options(r, units, mask, base):
                lost = sum(base[k] for k in range(len(units)) if (o.mask >> k) & 1)
                # An option with gain <= 0 is NOT dominated when it consumes units from another
                # "buy X get Y" rule's free pool: removing cheap units there makes that rule's
                # "cheapest free" units pricier, so a zero/negative-gain move can unlock a bigger one.
                if o.saving - lost > 0 or (o.mask & xfree[i]):
                    out.append(Option(o.saving, o.mask, o.count, o.end, o.free, o.saving - lost))
            return out

        # components among coupled rules (shared units or shared exclusivity group)
        parent = {i: i for i in coupled}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for a in range(len(coupled)):
            for b in range(a + 1, len(coupled)):
                i, j = coupled[a], coupled[b]
                if (rules[i].group is not None and rules[i].group == rules[j].group) or \
                        (self.pools[i] & self.pools[j]):
                    parent[find(i)] = find(j)
        comps: dict[int, list[int]] = {}
        for i in coupled:
            comps.setdefault(find(i), []).append(i)

        chosen, consumed = [], 0
        for idxs in sorted(comps.values()):
            for i, o in self._fast_component(idxs, gen, base):
                chosen.append((i, o))
                consumed |= o.mask
        total = sum(o.saving for _, o in chosen)
        by_rule: dict[int, list[int]] = {}
        for u in units:
            if not (consumed >> u[0]) & 1 and base[u[0]] > 0:
                by_rule.setdefault(base_rule[u[0]], []).append(u)
                total += base[u[0]]
        for i, us in by_rule.items():
            chosen.append((i, Option(sum(base[u[0]] for u in us), _mask(us), len(us), 0)))
        chosen.sort(key=lambda t: t[0])
        return {"saving": total, "chosen": chosen}

    def _fast_component(self, idxs, gen, base):
        """Memoised DP over (rule position, consumed units that later rules can still
        want, groups used). Identical sub-problems reached by different paths are
        solved once; options come from a cache keyed by the part of the mask the
        rule can see. Returns the best chosen options for this component."""
        rules, pools, m = [self.rules[i] for i in idxs], [self.pools[i] for i in idxs], len(idxs)
        later_pool = [0] * (m + 1)
        later_groups = [frozenset()] * (m + 1)
        for a in range(m - 1, -1, -1):
            later_pool[a] = later_pool[a + 1] | pools[a]
            later_groups[a] = later_groups[a + 1] | ({rules[a].group} if rules[a].group else frozenset())
        gen_cache: dict = {}
        memo: dict = {}

        def options(a, mask):
            k = (a, mask & pools[a])
            if k not in gen_cache:
                o = gen(idxs[a], mask)
                o.sort(key=lambda x: (-x.gain, -x.count, x.end))
                gen_cache[k] = o
            return gen_cache[k]

        # suffix upper bound: best standalone gain per exclusivity group (admissible)
        solo = [solo_bound(rules[a], self.units, options(a, 0), base) for a in range(m)]
        ub = [0] * (m + 1)
        for a in range(m):
            per_g, plain = {}, 0
            for b in range(a, m):
                g = rules[b].group
                if g is None:
                    plain += solo[b]
                else:
                    per_g[g] = max(per_g.get(g, 0), solo[b])
            ub[a] = plain + sum(per_g.values())

        def solve(a, mask, gused, need):
            """Best completion of rules a.. with gain >= need as (gain, key, chosen),
            else None. Exact entries and 'nothing reaches X' bounds are memoised, so
            equivalent sub-problems and hopeless branches are each paid for once.
            Ties on gain resolve to the smallest decision key (deterministic)."""
            if a == m:
                return (0, (), ()) if need <= 0 else None
            if ub[a] < need:
                return None
            self.nodes += 1
            if self.nodes > self.budget:
                self.exact = False
                raise _Budget
            state = (a, mask & later_pool[a], gused & later_groups[a])
            hit = memo.get(state)
            if hit is not None:
                if hit[0] == "exact":
                    return hit[1] if hit[1][0] >= need else None
                if need >= hit[1]:          # known: every completion scores below hit[1], so any
                    return None             # query demanding at least that much is hopeless
            r = rules[a]
            best = None
            cur = need
            if not (r.group is not None and r.group in gused):
                ng = gused | ({r.group} if r.group else frozenset())
                for o in options(a, mask):
                    if o.gain + ub[a + 1] < cur:
                        continue
                    sub = solve(a + 1, mask | o.mask, ng, cur - o.gain)
                    if sub is None:
                        continue
                    cand = (sub[0] + o.gain, ((r.rank, o.count, o.end),) + sub[1], ((a, o),) + sub[2])
                    if best is None or cand[0] > best[0] or (cand[0] == best[0] and cand[1] < best[1]):
                        best, cur = cand, max(cur, cand[0])
            sub = solve(a + 1, mask, gused, cur)                 # skip this rule
            if sub is not None and (best is None or sub[0] > best[0] or (sub[0] == best[0] and sub[1] < best[1])):
                best = sub
            memo[state] = ("exact", best) if best is not None else ("ub", need)
            return best

        try:
            res = solve(0, 0, frozenset(), 0)
        except _Budget:
            return self._greedy_by_gain(idxs, gen)     # flagged exact=False by the caller
        return [(idxs[a], o) for a, o in res[2]]

    def _greedy_by_gain(self, idxs, gen):
        """Anytime fallback when the node budget is hit: repeatedly take the single
        most valuable remaining option. Never exceeds the optimum; the trace is
        marked exact=false so nobody mistakes it for a proof."""
        mask, used, out, left = 0, set(), [], list(idxs)
        while True:
            best = None
            for i in left:
                r = self.rules[i]
                if r.group is not None and r.group in used:
                    continue
                for o in gen(i, mask):
                    if best is None or (o.gain, -self.rules[i].rank) > (best[1].gain, -self.rules[best[0]].rank):
                        best = (i, o)
            if best is None:
                return sorted(out, key=lambda t: t[0])
            i, o = best
            out.append((i, o))
            mask |= o.mask
            left.remove(i)
            if self.rules[i].group:
                used.add(self.rules[i].group)

    # ---- full search (explain / banded threshold cases) ---------------------------
    def _search(self, idxs, forced: int | None = None, cap: int | None = None):
        rules = [self.rules[i] for i in idxs]
        pools = [self.pools[i] for i in idxs]
        m = len(rules)
        gids: dict = {}
        for r in rules:
            if r.group is not None:
                gids.setdefault(r.group, len(gids))
        solo = [solo_bound(r, self.units, [Option(o.saving, o.mask, o.count, o.end, o.free, o.saving)
                                           for o in gen_options(r, self.units, 0)]) for r in rules]
        ub = [0] * (m + 1)
        for i in range(m):
            per_group, plain = {}, 0
            for j in range(i, m):
                g = rules[j].group
                if g is None:
                    plain += solo[j]
                else:
                    per_group[g] = max(per_group.get(g, 0), solo[j])
            ub[i] = plain + sum(per_group.values())
        later_pool = [0] * (m + 1)
        later_group = [set() for _ in range(m + 1)]
        for i in range(m - 1, -1, -1):
            later_pool[i] = later_pool[i + 1] | pools[i]
            later_group[i] = later_group[i + 1] | ({rules[i].group} if rules[i].group else set())
        order_ub = order_saving(self.order_rules, self.gross, self.visits, thresholds=False)[0]
        order_cache: dict = {}
        best = {"s": -1, "key": None, "chosen": None, "order": None}
        forced_pos = idxs.index(forced) if forced is not None and forced in idxs else None
        has_threshold = bool(self.thresholds)

        def leaf(acc, chosen):
            net = self.gross - acc
            if net not in order_cache:
                order_cache[net] = order_saving(self.order_rules, net, self.visits)
            osv, picks = order_cache[net]
            tot = acc + osv
            key = tuple((rules[i].rank, o.count, o.end) for i, o in chosen)
            if tot > best["s"] or (tot == best["s"] and key < best["key"]):
                best.update(s=tot, key=key, chosen=[(idxs[i], o) for i, o in chosen], order=picks)

        def dfs(i, mask, gused, acc, chosen):
            self.nodes += 1
            if self.nodes > self.budget:
                self.exact = False
                raise _Budget
            if cap is not None and acc > cap:
                return
            if i == m:
                leaf(acc, chosen)
                return
            if acc + ub[i] + order_ub < best["s"]:
                return
            r = rules[i]
            gbit = (1 << gids[r.group]) if r.group is not None else 0
            opts = [] if gbit & gused else gen_options(r, self.units, mask)
            if opts and not has_threshold and cap is None:
                contested = bool((pools[i] & ~mask) & later_pool[i + 1]) or \
                    (r.group is not None and r.group in later_group[i + 1])
                if not contested:
                    opts = [min(opts, key=lambda o: (-o.saving, o.count, o.end))]
            opts.sort(key=lambda o: (-o.saving, -o.count, o.end))
            for o in opts:
                dfs(i + 1, mask | o.mask, gused | gbit, acc + o.saving, chosen + [(i, o)])
            if forced_pos == i:
                return
            dfs(i + 1, mask, gused, acc, chosen)

        try:
            dfs(0, 0, 0, 0, [])
        except _Budget:
            pass
        if best["chosen"] is None:
            return None
        return {"saving": best["s"], "chosen": best["chosen"], "order": best["order"]}
