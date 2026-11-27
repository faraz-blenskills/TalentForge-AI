"""Employer side: roles, postings, applying with consent, ranking, decisions and isolation between companies."""
import itertools
import os
import re
import tempfile
from pathlib import Path

os.environ.setdefault("TALENTFORGE_DB", str(Path(tempfile.mkdtemp()) / "hiring-test.db"))
os.environ["PORTAL_AGENT_SCHEDULER"] = "0"
os.environ.pop("ANTHROPIC_API_KEY", None)

from fastapi.testclient import TestClient

from app import db
from portal import hiring, store
from portal.main import app
from portal.resume_score import score_resume
from portal.resume_struct import from_text

ROOT = Path(__file__).resolve().parent.parent
RESUME = (ROOT / "samples" / "sample_resume_fresher.txt").read_text(encoding="utf8")
_n = itertools.count(1)


def _register(c, role="candidate"):
    email = f"{role}{next(_n)}-hiring@demo.example"
    r = c.post("/register", data={"name": "Meera Nair" if role == "candidate" else "Boss Person", "email": email,
                                  "password": "longenough1", "consent": "1", "role": role}, follow_redirects=False)
    assert r.headers["location"] == ("/employer" if role == "employer" else "/dashboard")
    return db.one("SELECT * FROM users WHERE email=?", (email,))


def _company(c, name="Acme Labs"):
    user = _register(c, "employer")
    c.post("/employer/setup", data={"name": name})
    return user, hiring.get_org(user["id"])


