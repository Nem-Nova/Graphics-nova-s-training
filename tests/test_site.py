"""End-to-end tests for the order site, with stand-ins for the Claude API and PayPal."""
import json, os, re, subprocess, sys, copy
import pytest

ROOT = os.path.dirname(os.path.dirname(__file__))
FIX = os.path.join(ROOT, "tests", "fixtures")
sys.path.insert(0, ROOT)


@pytest.fixture(autouse=True)
def _fresh_limits():
    from app import security
    security.limits.hits.clear()
    yield


@pytest.fixture()
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    import importlib
    from app import config, db
    importlib.reload(config)
    config.DATA_DIR = str(tmp_path)
    config.ADMIN_PASSWORD = "testpass"
    config.PUBLIC_URL = "https://graphics.test"
    db._local.__dict__.clear()
    from app import jobs, paypal, main
    jobs._started = True            # no background thread; tests run conversions directly
    from app import settings as _settings
    _settings.set("ai_model", "claude-sonnet-5-5")   # tests mock Claude's API unless they choose another model
    calls = {"ai": [], "paypal": {}}

    def fake_ai(image_path, purpose="", feedback="", previous=None, **kw):
        import cv2
        h, w = cv2.imread(image_path).shape[:2]
        calls["ai"].append({"purpose": purpose, "feedback": feedback, "previous": previous is not None,
                            "rules": kw.get("rules")})
        if "notworkable" in purpose:
            return {"status": "not_workable", "status_reason": "Crowd photo with no clear subject.",
                    "title": "", "description": "", "items": []}
        scene = json.load(open(os.path.join(FIX, "pythag_scene.json")))
        k = w / 1275.0                 # fixture was read on the 1275-px-wide scan
        for it in scene["items"]:
            if it["type"] != "figure":
                continue
            for sh in it["shapes"]:
                sh["points"] = [[x*k, y*k] for x, y in sh["points"]]
            for r in it["right_angles"]:
                r["corner"] = [r["corner"][0]*k, r["corner"][1]*k]
            for lb in it["labels"]:
                lb["anchor"] = [lb["anchor"][0]*k, lb["anchor"][1]*k]
        if feedback:
            scene["description"] += " (Revised: " + feedback + ")"
        scene["_usage"] = {"input_tokens": 3000, "output_tokens": 900, "cache_creation_input_tokens": 0,
                           "cache_read_input_tokens": 5000, "calls": 1}
        return scene

    monkeypatch.setattr(jobs, "AI_READ", fake_ai)

    def fake_create(amount_cents, description, custom_id, return_url, cancel_url):
        pid = f"PP{len(calls['paypal'])+1:04d}"
        calls["paypal"][pid] = {"amount": amount_cents, "custom": custom_id, "pay": amount_cents}
        return pid, f"https://paypal.test/approve/{pid}"

    def fake_capture(pid):
        c = calls["paypal"][pid]
        return True, c["pay"], c["custom"], {"id": pid, "status": "COMPLETED",
                                             "purchase_units": [{"payments": {"captures": [{"id": "CAP-" + pid}]}}]}

    calls["refunds"] = []

    def fake_refund(cap_id, amount_cents, note="", request_id=""):
        calls["refunds"].append({"capture": cap_id, "amount": amount_cents, "note": note})
        return True, f"RF{len(calls['refunds'])}", "COMPLETED", ""

    monkeypatch.setattr(paypal, "create_order", fake_create)
    monkeypatch.setattr(paypal, "capture", fake_capture)
    monkeypatch.setattr(paypal, "refund", fake_refund)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as client:
        yield client, jobs, calls, db


def upload(client, files, purpose="find the missing side", code="ueb2", math="ueb", email="teacher@school.org", rights="yes",
           test_key="", name="", mode=None, subjects=""):
    mode = mode or ("professional" if purpose.strip() else "personal")
    data = {"email": email, "purpose": purpose, "code": code, "math_code": math, "test_key": test_key, "name": name,
            "mode": mode, "subjects": subjects}
    if rights:
        data["rights"] = rights
    return client.post("/order", data=data, files=[("files", (os.path.basename(f), open(f, "rb"))) for f in files],
                       follow_redirects=False)


def ids(resp):
    m = re.search(r"/o/([0-9a-f]+)\?t=([^&]+)", resp.headers["location"])
    return m.group(1), m.group(2)


def test_home_is_accessible_form(site):
    client, *_ = site
    html = client.get("/").text
    for needle in ['<html lang="en">', 'href="#main"', '<label for="files">', '<label for="code">Braille code for words</label>',
                   '<legend>Braille code for math</legend>', 'label for="email"', 'label for="rights"', "$6.00", "$4.00"]:
        assert needle in html, needle
    # every input has a label
    for inp in re.findall(r'<(?:input|select)[^>]+id="([^"]+)"', html):
        assert f'for="{inp}"' in html, inp


def test_validation_errors(site):
    client, *_ = site
    r = client.post("/order", data={"email": "nope"}, follow_redirects=False)
    assert r.status_code == 400
    assert 'role="alert"' in r.text and 'id="error-summary"' in r.text
    assert "doesn&#39;t look complete" in r.text and "Choose at least one" in r.text and "Confirm you have the right" in r.text
    assert 'aria-invalid="true"' in r.text


def test_rejects_bad_file_type(site, tmp_path):
    client, *_ = site
    bad = tmp_path / "virus.exe"; bad.write_bytes(b"MZ")
    r = upload(client, [str(bad)])
    assert r.status_code == 400 and "please upload a picture" in r.text


def test_full_order_revise_paypal_download(site):
    client, jobs, calls, db = site
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")])
    assert r.status_code == 303
    oid, t = ids(r)
    page = client.get(f"/o/{oid}?t={t}&new=1").text
    assert "Keep this page" in page and 'role="status"' in page
    assert client.get(f"/o/{oid}/status.json?t={t}").json()["status"] == "queued"
    jobs.process(oid)
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "proof", o["error"]
    assert o["price_cents"] == 600 and o["workable_pages"] == 1 and o["tactile_pages"] >= 2
    page = client.get(f"/o/{oid}?t={t}").text
    assert "Approve and pay $6.00" in page and "Preview of tactile page 1" in page
    img = re.search(r'src="(/o/[^"]+/preview/page-\d+\.png\?t=[^"]+)"', page).group(1)
    assert client.get(img).headers["content-type"] == "image/png"
    # download blocked before payment, wrong token blocked
    assert client.get(f"/o/{oid}/download?t={t}").status_code == 402
    assert client.get(f"/o/{oid}?t=wrong").status_code == 404
    # revision round trip
    r = client.post(f"/o/{oid}/revise?t={t}", data={"feedback": "make labels bigger"}, follow_redirects=False)
    assert r.status_code == 303
    jobs.process(oid)
    assert calls["ai"][-1] == {"purpose": "find the missing side", "feedback": "make labels bigger", "previous": True,
                               "rules": []}
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "proof" and o["revisions"] == 1 and "Revised" in o["description"]
    # pay with PayPal
    r = client.post(f"/o/{oid}/pay/paypal?t={t}", follow_redirects=False)
    assert r.headers["location"].startswith("https://paypal.test/approve/")
    pid = r.headers["location"].rsplit("/", 1)[1]
    assert calls["paypal"][pid]["amount"] == 600 and calls["paypal"][pid]["custom"] == f"order:{oid}"
    r = client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}&PayerID=X", follow_redirects=False)
    assert "msg=paid" in r.headers["location"]
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "paid"
    d = client.get(f"/o/{oid}/download?t={t}")
    assert d.status_code == 200 and d.content[:4] == b"%PDF"
    # the braille in the delivered file reads back correctly
    out = os.path.join(jobs.order_dir(oid), "first.pdf")
    subprocess.run(["pdfseparate", "-f", "1", "-l", "1", os.path.join(jobs.order_dir(oid), "tactile.pdf"), out], check=True)
    text = subprocess.run([sys.executable, os.path.join(ROOT, "engine", "verify.py"), out], capture_output=True,
                          text=True, cwd=os.path.join(ROOT, "engine")).stdout
    low = text.lower()
    for word in ("pythagorean", "theorem", "missing", "side", "triangle."):
        assert f"'{word}'" in low, text


def test_underpaid_capture_is_rejected(site):
    client, jobs, calls, db = site
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    r = client.post(f"/o/{oid}/pay/paypal?t={t}", follow_redirects=False)
    pid = r.headers["location"].rsplit("/", 1)[1]
    calls["paypal"][pid]["pay"] = 100           # PayPal reports a different amount
    r = client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    assert "payment_failed" in r.headers["location"]
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "proof"
    # a token from a different order is refused too
    r = client.get(f"/o/{oid}/paypal-return?t={t}&token=PP9999", follow_redirects=False)
    assert "payment_failed" in r.headers["location"]


def test_not_workable_is_free(site):
    client, jobs, calls, db = site
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], purpose="notworkable crowd"))
    jobs.process(oid)
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "not_workable" and o["price_cents"] == 0
    assert "not been charged" in client.get(f"/o/{oid}?t={t}").text


def test_multi_page_pdf_pricing(site):
    client, jobs, calls, db = site
    oid, t = ids(upload(client, [os.path.join(ROOT, "samples", "pythag.pdf")]))
    jobs.process(oid)
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["source_pages"] == 4 and o["workable_pages"] == 4
    assert o["price_cents"] == 600 + 3*400


def test_page_pack_purchase_and_use(site):
    client, jobs, calls, db = site
    assert "10-page pack: $40.00 ($4.00 per page)" in client.get("/packs").text
    r = client.post("/packs/buy", data={"pack": "pack10", "email": "tvi@district.org"}, follow_redirects=False)
    pid = r.headers["location"].rsplit("/", 1)[1]
    code = calls["paypal"][pid]["custom"].split(":", 1)[1]
    assert calls["paypal"][pid]["amount"] == 4000
    done = client.get(f"/packs/return?code={code}&token={pid}")
    assert code in done.text and "10 of 10 pages" in done.text
    assert "has 10 of 10 pages left" in client.get(f"/packs/balance?code={code.lower()}").text
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    r = client.post(f"/o/{oid}/pay/pack?t={t}", data={"pack_code": code.lower()}, follow_redirects=False)
    assert "msg=paid" in r.headers["location"]
    assert db.one("SELECT pages_left FROM packs WHERE code=?", code)["pages_left"] == 9
    # unknown code and not-enough-pages are refused without charging
    oid2, t2 = ids(upload(client, [os.path.join(ROOT, "samples", "pythag.pdf")]))
    jobs.process(oid2)
    r = client.post(f"/o/{oid2}/pay/pack?t={t2}", data={"pack_code": "NOVA-XXXX-XXXX"}, follow_redirects=False)
    assert "pack_unknown" in r.headers["location"]
    db.run("UPDATE packs SET pages_left=2 WHERE code=?", code)
    r = client.post(f"/o/{oid2}/pay/pack?t={t2}", data={"pack_code": code}, follow_redirects=False)
    assert "pack_short" in r.headers["location"]
    assert db.one("SELECT pages_left FROM packs WHERE code=?", code)["pages_left"] == 2
    # a pending (unpaid) pack can't be used
    r = client.post("/packs/buy", data={"pack": "pack25", "email": "x@y.org"}, follow_redirects=False)
    unpaid = calls["paypal"][r.headers["location"].rsplit("/", 1)[1]]["custom"].split(":", 1)[1]
    r = client.post(f"/o/{oid2}/pay/pack?t={t2}", data={"pack_code": unpaid}, follow_redirects=False)
    assert "pack_unknown" in r.headers["location"]


def test_admin(site):
    client, jobs, calls, db = site
    assert client.get("/admin", follow_redirects=False).status_code == 303
    assert client.get("/admin", auth=("nem", "wrong")).status_code == 401
    r = client.post("/admin/pack", headers={"origin": "https://graphics.test"}, data={"email": "school@cms.k12.nc.us", "pages": 30, "note": "PO 1234"},
                    auth=("nem", "testpass"), follow_redirects=False)
    code = r.headers["location"].split("pack_created:")[1]
    html = client.get("/admin/packs", auth=("nem", "testpass")).text
    assert code in html and "PO 1234" in html and "<caption>" in html


def test_braille_codes_change_output(site):
    client, jobs, calls, db = site
    oid1, _ = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], code="ueb2"))
    oid2, _ = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], code="ueb1", math="nemeth"))
    jobs.process(oid1); jobs.process(oid2)
    a = open(os.path.join(jobs.order_dir(oid1), "tactile.pdf"), "rb").read()
    b = open(os.path.join(jobs.order_dir(oid2), "tactile.pdf"), "rb").read()
    assert a != b


def test_test_mode_needs_the_secret_key_not_an_email(site):
    client, jobs, calls, db = site
    from app import config
    import hashlib
    config.TEST_KEY_HASH = hashlib.sha256(b"s3cret-test-key").hexdigest()
    config.TEST_EMAIL = "probe@example.org"
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], test_key="s3cret-test-key"))
    jobs.process(oid)
    page = client.get(f"/o/{oid}?t={t}").text
    assert "Test details" in page and client.get(f"/o/{oid}/download?t={t}").status_code == 200
    assert client.get(f"/o/{oid}/scene/1.json?t={t}").json()["title"]
    # knowing the test email address, or guessing a key, gets nothing
    for kw in ({"email": "probe@example.org"}, {"test_key": "guess"}):
        oid2, t2 = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], **kw))
        jobs.process(oid2)
        assert "Test details" not in client.get(f"/o/{oid2}?t={t2}").text
        assert client.get(f"/o/{oid2}/download?t={t2}").status_code == 402
        assert client.get(f"/o/{oid2}/scene/1.json?t={t2}").status_code == 404
    config.TEST_EMAIL = ""


