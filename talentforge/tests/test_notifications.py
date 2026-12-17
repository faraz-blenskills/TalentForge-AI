"""Job-post notifications for candidates."""
from test_hiring import _company, _post_job, _register          # sets up the isolated test database

from fastapi.testclient import TestClient

from portal import hiring
from portal.main import app


def test_every_candidate_old_or_new_is_notified_of_open_posts():
    with TestClient(app) as boss, TestClient(app) as early, TestClient(app) as late:
        _company(boss)
        first = _register(early)
        hiring.mark_seen(first["id"])                               # ignore jobs left over from other tests
        job_id = _post_job(boss, "Notify Me Engineer")
        draft = _post_job(boss, "Hidden Draft Role", status="draft")
        assert hiring.unread_count(first["id"]) == 1
        assert 'class="badge">1<' in early.get("/dashboard").text

        second = _register(late)                                    # signed up after the job was posted
        assert any(j["id"] == job_id and j["new"] for j in hiring.notifications(second["id"]))

        page = early.get("/notifications").text
        assert "Notify Me Engineer" in page and "Hidden Draft Role" not in page
        assert hiring.unread_count(first["id"]) == 0 and 'class="badge"' not in early.get("/dashboard").text
        assert hiring.unread_count(second["id"]) > 0                # reading is per person

        boss.post("/employer/jobs/save", data={"job_id": draft, "title": "Hidden Draft Role",
                                               "required": "python", "status": "open"})
        assert hiring.unread_count(first["id"]) == 1                # published later: notified then

        boss.post(f"/employer/jobs/{job_id}/status", data={"status": "closed"})
        assert "Notify Me Engineer" not in late.get("/notifications").text
        emp_page = boss.get("/notifications")            # employers get notices from the admin, never job posts
        assert emp_page.status_code == 200 and "New job posts" not in emp_page.text


def test_opening_a_job_marks_only_that_notification_read():
    with TestClient(app) as boss, TestClient(app) as cand:
        _company(boss)
        user = _register(cand)
        hiring.mark_seen(user["id"])
        one, _two = _post_job(boss, "Role One"), _post_job(boss, "Role Two")
        cand.get(f"/openings/{one}")
        assert hiring.unread_count(user["id"]) == 1
