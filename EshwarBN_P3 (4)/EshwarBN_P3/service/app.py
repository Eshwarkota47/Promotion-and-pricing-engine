"""HTTP API. Pricing is pure and in-memory; the DB is touched only to
(a) learn the current ruleset version, (b) check/claim once-per-customer
offers and (c) persist the quote for audit/replay."""
from __future__ import annotations
import json
import os
import threading
import time
from pathlib import Path
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from pricing.engine import CartError, expand_units, quote as price
from pricing.greedy import greedy_total
from pricing.rules import RuleError, canonical_hash, compile_rules
from .store import Store

HOLD_SECONDS = float(os.environ.get("CLAIM_HOLD_SECONDS", "600"))
REFRESH_SECONDS = 0.1

app = FastAPI(title="Promotion & pricing engine")
store = Store(os.environ.get("DB_PATH", "/data/pricing.db"))
_cache: dict[int, object] = {}          # version -> Compiled (immutable)
_latest = {"v": None, "at": 0.0}
_lock = threading.Lock()


def _json(obj, status: int = 200) -> Response:
    """Plain json.dumps instead of FastAPI's recursive jsonable_encoder: the quote payload is
    already JSON-safe (ints, strings, lists, dicts) and the generic encoder was a visible
    share of a 10 ms request."""
    return Response(json.dumps(obj, separators=(",", ":")), status_code=status,
                    media_type="application/json")


def compiled_for(version: int):
    c = _cache.get(version)
    if c is None:
        got = store.ruleset(version)
        if got is None:
            raise HTTPException(404, f"ruleset v{version} not found")
        c = compile_rules(got[0])
        _cache[version] = c
    return c


def snapshot():
    """(version, compiled) read ONCE per request: a quote never mixes versions."""
    now = time.monotonic()
    if _latest["v"] is None or now - _latest["at"] > REFRESH_SECONDS:
        v = store.latest_version()
        with _lock:
            _latest["v"], _latest["at"] = v, now
    v = _latest["v"]
    if v is None:
        raise HTTPException(409, "no ruleset published yet")
    return v, compiled_for(v)


def _price(compiled, cart, ctx, explain=False, **kw):
    try:
        return price(compiled, cart, ctx, explain, **kw)
    except CartError as e:
        raise HTTPException(422, str(e))
    except (TypeError, AttributeError, KeyError) as e:      # malformed JSON shape, not a server bug
        raise HTTPException(422, f"malformed cart: {type(e).__name__}")


def _once_rule_ids(compiled) -> list[str]:
    return [r.id for r in compiled.item_rules + compiled.order_rules if r.once_days]


def _visits(body: dict):
    v = body.get("visits_this_month")
    if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
        raise HTTPException(422, "visits_this_month must be a non-negative integer")
    return v


@app.get("/", include_in_schema=False)
def console():
    """Single-file web console (no build step, no CDN)."""
    return FileResponse(Path(__file__).with_name("static") / "index.html")


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": store.latest_version()}


@app.post("/rulesets", status_code=201)
def publish(body: dict = Body(...)):
    raw = body.get("rules")
    try:
        compile_rules(raw)                         # validate before it can be live
    except RuleError as e:
        raise HTTPException(422, str(e))
    v = store.publish(raw, canonical_hash(raw))    # single INSERT = atomic publish
    _latest["at"] = 0.0
    return {"version": v, "hash": canonical_hash(raw)}


@app.get("/rulesets/current")
def current():
    """Current ruleset, or nulls before the first publish ("none yet" is a normal state, not an error)."""
    v = store.latest_version()
    if v is None:
        return {"version": None, "hash": None}
    return {"version": v, "hash": compiled_for(v).version_hash}


@app.post("/quotes")
def create_quote(body: dict = Body(...)):
    v, comp = snapshot()
    cart, cust = body.get("cart") or {}, body.get("customer_id")
    if cust is not None and not isinstance(cust, str):
        raise HTTPException(422, "customer_id must be a string")
    ctx = {"visits_this_month": _visits(body)}
    # anonymous carts cannot redeem once-per-customer offers
    ctx["blocked_rules"] = store.blocked_rules(cust) if cust else _once_rule_ids(comp)
    res = _price(comp, cart, ctx, bool(body.get("explain")))
    qid = store.save_quote(cust, v, cart, ctx, res)
    extra = {}
    if body.get("compare"):          # what a naive priority-order greedy would have charged
        units, _, _ = expand_units(cart)
        avail = [r for r in comp.item_rules if r.id not in ctx["blocked_rules"]]
        orders = [r for r in comp.order_rules if r.id not in ctx["blocked_rules"]]
        extra["greedy_total"] = greedy_total(units, avail, orders, ctx["visits_this_month"])
    return _json({"quote_id": qid, "version": v, **extra, **res}, 201)


