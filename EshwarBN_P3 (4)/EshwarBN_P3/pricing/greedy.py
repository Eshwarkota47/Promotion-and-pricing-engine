"""Naive baseline: rules in priority order, each takes its single best option on what is
left. This is what the problem statement calls wrong; kept as a reference for the UI,
the harness and the tests to show how much the exact solver saves."""
from .solver import gen_options, order_saving


def greedy_total(units, items, orders, visits=None) -> int:
    mask, used, acc = 0, set(), 0
    for r in items:                                  # already (priority desc, id asc)
        if r.group in used:
            continue
        opts = gen_options(r, units, mask)
        if opts:
            o = max(opts, key=lambda o: o.saving)
            mask |= o.mask
            acc += o.saving
            if r.group:
                used.add(r.group)
    gross = sum(u[3] for u in units)
    return gross - acc - order_saving(orders, gross - acc, visits)[0]