def test_landing_seo(site):
    client, *_ = site
    html = client.get("/").text
    assert '<link rel="canonical" href="https://graphics.test/">' in html
    assert 'name="description"' in html and 'property="og:image"' in html
    assert "index, follow" in html
    ld = json.loads(re.search(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', html, re.S).group(1))
    kinds = {g["@type"] for g in ld["@graph"]}
    assert {"Organization", "Service", "FAQPage"} <= kinds
    assert len(re.findall(r"<h1[ >]", html)) == 1
    assert "novastraining.com/about-us/" in html and "info@novastraining.com" in html
    assert "Disallow: /o/" in client.get("/robots.txt").text
    assert "<loc>https://graphics.test/</loc>" in client.get("/sitemap.xml").text
    assert "noindex" in client.get("/packs").text


def test_mailed_copies_interest(site):
    client, jobs, calls, db = site
    assert client.post("/interest/mail").status_code == 204
    assert client.post("/interest/mail").status_code == 204          # within 2 s: burst guard, not counted
    db.run("UPDATE interest SET created = created - 10")
    import app.main as m
    m._beacon_last.clear()
    assert client.post("/interest/mail").status_code == 204          # a later choice counts again
    # choosing mail and submitting the order form (no JavaScript) shows the coming-soon page and logs it
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")])
    data = {"email": "mom@example.com", "delivery": "mail", "purpose": "math homework"}
    r = client.post("/order", data=data, follow_redirects=False)
    assert r.status_code == 200 and "coming soon" in r.text and 'value="mom@example.com"' in r.text
    r = client.post("/mail-interest", data={"message": "", "email": ""}, follow_redirects=False)
    assert r.status_code == 400 and 'role="alert"' in r.text
    r = client.post("/mail-interest", data={"message": "Weekly science diagrams", "email": "tvi@school.org"},
                    follow_redirects=False)
    assert r.headers["location"] == "/mailed-copies?thanks=1"
    assert "Thank you" in client.get("/mailed-copies?thanks=1").text
    html = client.get("/admin", auth=("nem", "testpass")).text
    h = html.replace("&#34;", '"').replace("&quot;", '"')
    assert "want mailed copies: 1, 1 unread" in h
    assert 'tactile copies" was chosen: 3' in h          # two beacon choices + one no-JavaScript order submit
    assert "by about 1 different people" in h
    fb = client.get("/admin/feedback", auth=("nem", "testpass")).text
    assert "Weekly science diagrams" in fb and "New: " in fb
    assert len(db.all_("SELECT * FROM orders WHERE email='mom@example.com'")) == 0


def test_wordpress_mail_relay(site):
    client, jobs, calls, db = site
    # feedback is queued for info@
    client.post("/mail-interest", data={"message": "Need mailed maps", "email": "a@b.org"}, follow_redirects=False)
    assert client.get("/relay/outbox").status_code == 401                      # no key
    assert client.post("/relay/pair", json={"key": "short"}).status_code == 400
    key = "k" * 64
    assert client.post("/relay/pair", json={"key": key}).status_code == 200
    assert client.post("/relay/pair", json={"key": "x" * 64}).status_code == 409  # only once
    assert client.get("/relay/outbox", headers={"X-Nova-Key": "x" * 64}).status_code == 401
    msgs = client.get("/relay/outbox", headers={"X-Nova-Key": key}).json()["messages"]
    assert len(msgs) == 1 and "Need mailed maps" in msgs[0]["body"] and msgs[0]["reply_to"] == "a@b.org"
    assert client.post("/relay/ack", headers={"X-Nova-Key": key}, json={"ids": [msgs[0]["id"]]}).json()["acked"] == 1
    assert client.get("/relay/outbox", headers={"X-Nova-Key": key}).json()["messages"] == []
    h = client.get("/healthz").json()
    assert h["email_relay"] is True and h["emails_waiting"] == 0


def test_customer_emails_queued(site):
    client, jobs, calls, db = site
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")])
    jobs.process(ids(r)[0])
    rows = db.all_("SELECT to_addr, subject, body FROM outbox ORDER BY id")
    subjects = [(x["to_addr"], x["subject"]) for x in rows]
    assert not any(s == "We're making your tactile graphics" for t, s in subjects), subjects   # 1 page: no "received" email
    assert any("proof is ready" in s for t, s in subjects), subjects
    proof = next(x for x in rows if "proof is ready" in x["subject"])
    assert "/o/" in proof["body"] and "$6.00" in proof["body"] and "reply" in proof["body"]


def test_scene_with_stringified_parts():
    from app.ai import validate_scene
    import json as _j
    items = [{"type": "text", "segments": [{"text": "Find x."}]},
             {"type": "figure", "shapes": _j.dumps([{"kind": "polygon", "points": [[10, 10], [100, 10], [10, 80]]}]),
              "labels": [{"segments": "x", "anchor": [50, 10]}]},
             "garbage"]
    sc = validate_scene({"status": "ok", "title": "T", "description": "d", "items": _j.dumps(items)}, 200, 200)
    assert [i["type"] for i in sc["items"]] == ["text", "figure"]
    assert sc["items"][1]["labels"][0]["segments"] == [{"text": "x", "mathml": ""}]


def test_one_bad_page_does_not_fail_order(site, monkeypatch):
    client, jobs, calls, db = site
    real = jobs.AI_READ
    n = {"c": 0}

    def flaky(path, **kw):
        n["c"] += 1
        if "ai-2" in path:
            raise RuntimeError("boom")
        return real(path, **kw)
    monkeypatch.setattr(jobs, "AI_READ", flaky)
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg"), os.path.join(FIX, "pythag_scan.jpg")])
    oid = ids(r)[0]
    jobs.process(oid)
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "proof" and o["workable_pages"] == 1 and o["price_cents"] == 600
    assert "technical problem" in o["notes"] and "boom" in o["error"]


def test_drawings_page_and_prefill(site):
    client, *_ = site
    html = client.get("/").text
    assert 'id="drawings"' in html and "Feel your child" in html and 'href="/start?for=drawing"' in html
    assert "A drawing by my child" in client.get("/start?for=drawing").text
    assert client.get("/drawings", follow_redirects=False).headers["location"] == "/#drawings"


def test_embosser_formats_built_and_downloadable(site):
    client, jobs, calls, db = site
    import zipfile, io, subprocess
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")])
    oid, t = ids(r)
    jobs.process(oid)
    db.update_order(oid, status="paid")
    html = client.get(f"/o/{oid}?t={t}").text
    for fmt in ("swell", "viewplus", "index", "brf"):
        assert f"fmt={fmt}" in html
    vp = client.get(f"/o/{oid}/download?t={t}&fmt=viewplus")
    assert vp.status_code == 200 and vp.content[:4] == b"%PDF"
    d = jobs.order_dir(oid)
    fonts = subprocess.run(["pdffonts", os.path.join(d, "tactile-viewplus.pdf")], capture_output=True, text=True).stdout
    assert "Braille29" in fonts and " no " in fonts.split("Braille29")[1].splitlines()[0]   # not embedded
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/o/{oid}/download?t={t}&fmt=index").content))
    names = z.namelist()
    assert "README.txt" in names and "braille.brf" in names and "page-01.png" in names and "page-01-lines.png" in names
    brf = client.get(f"/o/{oid}/download?t={t}&fmt=brf").text
    assert brf.strip() and all(ord(c) < 128 for c in brf)
    assert client.get(f"/o/{oid}/download?t={t}&fmt=nope").status_code == 200        # unknown -> swell


def test_area_textures_and_key():
    import math
    from app.convert import build_pdf
    arc = [[300 + 200*math.cos(math.radians(a)), 300 - 200*math.sin(math.radians(a))] for a in range(0, 46, 5)]
    scene = {"title": "T", "items": [{"type": "figure", "shapes": [
        {"kind": "ellipse", "center": [300, 300], "radius": [200, 200]},
        {"kind": "polygon", "points": [[300, 300]] + arc, "texture": "dots", "texture_meaning": "shaded part"},
        {"kind": "polygon", "points": [[0, 0], [100, 0], [100, 100], [0, 100]], "texture": "diagonal",
         "texture_meaning": "farm"}], "labels": [{"segments": [{"text": "x"}], "anchor": [50, 50]}], "right_angles": []}]}
    import tempfile, os
    d = tempfile.mkdtemp()
    r = build_pdf(scene, os.path.join(d, "t.pdf"))
    assert r["min_clearance_mm"] >= 3.0
    text = "\n".join("\n".join(p) for p in r["brf"])
    assert '%AD$ "P' in text                                  # key entry "shaded part" for the dots texture
    assert "F>M" in text                                      # and "farm" for the diagonal texture


def _two_page_order_with_bad_page2(client, jobs, monkeypatch):
    real = jobs.AI_READ

    def flaky(path, **kw):
        if "ai-2" in path:
            raise RuntimeError("boom")
        return real(path, **kw)
    monkeypatch.setattr(jobs, "AI_READ", flaky)
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg"), os.path.join(FIX, "pythag_scan.jpg")])
    oid, t = ids(r)
    jobs.process(oid)
    return oid, t


def test_partial_order_needs_customer_decision(site, monkeypatch):
    client, jobs, calls, db = site
    oid, t = _two_page_order_with_bad_page2(client, jobs, monkeypatch)
    html = client.get(f"/o/{oid}?t={t}").text
    assert "Some pages couldn" in html and "Page 2:" in html and "Approve and pay" not in html
    r = client.post(f"/o/{oid}/pay/paypal?t={t}", follow_redirects=False)
    assert "decide_first" in r.headers["location"]
    mails = db.all_("SELECT to_addr, subject FROM outbox ORDER BY id")
    assert any("couldn't convert" in m["subject"] for m in mails)
    assert any("waiting for the customer" in m["subject"] for m in mails)
    client.post(f"/o/{oid}/partial?t={t}", data={"choice": "continue"})
    html = client.get(f"/o/{oid}?t={t}").text
    assert "Approve and pay" in html
    r = client.post(f"/o/{oid}/pay/paypal?t={t}", follow_redirects=False)
    assert "paypal" in r.headers["location"]


def test_partial_order_cancel(site, monkeypatch):
    client, jobs, calls, db = site
    oid, t = _two_page_order_with_bad_page2(client, jobs, monkeypatch)
    client.post(f"/o/{oid}/partial?t={t}", data={"choice": "cancel"})
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "cancelled"
    assert "Order cancelled" in client.get(f"/o/{oid}?t={t}").text


def test_admin_order_page_and_failure_email(site, monkeypatch):
    client, jobs, calls, db = site
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")])
    oid, t = ids(r)
    jobs.process(oid)
    assert client.get(f"/admin/order/{oid}", follow_redirects=False).status_code == 303
    html = client.get(f"/admin/order/{oid}", auth=("nem", "testpass")).text
    assert "scene-1.json" in html and "tactile.pdf" in html and "Customer's order page" in html
    assert client.get(f"/admin/order/{oid}/file/scene-1.json", auth=("nem", "testpass")).status_code == 200
    assert client.get(f"/admin/order/{oid}/file/..%2Fx", auth=("nem", "testpass")).status_code == 404
    from app import emails
    db.update_order(oid, status="failed", error="Traceback...\nRuntimeError: Claude API error 401: invalid x-api-key")
    subj, body = emails.owner_failed(db.one("SELECT * FROM orders WHERE id=?", oid))
    assert "401" in subj and "/admin/order/" + oid in body and "API key" in body and "teacher@school.org" in body


def test_phone_upload_without_extension_and_picker(site):
    client, jobs, calls, db = site
    assert 'accept="image/*,application/pdf' in client.get("/").text   # phones offer camera + photos + files
    with open(os.path.join(FIX, "pythag_scan.jpg"), "rb") as f:
        r = client.post("/order", data={"email": "a@b.org", "rights": "yes", "code": "ueb2", "math_code": "ueb", "mode": "personal"},
                        files=[("files", ("image", f, "image/jpeg"))], follow_redirects=False)
    assert r.status_code == 303


def test_ai_retries_overloaded_then_succeeds(tmp_path, monkeypatch):
    import httpx, json as _j
    from app import ai
    monkeypatch.setattr(ai.time, "sleep", lambda s: None)
    img = os.path.join(FIX, "pythag_scan.jpg")
    out = str(tmp_path / "p.png"); ai.prepare_image(img, out)
    plan = {"status": "ok", "status_reason": "", "title": "T", "description": "d", "items": [
        {"type": "text", "segments": [{"text": "hi", "mathml": ""}], "number": "", "kind": "diagram",
         "shapes": [], "right_angles": [], "labels": []}]}
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error"}})
        return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5},
                                          "content": [{"type": "tool_use", "name": "submit_tactile_plan", "input": plan}]})
    c = httpx.Client(transport=httpx.MockTransport(handler))
    sc = ai.read_page(out, api_key="k", client=c)
    assert calls["n"] == 3 and sc["items"][0]["type"] == "text" and sc["_usage"]["input_tokens"] == 10


def test_transparent_png_and_rotated_photo_become_upright_on_white():
    from app.main import normalise_picture
    from PIL import Image
    import io as _io
    im = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    for x in range(20, 180):
        im.putpixel((x, 50), (0, 0, 0, 255))              # one black line on transparent
    b = _io.BytesIO(); im.save(b, "PNG")
    out = normalise_picture(b.getvalue())
    assert out.mode == "RGB" and out.getpixel((5, 5)) == (255, 255, 255) and out.getpixel((100, 50)) == (0, 0, 0)
    ph = Image.new("RGB", (300, 100), "white")
    for x in range(20, 280):
        ph.putpixel((x, 50), (0, 0, 0))
    exif = ph.getexif(); exif[0x0112] = 6                   # "rotate 90" flag, as phones write it
    b = _io.BytesIO(); ph.save(b, "JPEG", exif=exif)
    assert normalise_picture(b.getvalue()).size == (100, 300)


