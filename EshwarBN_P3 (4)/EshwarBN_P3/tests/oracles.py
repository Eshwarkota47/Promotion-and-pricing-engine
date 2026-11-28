"""Independent slow oracles used to check the fast solver."""
import itertools
from pricing.money import pct
from pricing.solver import gen_options, order_saving, _matches


def brute_total_saving(units, rules, order_rules, visits=None):
    """Plain exhaustive DFS over the same option space: no bounds, no
    components, no shortcuts. Validates the search machinery."""
    gross = sum(u[3] for u in units)
    best = [0]

    def dfs(i, mask, used_groups, acc):
        if i == len(rules):
            osv, _ = order_saving(order_rules, gross - acc, visits)
            best[0] = max(best[0], acc + osv)
            return
        r = rules[i]
        dfs(i + 1, mask, used_groups, acc)
        if r.group in used_groups:
            return
        for o in gen_options(r, units, mask):
            dfs(i + 1, mask | o.mask, used_groups | ({r.group} if r.group else set()), acc + o.saving)
    dfs(0, 0, frozenset(), 0)
    return best[0]


def unit_level_total_saving(units, rules, order_rules, visits=None):
    """Truly per-unit exhaustive assignment for pct/fixed-only rule sets:
    every unit independently picks a rule (or none). Validates that the
    (count, end) option policy loses nothing for these rule types."""
    gross = sum(u[3] for u in units)
    choices = [None] + list(range(len(rules)))
    best = 0
    for assign in itertools.product(choices, repeat=len(units)):
        used = {rules[a].group for a in assign if a is not None and rules[a].group}
        # one rule per group
        per_group = {}
        ok = True
        for a in set(x for x in assign if x is not None):
            g = rules[a].group
            if g:
                if g in per_group and per_group[g] != a:
                    ok = False
                per_group[g] = a
        if not ok:
            continue
        acc = 0
        for u, a in zip(units, assign):
            if a is None:
                continue
            r = rules[a]
            if not _matches(u, r.spec["target"]):
                acc = None
                break
            acc += pct(u[3], r.spec["bps"]) if r.type == "pct_off" else min(r.spec["amount"], u[3])
        if acc is None:
            continue
        osv, _ = order_saving(order_rules, gross - acc, visits)
        best = max(best, acc + osv)
    return best