def _post_job(c, title="Python Developer", status="open", **extra):
    data = {"title": title, "description": "Build REST APIs in Python with Flask and SQL.",
            "required": "python:3, sql:2, docker:1", "status": status, **extra}
    r = c.post("/employer/jobs/save", data=data, follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def _candidate_with_resume(c):
    user = _register(c)
    data = from_text(RESUME)
    rid = store.create_resume(user["id"], "Main", data, score_resume(data), "upload")
    return user, rid


def _apply(c, job_id, resume_id, consent="1"):
    return c.post(f"/openings/{job_id}/apply", data={"resume_id": resume_id, "consent": consent},
                  follow_redirects=False)


def test_roles_are_kept_apart():
    with TestClient(app) as boss, TestClient(app) as cand, TestClient(app) as anon:
        _company(boss)
        _register(cand)
        assert boss.get("/resumes").status_code == 403 and boss.get("/openings").status_code == 403
        assert cand.get("/employer").status_code == 403
        assert cand.post("/employer/jobs/save", data={"title": "x"}).status_code == 403
        assert anon.get("/employer", follow_redirects=False).headers["location"].startswith("/login")
        # a sign-up cannot choose any other role
        anon.post("/register", data={"name": "X", "email": "sneaky@demo.example", "password": "longenough1",
                                     "consent": "1", "role": "admin"})
        assert db.one("SELECT role FROM users WHERE email='sneaky@demo.example'")["role"] == "candidate"


def test_company_setup_comes_first_and_job_needs_catalogue_skills():
    with TestClient(app) as c:
        _register(c, "employer")
        assert c.get("/employer", follow_redirects=False).headers["location"] == "/employer/setup"
        c.post("/employer/setup", data={"name": "Northwind"})
        page = c.post("/employer/jobs/save", data={"title": "Chef", "required": "cooking:3"})
        assert "at least one required skill" in page.text
        page = c.post("/employer/jobs/save", data={"action": "extract", "title": "Dev", "description": "Python and SQL"})
        assert "python:2" in page.text and "sql:2" in page.text


def test_apply_rank_decide_and_shortlist():
    with TestClient(app) as boss, TestClient(app) as cand:
        _company(boss)
        job_id = _post_job(boss)
        user, rid = _candidate_with_resume(cand)
        assert "Python Developer" in cand.get("/openings").text
        assert "Your match" in cand.get(f"/openings/{job_id}").text

        assert _apply(cand, job_id, rid, consent="").headers["location"] == f"/openings/{job_id}"   # no consent
        assert not hiring.has_applied(job_id, user["id"])
        assert _apply(cand, job_id, rid).headers["location"] == "/applications"
        assert _apply(cand, job_id, rid).headers["location"] == "/applications"                     # no duplicate
        assert db.one("SELECT COUNT(*) AS n FROM applications WHERE job_id=?", (job_id,))["n"] == 1

        ranking = boss.get(f"/employer/jobs/{job_id}").text
        assert "Riya Deshmukh" in ranking
        app_id = db.one("SELECT id FROM applications WHERE job_id=?", (job_id,))["id"]
        assert "How the score was built" in boss.get(f"/employer/applications/{app_id}").text

        url = f"/employer/applications/{app_id}/decision"
        boss.post(url, data={"decision": "shortlist", "reason": "no"})                               # reason too short
        assert db.one("SELECT status FROM applications WHERE id=?", (app_id,))["status"] == "applied"
        boss.post(url, data={"decision": "shortlist", "reason": "PRIVATE-NOTE strong projects"})
        assert "Shortlisted" in cand.get("/applications").text
        assert "PRIVATE-NOTE" not in cand.get("/applications").text                                  # stays private
        assert "PRIVATE-NOTE" in boss.get(f"/employer/jobs/{job_id}/shortlist").text
        csv_text = boss.get(f"/employer/jobs/{job_id}/shortlist.csv").text
        assert "Riya Deshmukh" in csv_text and "PRIVATE-NOTE" in csv_text

        boss.post(url, data={"decision": "reject", "reason": "Role was filled", "share_feedback": "1"})
        tracker = cand.get("/applications").text
        assert "Not selected" in tracker and "Feedback:" in tracker and "Role was filled" not in tracker


def test_the_shared_copy_does_not_change_when_the_resume_does():
    with TestClient(app) as boss, TestClient(app) as cand:
        _company(boss)
        job_id = _post_job(boss)
        user, rid = _candidate_with_resume(cand)
        _apply(cand, job_id, rid)
        store.delete_resume(user["id"], rid)
        assert "Riya Deshmukh" in boss.get(f"/employer/jobs/{job_id}").text


def test_blind_review_hides_identity():
    with TestClient(app) as boss, TestClient(app) as cand:
        _company(boss)
        job_id = _post_job(boss)
        _, rid = _candidate_with_resume(cand)
        _apply(cand, job_id, rid)
        app_id = db.one("SELECT id FROM applications WHERE job_id=?", (job_id,))["id"]
        data = from_text(RESUME)
        secrets = ["Riya", "Deshmukh", data["basics"]["email"], data["education"][0]["institution"]]
        assert all(secrets)
        for url in (f"/employer/jobs/{job_id}?blind=1", f"/employer/applications/{app_id}?blind=1"):
            page = boss.get(url).text
            assert f"Candidate #{app_id}" in page
            for s in secrets:
                assert not re.search(re.escape(s), page, re.I), (url, s)


def test_one_company_cannot_touch_anothers_jobs_or_applicants():
    with TestClient(app) as a, TestClient(app) as b, TestClient(app) as cand:
        _company(a, "A Corp")
        _company(b, "B Corp")
        job_id = _post_job(a)
        _, rid = _candidate_with_resume(cand)
        _apply(cand, job_id, rid)
        app_id = db.one("SELECT id FROM applications WHERE job_id=?", (job_id,))["id"]
        for url in (f"/employer/jobs/{job_id}", f"/employer/jobs/{job_id}/edit", f"/employer/jobs/{job_id}/shortlist",
                    f"/employer/jobs/{job_id}/shortlist.csv", f"/employer/applications/{app_id}"):
            assert b.get(url).status_code == 404, url
        assert b.post(f"/employer/applications/{app_id}/decision",
                      data={"decision": "reject", "reason": "not mine to do"}).status_code == 404
        assert b.post(f"/employer/jobs/{job_id}/status", data={"status": "closed"}).status_code == 404
        assert b.post("/employer/jobs/save", data={"job_id": job_id, "title": "Hijack",
                                                   "required": "python"}).status_code == 404
        assert db.one("SELECT title, status FROM jobs WHERE id=?", (job_id,)) == \
            {"title": "Python Developer", "status": "open"}


def test_candidates_only_withdraw_their_own_and_closed_jobs_reject_applications():
    with TestClient(app) as boss, TestClient(app) as one, TestClient(app) as two:
        _company(boss)
        job_id = _post_job(boss)
        draft = _post_job(boss, "Secret Draft", status="draft")
        _, rid = _candidate_with_resume(one)
        _, rid2 = _candidate_with_resume(two)
        _apply(one, job_id, rid)
        app_id = db.one("SELECT id FROM applications WHERE job_id=?", (job_id,))["id"]
        assert _apply(two, job_id, rid).headers["location"] == f"/openings/{job_id}"      # someone else's resume
        assert two.post(f"/openings/applications/{app_id}/withdraw").status_code == 404
        assert "Secret Draft" not in two.get("/openings").text
        assert two.get(f"/openings/{draft}").status_code == 404
        boss.post(f"/employer/jobs/{job_id}/status", data={"status": "closed"})
        assert _apply(two, job_id, rid2).headers["location"] == "/openings"
        one.post(f"/openings/applications/{app_id}/withdraw")
        assert not db.one("SELECT 1 AS x FROM applications WHERE id=?", (app_id,))


def test_deleting_an_employer_removes_its_data():
    with TestClient(app) as boss, TestClient(app) as cand:
        user, org = _company(boss)
        job_id = _post_job(boss)
        _, rid = _candidate_with_resume(cand)
        _apply(cand, job_id, rid)
        app_id = db.one("SELECT id FROM applications WHERE job_id=?", (job_id,))["id"]
        boss.post(f"/employer/applications/{app_id}/decision", data={"decision": "hold", "reason": "Waiting on budget"})
        boss.post("/employer/delete", data={"confirm": "DELETE"})
        for table, column, value in (("users", "id", user["id"]), ("organisations", "id", org["id"]),
                                     ("jobs", "id", job_id), ("applications", "id", app_id),
                                     ("decisions", "application_id", app_id)):
            assert not db.one(f"SELECT 1 AS x FROM {table} WHERE {column}=?", (value,)), table


def test_csv_cells_cannot_become_formulas():
    from portal.employer import _cell
    assert _cell("=HYPERLINK(1)") == "'=HYPERLINK(1)" and _cell("@x") == "'@x" and _cell("Riya") == "Riya"