def test_crowded_labels_never_dropped():
    from engine.tactile import Page
    p = Page("t")
    # a dense cluster: 24 labels all anchored within a 20 mm square
    for i in range(30):
        try:
            p.label(f"label {i}", 100 + (i % 6) * 4, 120 + (i // 6) * 4)
        except RuntimeError:
            raise AssertionError(f"label {i} was dropped")
    assert len(p.key) == len(set(l for l, _ in p.key))      # no orphan or duplicate key letters


def test_free_proof_limits(site, monkeypatch):
    client, jobs, calls, db = site
    from app import config
    monkeypatch.setattr(config, "FREE_PAGES_PER_DAY", 2)
    for _ in range(2):
        assert upload(client, [os.path.join(FIX, "pythag_scan.jpg")], email="p@q.org").status_code == 303
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")], email="p@q.org")
    assert r.status_code == 400 and "limit of 2 pages of free proofs" in r.text
    monkeypatch.setattr(config, "FREE_PAGES_PER_DAY", 100)
    monkeypatch.setattr(config, "DAILY_PAGE_CAP", 2)
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")], email="new@x.org")
    assert r.status_code == 400 and "very busy" in r.text
    assert any("daily page cap" in m["subject"] for m in db.all_("SELECT subject FROM outbox"))


def test_odd_file_names_are_read_by_contents(site):
    client, jobs, calls, db = site
    data = open(os.path.join(FIX, "pythag_scan.jpg"), "rb").read()
    for name, ctype in [("photo.jfif", "image/jpeg"), ("scan.img", "application/octet-stream"), ("IMG_0001", "")]:
        r = client.post("/order", data={"email": "odd@x.org", "rights": "yes", "code": "ueb2", "math_code": "ueb", "mode": "personal"},
                        files=[("files", (name, data, ctype))], follow_redirects=False)
        assert r.status_code == 303, name
    r = client.post("/order", data={"email": "odd@x.org", "rights": "yes", "code": "ueb2", "math_code": "ueb", "mode": "personal"},
                    files=[("files", ("notes.txt", b"hello", "text/plain"))], follow_redirects=False)
    assert r.status_code == 400


def test_awkward_uploads_get_clear_messages(site, tmp_path):
    """Broken, locked, blank, tiny or enormous files are refused with a plain message, never a crash."""
    client, jobs, calls, db = site
    import pymupdf
    from PIL import Image
    junk = tmp_path / "broken.pdf"; junk.write_bytes(b"%PDF-1.4 garbage")
    locked = tmp_path / "locked.pdf"
    d = pymupdf.open(); d.new_page().insert_text((72, 72), "hi")
    d.save(str(locked), encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    blank = tmp_path / "blank.pdf"
    d = pymupdf.open(); d.new_page(); d.new_page(width=200*72, height=200*72); d.save(str(blank))
    tiny = tmp_path / "tiny.png"; Image.new("RGB", (40, 40), "white").save(tiny)
    white = tmp_path / "white.jpg"; Image.new("RGB", (900, 700), "white").save(white)
    big = tmp_path / "big.png"; Image.new("1", (12000, 12000), 1).save(big)
    for f, words in [(junk, "be opened"), (locked, "password-protected"), (blank, "No pages"),
                     (tiny, "too small"), (white, "looks blank"), (big, "too large")]:
        r = upload(client, [str(f)])
        assert r.status_code == 400 and words in r.text, (f.name, r.status_code)


def test_blank_pdf_pages_are_skipped(site, tmp_path):
    client, jobs, calls, db = site
    import pymupdf
    pdf = tmp_path / "packet.pdf"
    d = pymupdf.open()
    d.new_page().draw_rect(pymupdf.Rect(100, 100, 400, 400), width=4)
    d.new_page()                                   # "intentionally left blank"
    d.new_page().draw_circle((300, 300), 120, width=4)
    d.save(str(pdf))
    r = upload(client, [str(pdf)])
    assert r.status_code == 303
    oid, _ = ids(r)
    assert db.one("SELECT source_pages FROM orders WHERE id=?", oid)["source_pages"] == 2


def test_free_limit_uses_real_address_not_spoofed_header():
    from app.main import client_ip
    class R:
        headers = {"x-forwarded-for": "1.2.3.4, 203.0.113.9"}
        client = None
    assert client_ip(R()) == "203.0.113.9"


def test_damaged_ai_plans_never_crash():
    """The model's reply can come back with wrong types, NaN or missing fields; each bad part is dropped."""
    from app.ai import validate_scene
    from app.convert import build_pdf
    import tempfile
    bad = {"status": 7, "title": ["x"], "description": None, "items": [
        {"type": "text", "segments": 5}, {"type": "text", "segments": [{"text": None}, "plain words"]},
        {"type": "figure", "number": 3, "kind": "?", "shapes": [
            {"kind": "line", "points": [[0, 0], [float("nan"), 5], ["10", "20"], [1e12, 1]]},
            {"kind": "ellipse", "center": [50, 50], "radius": 20},
            {"kind": "ellipse", "center": [50, 50], "radius": [-30, "x"]},
            {"kind": "polygon", "points": [[10, 10], [90, 10], [90, 90]], "texture": ["dots"]},
            {"points": [[1, 1], [2, 2]]}, "junk", None],
         "labels": [{"segments": [{"text": 1.5}], "anchor": [20, 20]}, {"segments": "A", "anchor": "x"},
                    {"segments": [[]], "anchor": [5, 5]}],
         "right_angles": [5, {"corner": [10, 10]}]}]}
    sc = validate_scene(bad, 100, 100)
    fig = sc["items"][-1]
    assert sc["status"] == "ok" and [i["type"] for i in sc["items"]] == ["text", "figure"]
    assert [s["kind"] for s in fig["shapes"]] == ["line", "ellipse", "polygon"] and fig["number"] == "3"
    assert fig["shapes"][0]["points"] == [[0.0, 0.0], [10.0, 20.0]] and "texture" not in fig["shapes"][2]
    assert [l["segments"][0]["text"] for l in fig["labels"]] == ["1.5"]
    build_pdf(sc, os.path.join(tempfile.mkdtemp(), "t.pdf"))


def test_scripts_ueb_cannot_show_are_left_out_with_a_note():
    from app.convert import build_pdf
    import tempfile
    sc = {"title": "Timeline", "items": [{"type": "text", "segments": [{"text": "1648 — Конституція", "mathml": ""}]},
          {"type": "figure", "number": None, "kind": "diagram", "right_angles": [],
           "shapes": [{"kind": "line", "points": [[10, 10], [500, 10]]}],
           "labels": [{"segments": [{"text": "Орлик", "mathml": ""}], "anchor": [250, 10]}]}]}
    r = build_pdf(sc, os.path.join(tempfile.mkdtemp(), "t.pdf"))
    assert any("Cyrillic" in n for n in r["notes"])
    assert not any("could not be placed" in n for n in r["notes"])


def test_emails_have_html_with_logo_and_escaped_text():
    from app import emails
    h = emails.to_html("Hi", "Link: https://x.org/o/1?t=a&b=2\n<b>typed by a customer</b>")
    assert emails.LOGO_URL in h and 'alt="Nova\'s Training"' in h
    assert "&lt;b&gt;typed by a customer&lt;/b&gt;" in h and '<a href="https://x.org/o/1?t=a&amp;b=2"' in h


def test_other_language_braille_codes():
    from app.braille import TEXT_NAMES, text_cells, unsupported_chars
    assert len(TEXT_NAMES) > 50 and "es2" in TEXT_NAMES and "uk" in TEXT_NAMES
    assert text_cells("Давнина", "uk") and not unsupported_chars("Давнина і Середньовіччя", "uk")
    assert unsupported_chars("Давнина", "ueb2") == set("Давнина")
    assert text_cells("Xin chào", "vi") and text_cells("El niño", "es1")
    for code in TEXT_NAMES:                       # every listed code works and gives 6-dot cells
        assert all(0 <= c < 64 for c in text_cells("Abc 123", code)), code


def test_order_form_lists_languages_and_accepts_one(site):
    client, jobs, calls, db = site
    page = client.get("/").text
    assert '<select id="code" name="code"' in page and ">Spanish (contracted)</option>" in page
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")], code="es2")
    assert r.status_code == 303
    oid, _ = ids(r)
    assert db.one("SELECT code FROM orders WHERE id=?", oid)["code"] == "es2"


def test_security_headers_and_cross_site_forms(site):
    client, jobs, calls, db = site
    r = client.get("/")
    for h in ("content-security-policy", "x-frame-options", "x-content-type-options", "referrer-policy",
              "strict-transport-security"):
        assert h in r.headers, h
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    r = client.get(f"/o/{oid}?t={t}")
    assert r.headers["cache-control"] == "no-store" and "noindex" in r.headers["x-robots-tag"]
    # a form posted from another website is refused, for customers and admin alike
    evil = {"origin": "https://evil.example"}
    assert client.post(f"/o/{oid}/partial?t={t}", data={"choice": "cancel"}, headers=evil).status_code == 403
    assert client.post("/admin/pack", data={"email": "a@b.co", "pages": 5}, headers=evil,
                       auth=("nem", "pw")).status_code == 403
    assert client.post("/admin/pack", data={"email": "a@b.co", "pages": 5}, auth=("nem", "pw")).status_code == 403


def test_guessing_and_admin_password_limits(site):
    client, jobs, calls, db = site
    for _ in range(15):
        assert client.get("/o/deadbeef?t=nope").status_code == 404
    assert client.get("/o/deadbeef?t=nope").status_code == 429
    for _ in range(8):
        assert client.get("/admin", auth=("nem", "wrong")).status_code == 401
    assert client.get("/admin", auth=("nem", "wrong")).status_code == 429


def test_order_keys_never_reach_the_logs():
    import logging
    from app.security import _NoSecrets
    rec = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4", "GET", "/o/abc?t=SECRET", "1.1", 200), None)
    _NoSecrets().filter(rec)
    assert "SECRET" not in rec.getMessage()


def test_privacy_terms_and_customer_delete(site):
    client, jobs, calls, db = site
    assert "How long we keep it" in client.get("/privacy").text and "Fair use" in client.get("/terms").text
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    origin = {"origin": "https://graphics.test"}
    r = client.post(f"/o/{oid}/delete?t={t}", data={}, headers=origin, follow_redirects=False)
    assert "delete_confirm" in r.headers["location"] and os.path.isdir(jobs.order_dir(oid))
    r = client.post(f"/o/{oid}/delete?t={t}", data={"confirm": "yes"}, headers=origin, follow_redirects=False)
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "deleted" and o["email"] == "" and not os.path.exists(jobs.order_dir(oid))
    assert "have been removed" in client.get(f"/o/{oid}?t={t}").text


def test_retention_schedule(site):
    client, jobs, calls, db = site
    from app import retention
    import time as _t
    old, paid = [ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))[0] for _ in range(2)]
    for oid in (old, paid):
        jobs.process(oid)
    day = 86400
    db.run("UPDATE orders SET created=?, ip='9.9.9.9' WHERE id=?", _t.time() - 31 * day, old)
    db.run("UPDATE orders SET status='paid', paid_at=?, created=? WHERE id=?", _t.time() - 91 * day,
           _t.time() - 91 * day, paid)
    r = retention.run_once()
    assert r["expired"] == 1 and r["paid_files"] == 1
    o = db.one("SELECT * FROM orders WHERE id=?", old)
    assert o["email"] == "" and o["ip"] is None and not os.path.exists(jobs.order_dir(old))
    p = db.one("SELECT * FROM orders WHERE id=?", paid)
    assert p["email"] and p["files_deleted"] and not os.path.exists(jobs.order_dir(paid))
    assert client.get(f"/o/{paid}/download?t={p['token']}").status_code == 410
    db.run("UPDATE orders SET paid_at=? WHERE id=?", _t.time() - 366 * day, paid)
    retention.run_once()
    assert db.one("SELECT email FROM orders WHERE id=?", paid)["email"] == ""


def test_admin_login_page_and_emailed_password_reset(site):
    client, jobs, calls, db = site
    from app import config
    origin = {"origin": "https://graphics.test"}
    # a browser without a login is sent to the login page (no pop-up)
    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/login")
    assert "Forgot your password?" in client.get("/admin/login").text
    assert client.post("/admin/login", data={"password": "nope"}, headers=origin).status_code == 401
    r = client.post("/admin/login", data={"password": "testpass", "next": "/admin"}, headers=origin,
                    follow_redirects=False)
    assert r.status_code == 303 and "nova_admin" in r.headers["set-cookie"]
    assert "Admin overview" in client.get("/admin").text
    client.post("/admin/logout", headers=origin)
    client.cookies.clear()
    # forgot: the link only ever goes to the owner's address
    r = client.post("/admin/forgot", headers=origin)
    assert "on its way" in r.text
    mail = db.one("SELECT * FROM outbox ORDER BY id DESC LIMIT 1")
    assert mail["to_addr"] == config.NOTIFY_EMAIL
    k = re.search(r"/admin/reset\?k=(\S+)", mail["body"]).group(1)
    assert "expired" in client.get("/admin/reset?k=wrong").text
    r = client.post("/admin/reset", data={"k": k, "password": "short", "again": "short"}, headers=origin)
    assert "at least 12" in r.text
    r = client.post("/admin/reset", data={"k": k, "password": "purple tractor lamp", "again": "purple tractor lamp"},
                    headers=origin, follow_redirects=False)
    assert r.status_code == 303 and "nova_admin" in r.headers["set-cookie"]
    # the link works once; the old password no longer works; the new one does
    assert "expired" in client.get(f"/admin/reset?k={k}").text
    client.cookies.clear()
    assert client.get("/admin", auth=("nem", "testpass")).status_code == 401
    assert client.get("/admin", auth=("nem", "purple tractor lamp")).status_code == 200



def _admin_post(client, url, **data):
    return client.post(url, data=data, auth=("nem", "testpass"), headers={"origin": "https://graphics.test"},
                       follow_redirects=False)


def _paid_by_paypal(client, jobs):
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    pid = client.post(f"/o/{oid}/pay/paypal?t={t}", follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    return oid, t


def test_admin_order_actions_and_paypal_refunds(site):
    client, jobs, calls, db = site
    oid, t = _paid_by_paypal(client, jobs)
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "paid"
    page = client.get(f"/admin/order/{oid}", auth=("nem", "testpass")).text
    assert "write in your own email program" in page and "mailto:teacher@school.org?subject=" in page
    # refund needs confirming; partial then full
    r = _admin_post(client, f"/admin/order/{oid}/action", action="refund", amount="2.00")
    assert "Tick" in client.get(r.headers["location"], auth=("nem", "testpass")).text
    _admin_post(client, f"/admin/order/{oid}/action", action="refund", amount="2.00", confirm="1", note="sorry")
    assert calls["refunds"][-1] == {"capture": "CAP-PP0001", "amount": 200, "note": "sorry"}
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "paid" and o["refunded_cents"] == 200
    r = _admin_post(client, f"/admin/order/{oid}/action", action="refund", amount="9.00", confirm="1")
    assert "between" in client.get(r.headers["location"], auth=("nem", "testpass")).text
    _admin_post(client, f"/admin/order/{oid}/action", action="refund", confirm="1", notify="1")
    assert calls["refunds"][-1]["amount"] == 400          # the rest, as an exact amount
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "refunded" and o["refunded_cents"] == 600
    assert client.get(f"/o/{oid}/download?t={t}").status_code == 402     # no downloads after a refund
    assert "Refund for your tactile graphics order" in db.one("SELECT subject FROM outbox ORDER BY id DESC LIMIT 1")["subject"]
    # mark paid, cancel, set status, note, history
    oid2, t2 = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid2)
    _admin_post(client, f"/admin/order/{oid2}/action", action="mark_paid", note="paid by check", notify="1")
    assert db.one("SELECT status, paid_via FROM orders WHERE id=?", oid2) == {"status": "paid", "paid_via": "admin"}
    assert client.get(f"/o/{oid2}/download?t={t2}").status_code == 200
    r = _admin_post(client, f"/admin/order/{oid2}/action", action="cancel")
    assert db.one("SELECT status FROM orders WHERE id=?", oid2)["status"] == "paid"      # paid: needs the extra tick
    _admin_post(client, f"/admin/order/{oid2}/action", action="cancel", confirm="1")
    assert db.one("SELECT status FROM orders WHERE id=?", oid2)["status"] == "cancelled"
    _admin_post(client, f"/admin/order/{oid2}/action", action="set_status", status="proof", note="mix-up")
    _admin_post(client, f"/admin/order/{oid2}/action", action="note", note="school PO pending")
    page = client.get(f"/admin/order/{oid2}", auth=("nem", "testpass")).text
    for words in ("marked paid", "cancelled", "status changed from cancelled to proof", "school PO pending"):
        assert words in page, words
    _admin_post(client, f"/admin/order/{oid2}/action", action="delete_files", confirm="1")
    assert db.one("SELECT status, email FROM orders WHERE id=?", oid2) == {"status": "deleted", "email": ""}
    lst = client.get("/admin/orders?status=refunded", auth=("nem", "testpass")).text
    assert oid in lst and oid2 not in lst


def test_admin_pack_actions_and_pack_order_refund(site):
    client, jobs, calls, db = site
    _admin_post(client, "/admin/packs/create", email="school@x.org", pages="10", note="PO 9")
    code = db.one("SELECT code FROM packs WHERE email='school@x.org'")["code"]
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    client.post(f"/o/{oid}/pay/pack?t={t}", data={"pack_code": code}, headers={"origin": "https://graphics.test"})
    assert db.one("SELECT pages_left FROM packs WHERE code=?", code)["pages_left"] == 9
    _admin_post(client, f"/admin/order/{oid}/action", action="refund", confirm="1")
    assert db.one("SELECT pages_left FROM packs WHERE code=?", code)["pages_left"] == 10
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "refunded"
    r = _admin_post(client, f"/admin/order/{oid}/action", action="refund", confirm="1", pages="1")   # not twice
    assert "already" in r.headers["location"]
    assert db.one("SELECT pages_left FROM packs WHERE code=?", code)["pages_left"] == 10
    _admin_post(client, f"/admin/pack/{code}/action", action="set_pages", pages="25")
    assert db.one("SELECT pages_left, pages_total FROM packs WHERE code=?", code) == {"pages_left": 25, "pages_total": 25}
    _admin_post(client, f"/admin/pack/{code}/action", action="deactivate")
    oid2, t2 = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid2)
    client.post(f"/o/{oid2}/pay/pack?t={t2}", data={"pack_code": code}, headers={"origin": "https://graphics.test"})
    assert db.one("SELECT status FROM orders WHERE id=?", oid2)["status"] == "proof"     # inactive pack refused
    r = _admin_post(client, f"/admin/pack/{code}/action", action="refund", confirm="1")
    assert "wasn" in client.get(r.headers["location"], auth=("nem", "testpass")).text  # not bought via PayPal
    _admin_post(client, f"/admin/pack/{code}/action", action="delete", confirm="1")
    assert db.one("SELECT status, pages_left FROM packs WHERE code=?", code) == {"status": "deleted", "pages_left": 0}
    page = client.get(f"/admin/pack/{code}", auth=("nem", "testpass")).text
    assert "pages left changed from 10 to 25" in page and "deleted" in page


