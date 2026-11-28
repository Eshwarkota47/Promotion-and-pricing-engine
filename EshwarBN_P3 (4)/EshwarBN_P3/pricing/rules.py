"""Rule parsing, validation and compilation into an in-memory index.

Compilation happens once per published version, never per quote, so pricing
never touches the database to find rules.
"""
from __future__ import annotations
import hashlib
import json
from dataclasses import dataclass, field

ITEM_TYPES = {"pct_off", "fixed_off", "bogo", "bundle"}
ORDER_TYPES = {"order_threshold", "nth_visit"}


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    id: str
    type: str
    priority: int
    group: str | None
    once_days: int | None
    spec: dict = field(compare=False, hash=False)
    rank: int = -1  # position in (priority desc, id asc); set at compile time

    @property
    def order_level(self) -> bool:
        return self.type in ORDER_TYPES


def _target(d, where):
    if not isinstance(d, dict) or len(d) != 1 or next(iter(d)) not in ("sku", "category"):
        raise RuleError(f"{where}: target must be exactly one of sku/category")
    k, v = next(iter(d.items()))
    if not isinstance(v, str) or not v:
        raise RuleError(f"{where}: bad target value")
    return (k, v)


def _int(d, k, where, lo=0):
    v = d.get(k)
    if not isinstance(v, int) or isinstance(v, bool) or v < lo:
        raise RuleError(f"{where}: '{k}' must be an integer >= {lo}")
    return v


def _bps(d, where):
    """Accept 'percent' (may be fractional) or 'bps'; store integer bps."""
    if "bps" in d:
        return _int(d, "bps", where, 1)
    p = d.get("percent")
    if not isinstance(p, (int, float)) or isinstance(p, bool) or not (0 < p <= 100):
        raise RuleError(f"{where}: need 'percent' in (0,100] or 'bps'")
    return int(round(p * 100))


def _order_discount(raw, w):
    if "amount" in raw:
        return {"amount": _int(raw, "amount", w, 1)}
    return {"bps": _bps(raw, w)}


def parse_rule(raw: dict) -> Rule:
    rid = raw.get("id")
    if not isinstance(rid, str) or not rid:
        raise RuleError("rule needs a string id")
    w, t = f"rule {rid}", raw.get("type")
    if t not in ITEM_TYPES | ORDER_TYPES:
        raise RuleError(f"{w}: unknown type {t!r}")
    prio = raw.get("priority", 0)
    if not isinstance(prio, int) or isinstance(prio, bool):
        raise RuleError(f"{w}: priority must be int")
    once = raw.get("once_per_customer_days")
    if once is not None:
        once = _int(raw, "once_per_customer_days", w, 1)
    spec: dict = {}
    if t == "pct_off":
        spec = {"target": _target(raw.get("target"), w), "bps": _bps(raw, w)}
    elif t == "fixed_off":
        spec = {"target": _target(raw.get("target"), w), "amount": _int(raw, "amount", w, 1)}
    elif t == "bogo":
        sides = {}
        for side in ("buy", "get"):
            s = raw.get(side) or {}
            tgt = {k: s[k] for k in ("sku", "category") if k in s}
            sides[side] = (_target(tgt, f"{w}.{side}"), _int(s, "qty", f"{w}.{side}", 1))
        spec = sides
    elif t == "bundle":
        items = raw.get("items")
        if not isinstance(items, list) or not items:
            raise RuleError(f"{w}: bundle needs items")
        spec = {"items": [(i["sku"], _int(i, "qty", w, 1)) for i in items],
                "price": _int(raw, "price", w, 0)}
        if len({s for s, _ in spec["items"]}) != len(spec["items"]):
            raise RuleError(f"{w}: duplicate sku in bundle")
    elif t == "order_threshold":
        spec = {"min_spend": _int(raw, "min_spend", w, 0)}
        spec.update(_order_discount(raw, w))
    elif t == "nth_visit":
        spec = {"n": _int(raw, "n", w, 1)}
        spec.update(_order_discount(raw, w))
    return Rule(rid, t, prio, raw.get("group"), once, spec)


@dataclass
class Compiled:
    version_hash: str
    item_rules: list[Rule]
    order_rules: list[Rule]
    by_sku: dict[str, set[str]]
    by_cat: dict[str, set[str]]
    by_id: dict[str, Rule]

    def relevant(self, skus: set[str], cats: set[str]) -> list[Rule]:
        """Index lookup: only rules that can possibly touch this cart."""
        ids: set[str] = set()
        for s in skus:
            ids |= self.by_sku.get(s, set())
        for c in cats:
            ids |= self.by_cat.get(c, set())
        return [r for r in self.item_rules if r.id in ids]


def canonical_hash(raw_rules: list[dict]) -> str:
    body = json.dumps(sorted(raw_rules, key=lambda r: str(r.get("id"))),
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def compile_rules(raw_rules: list[dict]) -> Compiled:
    if not isinstance(raw_rules, list) or not raw_rules:
        raise RuleError("rules must be a non-empty list")
    parsed = [parse_rule(r) for r in raw_rules]
    if len({r.id for r in parsed}) != len(parsed):
        raise RuleError("duplicate rule ids")
    parsed.sort(key=lambda r: (-r.priority, r.id))
    parsed = [Rule(r.id, r.type, r.priority, r.group, r.once_days, r.spec, i)
              for i, r in enumerate(parsed)]
    by_sku: dict[str, set[str]] = {}
    by_cat: dict[str, set[str]] = {}

    def add(tgt, rid):
        (by_sku if tgt[0] == "sku" else by_cat).setdefault(tgt[1], set()).add(rid)

    for r in parsed:
        if r.type in ("pct_off", "fixed_off"):
            add(r.spec["target"], r.id)
        elif r.type == "bogo":
            add(r.spec["buy"][0], r.id)
            add(r.spec["get"][0], r.id)
        elif r.type == "bundle":
            for sku, _ in r.spec["items"]:
                add(("sku", sku), r.id)
    return Compiled(canonical_hash(raw_rules),
                    [r for r in parsed if not r.order_level],
                    [r for r in parsed if r.order_level],
                    by_sku, by_cat, {r.id: r for r in parsed})
