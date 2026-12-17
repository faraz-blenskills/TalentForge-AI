"""Admin console: separate sign-in, role isolation, and dashboards that reflect the database."""
import os
import tempfile
import time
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


# ----------------------------------------------------------------------------- profile, suspend, delete, messages
def _uid(email):
    return db.one("SELECT id FROM users WHERE email=?", (email,))["id"]


def test_profile_view_shows_candidate_and_employer_details():
    c = _admin_client()
    with TestClient(app) as cand, TestClient(app) as emp:
        _register(cand, "profile.cand@demo.example", "candidate", "Profile Candidate")
        _register(emp, "profile.emp@demo.example", "employer", "Profile Employer")
        cand.post("/resumes/new", data={"title": "My first resume"})
        emp.post("/employer/setup", data={"name": "Profile Co", "industry": "Software"})
    page = c.get(f"/admin/users/{_uid('profile.cand@demo.example')}")
    assert page.status_code == 200 and "Profile Candidate" in page.text and "My first resume" in page.text
    assert "Resume scores over time" in page.text and "<svg" in page.text
    epage = c.get(f"/admin/users/{_uid('profile.emp@demo.example')}")
    assert "Profile Co" in epage.text and "Job postings" in epage.text
    assert c.get("/admin/users/999999").status_code == 404
    admin_id = db.one("SELECT id FROM users WHERE role='admin'")["id"]
    assert c.get(f"/admin/users/{admin_id}").status_code == 404        # admins are not manageable here


def test_suspend_blocks_sign_in_and_reactivate_restores_it():
    c = _admin_client()
    with TestClient(app) as cand:
        _register(cand, "susp.cand@demo.example", "candidate")
        uid = _uid("susp.cand@demo.example")
        assert cand.get("/dashboard").status_code == 200
        c.post(f"/admin/users/{uid}/suspend", data={"action": "suspend"})
        assert cand.get("/dashboard", follow_redirects=False).status_code == 303      # signed out at once
        r = TestClient(app).post("/login", data={"email": "susp.cand@demo.example", "password": "longenough1"},
                                 follow_redirects=False)
        assert r.headers["location"] == "/login"
        c.post(f"/admin/users/{uid}/suspend", data={"action": "activate"})
        assert cand.get("/dashboard").status_code == 200


def test_suspended_employer_postings_are_hidden_from_candidates():
    from portal import hiring
    c = _admin_client()
    with TestClient(app) as emp, TestClient(app) as cand:
        _register(emp, "susp.emp@demo.example", "employer")
        emp.post("/employer/setup", data={"name": "Hide Me Ltd"})
        emp.post("/employer/jobs/save", data={"title": "Hidden While Suspended", "required": "python", "status": "open"})
        _register(cand, "see.jobs@demo.example", "candidate")
        assert "Hidden While Suspended" in cand.get("/openings").text
        eid = _uid("susp.emp@demo.example")
        c.post(f"/admin/users/{eid}/suspend", data={"action": "suspend"})
        assert "Hidden While Suspended" not in cand.get("/openings").text
        c.post(f"/admin/users/{eid}/suspend", data={"action": "activate"})
        assert "Hidden While Suspended" in cand.get("/openings").text
        # leave no postings behind: other test modules count on the first job id of a fresh database
        hiring.delete_employer(eid)
        if not db.USE_PG:
            for t in ("jobs", "organisations"):
                db.run("DELETE FROM sqlite_sequence WHERE name=?", (t,))


def test_delete_requires_exact_email_and_removes_everything():
    c = _admin_client()
    with TestClient(app) as cand:
        _register(cand, "del.cand@demo.example", "candidate")
        cand.post("/resumes/new", data={"title": "Goes away"})
        uid = _uid("del.cand@demo.example")
        r = c.post(f"/admin/users/{uid}/delete", data={"confirm": "wrong@x.com"}, follow_redirects=False)
        assert db.one("SELECT 1 AS x FROM users WHERE id=?", (uid,))
        c.post(f"/admin/users/{uid}/delete", data={"confirm": "DEL.cand@demo.example"})
        assert not db.one("SELECT 1 AS x FROM users WHERE id=?", (uid,))
        assert not db.one("SELECT 1 AS x FROM resumes WHERE user_id=?", (uid,))
        assert db.one("SELECT 1 AS x FROM audit_events WHERE action='user_deleted' AND ref=?", (f"user:{uid}",))