def test_admin_paypal_pack_partial_refund(site):
    client, jobs, calls, db = site
    from app import config
    pack = next(iter(config.PACKS))
    r = client.post("/packs/buy", data={"pack": pack, "email": "buyer@x.org"}, headers={"origin": "https://graphics.test"},
                    follow_redirects=False)
    pid = r.headers["location"].rsplit("/", 1)[1]
    code = db.one("SELECT code FROM packs WHERE email='buyer@x.org'")["code"]
    client.get(f"/packs/return?code={code}&token={pid}")
    p = db.one("SELECT * FROM packs WHERE code=?", code)
    assert p["status"] == "active"
    _admin_post(client, f"/admin/pack/{code}/action", action="refund", amount="5.00", pages="2", confirm="1")
    assert calls["refunds"][-1]["amount"] == 500
    assert db.one("SELECT pages_left FROM packs WHERE code=?", code)["pages_left"] == p["pages_left"] - 2
    _admin_post(client, f"/admin/pack/{code}/action", action="refund", confirm="1")
    assert db.one("SELECT status, pages_left FROM packs WHERE code=?", code) == {"status": "refunded", "pages_left": 0}


def test_discount_codes(site):
    client, jobs, calls, db = site
    origin = {"origin": "https://graphics.test"}
    _admin_post(client, "/admin/discounts/create", code="teach25", kind="percent", value="25", max_uses="1")
    _admin_post(client, "/admin/discounts/create", code="FREEBIE", kind="amount", value="100.00")
    _admin_post(client, "/admin/discounts/create", code="OLD", kind="percent", value="10", expires="2020-01-01")
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    client.post(f"/o/{oid}/discount?t={t}", data={"discount_code": "old"}, headers=origin)
    assert "Approve and pay $6.00" in client.get(f"/o/{oid}?t={t}").text            # expired code ignored
    client.post(f"/o/{oid}/discount?t={t}", data={"discount_code": "teach25"}, headers=origin)
    page = client.get(f"/o/{oid}?t={t}").text
    assert "Approve and pay $4.50" in page and "TEACH25" in page
    pid = client.post(f"/o/{oid}/pay/paypal?t={t}", follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    assert calls["paypal"][pid]["amount"] == 450
    calls["paypal"][pid]["pay"] = 450
    client.get(f"/o/{oid}/paypal-return?t={t}&token={pid}", follow_redirects=False)
    assert db.one("SELECT status, discount_cents FROM orders WHERE id=?", oid) == {"status": "paid", "discount_cents": 150}
    assert db.one("SELECT uses FROM discounts WHERE code='TEACH25'")["uses"] == 1
    # used up now; a code covering everything makes the order free
    oid2, t2 = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid2)
    client.post(f"/o/{oid2}/discount?t={t2}", data={"discount_code": "TEACH25"}, headers=origin)
    assert "Approve and pay $6.00" in client.get(f"/o/{oid2}?t={t2}").text
    client.post(f"/o/{oid2}/discount?t={t2}", data={"discount_code": "freebie"}, headers=origin)
    assert "free with your code" in client.get(f"/o/{oid2}?t={t2}").text
    client.post(f"/o/{oid2}/pay/free?t={t2}", headers=origin)
    assert db.one("SELECT status, paid_via FROM orders WHERE id=?", oid2) == {"status": "paid", "paid_via": "discount"}
    page = client.get("/admin/discounts", auth=("nem", "testpass")).text
    assert "TEACH25: 25% off" in page and "Used 1 time of 1" in page and "FREEBIE: $100.00 off" in page
    _admin_post(client, "/admin/discounts/FREEBIE/action", action="deactivate")
    assert db.one("SELECT active FROM discounts WHERE code='FREEBIE'")["active"] == 0


def test_feedback_read_and_claude_cost_links(site):
    client, jobs, calls, db = site
    client.post("/mail-interest", data={"message": "Please mail maps", "email": "a@b.org"},
                headers={"origin": "https://graphics.test"})
    fid = db.one("SELECT id FROM interest WHERE kind='mail_feedback'")["id"]
    fb = client.get("/admin/feedback", auth=("nem", "testpass")).text
    assert "Please mail maps" in fb and "Reply to a@b.org" in fb and "New: " in fb
    _admin_post(client, f"/admin/feedback/{fid}/read")
    assert "New: " not in client.get("/admin/feedback", auth=("nem", "testpass")).text
    home = client.get("/admin", auth=("nem", "testpass")).text
    assert "https://platform.claude.com/cost" in home and "Server security" not in home


def test_bulk_actions_and_filters(site):
    client, jobs, calls, db = site
    a = ("nem", "testpass")
    made = []
    for email in ("one@school.org", "two@school.org", "three@home.net"):
        oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], email=email))
        jobs.process(oid)
        made.append(oid)
    # filters: customer, order number, date
    html = client.get("/admin/orders?customer=school.org", auth=a).text
    assert made[0] in html and made[1] in html and made[2] not in html
    html = client.get(f"/admin/orders?oid={made[2][:6]}", auth=a).text
    assert made[2] in html and made[0] not in html
    assert made[0] not in client.get("/admin/orders?date_to=2020-01-01", auth=a).text
    csv_text = client.get("/admin/orders.csv?customer=school.org", auth=a).text
    assert csv_text.startswith("order,placed,status") and "one@school.org" in csv_text and "three@home.net" not in csv_text
    # bulk change status on ticked orders
    r = _admin_post(client, "/admin/orders/bulk", bulk_action="set_status", new_status="cancelled", status="proof", ids=[made[0], made[1]])
    assert "done for 2" in client.get(r.headers["location"], auth=a).text
    assert "status=proof" in r.headers["location"]
    assert [db.one("SELECT status FROM orders WHERE id=?", o)["status"] for o in made] == ["cancelled", "cancelled", "proof"]
    # bulk mark paid needs the tick; then works on everything a filter lists
    r = _admin_post(client, "/admin/orders/bulk", bulk_action="mark_paid", all_listed="1", customer="home.net")
    assert "Tick the box" in client.get(r.headers["location"], auth=a).text
    _admin_post(client, "/admin/orders/bulk", bulk_action="mark_paid", all_listed="1", customer="home.net", confirm="1")
    assert db.one("SELECT status FROM orders WHERE id=?", made[2])["status"] == "paid"
    # bulk cancel skips paid orders and says so
    r = _admin_post(client, "/admin/orders/bulk", bulk_action="cancel", confirm="1", ids=made)
    page = client.get(r.headers["location"], auth=a).text
    assert "Skipped" in page and made[2] in page
    assert db.one("SELECT status FROM orders WHERE id=?", made[2])["status"] == "paid"
    # packs: add pages to several, then delete in bulk
    for e in ("p1@x.org", "p2@x.org"):
        _admin_post(client, "/admin/packs/create", email=e, pages="5")
    codes = [p["code"] for p in db.all_("SELECT code FROM packs ORDER BY code")]
    _admin_post(client, "/admin/packs/bulk", bulk_action="add_pages", pages="3", codes=codes)
    assert [p["pages_left"] for p in db.all_("SELECT pages_left FROM packs")] == [8, 8]
    assert "p1@x.org" in client.get("/admin/packs?customer=p1", auth=a).text
    assert "p2@x.org" not in client.get("/admin/packs?customer=p1", auth=a).text
    _admin_post(client, "/admin/packs/bulk", bulk_action="delete", all_listed="1", confirm="1")
    assert {p["status"] for p in db.all_("SELECT status FROM packs")} == {"deleted"}
    # discount codes: deactivate several at once, filter by state
    for c in ("AAA1", "BBB2"):
        _admin_post(client, "/admin/discounts/create", code=c, kind="percent", value="10")
    _admin_post(client, "/admin/discounts/bulk", bulk_action="deactivate", codes=["AAA1", "BBB2"])
    assert {d["active"] for d in db.all_("SELECT active FROM discounts")} == {0}
    assert "AAA1" in client.get("/admin/discounts?state=inactive", auth=a).text
    assert "AAA1" not in client.get("/admin/discounts?state=usable", auth=a).text
    # messages: mark all listed read
    for m in ("maps please", "graphs please"):
        client.post("/mail-interest", data={"message": m}, headers={"origin": "https://graphics.test"})
    assert "maps please" in client.get("/admin/feedback?search=maps", auth=a).text
    assert "graphs please" not in client.get("/admin/feedback?search=maps", auth=a).text
    _admin_post(client, "/admin/feedback/bulk", bulk_action="read", all_listed="1", show="unread")
    assert db.one("SELECT COUNT(*) AS n FROM interest WHERE kind='mail_feedback' AND read=0")["n"] == 0
    assert "graphs please" in client.get("/admin/feedback.csv", auth=a).text