@app.get("/quotes/{qid}")
def get_quote(qid: str):
    q = store.quote(qid)
    if not q:
        raise HTTPException(404, "unknown quote")
    return _json({"quote_id": qid, "version": q["version"], "customer_id": q["customer_id"], **q["result"]})


@app.get("/quotes/{qid}/replay")
def replay(qid: str):
    q = store.quote(qid)
    if not q:
        raise HTTPException(404, "unknown quote")
    old = q["result"]
    # Re-run with the node budget recorded at quote time so even budget-limited quotes replay identically.
    res = _price(compiled_for(q["version"]), q["cart"], q["ctx"], node_budget=old["trace"].get("node_budget", 25_000))
    strip = lambda r: {k: v for k, v in r["trace"].items() if k != "search_nodes"}
    return _json({"quote_id": qid, "version": q["version"], "match": res["total"] == old["total"]
                  and res["lines"] == old["lines"] and strip(res) == strip(old),
                  "original_total": old["total"], "replayed_total": res["total"], "trace": res["trace"]})


@app.post("/quotes/{qid}/redeem")
def redeem(qid: str):
    """Reserve once-per-customer offers for this quote. If another order won the
    race for an offer, reprice WITHOUT it (the trace says why) and return the
    new quote; claims on abandoned quotes lapse after HOLD_SECONDS."""
    q = store.quote(qid)
    if not q:
        raise HTTPException(404, "unknown quote")
    comp = compiled_for(q["version"])
    cust, cart, ctx, res = q["customer_id"], q["cart"], dict(q["ctx"]), q["result"]
    cur = qid
    for _ in range(len(comp.by_id) + 1):
        used = [a["rule"] for a in res["trace"]["applied"] + res["trace"]["order_level"]
                if comp.by_id[a["rule"]].once_days]
        won, lost = [], []
        for rid in used:
            if not cust:
                lost.append(rid)
            elif store.try_claim(cust, rid, cur, comp.by_id[rid].once_days, HOLD_SECONDS):
                won.append(rid)
            else:
                lost.append(rid)
        if not lost:
            return _json({"quote_id": cur, "claimed": won, "repriced": cur != qid, "version": q["version"], **res})
        store.release_quote(cur)
        ctx["blocked_rules"] = sorted(set(ctx["blocked_rules"]) | set(lost))
        res = _price(comp, cart, ctx)
        cur = store.save_quote(cust, q["version"], cart, ctx, res, parent=qid)
    raise HTTPException(500, "redeem did not converge")


@app.post("/quotes/{qid}/confirm")
def confirm(qid: str):
    return {"quote_id": qid, "committed": store.commit_quote(qid)}


@app.post("/quotes/{qid}/abandon")
def abandon(qid: str):
    return {"quote_id": qid, "released": store.release_quote(qid)}


@app.get("/quotes/{qid}/lines/{idx}/refund")
def refund(qid: str, idx: int):
    q = store.quote(qid)
    if not q or not (0 <= idx < len(q["result"]["lines"])):
        raise HTTPException(404, "unknown quote/line")
    ln = q["result"]["lines"][idx]
    return {"quote_id": qid, "line": idx, "refund": ln["net"],
            "gross": ln["gross"], "discount_carried": ln["item_discount"] + ln["order_discount"]}


@app.post("/simulate")
def simulate(body: dict = Body(...)):
    """What would recent orders have cost under this draft ruleset?"""
    try:
        comp = compile_rules(body.get("rules"))
    except RuleError as e:
        raise HTTPException(422, str(e))
    limit = body.get("limit", 500)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 5000):
        raise HTTPException(422, "limit must be an integer in [1, 5000]")
    rows, old_sum, new_sum, changed = store.recent_quotes(limit, body.get("since")), 0, 0, []
    for qid, cart, ctx, old in rows:
        new = _price(comp, cart, {**ctx, "blocked_rules": [b for b in ctx.get("blocked_rules", []) if b in comp.by_id]})
        old_sum += old["total"]
        new_sum += new["total"]
        if new["total"] != old["total"]:
            changed.append({"quote_id": qid, "old": old["total"], "new": new["total"]})
    return {"quotes": len(rows), "old_total": old_sum, "new_total": new_sum,
            "delta": new_sum - old_sum, "changed": changed[:100]}
