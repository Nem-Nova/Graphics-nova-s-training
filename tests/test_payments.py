"""Money paths: double clicks, stale PayPal checkouts, discount limits, and the converter racing a payment."""
import os
from tests.test_site import site, _fresh_limits, upload, ids, _admin_post, FIX  # noqa: F401  (fixtures)

IMG = os.path.join(FIX, "pythag_scan.jpg")


def _proof(client, jobs):
    oid, t = ids(upload(client, [IMG]))
    jobs.process(oid)
    return oid, t


def _checkout(client, oid, t):
    return client.post(f"/o/{oid}/pay/paypal?t={t}", follow_redirects=False).headers["location"].rsplit("/", 1)[1]


def _pack(db, pages=10):
    from app import main
    code = main.new_pack_code()
    db.run("INSERT INTO packs(code,email,pages_total,pages_left,created,source,status) VALUES(?,?,?,?,?,?,?)",
           code, "a@b.org", pages, pages, 0, "admin", "active")
    return code


def test_pack_pay_twice_takes_pages_once(site, monkeypatch):
    client, jobs, calls, db = site
    from app import main
    code = _pack(db)
    oid, t = _proof(client, jobs)
    stale = db.one("SELECT * FROM orders WHERE id=?", oid)      # what a second, simultaneous click read
    client.post(f"/o/{oid}/pay/pack?t={t}", data={"pack_code": code}, follow_redirects=False)
    monkeypatch.setattr(main, "get_order", lambda *a, **k: dict(stale))
    client.post(f"/o/{oid}/pay/pack?t={t}", data={"pack_code": code}, follow_redirects=False)
    assert db.one("SELECT pages_left FROM packs WHERE code=?", code)["pages_left"] == 9
    assert db.one("SELECT COUNT(*) n FROM pack_uses WHERE order_id=?", oid)["n"] == 1


def test_paypal_return_after_revision_request_takes_no_money(site):
    client, jobs, calls, db = site
    oid, t = _proof(client, jobs)
    pid = _checkout(client, oid, t)
    client.post(f"/o/{oid}/revise?t={t}", data={"feedback": "bigger labels"}, follow_redirects=False)
    r = client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    assert "payment_failed" in r.headers["location"]
    assert db.one("SELECT status FROM payments WHERE paypal_order_id=?", pid)["status"] == "created"
    jobs.process(oid)
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "proof"


def test_paypal_return_on_cancelled_order_takes_no_money(site):
    client, jobs, calls, db = site
    oid, t = _proof(client, jobs)
    pid = _checkout(client, oid, t)
    db.update_order(oid, status="cancelled")
    client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "cancelled"
    assert db.one("SELECT status FROM payments WHERE paypal_order_id=?", pid)["status"] == "created"


def test_old_checkout_at_old_price_is_refused(site):
    client, jobs, calls, db = site
    oid, t = _proof(client, jobs)
    pid = _checkout(client, oid, t)
    db.update_order(oid, price_cents=2200)          # a revision made the order bigger after the checkout
    r = client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    assert "price_changed" in r.headers["location"]
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "proof"


def test_converter_does_not_undo_admin_cancel(site):
    client, jobs, calls, db = site
    oid, t = ids(upload(client, [IMG]))
    real = jobs.AI_READ
    def ai_then_admin_cancels(*a, **k):
        db.update_order(oid, status="cancelled")
        return real(*a, **k)
    jobs.AI_READ = ai_then_admin_cancels
    try:
        jobs.process(oid)
    finally:
        jobs.AI_READ = real
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "cancelled"


def test_revision_keeps_its_feedback_after_restart(site):
    client, jobs, calls, db = site
    oid, t = _proof(client, jobs)
    client.post(f"/o/{oid}/revise?t={t}", data={"feedback": "remove the title"}, follow_redirects=False)
    jobs.process(oid)
    assert calls["ai"][-1]["feedback"] == "remove the title"


def test_single_use_free_code_works_once(site):
    client, jobs, calls, db = site
    db.run("INSERT INTO discounts(code,kind,value,max_uses,uses,active,created) VALUES('ONCE','percent',100,1,0,1,0)")
    for _ in range(3):
        oid, t = _proof(client, jobs)
        client.post(f"/o/{oid}/discount?t={t}", data={"discount_code": "ONCE"}, follow_redirects=False)
    paid = 0
    for o in db.all_("SELECT id, token FROM orders WHERE discount_code='ONCE'"):
        r = client.post(f"/o/{o['id']}/pay/free?t={o['token']}", follow_redirects=False)
        paid += "msg=paid" in r.headers["location"]
    assert paid == 1
    assert db.one("SELECT uses FROM discounts WHERE code='ONCE'")["uses"] == 1


def test_single_use_code_through_paypal_works_once(site):
    client, jobs, calls, db = site
    db.run("INSERT INTO discounts(code,kind,value,max_uses,uses,active,created) VALUES('HALF1','percent',50,1,0,1,0)")
    pend = []
    for _ in range(3):
        oid, t = _proof(client, jobs)
        client.post(f"/o/{oid}/discount?t={t}", data={"discount_code": "HALF1"}, follow_redirects=False)
        pend.append((oid, t, _checkout(client, oid, t)))
    for oid, t, pid in pend:
        client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    assert db.one("SELECT uses FROM discounts WHERE code='HALF1'")["uses"] == 1
    paid = [db.one("SELECT status FROM orders WHERE id=?", oid)["status"] for oid, *_ in pend]
    assert paid.count("paid") == 1