def test_unpaid_proofs_expire_and_cleanup_covers_stuck_orders(site):
    client, jobs, calls, db = site
    from app import retention
    import time as _t
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    stuck, _ = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))       # never converted
    hand, _ = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(hand)
    old = _t.time() - 31 * 86400
    db.run("UPDATE orders SET created=? WHERE id IN (?, ?)", old, oid, stuck)
    db.run("UPDATE orders SET status='paid', paid_at=NULL, updated=?, created=? WHERE id=?",
           _t.time() - 91 * 86400, _t.time() - 91 * 86400, hand)
    stray = os.path.join(os.path.dirname(jobs.order_dir("x")), "abcdef123456")
    os.makedirs(stray)
    os.utime(stray, (old, old))
    r = retention.run_once()
    assert r["expired"] == 2 and r["paid_files"] == 1 and r["stray_folders"] == 1
    assert db.one("SELECT status FROM orders WHERE id=?", stuck)["status"] == "expired"
    assert not os.path.exists(stray) and not os.path.exists(jobs.order_dir(hand))
    page = client.get(f"/o/{oid}?t={t}").text
    assert "Proof expired" in page and "Approve and pay" not in page
    r = client.post(f"/o/{oid}/pay/paypal?t={t}", follow_redirects=False, headers={"origin": "https://graphics.test"})
    assert "paypal.test" not in r.headers["location"]                                 # can't pay for it
    assert client.get("/healthz").json()["data_cleanup"]["removed_so_far"]["expired"] == 2


def test_reminder_emails(site):
    client, jobs, calls, db = site
    from app import reminders
    import time as _t
    day = 86400
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    made = db.one("SELECT created FROM orders WHERE id=?", oid)["created"]
    subjects = lambda: [m["subject"] for m in db.all_("SELECT subject FROM outbox WHERE to_addr='teacher@school.org' ORDER BY id")]
    before = len(subjects())
    # nothing before a week; weekly reminders; one per step even if run every hour
    assert reminders.run_once(made + 6 * day, force_daytime=True)["proof"] == 0
    for d in (7, 7.1, 14, 21, 27):
        reminders.run_once(made + d * day, force_daytime=True)
    sent = subjects()[before:]
    assert sent == ["Your tactile graphics proof is waiting"] * 3 + ["Your tactile graphics proof expires in 3 days"]
    body = db.one("SELECT body FROM outbox ORDER BY id DESC LIMIT 1")["body"]
    assert f"/o/{oid}/reminders?t=" in body and "in 3 days" in body
    # night time: nothing goes out
    from datetime import datetime
    from zoneinfo import ZoneInfo
    night = datetime(2026, 12, 4, 3, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
    noon = datetime(2026, 12, 4, 12, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
    assert not reminders.daytime(night) and reminders.daytime(noon)
    assert reminders.run_once(night) == {"proof": 0, "checkin": 0, "files": 0, "pack": 0}
    # turning reminders off (a button, not a link) stops them
    oid2, t2 = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid2)
    assert "Turn off these reminders" in client.get(f"/o/{oid2}/reminders?t={t2}").text
    client.post(f"/o/{oid2}/reminders?t={t2}", headers={"origin": "https://graphics.test"})
    made2 = db.one("SELECT created FROM orders WHERE id=?", oid2)["created"]
    assert reminders.run_once(made2 + 8 * day, force_daytime=True)["proof"] == 0
    # paid order: check-in after 2 days, files warning at day 83
    _admin_post(client, f"/admin/order/{oid}/action", action="mark_paid", note="test")
    paid = db.one("SELECT paid_at FROM orders WHERE id=?", oid)["paid_at"]
    assert reminders.run_once(paid + 3 * day, force_daytime=True)["checkin"] == 1
    assert reminders.run_once(paid + 4 * day, force_daytime=True)["checkin"] == 0
    assert reminders.run_once(paid + 84 * day, force_daytime=True)["files"] == 1
    assert "automatic email: how did it print?" in client.get(f"/admin/order/{oid}", auth=("nem", "testpass")).text
    # page pack: low, then used up, then topped up and low again
    _admin_post(client, "/admin/packs/create", email="pack@x.org", pages="2")
    code = db.one("SELECT code FROM packs WHERE email='pack@x.org'")["code"]
    assert reminders.run_once(force_daytime=True)["pack"] == 1
    assert reminders.run_once(force_daytime=True)["pack"] == 0
    db.run("UPDATE packs SET pages_left=0 WHERE code=?", code)
    assert reminders.run_once(force_daytime=True)["pack"] == 1
    db.run("UPDATE packs SET pages_left=10 WHERE code=?", code)
    reminders.run_once(force_daytime=True)
    db.run("UPDATE packs SET pages_left=1 WHERE code=?", code)
    assert reminders.run_once(force_daytime=True)["pack"] == 1
    assert "Turn off these reminders" in client.get(f"/packs/reminders?code={code}").text



def test_start_page_and_friendly_errors(site):
    client, *_ = site
    home = client.get("/").text
    assert home.count('href="/start"') >= 3 and 'class="btn btn-blue header-order" href="/start"' in home
    start = client.get("/start").text
    assert '<h1 id="order-title">Start your order</h1>' in start and 'id="order-form"' in start
    assert 'maxlength="1500"' in start
    # a form error comes back on the short start page, not the long sales page
    r = client.post("/order", data={"email": "nope"}, headers={"origin": "https://graphics.test"})
    assert r.status_code == 400 and '<h1 id="order-title">Start your order</h1>' in r.text and "How it works</h2>" not in r.text
    # people get a page, scripts keep JSON
    page = client.get("/o/abcdef123456?t=x", headers={"accept": "text/html"})
    assert page.status_code == 404 and "<h1>Page not found</h1>" in page.text and "Start a new order" in page.text
    assert client.get("/nope", headers={"accept": "text/html"}).status_code == 404
    assert client.get("/o/abcdef123456/status.json?t=x").json()["detail"]


def test_files_are_kept_when_another_field_needs_fixing(site):
    client, jobs, calls, db = site
    origin = {"origin": "https://graphics.test"}
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")], email="oops")
    assert r.status_code == 400 and "We kept your file: pythag_scan.jpg (1 page)" in r.text
    held = re.search(r'name="draft" value="([^"]+)"', r.text).group(1)
    r = client.post("/order", data={"email": "teacher@school.org", "rights": "yes", "code": "ueb2", "math_code": "ueb", "mode": "personal",
                                    "draft": held}, headers=origin, follow_redirects=False)
    assert r.status_code == 303
    oid, t = ids(r)
    assert db.one("SELECT source_pages FROM orders WHERE id=?", oid)["source_pages"] == 1
    assert os.path.exists(os.path.join(jobs.order_dir(oid), "src-01.png"))
    # the held files are used once; a made-up holding code gets nothing
    r = client.post("/order", data={"email": "a@b.co", "rights": "yes", "draft": held}, headers=origin)
    assert "Choose at least one picture" in r.text
    r = client.post("/order", data={"email": "a@b.co", "rights": "yes", "draft": "../../etc"}, headers=origin)
    assert "Choose at least one picture" in r.text


def test_admin_instructions_to_claude_and_conversation(site, monkeypatch):
    client, jobs, calls, db = site
    seen = []
    real = jobs.AI_READ

    def spy(path, **kw):
        seen.append(kw)
        return real(path, **kw)
    monkeypatch.setattr(jobs, "AI_READ", spy)
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], purpose="label the hypotenuse"))
    jobs.process(oid)
    page = client.get(f"/admin/order/{oid}", auth=("nem", "testpass")).text
    assert "Work with Claude" in page and "label the hypotenuse" in page and "Send to Claude" in page
    assert "Convert again" not in page

    # empty instructions for a change are refused; nothing queued
    r = _admin_post(client, f"/admin/order/{oid}/action", action="instruct", instruction="  ", mode="revise")
    assert "err=" in r.headers["location"]
    # a real instruction: builds on the last plan, doesn't use a customer revision, customer not emailed
    before_mail = db.one("SELECT COUNT(*) n FROM outbox")["n"]
    r = _admin_post(client, f"/admin/order/{oid}/action", action="instruct",
                    instruction="Drop the gridlines and spell out Angle A.", mode="revise")
    assert r.headers["location"].endswith("#claude") and "msg=" in r.headers["location"]
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "revising" and o["revisions"] == 0
    jobs.process(oid)
    assert seen[-1]["expert"] == "Drop the gridlines and spell out Angle A." and seen[-1]["previous"] is not None
    assert "label the hypotenuse" in seen[-1]["history"]
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "proof" and not o["admin_instruction"]
    assert db.one("SELECT COUNT(*) n FROM outbox")["n"] == before_mail          # quiet: customer not told
    roles = [m["role"] for m in db.messages(oid)]
    assert roles == ["customer", "claude", "admin", "claude"]

    # start over, email the customer, from the conversation page
    r = _admin_post(client, f"/admin/order/{oid}/action", action="instruct", instruction="", mode="fresh",
                    notify="1", return_to="conversation")
    assert r.headers["location"].startswith(f"/admin/order/{oid}/conversation?msg=")
    jobs.process(oid)
    assert seen[-1]["previous"] is None and not seen[-1].get("expert")
    assert db.one("SELECT COUNT(*) n FROM outbox")["n"] == before_mail + 1
    conv = client.get(f"/admin/order/{oid}/conversation", auth=("nem", "testpass")).text
    assert conv.count("<h3>") == 6 and "Start over from the original picture" in conv

    # a paid order can be fixed: stays paid, price untouched, customer gets the new files
    pid, pt = _paid_by_paypal(client, jobs)
    price = db.one("SELECT price_cents FROM orders WHERE id=?", pid)["price_cents"]
    _admin_post(client, f"/admin/order/{pid}/action", action="instruct", instruction="Bigger braille key.",
                mode="revise", notify="1")
    assert db.one("SELECT status_before FROM orders WHERE id=?", pid)["status_before"] == "paid"
    jobs.process(pid)
    o = db.one("SELECT * FROM orders WHERE id=?", pid)
    assert o["status"] == "paid" and o["price_cents"] == price and not o["status_before"]
    assert db.one("SELECT subject FROM outbox ORDER BY id DESC LIMIT 1")["subject"] == "Your updated tactile graphics are ready"
    # bulk "start over" refuses paid orders
    r = _admin_post(client, "/admin/orders/bulk", bulk_action="retry", ids=pid)
    assert "Skipped" in client.get(r.headers["location"], auth=("nem", "testpass")).text or "err=" in r.headers["location"]
    # deleted files: Claude can't work on it
    _admin_post(client, f"/admin/order/{oid}/action", action="delete_files", confirm="yes")
    r = _admin_post(client, f"/admin/order/{oid}/action", action="instruct", instruction="x", mode="revise")
    assert "err=" in r.headers["location"]


def test_branded_email_to_customer(site):
    client, jobs, calls, db = site
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], email="jo@school.org"))
    db.run("UPDATE orders SET name='Jo Banks' WHERE id=?", oid)
    page = client.get(f"/admin/order/{oid}", auth=("nem", "testpass")).text
    assert "Jo Banks" in page and f"/admin/email?order={oid}" in page and "Hi%20Jo%2C" in page
    form = client.get(f"/admin/email?order={oid}", auth=("nem", "testpass")).text
    assert "Hi Jo," in form and f"/o/{oid}?t=" in form
    r = _admin_post(client, "/admin/email", order=oid, subject="About your graphic", body="Hi Jo,\n\nAll set.\n\nNem")
    assert r.headers["location"].startswith(f"/admin/order/{oid}?msg=")
    m = db.one("SELECT * FROM outbox ORDER BY id DESC LIMIT 1")
    assert m["to_addr"] == "jo@school.org" and m["subject"] == "About your graphic" and "Questions? Just reply" in m["body"]
    assert _admin_post(client, "/admin/email", order=oid, subject="", body="x").headers["location"].count("err=")
    prev = client.get("/admin/email/preview", params={"subject": "S", "body": "Hi <b>x</b>"}, auth=("nem", "testpass")).text
    assert 'alt="Nova\'s Training"' in prev and "&lt;b&gt;" in prev
    # a pack bought with the same address borrows the name from the order
    _admin_post(client, "/admin/packs/create", email="jo@school.org", pages="5")
    code = db.one("SELECT code FROM packs WHERE email='jo@school.org'")["code"]
    assert "Hi Jo," in client.get(f"/admin/email?pack={code}", auth=("nem", "testpass")).text


def test_admin_login_remembered_on_device(site):
    import time as _t
    from app import adminauth
    client, jobs, calls, db = site
    origin = {"origin": "https://graphics.test"}
    r = client.post("/admin/login", data={"password": "testpass", "next": "/admin"}, headers=origin,
                    follow_redirects=False)
    sc = r.headers["set-cookie"]
    assert "Max-Age=2592000" in sc and "HttpOnly" in sc and "SameSite=strict" in sc and "Path=/admin" in sc
    assert client.get("/admin", follow_redirects=False).status_code == 200
    # shared computer: no lasting cookie
    client.cookies.clear()
    r = client.post("/admin/login", data={"password": "testpass", "shared": "1"}, headers=origin,
                    follow_redirects=False)
    assert "Max-Age" not in r.headers["set-cookie"]
    # an older remembered login renews itself on use
    old = adminauth.new_session(True)
    exp, kind, _ = old.split(".")
    import hmac, hashlib
    exp2 = str(int(_t.time()) + 10 * 86400)
    sig = hmac.new(adminauth._session_key(), f"admin|r|{exp2}".encode(), hashlib.sha256).hexdigest()
    client.cookies.clear()
    client.cookies.set("nova_admin", f"{exp2}.r.{sig}", path="/admin")
    r = client.get("/admin/orders")
    assert r.status_code == 200 and "Max-Age=2592000" in r.headers.get("set-cookie", "")
    # sign out everywhere: an old cookie stops working
    keep = adminauth.new_session(True)
    client.post("/admin/logout", data={"everywhere": "1"}, headers=origin, follow_redirects=False)
    client.cookies.clear()
    client.cookies.set("nova_admin", keep, path="/admin")
    assert client.get("/admin", follow_redirects=False).status_code == 303
    assert "every device" in client.get("/admin/login?msg=everywhere").text


