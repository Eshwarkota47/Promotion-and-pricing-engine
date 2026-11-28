"""Quote = pure function of (compiled ruleset, cart, context). No I/O."""
from __future__ import annotations
from collections import defaultdict
from .money import pct, spread
from .solver import DEFAULT_NODE_BUDGET, Solver, gen_options, pool_mask

MAX_UNITS = 500


class CartError(ValueError):
    pass


def expand_units(cart: dict):
    """Cart lines -> (units, line_of_unit, names). Unit names are sku#k (k per sku)."""
    lines = cart.get("lines")
    if not isinstance(lines, list) or not lines:
        raise CartError("cart.lines must be a non-empty list")
    units, line_of, names, seq = [], [], [], defaultdict(int)
    for li, ln in enumerate(lines):
        try:
            sku, cat, price, qty = ln["sku"], ln.get("category", ""), ln["unit_price"], ln["qty"]
        except KeyError as e:
            raise CartError(f"line {li}: missing {e}") from None
        for v in (price, qty):
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise CartError(f"line {li}: unit_price/qty must be non-negative integers")
        for _ in range(qty):
            seq[sku] += 1
            units.append((len(units), sku, cat, price))
            line_of.append(li)
            names.append(f"{sku}#{seq[sku]}")
    if len(units) > MAX_UNITS:
        raise CartError(f"too many units (max {MAX_UNITS})")
    return units, line_of, names


def quote(compiled, cart: dict, ctx: dict | None = None, explain: bool = False,
          node_budget: int = DEFAULT_NODE_BUDGET) -> dict:
    ctx = ctx or {}
    blocked = set(ctx.get("blocked_rules", []))
    visits = ctx.get("visits_this_month")
    units, line_of, names = expand_units(cart)
    skus = {u[1] for u in units}
    cats = {u[2] for u in units if u[2]}
    gross = sum(u[3] for u in units)

    relevant = compiled.relevant(skus, cats)
    rejected, items = [], []
    for r in relevant:
        if r.id in blocked:
            rejected.append({"rule": r.id, "reason": "once_per_customer_window_used"})
        elif pool_mask(r, units) == 0 or (r.type in ("bogo", "bundle") and not gen_options(r, units, 0)):
            rejected.append({"rule": r.id, "reason": "no_saving_possible"})
        else:
            items.append(r)
    orders = []
    for r in compiled.order_rules:
        if r.id in blocked:
            rejected.append({"rule": r.id, "reason": "once_per_customer_window_used"})
        elif r.type == "nth_visit" and visits != r.spec["n"]:
            rejected.append({"rule": r.id, "reason": "visit_count_mismatch"})
        else:
            orders.append(r)

    solver = Solver(units, items, orders, visits, node_budget)
    sol = solver.solve() if (items or orders) else {"saving": 0, "chosen": [], "order": []}

    # ---- item-level result ---------------------------------------------------
    unit_disc = [0] * len(units)
    applied = []
    applied_ids, used_groups = set(), {}
    for idx, o in sol["chosen"]:
        r = items[idx]
        applied_ids.add(r.id)
        if r.group:
            used_groups[r.group] = r.id
        uids = [i for i in range(len(units)) if (o.mask >> i) & 1]
        saving = 0
        if r.type in ("pct_off", "fixed_off"):
            for i in uids:
                sv = pct(units[i][3], r.spec["bps"]) if r.type == "pct_off" \
                    else min(r.spec["amount"], units[i][3])
                unit_disc[i] += sv
                saving += sv
        else:  # bogo / bundle: attribute the saving to specific units
            if r.type == "bogo":
                for i in o.free:
                    unit_disc[i] += units[i][3]
                saving = o.saving
            else:
                per_bundle = r.spec["price"]
                paid_total = o.count * per_bundle
                tot = sum(units[i][3] for i in uids)
                shares = spread(tot - paid_total, [units[i][3] for i in uids])
                for i, sh in zip(uids, shares):
                    unit_disc[i] += sh
                saving = o.saving
        applied.append({"rule": r.id, "units": [names[i] for i in uids],
                        "saving": saving, **({"free": [names[i] for i in o.free]} if o.free else {})})

    item_saving = sum(unit_disc)
    line_item = [0] * len(cart["lines"])
    for i, d in enumerate(unit_disc):
        line_item[line_of[i]] += d
    line_gross = [0] * len(line_item)
    for u in units:
        line_gross[line_of[u[0]]] += u[3]
    weights = [g - d for g, d in zip(line_gross, line_item)]

    # ---- order-level: spread each rule across lines, exactly -----------------
    line_order = [0] * len(line_item)
    order_applied = []
    for rank, sav in sol["order"]:
        r = next(x for x in orders if x.rank == rank)
        sh = spread(sav, weights)
        line_order = [a + b for a, b in zip(line_order, sh)]
        order_applied.append({"rule": r.id, "saving": sav, "line_allocation": sh})
        applied_ids.add(r.id)
        used_groups[r.group or "__order__"] = r.id
    order_saving_total = sum(s for _, s in sol["order"])
    discount = item_saving + order_saving_total
    assert sum(line_order) == order_saving_total and discount == sol["saving"], "accounting drift"

    # ---- rejected-rule reasons (+ optional counterfactual) -------------------
    best_total = gross - discount
    for r in items + orders:
        if r.id in applied_ids:
            continue
        eg = r.group or ("__order__" if r.order_level else None)
        if eg and eg in used_groups:
            rej = {"rule": r.id, "reason": f"exclusive_with:{used_groups[eg]}"}
        elif r.type == "order_threshold" and (gross - item_saving) < r.spec["min_spend"]:
            rej = {"rule": r.id, "reason": "threshold_not_met"}
        else:
            rej = {"rule": r.id, "reason": "worse_total"}
        if explain and not r.order_level:
            f = Solver(units, items, orders, visits, node_budget).solve(forced=items.index(r))
            if f is not None:
                rej["total_if_forced"] = gross - f["saving"]
                rej["worse_by"] = (gross - f["saving"]) - best_total
        rejected.append(rej)
    rejected.sort(key=lambda x: x["rule"])

    lines = []
    for li, ln in enumerate(cart["lines"]):
        lines.append({"sku": ln["sku"], "qty": ln["qty"], "unit_price": ln["unit_price"],
                      "gross": line_gross[li], "item_discount": line_item[li],
                      "order_discount": line_order[li],
                      "net": line_gross[li] - line_item[li] - line_order[li]})
    return {"subtotal": gross, "discount": discount, "total": best_total, "lines": lines,
            "trace": {"hash": compiled.version_hash, "applied": applied,
                      "order_level": order_applied, "rejected": rejected,
                      "search_nodes": solver.nodes, "node_budget": node_budget,
                      "exact": solver.exact}}