def test_discount_removed_after_checkout_is_not_taken(site):
    client, jobs, calls, db = site
    db.run("INSERT INTO discounts(code,kind,value,max_uses,uses,active,created) VALUES('HALF','percent',50,0,0,1,0)")
    oid, t = _proof(client, jobs)
    client.post(f"/o/{oid}/discount?t={t}", data={"discount_code": "HALF"}, follow_redirects=False)
    pid = _checkout(client, oid, t)
    client.post(f"/o/{oid}/discount?t={t}", data={"remove": "1"}, follow_redirects=False)
    r = client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    assert "price_changed" in r.headers["location"]
    assert db.one("SELECT status FROM payments WHERE paypal_order_id=?", pid)["status"] == "created"


def test_paypal_discount_is_recorded(site):
    client, jobs, calls, db = site
    db.run("INSERT INTO discounts(code,kind,value,max_uses,uses,active,created) VALUES('HALF2','percent',50,0,0,1,0)")
    oid, t = _proof(client, jobs)
    client.post(f"/o/{oid}/discount?t={t}", data={"discount_code": "HALF2"}, follow_redirects=False)
    pid = _checkout(client, oid, t)
    r = client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    assert "msg=paid" in r.headers["location"]
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["discount_cents"] == o["price_cents"] // 2
    assert db.one("SELECT uses FROM discounts WHERE code='HALF2'")["uses"] == 1


def test_pack_send_code_works(site):
    client, jobs, calls, db = site
    code = _pack(db)
    r = _admin_post(client, f"/admin/pack/{code}/action", action="resend")
    assert r.status_code in (200, 303)


def test_ai_outage_holds_the_order_instead_of_failing(site):
    client, jobs, calls, db = site
    oid, t = ids(upload(client, [IMG]))
    real = jobs.AI_READ
    def down(*a, **k):
        raise RuntimeError("Gemini API error 503: UNAVAILABLE")
    jobs.AI_READ = down
    try:
        jobs.process(oid)
    finally:
        jobs.AI_READ = real
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "queued" and o["ai_retries"] == 1 and o["ai_wait_until"]
    page = client.get(f"/o/{oid}?t={t}").text
    assert "catching up" in page
    db.update_order(oid, ai_wait_until=None)          # the wait is over
    jobs.process(oid)
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "proof"
    from app import settings
    assert not settings.get("ai_down_since")


def test_failed_change_request_keeps_the_proof(site):
    client, jobs, calls, db = site
    oid, t = _proof(client, jobs)
    client.post(f"/o/{oid}/revise?t={t}", data={"feedback": "bigger labels"}, follow_redirects=False)
    real = jobs.process
    jobs.process = lambda oid: (_ for _ in ()).throw(RuntimeError("drawing engine broke"))
    try:
        jobs._run(oid)
    finally:
        jobs.process = real
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "proof"


def test_unprinted_labels_removed_on_school_pages_only():
    from app import jobs
    scene = {"items": [{"type": "figure", "labels": [
        {"segments": [{"text": "nucleus"}], "anchor": [1, 1], "printed": True},
        {"segments": [{"text": "mitochondria"}], "anchor": [2, 2], "printed": False},
        {"segments": [{"text": "wall"}], "anchor": [3, 3]}]}]}
    assert jobs.drop_unprinted_labels(scene) == ["mitochondria"]
    assert [lb["segments"][0]["text"] for lb in scene["items"][0]["labels"]] == ["nucleus", "wall"]


def test_validate_keeps_printed_flag():
    from app import ai
    sc = ai.validate_scene({"items": [{"type": "figure", "graph_type": "biology", "shapes": [
        {"kind": "line", "points": [[10, 10], [200, 200]]}], "labels": [
        {"segments": [{"text": "x"}], "anchor": [50, 50], "printed": False}]}]}, 400, 400)
    assert sc["items"][0]["labels"][0]["printed"] is False


def test_sweep_captures_approved_payment_when_customer_never_returned(site, monkeypatch):
    client, jobs, calls, db = site
    from app import main, paypal
    oid, t = _proof(client, jobs)
    pid = _checkout(client, oid, t)
    db.run("UPDATE payments SET created=created-3600 WHERE paypal_order_id=?", pid)
    monkeypatch.setattr(paypal, "order_status", lambda p: "APPROVED")
    assert main.sweep_paypal() == 1
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "paid"
    assert main.sweep_paypal() == 0


def test_proof_page_lists_braille_labels(site):
    client, jobs, calls, db = site
    oid, t = _proof(client, jobs)
    page = client.get(f"/o/{oid}?t={t}").text
    assert "Labels in the braille" in page or db.one("SELECT status FROM orders WHERE id=?", oid)["status"] != "proof"