def test_admin_guards_found_in_live_testing(site):
    client, jobs, calls, db = site
    oid, t = _paid_by_paypal(client, jobs)
    A = f"/admin/order/{oid}/action"
    _admin_post(client, A, action="cancel", confirm="1")
    assert "already" in _admin_post(client, A, action="cancel", confirm="1").headers["location"]
    page = client.get(f"/o/{oid}?t={t}").text
    assert "cancelled after it was paid" in page and "weren&#39;t charged" not in page and "weren't charged" not in page
    _admin_post(client, A, action="delete_files", confirm="1")
    assert "only%20a%20private%20note" in _admin_post(client, A, action="resend").headers["location"]
    assert "deleted" in _admin_post(client, A, action="instruct", instruction="x").headers["location"]
    assert "only%20a%20private%20note" in _admin_post(client, A, action="cancel", confirm="1").headers["location"]
    assert db.one("SELECT status FROM orders WHERE id=?", oid)["status"] == "deleted"


def test_csv_formulas_neutralised_and_past_discount_dates(site):
    client, jobs, calls, db = site
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], email="x@school.org"))
    jobs.process(oid)
    db.run("UPDATE orders SET name='=HYPERLINK(\"http://evil\")' WHERE id=?", oid)
    csv_text = client.get("/admin/orders.csv", auth=("nem", "testpass")).text
    assert "'=HYPERLINK" in csv_text
    r = _admin_post(client, "/admin/discounts/create", code="OLDONE", kind="percent", value="10", expires="2020-01-01")
    assert "passed" in r.headers["location"] and not db.one("SELECT code FROM discounts WHERE code='OLDONE'")
    st = client.get(f"/admin/order/{oid}/state", auth=("nem", "testpass")).json()
    assert st["working"] is False and st["messages"] >= 2


def test_feedback_delete_one_selected_all_and_no_attention_box(site):
    client, jobs, calls, db = site
    for m in ("one", "two", "three", "four"):
        client.post("/mail-interest", data={"message": f"msg {m}", "email": "a@b.org"}, headers={"origin": "https://graphics.test"})
    ids_ = [r["id"] for r in db.all_("SELECT id FROM interest WHERE kind='mail_feedback' ORDER BY id")]
    count = lambda: db.one("SELECT COUNT(*) n FROM interest WHERE kind='mail_feedback'")["n"]
    fb = client.get("/admin/feedback", auth=("nem", "testpass")).text
    assert "Delete this message" in fb and "Delete all messages" in fb and "Delete selected" in fb
    _admin_post(client, f"/admin/feedback/{ids_[0]}/delete")
    assert count() == 3
    r = _admin_post(client, "/admin/feedback/bulk", bulk_action="delete", ids=[ids_[1]])
    assert "err=" in r.headers["location"] and count() == 3
    _admin_post(client, "/admin/feedback/bulk", bulk_action="delete", ids=[ids_[1]], confirm="1")
    assert count() == 2
    assert "err=" in _admin_post(client, "/admin/feedback/delete-all").headers["location"] and count() == 2
    _admin_post(client, "/admin/feedback/delete-all", confirm="1")
    assert count() == 0
    assert "Needs attention" not in client.get("/admin", auth=("nem", "testpass")).text


# ---------------------------------------------------------------- BANA standards in the layout
def _fig(shapes, labels=(), **kw):
    return {"type": "figure", "shapes": shapes, "labels": list(labels), "right_angles": [], "kind": "diagram", **kw}


def _render(scene, tmp_path, code="ueb2", math="ueb"):
    from app.convert import Layout
    import app.convert as C
    cap = {}
    orig = C.Layout.render
    def grab(self, path, extra=True):
        cap["lay"] = self
        return orig(self, path, extra=False)
    C.Layout.render = grab
    try:
        r = C.build_pdf(scene, str(tmp_path / "t.pdf"), code, math)
    finally:
        C.Layout.render = orig
    return r, cap["lay"]


def test_bana_key_symbols():
    from engine.tactile import make_key, key_cells, LETTER_DOTS
    used = set()
    for name in ["stomach", "Africa", "aorta", "cecum", "liver", "x", "元素"]:
        k = make_key(name, used)
        if not k.startswith("#"):
            assert len(k) == 2 and (k[0] == name.lower()[0] or not name.isascii())
            assert any(LETTER_DOTS[c] & 0b100100 for c in k)        # dot 3 or dot 6 (BANA 5.8.1.2)
            assert k not in ("aa", "ac", "cc", "ca")
        assert k not in used
        used.add(k)
    # a label with no English letters (a number, Chinese) gets a letter key: never a number standing for a number
    assert make_key("24", set()).isalpha() and make_key("元素", set()).isalpha() and key_cells("#12")[0] == 60


def test_bana_numeric_indicator_left_off_number_lines(tmp_path):
    tick = lambda x: {"kind": "line", "points": [[x, 90], [x, 110]], "weight": "detail", "style": "solid"}
    shapes = [{"kind": "arrow", "points": [[10, 100], [410, 100]], "arrow_ends": "both", "weight": "main",
               "style": "solid"}] + [tick(x) for x in range(50, 400, 75)]
    labels = [{"segments": [{"text": str(n)}], "anchor": [x, 120]} for n, x in zip(range(-2, 3), range(50, 400, 75))]
    for gt, expect in (("number_line", False), ("bar_graph", True)):
        _, lay = _render({"title": "Number line", "items": [_fig(shapes, labels, graph_type=gt)]}, tmp_path)
        runs = [c for p in lay.pages for _, _, c in p.runs]
        has_ind = any(60 in c for c in runs[1:])
        assert has_ind == expect, gt


def test_bana_points_lines_key_before_graphic_and_title_centred(tmp_path):
    shapes = [{"kind": "polyline", "points": [[20, 300], [150, 120], [300, 60]], "weight": "bold", "style": "solid",
               "meaning": "boys"},
              {"kind": "polyline", "points": [[20, 320], [150, 220], [300, 160]], "weight": "bold", "style": "dashed",
               "meaning": "girls"},
              {"kind": "point", "center": [150, 120], "symbol": "filled_circle", "meaning": "measured"},
              {"kind": "line", "points": [[10, 340], [320, 340]], "weight": "main", "style": "solid"},
              {"kind": "line", "points": [[10, 340], [10, 40]], "weight": "main", "style": "solid"}]
    r, lay = _render({"title": "Growth", "items": [_fig(shapes, graph_type="line_graph")]}, tmp_path)
    p = lay.pages[-1]
    assert len(p.lkey) == 2 and len(p.pkey) == 1                     # line styles and point symbol in the key
    assert p.key_y is not None                                       # key placed before the graphic (5.8.3)
    key_bottom = p.key_y + p.key_height()
    drawing = [y for pts, w, *_ in p.strokes if w >= 2.0 and len(pts) > 2 for _, y in pts]   # plotted lines
    assert min(drawing) > key_bottom
    x, y, cells = p.runs[0]                                          # title is centred (5.3.1)
    from engine.tactile import braille_size, PAGE_W
    assert abs(x + braille_size(cells)[0] / 2 - PAGE_W / 2) < 1
    assert any(w < 0 for _, w, *_ in p.strokes)                      # blank space around the point (6.6.2.2)
    assert r["min_clearance_mm"] >= 3.0


def test_bana_numbered_figures_stack_answer_choices_may_sit_side_by_side(tmp_path):
    sq = lambda: [{"kind": "polygon", "points": [[0, 0], [60, 0], [60, 60], [0, 60]], "weight": "main",
                   "style": "solid"}]
    for nums, side in ((["1.", "2."], False), (["A.", "B."], True)):
        _, lay = _render({"title": "Shapes", "items": [_fig(sq(), number=n) for n in nums]}, tmp_path)
        xs = sorted({round(min(x for x, _ in pts)) for p in lay.pages for pts, w, *_ in p.strokes if w == 1.5})
        assert (max(xs) - min(xs) > 60) == side, nums


def test_bana_lead_lines_touch_component_and_are_long_enough(tmp_path):
    import math
    shapes = [{"kind": "polygon", "points": [[0, 0], [400, 0], [400, 300], [0, 300]], "weight": "main", "style": "solid"},
              {"kind": "polygon", "points": [[180, 130], [220, 130], [220, 170], [180, 170]], "weight": "detail",
               "style": "solid"}]
    labels = [{"segments": [{"text": "the nucleus of the cell"}], "anchor": [200, 150]},
              {"segments": [{"text": "cell wall"}], "anchor": [0, 150]}]
    _, lay = _render({"title": "Cell", "items": [_fig(shapes, labels, graph_type="biology")]}, tmp_path)
    for p in lay.pages:
        for i in p.leaders:
            (x0, y0), (x1, y1) = p.strokes[i][0][:2]
            assert math.hypot(x1 - x0, y1 - y0) >= 12                  # no stub lead lines (3.4.3.5)


def test_bana_crowded_axis_thinned_and_map_keys(tmp_path):
    shapes = [{"kind": "line", "points": [[0, 300], [400, 300]], "weight": "main", "style": "solid"},
              {"kind": "line", "points": [[0, 0], [0, 300]], "weight": "main", "style": "solid"}]
    labels = [{"segments": [{"text": str(1990 + k)}], "anchor": [k * 20, 300]} for k in range(20)]
    r, lay = _render({"title": "Years", "items": [_fig(shapes, labels, graph_type="line_graph")]}, tmp_path)
    assert any("round numbers" in n for n in r["notes"])
    from app.convert import map_keygen
    assert map_keygen("New York", set()) == "ny" and map_keygen("Quebec", set()) == "qc"
    assert map_keygen("Brazil", set()) == "br" and map_keygen("Gondor", set()) != ""
    assert r["min_clearance_mm"] >= 3.0


def test_orientation_triangle_on_every_page_clear_of_braille(tmp_path):
    import fitz
    from engine.tactile import PAGE_W, ORIENT_INSET, ORIENT_LEG, DOT_DIAM
    sq = [{"kind": "polygon", "points": [[0, 0], [300, 0], [300, 300], [0, 300]], "weight": "main", "style": "solid"}]
    title = "A very long worksheet title that wraps onto a second braille line for sure"
    r, lay = _render({"title": title, "items": [_fig(sq, [{"segments": [{"text": "square"}], "anchor": [300, 0]}])]},
                     tmp_path)
    doc = fitz.open(str(tmp_path / "t.pdf"))
    for page in doc:
        clip = fitz.Rect((PAGE_W - ORIENT_INSET - ORIENT_LEG + 2) * 72 / 25.4, (ORIENT_INSET + 1) * 72 / 25.4,
                         (PAGE_W - ORIENT_INSET - 1) * 72 / 25.4, (ORIENT_INSET + 3) * 72 / 25.4)
        pix = page.get_pixmap(clip=clip, dpi=150)
        assert min(pix.samples) < 50                       # the corner is inked on every page
    x_min = PAGE_W - ORIENT_INSET - ORIENT_LEG
    for p in lay.pages:
        for x, y in p.dots:
            assert not (x + DOT_DIAM > x_min - 5 and y - DOT_DIAM < ORIENT_INSET + ORIENT_LEG + 5)


def _first_look(body):
    """Answer the classifier call (the page's first look) in mocked AI tests; None for other calls."""
    import httpx
    if (body.get("tool_choice") or {}).get("name") == "describe_page":
        return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {"input_tokens": 0, "output_tokens": 0},
                                          "content": [{"type": "tool_use", "id": "c", "name": "describe_page",
                                                       "input": {"topics": ["text", "geometry"]}}]})
    return None


def test_prompt_caching_request_report_and_toggle(site, tmp_path):
    import httpx, json as _j
    from app import ai, settings, admin_routes
    client, jobs, calls, db = site
    img = os.path.join(FIX, "pythag_scan.jpg")
    out = str(tmp_path / "p.png"); ai.prepare_image(img, out)
    plan = {"status": "ok", "status_reason": "", "title": "T", "description": "d", "items": []}
    seen = []

    def handler(req):
        if _first_look(_j.loads(req.content)):
            return _first_look(_j.loads(req.content))
        seen.append(_j.loads(req.content))
        return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {
            "input_tokens": 3000, "output_tokens": 500, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 5000},
            "content": [{"type": "tool_use", "name": "submit_tactile_plan", "input": plan}]})
    c = httpx.Client(transport=httpx.MockTransport(handler))
    settings.set("prompt_cache", True)
    sc = ai.read_page(out, api_key="k", client=c)
    assert seen[-1]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert sc["_usage"]["cache_read_input_tokens"] == 5000 and sc["_usage"]["calls"] == 2   # first look + plan
    settings.set("prompt_cache", False)
    ai.read_page(out, purpose="a different request", api_key="k", client=c)
    assert isinstance(seen[-1]["system"], str)

    # a job records each page's cache use; the overview reports savings and has the switch
    settings.set("prompt_cache", True)
    import time as _t
    db.run("INSERT INTO ai_calls(created, oid, calls, input, output, cache_write, cache_read, cached) "
           "VALUES(?,?,?,?,?,?,?,?)", _t.time(), "x", 1, 3000, 500, 5000, 0, 1)
    db.run("INSERT INTO ai_calls(created, oid, calls, input, output, cache_write, cache_read, cached) "
           "VALUES(?,?,?,?,?,?,?,?)", _t.time(), "x", 1, 3000, 500, 0, 5000, 1)
    rep = admin_routes.cache_report(_t.time() - 3600)
    assert rep["pages"] == 2 and rep["hits"] == 1
    assert abs(rep["saved"] - (10000 - 5000 * 1.25 - 5000 * 0.05) * 2.0 / 1e6) < 1e-9     # 1 write + 1 read pays off
    home = client.get("/admin", auth=("nem", "testpass")).text
    assert "Prompt caching is <strong>on</strong>" in home and "Caching saved about" in home
    _admin_post(client, "/admin/settings/prompt-cache", on="0")
    assert settings.get("prompt_cache") is False
    assert "Turn prompt caching on" in client.get("/admin", auth=("nem", "testpass")).text
    settings.set("prompt_cache", True)

    # a real conversion stores the cache numbers
    oid, t = ids(upload(client, [img]))
    jobs.process(oid)
    assert db.one("SELECT COUNT(*) n FROM ai_calls WHERE oid=?", oid)["n"] == 1