def test_messages_reach_the_right_people_as_talentforge_team():
    c = _admin_client()
    with TestClient(app) as cand, TestClient(app) as cand2, TestClient(app) as emp:
        _register(cand, "msg.cand@demo.example", "candidate")
        _register(cand2, "msg.cand2@demo.example", "candidate")
        _register(emp, "msg.emp@demo.example", "employer")
        c.post("/admin/messages/send", data={"audience": "candidates", "title": "Candidates only", "body": "Hello job seekers"})
        c.post("/admin/messages/send", data={"audience": "employers", "title": "Employers only", "body": "Hello hirers"})
        c.post("/admin/messages/send", data={"audience": "user", "to_email": "msg.cand2@demo.example",
                                             "title": "Just for you", "body": "Private note"})
        c.post("/admin/messages/send", data={"audience": "all", "title": "To everyone", "body": "Platform notice"})
        p1, p2, pe = (x.get("/notifications").text for x in (cand, cand2, emp))
        assert "TalentForge Team" in p1 and "Candidates only" in p1 and "To everyone" in p1
        assert "Employers only" not in p1 and "Just for you" not in p1
        assert "Just for you" in p2 and "Candidates only" in p2
        assert "Employers only" in pe and "To everyone" in pe and "Candidates only" not in pe
        # the badge counts unread notices, and clears once the page was opened
        again = cand.get("/dashboard").text
        assert 'class="badge"' not in again
        time.sleep(1.1)                                                   # timestamps have 1-second resolution
        late = TestClient(app)
        late.__enter__()
        _register(late, "msg.late@demo.example", "candidate")
        assert "To everyone" not in late.get("/notifications").text        # sent before they joined
    hist = c.get("/admin/messages").text
    assert "Candidates only" in hist and "read" in hist


def test_unread_badge_counts_new_notices_then_clears():
    c = _admin_client()
    with TestClient(app) as cand:
        _register(cand, "badge.cand@demo.example", "candidate")
        assert 'class="badge"' not in cand.get("/dashboard").text
        c.post("/admin/messages/send", data={"audience": "all", "title": "Badge check", "body": "x"})
        assert 'class="badge"' in cand.get("/dashboard").text
        cand.get("/notifications")
        assert 'class="badge"' not in cand.get("/dashboard").text


def test_only_admins_can_message_or_manage_users():
    with TestClient(app) as cand:
        _register(cand, "nomsg.cand@demo.example", "candidate")
        for path, data in (("/admin/messages/send", {"audience": "all", "title": "x", "body": "y"}),
                           ("/admin/users/1/suspend", {"action": "suspend"}),
                           ("/admin/users/1/delete", {"confirm": "x"})):
            assert cand.post(path, data=data).status_code == 403
        assert cand.get("/admin/messages").status_code == 403


def test_dashboard_has_score_trend_chart():
    c = _admin_client()
    with TestClient(app) as cand:
        _register(cand, "trend.cand@demo.example", "candidate")
        cand.post("/resumes/new", data={"title": "Trend resume"})
    page = c.get("/admin").text
    assert "Resume scores over time" in page and "linechart" in page


def test_database_created_by_an_older_version_is_upgraded_on_first_use():
    """Serverless cold starts skip init_db(), so an old database must be upgraded lazily."""
    if db.USE_PG:
        return
    with db.connect() as conn:
        conn.execute("DROP TABLE IF EXISTS admin_message_reads")
        conn.execute("DROP TABLE IF EXISTS admin_messages")
        conn.execute("ALTER TABLE users DROP COLUMN suspended")
        conn.execute("ALTER TABLE users DROP COLUMN suspended_at")
    assert "suspended" not in db.table_columns("users")
    db._UPGRADED = False
    db.ensure_upgraded()
    assert {"suspended", "suspended_at"} <= db.table_columns("users")
    assert db.one("SELECT COUNT(*) AS n FROM admin_messages")["n"] == 0
