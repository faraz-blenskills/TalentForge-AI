"""Admin console: separate sign-in, role isolation, and dashboards that reflect the database."""
import os
import tempfile
from pathlib import Path

os.environ.setdefault("TALENTFORGE_DB", str(Path(tempfile.mkdtemp()) / "admin-test.db"))
os.environ["PORTAL_AGENT_SCHEDULER"] = "0"

from fastapi.testclient import TestClient

from app import db
from portal import admin, store
from portal.main import app

ADMIN = {"email": admin.DEMO_ADMIN_EMAIL, "password": admin.DEMO_ADMIN_PASSWORD}


def _register(c, email, role, name="Test User"):
    c.post("/register", data={"name": name, "email": email, "password": "longenough1", "consent": "1", "role": role})


def _admin_client():
    c = TestClient(app)
    c.__enter__()
    r = c.post("/admin/login", data=ADMIN, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    return c


def test_login_page_has_admin_button():
    with TestClient(app) as c:
        html = c.get("/login").text
        assert 'href="/admin/login"' in html and "Admin login" in html
        assert c.get("/admin/login").status_code == 200


def test_admin_requires_admin_login_and_wrong_password_fails():
    with TestClient(app) as anon:
        r = anon.get("/admin", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/login"
        bad = anon.post("/admin/login", data={"email": ADMIN["email"], "password": "nope"}, follow_redirects=False)
        assert bad.headers["location"] == "/admin/login"
        assert anon.get("/admin", follow_redirects=False).status_code == 303


def test_normal_users_cannot_reach_admin_or_use_admin_login():
    with TestClient(app) as cand, TestClient(app) as emp:
        _register(cand, "cand.admintest@demo.example", "candidate")
        _register(emp, "emp.admintest@demo.example", "employer")
        for c in (cand, emp):
            assert c.get("/admin").status_code == 403
            assert c.get("/admin/candidates.csv").status_code == 403
        r = TestClient(app).post("/admin/login", data={"email": "cand.admintest@demo.example",
                                                       "password": "longenough1"}, follow_redirects=False)
        assert r.headers["location"] == "/admin/login"


def test_admin_cannot_use_the_normal_login_and_signup_cannot_make_admin():
    with TestClient(app) as c:
        admin.ensure_admin()
        r = c.post("/login", data=ADMIN, follow_redirects=False)
        assert r.headers["location"] == "/login"
        c.post("/register", data={"name": "X", "email": "sneaky.admin@demo.example", "password": "longenough1",
                                  "consent": "1", "role": "admin"})
        assert db.one("SELECT role FROM users WHERE email='sneaky.admin@demo.example'")["role"] == "candidate"


def test_dashboard_reflects_database_and_separates_roles():
    c = _admin_client()
    base = admin.summary()
    with TestClient(app) as cand, TestClient(app) as emp:
        _register(cand, "live.cand@demo.example", "candidate", "Live Candidate")
        _register(emp, "live.emp@demo.example", "employer", "Live Employer")
    after = admin.summary()
    assert after["roles"]["candidate"] == base["roles"]["candidate"] + 1
    assert after["roles"]["employer"] == base["roles"]["employer"] + 1
    cand_html = c.get("/admin/candidates").text
    emp_html = c.get("/admin/employers").text
    assert "live.cand@demo.example" in cand_html and "live.emp@demo.example" not in cand_html
    assert "live.emp@demo.example" in emp_html and "live.cand@demo.example" not in emp_html
    dash = c.get("/admin")
    assert dash.status_code == 200 and "Registered candidates" in dash.text and "Registered employers" in dash.text
    assert "live.cand@demo.example" in dash.text                      # latest sign-ups
    assert admin.DEMO_ADMIN_EMAIL not in cand_html                    # the admin is not listed as a candidate
    assert c.get("/admin/activity").status_code == 200


def test_csv_export_is_safe_and_complete():
    c = _admin_client()
    with TestClient(app) as cand:
        _register(cand, "csv.cand@demo.example", "candidate", "=cmd|calc")
    body = c.get("/admin/candidates.csv").text
    assert "csv.cand@demo.example" in body
    assert "'=cmd|calc" in body                                       # formula-injection guard
    assert c.get("/admin/employers.csv").text.startswith("ID,Name,Email")


def test_existing_non_admin_account_is_never_converted():
    with TestClient(app) as c:
        email = os.environ.get("ADMIN_EMAIL", "").strip() or "someone.else@demo.example"
        _register(c, "someone.else@demo.example", "candidate")
        os.environ["ADMIN_EMAIL"] = "someone.else@demo.example"
        try:
            assert admin.ensure_admin() is None
            assert db.one("SELECT role FROM users WHERE email=?", ("someone.else@demo.example",))["role"] == "candidate"
        finally:
            os.environ.pop("ADMIN_EMAIL", None)