def test_house_rules_learned_with_approval(site, tmp_path):
    import httpx, json as _j
    from app import ai, settings
    client, jobs, calls, db = site
    A = "/admin/rules"
    assert "err=" in _admin_post(client, A, action="add", text="hi").headers["location"]
    _admin_post(client, A, action="add", text="Label graph axes with full words, never single letters.", source="abc")
    _admin_post(client, A, action="add", text="Keep every arrowhead on food web diagrams.")
    rid = db.one("SELECT id FROM house_rules ORDER BY id DESC LIMIT 1")["id"]
    _admin_post(client, A, action="off", rid=str(rid))
    assert db.active_rules() == ["Label graph axes with full words, never single letters."]
    page_ = client.get(A, auth=("nem", "testpass")).text
    assert "1 of 40 rules are on" in page_ and "(off)" in page_
    assert "err=" in _admin_post(client, A, action="delete", rid=str(rid)).headers["location"]
    _admin_post(client, A, action="delete", rid=str(rid), confirm="1")
    assert db.one("SELECT COUNT(*) n FROM house_rules")["n"] == 1

    # every conversion gets the active rules
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    assert calls["ai"][-1]["rules"] == ["Label graph axes with full words, never single letters."]
    # the conversation offers to turn a change request into a rule
    db.add_message(oid, "customer", "Asked for changes: please use full words on the axes")
    conv = client.get(f"/admin/order/{oid}/conversation", auth=("nem", "testpass")).text
    assert "Make a house rule from this customer request" in conv and "Placed the order" in conv
    assert conv.count("Make a house rule") == 1

    # the rules reach Claude's instructions, after the standards
    out = str(tmp_path / "p.png"); ai.prepare_image(os.path.join(FIX, "pythag_scan.jpg"), out)
    seen = []
    def handler(req):
        seen.append(_j.loads(req.content))
        return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1},
                                          "content": [{"type": "tool_use", "name": "submit_tactile_plan",
                                                       "input": {"status": "ok", "title": "", "description": "",
                                                                 "items": []}}]})
    ai.read_page(out, api_key="k", client=httpx.Client(transport=httpx.MockTransport(handler)),
                 rules=db.active_rules())
    sys_text = seen[-1]["system"][0]["text"] if isinstance(seen[-1]["system"], list) else seen[-1]["system"]
    assert "<house_rules>" in sys_text and "house rule wins" in sys_text
    assert sys_text.index("</core_rules>") < sys_text.index("- Label graph axes with full words, never single letters.")


def test_phone_alerts_sounds_per_event(site, monkeypatch):
    from app import notify, settings
    client, jobs, calls, db = site
    sent = []
    monkeypatch.setattr(notify, "_post", lambda d: sent.append(d))
    # not set up: nothing sent
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    assert sent == []
    A = "/admin/alerts"
    assert "err=" in _admin_post(client, A, action="keys", user="short", token="x").headers["location"]
    _admin_post(client, A, action="keys", user="u" * 30, token="a" * 30)
    assert notify.configured()
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")], name="Jo"))
    assert sent[-1]["sound"] == "pushover" and oid in sent[-1]["message"] and "from Jo" in sent[-1]["message"]
    assert sent[-1]["url"].endswith(f"/admin/order/{oid}") and sent[-1]["user"] == "u" * 30
    jobs.process(oid)
    client.post(f"/o/{oid}/revise?t={t}", data={"feedback": "bigger labels"}, headers={"origin": "https://graphics.test"})
    assert sent[-1]["title"] == "Change request" and sent[-1]["sound"] == "pushover"
    jobs.process(oid)
    # paid with a page pack: happy sound
    _admin_post(client, "/admin/packs/create", email="jo@x.org", pages="10")
    code = db.one("SELECT code FROM packs WHERE email='jo@x.org'")["code"]
    client.post(f"/o/{oid}/pay/pack?t={t}", data={"pack_code": code}, headers={"origin": "https://graphics.test"})
    assert sent[-1]["sound"] == "cashregister" and "paid" in sent[-1]["message"]
    # a failure: angry sound, high priority
    oid2, t2 = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    def boom(*a, **k): raise RuntimeError("x")
    monkeypatch.setattr(jobs, "process", boom)
    jobs._run(oid2)
    assert sent[-1]["sound"] == "siren" and sent[-1]["priority"] == 1 and oid2 in sent[-1]["message"]
    assert db.one("SELECT status FROM orders WHERE id=?", oid2)["status"] == "failed"
    # settings: change a sound, turn an alert off, test button
    _admin_post(client, A, action="settings", sound_new="bike", on_new="1", sound_paid="magic", on_paid="1",
                sound_failed="siren")
    assert notify.sound_for("new") == "bike" and not notify.enabled("failed")
    r = _admin_post(client, A, action="test_failed")
    assert sent[-1]["sound"] == "siren" and sent[-1]["priority"] == 1 and sent[-1]["title"].startswith("Test")
    page_ = client.get(A, auth=("nem", "testpass")).text
    assert "set up" in page_ and "u" * 30 not in page_ and "a" * 30 not in page_       # keys never shown back
    _admin_post(client, A, action="remove_keys")
    assert not notify.configured()


def test_change_requests_cannot_add_lots_of_new_content(site, monkeypatch):
    client, jobs, calls, db = site
    real = jobs.AI_READ

    def ai(image_path, purpose="", feedback="", previous=None, **kw):
        sc = real(image_path, purpose=purpose, feedback=feedback, previous=previous, **kw)
        if "essay" in feedback:
            sc["items"].append({"type": "text", "segments": [{"text": "An essay paragraph. " * 200}]})
        elif "label" in feedback:
            sc["items"].append({"type": "text", "segments": [{"text": "Hypotenuse is the longest side."}]})
        elif "story" in feedback:
            sc["declined_changes"] = "We didn't add the story; upload it as its own order."
        return sc
    monkeypatch.setattr(jobs, "AI_READ", ai)
    O = {"origin": "https://graphics.test"}
    oid, t = ids(upload(client, [os.path.join(FIX, "pythag_scan.jpg")]))
    jobs.process(oid)
    d = jobs.order_dir(oid)
    base = json.load(open(os.path.join(d, "base-1.json")))["size"]
    assert base > 0
    before = json.load(open(os.path.join(d, "scene-1.json")))
    # a big addition: the page is kept as it was, and the customer is told why
    client.post(f"/o/{oid}/revise?t={t}", data={"feedback": "add a 300 page essay"}, headers=O)
    jobs.process(oid)
    after = json.load(open(os.path.join(d, "scene-1.json")))
    assert after["items"] == before["items"]
    o = db.one("SELECT * FROM orders WHERE id=?", oid)
    assert o["status"] == "proof" and "more than half again" in o["notes"]
    assert json.load(open(os.path.join(d, "base-1.json")))["size"] == base       # the baseline doesn't move
    # a small addition goes through
    client.post(f"/o/{oid}/revise?t={t}", data={"feedback": "add a label"}, headers=O)
    jobs.process(oid)
    assert "longest side" in json.dumps(json.load(open(os.path.join(d, "scene-1.json"))))
    # what the model turned down is shown to the customer
    client.post(f"/o/{oid}/revise?t={t}", data={"feedback": "add a story"}, headers=O)
    jobs.process(oid)
    assert "didn't add the story" in db.one("SELECT notes FROM orders WHERE id=?", oid)["notes"]
    assert jobs.content_size({"items": [{"segments": [{"mathml": "<math><mn>65</mn></math>"}]}]}) == 2


def test_axis_thinning_keeps_round_numbers_and_print_scale(tmp_path):
    """BANA 6-26: a crowded scale keeps round values at an even step; a scale print already thinned
    (-4, -2, 0, 2, 4) keeps every number when it fits."""
    from app.convert import Layout
    lay = Layout("t", "ueb2", "ueb")
    g = [(k, 10.0 * k, 0, 3, str(68 + k)) for k in range(28)]
    kept = Layout._nice_values(g, 6.0, 20.0)
    assert {68 + k for k in kept} == {70, 75, 80, 85, 90, 95}
    g = [(k, 20.0 * k, 0, 3, str(70 + 10 * k)) for k in range(9)]       # 70 ... 150 by 10
    kept = Layout._nice_values(g, 18.0, 23.0)
    assert {70 + 10 * k for k in kept} == {70, 90, 110, 130, 150}       # keeps both ends
    shapes = [{"kind": "line", "points": [[0, 50], [1000, 50]], "weight": "main", "style": "solid"}]
    labels = [{"segments": [{"text": str(v)}], "anchor": [500 + v * 100, 50]} for v in (-4, -2, 0, 2, 4)]
    r, _ = _render({"title": "", "items": [_fig(shapes, labels, graph_type="number_line")]}, tmp_path)
    assert not any("round numbers" in n for n in r["notes"])


def test_tilt_corrected_only_for_a_really_tilted_page(tmp_path):
    """A photographed page tilted 3 degrees is straightened; a clean diagram whose straight lines sit near
    arcs and symbols is never tipped (a skip-counting line came out 2.8 degrees off before)."""
    import cv2, numpy as np, math
    from app.convert import refine_scene
    a = math.radians(3)
    rot = lambda x, y: [600 + (x - 600) * math.cos(a) - (y - 400) * math.sin(a),
                        400 + (x - 600) * math.sin(a) + (y - 400) * math.cos(a)]
    img = np.full((800, 1200, 3), 255, np.uint8)
    rect = [rot(200, 200), rot(1000, 200), rot(1000, 600), rot(200, 600)]
    cv2.polylines(img, [np.array(rect, np.int32)], True, (0, 0, 0), 4)
    path = str(tmp_path / "tilt.png"); cv2.imwrite(path, img)
    scene = {"items": [{"type": "figure", "shapes": [{"kind": "polygon", "points": rect}], "labels": [],
                        "right_angles": []}]}
    _, rep = refine_scene(scene, path)
    assert abs(abs(rep["tilt_corrected_deg"]) - 3) < 0.6
    img = np.full((400, 1200, 3), 255, np.uint8)
    cv2.line(img, (50, 300), (1150, 300), (0, 0, 0), 4)
    for k in range(5):                                     # jump arcs sitting on the line
        cv2.ellipse(img, (250 + 150 * k, 300), (75, 70), 0, 180, 360, (0, 0, 0), 4)
    for k in range(10):
        cv2.line(img, (100 + 110 * k, 285), (100 + 110 * k, 315), (0, 0, 0), 3)
    path = str(tmp_path / "flat.png"); cv2.imwrite(path, img)
    shapes = [{"kind": "line", "points": [[50, 300], [1150, 300]]}] + \
             [{"kind": "line", "points": [[100 + 110 * k, 285], [100 + 110 * k, 315]]} for k in range(10)] + \
             [{"kind": "polyline", "points": [[175 + 150 * k, 300], [250 + 150 * k, 230], [325 + 150 * k, 300]]}
              for k in range(5)]
    scene = {"items": [{"type": "figure", "shapes": shapes, "labels": [], "right_angles": []}]}
    out, rep = refine_scene(scene, path)
    assert rep["tilt_corrected_deg"] == 0
    (x0, y0), (x1, y1) = out["items"][0]["shapes"][0]["points"]
    assert abs(y1 - y0) < 0.5                              # the number line stays level


def test_same_size_figures_and_small_shaded_squares(tmp_path):
    """Two hundred blocks to compare come out the same size; small shaded squares get a dot when too small
    for a texture (BANA 6.8.3.2)."""
    def block(x0, shaded):
        shapes = [{"kind": "polygon", "points": [[x0, 0], [x0 + 200, 0], [x0 + 200, 200], [x0, 200]], "weight": "main",
                   "style": "solid"}]
        shapes += [{"kind": "line", "points": [[x0 + 20 * k, 0], [x0 + 20 * k, 200]], "weight": "grid", "style": "solid"}
                   for k in range(1, 10)]
        shapes += [{"kind": "polygon", "points": [[x0, 20 * k], [x0 + 20, 20 * k], [x0 + 20, 20 * k + 20], [x0, 20 * k + 20]],
                    "weight": "detail", "style": "solid", "texture": "dots", "texture_meaning": "shaded"}
                   for k in range(shaded)]
        return _fig(shapes, [])
    scene = {"title": "", "items": [block(0, 4), block(300, 1)]}
    from app.convert import build_pdf
    r = build_pdf(scene, str(tmp_path / "b.pdf"))
    a, b = scene["items"]
    assert a.get("_same_size") == b.get("_same_size") and a["_same_size"] <= 86
    assert not any("too small for a texture" in n for n in r["notes"])


def test_number_line_numbers_from_mathml_sit_below_all_kept(tmp_path):
    """Scale numbers given only as MathML are real numbers: all of -4..4 are kept (no numeric indicator counted),
    and they sit below the line, not keyed (BANA 6.5.1.8)."""
    shapes = [{"kind": "arrow", "points": [[0, 50], [1000, 50]], "weight": "main", "style": "solid", "arrow_ends": "both"}]
    shapes += [{"kind": "line", "points": [[100 + 100 * k, 35], [100 + 100 * k, 65]], "weight": "detail", "style": "solid"}
               for k in range(9)]
    labels = [{"segments": [{"text": "", "mathml": f"<math><mn>{v}</mn></math>" if v >= 0 else
                             f"<math><mo>-</mo><mn>{-v}</mn></math>"}], "anchor": [500 + v * 100, 50]}
              for v in (-4, -2, 0, 2, 4)]
    r, lay = _render({"title": "", "items": [_fig(shapes, labels, graph_type="number_line")]}, tmp_path)
    p = lay.pages[-1]
    assert not p.key and not any("round numbers" in n for n in r["notes"])
    line_y = None
    ys = [y for x, y in p.dots]
    assert ys and min(ys) > 0


