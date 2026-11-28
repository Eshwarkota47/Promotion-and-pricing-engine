import os
import tempfile
import threading
import time
import pytest
from fastapi.testclient import TestClient

RULES = [{"id": "WELCOME", "type": "pct_off", "percent": 50, "target": {"sku": "a"},
          "once_per_customer_days": 30},
         {"id": "BASE", "type": "pct_off", "percent": 10, "target": {"sku": "a"}}]
CART = {"lines": [{"sku": "a", "unit_price": 1000, "qty": 1}]}


@pytest.fixture()
def env(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("DB_PATH", os.path.join(d, "t.db"))
    import importlib
    import service.app as appmod
    importlib.reload(appmod)
    return appmod, TestClient(appmod.app)


def test_publish_quote_replay_survives_new_version(env):
    app, cl = env
    assert cl.post("/rulesets", json={"rules": RULES}).json()["version"] == 1
    q = cl.post("/quotes", json={"customer_id": "c1", "cart": CART}).json()
    assert q["version"] == 1 and q["total"] == 500
    cl.post("/rulesets", json={"rules": [{"id": "BIG", "type": "pct_off", "percent": 90, "target": {"sku": "a"}}]})
    app._latest["at"] = 0
    assert cl.get("/rulesets/current").json()["version"] == 2
    rep = cl.get(f"/quotes/{q['quote_id']}/replay").json()
    assert rep["match"] and rep["version"] == 1 and rep["replayed_total"] == 500


def test_invalid_ruleset_rejected_and_never_goes_live(env):
    _, cl = env
    cl.post("/rulesets", json={"rules": RULES})
    assert cl.post("/rulesets", json={"rules": [{"id": "x", "type": "nope"}]}).status_code == 422
    assert cl.get("/rulesets/current").json()["version"] == 1


def test_once_per_30_days_exactly_one_of_200_concurrent(env):
    app, cl = env
    cl.post("/rulesets", json={"rules": RULES})
    qs = [cl.post("/quotes", json={"customer_id": "cust", "cart": CART}).json()["quote_id"] for _ in range(200)]
    results, lock = [], threading.Lock()

    def go(q):
        r = TestClient(app.app).post(f"/quotes/{q}/redeem").json()
        with lock:
            results.append(r)
    ts = [threading.Thread(target=go, args=(q,)) for q in qs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    winners = [r for r in results if "WELCOME" in r["claimed"]]
    assert len(winners) == 1 and winners[0]["total"] == 500
    losers = [r for r in results if "WELCOME" not in r["claimed"]]
    assert len(losers) == 199
    assert all(r["total"] == 900 and r["repriced"] for r in losers)        # fell back to BASE 10%
    assert all({"rule": "WELCOME", "reason": "once_per_customer_window_used"} in r["trace"]["rejected"] for r in losers)


def test_abandoned_order_releases_the_claim(env):
    app, cl = env
    cl.post("/rulesets", json={"rules": RULES})
    q1 = cl.post("/quotes", json={"customer_id": "c", "cart": CART}).json()["quote_id"]
    assert cl.post(f"/quotes/{q1}/redeem").json()["claimed"] == ["WELCOME"]
    q2 = cl.post("/quotes", json={"customer_id": "c", "cart": CART}).json()
    assert q2["total"] == 900                                   # held by q1 -> not offered
    cl.post(f"/quotes/{q1}/abandon")
    q3 = cl.post("/quotes", json={"customer_id": "c", "cart": CART}).json()
    assert q3["total"] == 500


def test_claim_expires_without_anyone_calling(env, monkeypatch):
    app, cl = env
    monkeypatch.setattr(app, "HOLD_SECONDS", 0.2)
    cl.post("/rulesets", json={"rules": RULES})
    q1 = cl.post("/quotes", json={"customer_id": "c", "cart": CART}).json()["quote_id"]
    cl.post(f"/quotes/{q1}/redeem")
    time.sleep(0.3)
    q2 = cl.post("/quotes", json={"customer_id": "c", "cart": CART}).json()["quote_id"]
    assert cl.post(f"/quotes/{q2}/redeem").json()["claimed"] == ["WELCOME"]


def test_committed_claim_blocks_for_window_then_expires(env):
    app, cl = env
    cl.post("/rulesets", json={"rules": RULES})
    q1 = cl.post("/quotes", json={"customer_id": "c", "cart": CART}).json()["quote_id"]
    cl.post(f"/quotes/{q1}/redeem")
    assert cl.post(f"/quotes/{q1}/confirm").json()["committed"] == 1
    assert cl.post("/quotes", json={"customer_id": "c", "cart": CART}).json()["total"] == 900
    with app.store.tx() as c:                                   # pretend 31 days passed
        c.execute("UPDATE claims SET committed_at = committed_at - ?", (31 * 86400,))
    q2 = cl.post("/quotes", json={"customer_id": "c", "cart": CART}).json()
    assert q2["total"] == 500


def test_refund_for_a_line_is_net_paid(env):
    _, cl = env
    cl.post("/rulesets", json={"rules": [{"id": "O", "type": "order_threshold", "min_spend": 0, "amount": 1000}]})
    cart = {"lines": [{"sku": s, "unit_price": 1000, "qty": 1} for s in "abc"]}
    q = cl.post("/quotes", json={"cart": cart}).json()
    assert cl.get(f"/quotes/{q['quote_id']}/lines/2/refund").json()["refund"] == 666


def test_simulate_draft_against_past_quotes(env):
    _, cl = env
    cl.post("/rulesets", json={"rules": [{"id": "B", "type": "pct_off", "percent": 10, "target": {"sku": "a"}}]})
    for _ in range(3):
        cl.post("/quotes", json={"cart": CART})
    s = cl.post("/simulate", json={"rules": [{"id": "B", "type": "pct_off", "percent": 20, "target": {"sku": "a"}}]}).json()
    assert s["quotes"] == 3 and s["delta"] == -300


# ---- regressions found in review -------------------------------------------------------
def test_redeem_retry_keeps_the_offer(env):
    """A network retry of /redeem must not strip the discount the customer already holds."""
    _, cl = env
    cl.post("/rulesets", json={"rules": RULES})
    q = cl.post("/quotes", json={"customer_id": "c1", "cart": CART}).json()["quote_id"]
    first = cl.post(f"/quotes/{q}/redeem").json()
    again = cl.post(f"/quotes/{q}/redeem").json()
    assert first["claimed"] == again["claimed"] == ["WELCOME"]
    assert again["quote_id"] == q and again["total"] == first["total"] == 500 and not again["repriced"]


def test_redeem_retry_after_confirm_is_still_idempotent(env):
    _, cl = env
    cl.post("/rulesets", json={"rules": RULES})
    q = cl.post("/quotes", json={"customer_id": "c1", "cart": CART}).json()["quote_id"]
    cl.post(f"/quotes/{q}/redeem")
    assert cl.post(f"/quotes/{q}/confirm").json()["committed"] == 1
    assert cl.post(f"/quotes/{q}/redeem").json()["claimed"] == ["WELCOME"]


@pytest.mark.parametrize("body", [
    {"cart": {"lines": ["x"]}},
    {"cart": {"lines": [{"sku": "a", "unit_price": "5", "qty": 1}]}},
    {"cart": "nope"},
    {"cart": CART, "visits_this_month": "abc"},
    {"cart": CART, "customer_id": 42},
])
def test_malformed_input_is_a_422_never_a_500(env, body):
    _, cl = env
    cl.post("/rulesets", json={"rules": RULES})
    assert cl.post("/quotes", json=body).status_code == 422


def test_replay_uses_the_budget_recorded_at_quote_time(env):
    """Budget-limited (exact:false) quotes must still replay identically."""
    import pricing.solver as solver
    app, cl = env
    rules = [{"id": f"B{i}", "type": "bogo", "buy": {"category": "c", "qty": 1}, "get": {"category": "c", "qty": 1}}
             for i in range(6)]
    cl.post("/rulesets", json={"rules": rules})
    cart = {"lines": [{"sku": f"s{i}", "category": "c", "unit_price": 100 + 37 * i, "qty": 2} for i in range(8)]}
    q = cl.post("/quotes", json={"cart": cart}).json()
    old = solver.DEFAULT_NODE_BUDGET
    try:
        solver.DEFAULT_NODE_BUDGET = 50            # a later config change must not break old replays
        assert cl.get(f"/quotes/{q['quote_id']}/replay").json()["match"]
    finally:
        solver.DEFAULT_NODE_BUDGET = old


# ---- console + compare ----------------------------------------------------------------
def test_console_page_is_served(env):
    _, cl = env
    r = cl.get("/")
    assert r.status_code == 200 and "Pricing Engine" in r.text


def test_compare_reports_what_greedy_would_charge(env):
    _, cl = env
    rules = [{"id": "X", "type": "bogo", "priority": 9, "buy": {"sku": "shirt", "qty": 2}, "get": {"sku": "cap", "qty": 1}},
             {"id": "Y", "type": "pct_off", "priority": 1, "percent": 40, "target": {"sku": "shirt"}}]
    cl.post("/rulesets", json={"rules": rules})
    cart = {"lines": [{"sku": "shirt", "unit_price": 2000, "qty": 2}, {"sku": "cap", "unit_price": 1000, "qty": 1}]}
    q = cl.post("/quotes", json={"cart": cart, "compare": True}).json()
    assert q["total"] == 3400 and q["greedy_total"] == 4000          # the brief's $34 vs $40 example
    assert "greedy_total" not in cl.post("/quotes", json={"cart": cart}).json()


def test_current_ruleset_before_first_publish_is_not_an_error(env):
    _, cl = env
    r = cl.get("/rulesets/current")
    assert r.status_code == 200 and r.json() == {"version": None, "hash": None}
    assert cl.post("/quotes", json={"cart": CART}).status_code == 409     # quoting still needs a ruleset