def test_plans_repeatable_and_rules_checked(site, tmp_path):
    """Only the guidelines the page needs; an identical request reuses its plan (no new AI call); a broken rule (a 3-D view of a
    cross-section) is sent back once and the corrected plan is used."""
    import httpx, json as _j
    from app import ai
    img = os.path.join(FIX, "pythag_scan.jpg")
    out = str(tmp_path / "p.png"); ai.prepare_image(img, out)
    fig = {"type": "figure", "segments": [{"text": "Skin"}], "graph_type": "biology", "view": "perspective",
           "shapes": [{"kind": "polygon", "points": [[10, 10], [200, 10], [200, 200], [10, 200]]}] * 3,
           "labels": [{"segments": [{"text": "hair"}], "anchor": [50, 50]}]}
    bad = {"status": "ok", "status_reason": "", "title": "T", "description": "d", "items": [fig]}
    good = _j.loads(_j.dumps(bad)); good["items"][0]["view"] = "cross_section"
    seen = []

    def handler(req):
        body = _j.loads(req.content)
        if _first_look(body):
            return _first_look(body)
        seen.append(body)
        plan = good if len(body["messages"]) > 1 else bad
        return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5},
            "content": [{"type": "tool_use", "id": f"t{len(seen)}", "name": "submit_tactile_plan", "input": plan}]})
    c = httpx.Client(transport=httpx.MockTransport(handler))
    sc = ai.read_page(out, purpose="skin", api_key="k", client=c)
    assert "temperature" not in seen[0]                 # current models refuse it; repeatability is the plan cache
    st = seen[0]["system"] if isinstance(seen[0]["system"], str) else seen[0]["system"][0]["text"]
    assert '<section name="three_d">' in st and '<section name="map">' not in st
    assert len(seen) == 2 and "perspective" in seen[1]["messages"][-1]["content"][0]["content"]
    assert sc["items"][0]["view"] == "cross_section"
    sc2 = ai.read_page(out, purpose="skin", api_key="k", client=c)
    assert len(seen) == 2 and sc2["_usage"]["plan_reused"] == 1
    assert _j.dumps(sc2["items"]) == _j.dumps(sc["items"])
    ai.read_page(out, purpose="skin, bigger", api_key="k", client=c)      # a different request asks again
    assert len(seen) == 4


def test_outline_traced_from_ink(tmp_path):
    """A rough AI outline of a blob on a coloured sea comes back following the printed coast; a box stays a box."""
    import cv2, numpy as np
    from engine.trace import Tracer
    img = np.full((600, 800, 3), (230, 200, 150), np.uint8)              # a blue-ish sea
    t = np.linspace(0, 2 * np.pi, 400)
    r = 180 + 30 * np.sin(5 * t) + 12 * np.sin(17 * t)                     # a wiggly island
    island = np.stack([400 + r * np.cos(t), 300 + 0.8 * r * np.sin(t)], 1).astype(np.int32)
    cv2.fillPoly(img, [island], (200, 235, 245))
    cv2.polylines(img, [island], True, (90, 90, 90), 2)
    path = str(tmp_path / "isl.png"); cv2.imwrite(path, img)
    T = Tracer(path)
    rough = island[::14].astype(float).tolist()           # what the AI gives: a coarse sketch of the coast
    assert T.freeform(rough)
    out, how = T.trace(rough, True, 1.0)
    assert out and how == "region"
    d = cv2.distanceTransform(255 - cv2.polylines(np.zeros((600, 800), np.uint8), [island], True, 255, 1), cv2.DIST_L2, 3)
    errs = [d[int(y), int(x)] for x, y in out]
    assert np.percentile(errs, 95) < 4          # within a few pixels of the printed coast
    assert not T.freeform([[0, 0], [100, 0], [100, 100], [0, 100]])


def test_text_and_math_pieces_get_spaces_between_them():
    """The model splits running text into word and math pieces without spaces ("where", m, "is the mass");
    the braille must still read "where m is the mass", with no space before punctuation."""
    from app.braille import rich_cells, needs_space
    segs = [{"text": "where"}, {"text": "m", "mathml": "<math><mi>m</mi></math>"}, {"text": "is the mass,"}]
    cells = rich_cells(segs)
    zeros = [i for i, c in enumerate(cells) if c == 0]
    assert len(zeros) >= 4                                     # where_m_is_the_mass
    assert not needs_space({"text": "5"}, {"text": "%"}) and not needs_space({"text": "("}, {"text": "x"})
    assert not needs_space({"text": "a "}, {"text": "b"}) and needs_space({"text": "a"}, {"text": "b"})


def test_model_choice_and_cost_per_model(site):
    """The admin page picks the model; costs are counted at that model's own price."""
    from app import ai, settings
    client, jobs, calls, db = site
    assert "Model that makes new pages" in client.get("/admin", auth=("nem", "testpass")).text
    r = _admin_post(client, "/admin/settings/model", model="claude-sonnet-5-5")
    assert "err=" not in r.headers["location"] and ai.current_model() == "claude-sonnet-5-5"
    assert "err=" in _admin_post(client, "/admin/settings/model", model="gpt-9").headers["location"]
    u = {"input_tokens": 1_000_000, "output_tokens": 100_000}
    assert abs(ai.usage_cost("claude-sonnet-5-5", u) - 3.0) < 1e-9
    assert abs(ai.usage_cost("claude-opus-5-5", u) - 6.0) < 1e-9
    _admin_post(client, "/admin/settings/model", model="claude-opus-5-5")
    assert ai.current_model() == "claude-opus-5-5"


def test_gemini_key_page(site, monkeypatch):
    """The admin saves a Gemini key only after Google accepts it; it can be checked and removed."""
    from app import admin_routes, settings
    client, jobs, calls, db = site
    assert "Gemini API key" in client.get("/admin/gemini", auth=("nem", "testpass")).text
    monkeypatch.setattr(admin_routes, "gemini_check", lambda k: "" if k == "AIzaGOODkey0123456789abcdef" else "Google didn't accept that key.")
    r = _admin_post(client, "/admin/gemini", action="save", key="AIzaBADkey0123456789abcdefg")
    assert "err=" in r.headers["location"] and not settings.get("gemini_key")
    r = _admin_post(client, "/admin/gemini", action="save", key=" AIzaGOODkey0123456789abcdef ")
    assert "err=" not in r.headers["location"] and settings.get("gemini_key") == "AIzaGOODkey0123456789abcdef"
    assert "ending in cdef" in client.get("/admin/gemini", auth=("nem", "testpass")).text
    _admin_post(client, "/admin/gemini", action="remove")
    assert not settings.get("gemini_key")


def test_gemini_planner_same_plan_format(site, tmp_path, monkeypatch):
    """With Gemini chosen, the page gets the same instructions (coordinates on Gemini's 0-1000 scale), the plan is
    scaled back to pixels, a broken rule is sent back once, and cost is kept at Gemini's price."""
    import httpx, json as _j
    from app import ai, gemini, settings
    img = os.path.join(FIX, "pythag_scan.jpg")
    out = str(tmp_path / "p.png"); ai.prepare_image(img, out)
    import cv2
    h, w = cv2.imread(out).shape[:2]
    settings.set("ai_model", "gemini-4-neon"); settings.set("gemini_key", "AIzaTESTkey0123456789")
    fig = {"type": "figure", "segments": [{"text": "Skin"}], "graph_type": "biology", "view": "perspective",
           "shapes": [{"kind": "polygon", "points": [[100, 100], [900, 100], [900, 900], [100, 900]]}] * 3,
           "labels": [{"segments": [{"text": "hair"}], "anchor": [500, 500]}]}
    bad = {"status": "ok", "status_reason": "", "title": "T", "description": "d", "items": [fig]}
    good = _j.loads(_j.dumps(bad)); good["items"][0]["view"] = "cross_section"
    seen = []

    def fake_post(client, model, body):
        seen.append(body)
        if "topics" in _j.dumps(body["generationConfig"]):
            out_ = {"topics": ["biology"]}
        else:
            out_ = good if len(body["contents"]) > 1 else bad
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": _j.dumps(out_)}]},
                                                         "finishReason": "STOP"}],
                                         "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 100,
                                                           "thoughtsTokenCount": 400}})
    monkeypatch.setattr(gemini, "_post", fake_post)
    try:
        sc = ai.read_page(out, purpose="skin")
    finally:
        settings.set("ai_model", "claude-sonnet-5-5")
    plan_calls = [b for b in seen if "topics" not in _j.dumps(b["generationConfig"])]
    assert len(plan_calls) == 2                                          # first plan, then the check-back
    sysi = plan_calls[0]["systemInstruction"]["parts"][0]["text"]
    assert "0 to 1000 scale" in sysi and "submit_tactile_plan" not in sysi
    assert sc["items"][0]["view"] == "cross_section"
    x, y = sc["items"][0]["labels"][0]["anchor"]
    assert abs(x - w / 2) < 2 and abs(y - h / 2) < 2                    # 500/1000 scaled back to pixels
    assert sc["_guidelines"]["model"] == "gemini-4-neon"
    assert abs(sc["_guidelines"]["cost"] - ai.usage_cost("gemini-4-neon", sc["_usage"])) < 1e-6


def test_gemini_cut_off_plan_is_asked_again_with_less_thinking(site, tmp_path, monkeypatch):
    """If Gemini thinks until its output limit runs out, the page is asked again at medium thinking instead of
    failing; a plan that isn't JSON is asked for once more."""
    import httpx, json as _j
    from app import ai, gemini, settings
    out = str(tmp_path / "p.png"); ai.prepare_image(os.path.join(FIX, "pythag_scan.jpg"), out)
    settings.set("ai_model", "gemini-4-neon"); settings.set("gemini_key", "AIzaTESTkey0123456789")
    plan = {"status": "ok", "status_reason": "", "title": "T", "description": "d",
            "items": [{"type": "text", "segments": [{"text": "Hello"}]}]}
    seen = []

    def fake_post(client, model, body):
        gc = body["generationConfig"]
        if "topics" in _j.dumps(gc):
            text, why = _j.dumps({"topics": ["text_layout"]}), "STOP"
        else:
            seen.append(gc["thinkingConfig"]["thinkingLevel"])
            text, why = (("", "MAX_TOKENS") if len(seen) == 1 else ("not json", "STOP") if len(seen) == 2
                         else (_j.dumps(plan), "STOP"))
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": text}]},
                                                         "finishReason": why}], "usageMetadata": {}})
    monkeypatch.setattr(gemini, "_post", fake_post)
    try:
        with pytest.raises(RuntimeError, match="as JSON"):
            ai.read_page(out, purpose="cut")      # cut off, then the medium-thinking answer isn't JSON either
        seen.clear(); seen.append("skip-cutoff")  # next: plain bad JSON, then a good plan
        sc = ai.read_page(out, purpose="json")
    finally:
        settings.set("ai_model", "claude-sonnet-5-5")
    assert seen[:3] == ["skip-cutoff", "high", "high"] and sc["_guidelines"]["retried"] == "plan was not JSON"


def test_embosser_version_is_letter_size_like_swell(tmp_path):
    """Letter pages print at full size on a PixBlaster from a browser; an 11 x 11 page was shrunk to fit."""
    import subprocess
    from app.convert import build_pdf
    scene = {"title": "Test", "items": [{"type": "text", "segments": [{"text": "A short page of text."}]}]}
    out = str(tmp_path / "t.pdf")
    build_pdf(scene, out)
    size = lambda p: [l for l in subprocess.run(["pdfinfo", p], capture_output=True, text=True).stdout.splitlines()
                      if l.startswith("Page size")][0]
    assert "612 x 792" in size(out) and "612 x 792" in size(out[:-4] + "-viewplus.pdf")


def test_paper_choice_lays_every_download_out_on_that_paper(tmp_path):
    """The customer picks the paper; swell, embosser and lines files are all laid out on it."""
    import subprocess
    from app.convert import build_pdf
    scene = {"title": "Test", "items": [{"type": "text", "segments": [{"text": "A short page of text."}]}]}
    size = lambda p: [l for l in subprocess.run(["pdfinfo", p], capture_output=True, text=True).stdout.splitlines()
                      if l.startswith("Page size")][0]
    out = str(tmp_path / "b.pdf")
    r = build_pdf(scene, out, paper="braille")
    assert r["pages"] == 1 and r["brf"]
    for f in (out, out[:-4] + "-viewplus.pdf", out[:-4] + "-lines.pdf"):
        assert "792 x 828" in size(f)
    out = str(tmp_path / "l.pdf")
    build_pdf(scene, out)
    assert "612 x 792" in size(out)


def test_order_form_asks_for_paper(site):
    c, *_ = site
    r = c.get("/start")
    assert 'name="paper"' in r.text and "11.5 by 11" in r.text



def test_order_type_is_asked_and_school_work_needs_a_purpose(site):
    """The customer says whether a picture is personal or for school or work (the site never guesses: that
    would mean sending it to the AI twice). School or work needs a purpose; personal doesn't."""
    client, jobs, calls, db = site
    html = client.get("/start").text
    assert 'name="mode"' in html and "checked" not in html.split('id="mode"')[1].split("</fieldset>")[0]
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")], purpose="", mode="professional")
    assert r.status_code == 400 and "what the reader needs" in r.text
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")], purpose="", mode="unknown")
    assert r.status_code == 400 and "personal picture or for school or work" in r.text
    r = upload(client, [os.path.join(FIX, "pythag_scan.jpg")], purpose="", mode="personal", subjects="Mila and Minnie")
    assert r.status_code == 303
    oid = r.headers["location"].split("/o/")[1].split("?")[0]
    o = db.one("SELECT mode, subjects FROM orders WHERE id=?", oid)
    assert o["mode"] == "personal" and o["subjects"] == "Mila and Minnie"


def test_personal_pictures_get_their_own_instructions_and_fill_the_page():
    from app import prompt as P, ai
    assert "<personal_picture>" in P.build_system(["photo"], personal=True)
    assert "<personal_picture>" not in P.build_system(["photo"])
    t = ai.request_text(1000, 800, "", personal=True, subjects="Mila")
    assert "personal picture" in t and "Mila" in t
