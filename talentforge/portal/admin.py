"""Admin console: separate sign-in, plus live dashboards of everything in the database.

Everything on these pages is read from the database on every request, so a new sign-up, job, application or
decision shows up the next time the page loads (and the pages refresh themselves while open).
Admin accounts cannot be created from the sign-up form; the demo admin is created by `ensure_admin()`.
"""
from __future__ import annotations

import csv
import io
import os
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import db
from app.security import hash_password, verify_password

from . import hiring, messages
from .web import NeedLogin, current_user, flash, render

router = APIRouter(prefix="/admin")

# Demo credentials requested for the project demo. Override both with ADMIN_EMAIL / ADMIN_PASSWORD
# (environment variables) for any real deployment.
DEMO_ADMIN_EMAIL = "yashjagtap9616@gmail.com"
DEMO_ADMIN_PASSWORD = "Yash@2026"
DEMO_ADMIN_NAME = "Yash Jagtap"

_ATTEMPTS: dict[str, list[float]] = {}


def _go(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _throttled(key: str, limit: int = 8, window: float = 600.0) -> bool:
    now = time.time()
    hits = [t for t in _ATTEMPTS.get(key, []) if now - t < window]
    _ATTEMPTS[key] = hits
    return len(hits) >= limit


def _record_failure(key: str) -> None:
    _ATTEMPTS.setdefault(key, []).append(time.time())


def ensure_admin() -> int | None:
    """Create the demo admin if missing (and keep its password in step with the configured one).
    An existing candidate/employer account with the same email is never converted."""
    email = os.environ.get("ADMIN_EMAIL", DEMO_ADMIN_EMAIL).strip().lower()
    password = os.environ.get("ADMIN_PASSWORD", DEMO_ADMIN_PASSWORD)
    u = db.one("SELECT id, role, password_hash FROM users WHERE email=?", (email,))
    if not u:
        ts = db.now()
        uid = db.run("INSERT INTO users(email, name, password_hash, role, consent_at, created_at) "
                     "VALUES (?,?,?,?,?,?)", (email, DEMO_ADMIN_NAME, hash_password(password), "admin", ts, ts))
        db.audit(uid, "admin_created", f"user:{uid}", "admin account created")
        return uid
    if u["role"] != "admin":
        return None
    if not verify_password(password, u["password_hash"]):
        db.run("UPDATE users SET password_hash=? WHERE id=?", (hash_password(password), u["id"]))
    return u["id"]


def require_admin(request: Request) -> dict:
    u = current_user(request)
    if not u:
        raise NeedLogin("/admin")
    if u["role"] != "admin":
        raise HTTPException(403, "This page is for administrators.")
    return u


# --------------------------------------------------------------------------- sign-in
@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    u = current_user(request)
    if u and u["role"] == "admin":
        return _go("/admin")
    return render(request, "admin_login.html")


@router.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...)):
    ip = request.client.host if request.client else "unknown"
    email = email.strip().lower()
    key = f"{ip}|{email}"
    if _throttled(key):
        flash(request, "Too many attempts. Please wait a few minutes and try again.", "error")
        return _go("/admin/login")
    ensure_admin()
    u = db.one("SELECT * FROM users WHERE email=? AND role='admin'", (email,))
    if not u or not verify_password(password, u["password_hash"]):
        _record_failure(key)
        flash(request, "Incorrect admin email or password.", "error")
        return _go("/admin/login")
    request.session.clear()
    request.session["uid"] = u["id"]
    db.audit(u["id"], "admin_login", f"user:{u['id']}")
    return _go("/admin")


# --------------------------------------------------------------------------- data
def _count(sql: str, args: tuple = ()) -> int:
    r = db.one(sql, args)
    return int(next(iter(r.values())) or 0) if r else 0


def _by(sql: str) -> dict[str, int]:
    return {str(r["k"]): int(r["n"]) for r in db.rows(sql)}


def _days(n: int) -> list[str]:
    today = datetime.now(timezone.utc).date()
    return [(today - timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]


def _method(password_hash: str) -> str:
    return "Google / email code" if password_hash == "!external" else "Password"


def candidates() -> list[dict]:
    rows = db.rows(
        "SELECT u.id, u.email, u.name, u.created_at, u.password_hash, u.suspended, "
        "(SELECT COUNT(*) FROM resumes r WHERE r.user_id=u.id) AS n_resumes, "
        "(SELECT MAX(r.score) FROM resumes r WHERE r.user_id=u.id) AS best_score, "
        "(SELECT COUNT(*) FROM applications a WHERE a.candidate_id=u.id) AS n_apps, "
        "(SELECT COUNT(*) FROM job_agents g WHERE g.user_id=u.id) AS n_agents, "
        "(SELECT MAX(e.created_at) FROM audit_events e WHERE e.actor_id=u.id AND e.action='login') AS last_login "
        "FROM users u WHERE u.role='candidate' ORDER BY u.id DESC LIMIT 2000")
    for r in rows:
        r["method"] = _method(r.pop("password_hash"))
        r["best_score"] = round(r["best_score"]) if r["best_score"] is not None else None
    return rows


def employers() -> list[dict]:
    rows = db.rows(
        "SELECT u.id, u.email, u.name, u.created_at, u.password_hash, u.suspended, o.name AS org_name, o.industry, o.size, "
        "(SELECT COUNT(*) FROM jobs j WHERE j.org_id=o.id) AS n_jobs, "
        "(SELECT COUNT(*) FROM jobs j WHERE j.org_id=o.id AND j.status='open') AS n_open, "
        "(SELECT COUNT(*) FROM applications a JOIN jobs j ON j.id=a.job_id WHERE j.org_id=o.id) AS n_apps, "
        "(SELECT COUNT(*) FROM decisions d JOIN applications a ON a.id=d.application_id "
        " JOIN jobs j ON j.id=a.job_id WHERE j.org_id=o.id) AS n_decisions, "
        "(SELECT MAX(e.created_at) FROM audit_events e WHERE e.actor_id=u.id AND e.action='login') AS last_login "
        "FROM users u LEFT JOIN organisations o ON o.owner_id=u.id WHERE u.role='employer' "
        "ORDER BY u.id DESC LIMIT 2000")
    for r in rows:
        r["method"] = _method(r.pop("password_hash"))
    return rows


def line_chart(points: list[tuple[str, float | None]], w: int = 600, h: int = 190) -> dict:
    """Pre-computed SVG geometry for a 0-100 line chart. Days without data leave a gap in the line."""
    left, right, top, bottom = 34, 12, 12, 26
    n = max(len(points) - 1, 1)
    xs = [left + (w - left - right) * i / n for i in range(len(points))]

    def y(v: float) -> float:
        return round(top + (h - top - bottom) * (1 - max(0.0, min(100.0, v)) / 100), 1)

    segs, cur, dots = [], [], []
    for x, (label, v) in zip(xs, points):
        if v is None:
            if cur:
                segs.append(cur)
            cur = []
            continue
        cur.append(f"{round(x, 1)},{y(v)}")
        dots.append({"x": round(x, 1), "y": y(v), "label": label, "v": round(v)})
    if cur:
        segs.append(cur)
    step = max(1, len(points) // 7)
    return {"w": w, "h": h, "segs": [" ".join(sg) for sg in segs if len(sg) > 1], "dots": dots,
            "grid": [{"y": y(v), "label": v} for v in (0, 25, 50, 75, 100)], "left": left, "right": w - right,
            "xl": [{"x": round(xs[i], 1), "label": points[i][0]} for i in range(0, len(points), step)]}


def score_trend(days: int = 30) -> dict:
    day_list = _days(days)
    buckets: dict[str, list[float]] = {d: [] for d in day_list}
    for r in db.rows("SELECT score, created_at FROM resumes"):
        d = (r["created_at"] or "")[:10]
        if d in buckets:
            buckets[d].append(float(r["score"] or 0))
    pts = [(d[5:], (sum(v) / len(v)) if v else None) for d, v in buckets.items()]
    made = sum(len(v) for v in buckets.values())
    return {"chart": line_chart(pts), "made": made, "days": days}


def summary() -> dict:
    users = db.rows("SELECT id, email, name, role, created_at FROM users ORDER BY id")
    roles = {"candidate": 0, "employer": 0, "admin": 0}
    for u in users:
        roles[u["role"]] = roles.get(u["role"], 0) + 1

    days = _days(14)
    series = {d: {"candidate": 0, "employer": 0} for d in days}
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    new7 = {"candidate": 0, "employer": 0}
    for u in users:
        if u["role"] in new7 and (u["created_at"] or "") >= week_ago:
            new7[u["role"]] += 1
        d = (u["created_at"] or "")[:10]
        if d in series and u["role"] in series[d]:
            series[d][u["role"]] += 1
    peak = max([1] + [v["candidate"] + v["employer"] for v in series.values()])
    chart = [{"day": d, "label": d[5:], "c": v["candidate"], "e": v["employer"],
              "ch": round(100 * v["candidate"] / peak, 1), "eh": round(100 * v["employer"] / peak, 1)}
             for d, v in series.items()]

    jobs_by = _by("SELECT status AS k, COUNT(*) AS n FROM jobs GROUP BY status")
    apps_by = _by("SELECT status AS k, COUNT(*) AS n FROM applications GROUP BY status")
    dec_by = _by("SELECT decision AS k, COUNT(*) AS n FROM decisions GROUP BY decision")
    scores = [float(r["score"] or 0) for r in db.rows("SELECT score FROM resumes")]
    buckets = [("0-39", 0), ("40-59", 0), ("60-79", 0), ("80-100", 0)]
    counts = [0, 0, 0, 0]
    for s in scores:
        counts[0 if s < 40 else 1 if s < 60 else 2 if s < 80 else 3] += 1
    top_scores = max(counts + [1])
    resume_dist = [{"label": b[0], "n": counts[i], "pct": round(100 * counts[i] / top_scores)}
                   for i, b in enumerate(buckets)]

    total_apps = sum(apps_by.values())
    funnel = [("Applied", total_apps),
              ("Decided by a human", _count("SELECT COUNT(DISTINCT application_id) FROM decisions")),
              ("Shortlisted", apps_by.get("shortlisted", 0))]

    return {
        "roles": roles, "total_users": len(users), "new7": new7, "chart": chart,
        "jobs": jobs_by, "n_jobs": sum(jobs_by.values()),
        "apps": apps_by, "n_apps": total_apps, "decisions": dec_by, "n_decisions": sum(dec_by.values()),
        "n_resumes": len(scores), "avg_score": round(sum(scores) / len(scores)) if scores else 0,
        "resume_dist": resume_dist,
        "n_agents": _count("SELECT COUNT(*) FROM job_agents"),
        "n_active_agents": _count("SELECT COUNT(*) FROM job_agents WHERE active=1"),
        "n_found": _count("SELECT COUNT(*) FROM job_results"),
        "n_orgs": _count("SELECT COUNT(*) FROM organisations"),
        "funnel": funnel,
        "recent_users": [u for u in reversed(users) if u["role"] != "admin"][:8],
        "top_jobs": db.rows(
            "SELECT j.id, j.title, j.status, o.name AS org_name, "
            "(SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id) AS n_apps "
            "FROM jobs j JOIN organisations o ON o.id=j.org_id ORDER BY n_apps DESC, j.id DESC LIMIT 6"),
        "activity": db.rows(
            "SELECT e.created_at, e.action, e.detail, u.email AS actor FROM audit_events e "
            "LEFT JOIN users u ON u.id=e.actor_id ORDER BY e.id DESC LIMIT 8"),
        "trend": score_trend(),
        "n_suspended": _count("SELECT COUNT(*) FROM users WHERE suspended=1"),
        "now": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
    }


# --------------------------------------------------------------------------- pages
@router.get("", response_class=HTMLResponse)
def dashboard(request: Request, user: dict = Depends(require_admin)):
    return render(request, "admin_dashboard.html", s=summary())


@router.get("/candidates", response_class=HTMLResponse)
def candidates_page(request: Request, user: dict = Depends(require_admin)):
    rows = candidates()
    return render(request, "admin_candidates.html", rows=rows, total=len(rows),
                  with_resume=sum(1 for r in rows if r["n_resumes"]),
                  applied=sum(1 for r in rows if r["n_apps"]), now=datetime.now(timezone.utc).strftime("%H:%M:%S UTC"))


@router.get("/employers", response_class=HTMLResponse)
def employers_page(request: Request, user: dict = Depends(require_admin)):
    rows = employers()
    return render(request, "admin_employers.html", rows=rows, total=len(rows),
                  with_company=sum(1 for r in rows if r["org_name"]),
                  n_hiring=sum(1 for r in rows if r["n_open"]), now=datetime.now(timezone.utc).strftime("%H:%M:%S UTC"))


@router.get("/activity", response_class=HTMLResponse)
def activity_page(request: Request, user: dict = Depends(require_admin)):
    events = db.rows("SELECT e.created_at, e.action, e.ref, e.detail, u.email AS actor FROM audit_events e "
                     "LEFT JOIN users u ON u.id=e.actor_id ORDER BY e.id DESC LIMIT 300")
    return render(request, "admin_activity.html", events=events, now=datetime.now(timezone.utc).strftime("%H:%M:%S UTC"))


def _safe_cell(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s       # no spreadsheet formula injection


def _csv(name: str, header: list[str], keys: list[str], rows: list[dict]) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([_safe_cell(r.get(k)) for k in keys])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


@router.get("/candidates.csv")
def candidates_csv(user: dict = Depends(require_admin)):
    return _csv("candidates", ["ID", "Name", "Email", "Joined", "Sign-in", "Resumes", "Best score", "Applications",
                               "Job agents", "Last login"],
                ["id", "name", "email", "created_at", "method", "n_resumes", "best_score", "n_apps", "n_agents",
                 "last_login"], candidates())


@router.get("/employers.csv")
def employers_csv(user: dict = Depends(require_admin)):
    return _csv("employers", ["ID", "Name", "Email", "Joined", "Sign-in", "Company", "Industry", "Size", "Jobs",
                              "Open jobs", "Applicants", "Decisions", "Last login"],
                ["id", "name", "email", "created_at", "method", "org_name", "industry", "size", "n_jobs", "n_open",
                 "n_apps", "n_decisions", "last_login"], employers())


# --------------------------------------------------------------------------- one user
def _get_user(user_id: int) -> dict:
    u = db.one("SELECT id, email, name, role, created_at, consent_at, password_hash, suspended, suspended_at "
               "FROM users WHERE id=?", (user_id,))
    if not u or u["role"] == "admin":
        raise HTTPException(404, "User not found")
    u["method"] = _method(u.pop("password_hash"))
    return u


@router.get("/users/{user_id}", response_class=HTMLResponse)
def user_profile(user_id: int, request: Request, user: dict = Depends(require_admin)):
    u = _get_user(user_id)
    last = db.one("SELECT MAX(created_at) AS t FROM audit_events WHERE actor_id=? AND action='login'", (user_id,))
    ctx: dict = {"u": u, "last_login": last["t"] if last else None, "sent": messages.for_user(user_id),
                 "events": db.rows("SELECT created_at, action, detail FROM audit_events WHERE actor_id=? "
                                   "ORDER BY id DESC LIMIT 15", (user_id,))}
    if u["role"] == "candidate":
        resumes = db.rows("SELECT id, title, source, is_default, job_title, job_company, score, created_at, updated_at "
                          "FROM resumes WHERE user_id=? ORDER BY created_at, id", (user_id,))
        ctx["resumes"] = list(reversed(resumes))
        ctx["chart"] = line_chart([((r["created_at"] or "")[5:10], float(r["score"] or 0)) for r in resumes]) if resumes else None
        ctx["apps"] = db.rows(
            "SELECT a.id, a.status, a.match_score, a.applied_at, j.title, o.name AS org_name FROM applications a "
            "JOIN jobs j ON j.id=a.job_id JOIN organisations o ON o.id=j.org_id WHERE a.candidate_id=? "
            "ORDER BY a.id DESC", (user_id,))
        ctx["agents"] = db.rows("SELECT name, query, level, active, last_run_at, created_at FROM job_agents "
                                "WHERE user_id=? ORDER BY id DESC", (user_id,))
    else:
        org = hiring.get_org(user_id)
        ctx["org"] = org
        ctx["jobs"] = db.rows(
            "SELECT j.id, j.title, j.status, j.location, j.job_type, j.created_at, "
            "(SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id) AS n_apps, "
            "(SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id AND a.status='shortlisted') AS n_short "
            "FROM jobs j WHERE j.org_id=? ORDER BY j.id DESC", (org["id"],)) if org else []
    return render(request, "admin_user.html", **ctx)


@router.post("/users/{user_id}/suspend")
def suspend(user_id: int, request: Request, action: str = Form("suspend"), user: dict = Depends(require_admin)):
    u = _get_user(user_id)
    on = action != "activate"
    db.run("UPDATE users SET suspended=?, suspended_at=? WHERE id=?", (1 if on else 0, db.now() if on else None, user_id))
    db.audit(user["id"], "user_suspended" if on else "user_reactivated", f"user:{user_id}", u["email"])
    flash(request, f"{u['name']} has been {'suspended and signed out' if on else 'reactivated'}.", "ok")
    return _go(f"/admin/users/{user_id}")


@router.post("/users/{user_id}/delete")
def delete_user(user_id: int, request: Request, confirm: str = Form(""), user: dict = Depends(require_admin)):
    u = _get_user(user_id)
    if confirm.strip().lower() != u["email"].lower():
        flash(request, "Type the user's exact email address to confirm the deletion.", "error")
        return _go(f"/admin/users/{user_id}")
    (hiring.delete_candidate if u["role"] == "candidate" else hiring.delete_employer)(user_id)
    db.audit(user["id"], "user_deleted", f"user:{user_id}", f"{u['role']} {u['email']}")
    flash(request, f"{u['name']} ({u['email']}) and all their data were deleted.", "ok")
    return _go("/admin/candidates" if u["role"] == "candidate" else "/admin/employers")


# --------------------------------------------------------------------------- messages from the TalentForge Team
@router.get("/messages", response_class=HTMLResponse)
def messages_page(request: Request, user: dict = Depends(require_admin)):
    to = request.query_params.get("to", "")
    target = _get_user(int(to)) if to.isdigit() else None
    people = db.rows("SELECT email, name, role FROM users WHERE role IN ('candidate','employer') ORDER BY email LIMIT 3000")
    return render(request, "admin_messages.html", history=messages.history(), people=people, target=target,
                  audiences=messages.AUDIENCES,
                  counts={a: messages.recipients(a, 1) for a in ("all", "candidates", "employers")},
                  now=datetime.now(timezone.utc).strftime("%H:%M:%S UTC"))


@router.post("/messages/send")
def send_message(request: Request, audience: str = Form("all"), to_email: str = Form(""), title: str = Form(""),
                 body: str = Form(""), user: dict = Depends(require_admin)):
    title, body = title.strip(), body.strip()
    if audience not in messages.AUDIENCES:
        raise HTTPException(400, "Unknown audience")
    if not title or not body:
        flash(request, "Add a title and a message.", "error")
        return _go("/admin/messages")
    rid = None
    if audience == "user":
        t = db.one("SELECT id FROM users WHERE email=? AND role IN ('candidate','employer')", (to_email.strip().lower(),))
        if not t:
            flash(request, "No candidate or employer has that email address.", "error")
            return _go("/admin/messages")
        rid = t["id"]
    n = messages.recipients(audience, rid)
    if not n:
        flash(request, "There is nobody in that audience yet.", "error")
        return _go("/admin/messages")
    messages.send(user["id"], audience, title, body, rid)
    db.audit(user["id"], "message_sent", f"audience:{audience}", f"{title[:80]} ({n} recipient(s))")
    flash(request, f"Sent to {n} recipient(s) as {messages.SENDER}. It appears in their Notifications.", "ok")
    return _go("/admin/messages")


@router.post("/messages/{message_id}/delete")
def delete_message(message_id: int, request: Request, user: dict = Depends(require_admin)):
    messages.delete(message_id)
    db.audit(user["id"], "message_deleted", f"message:{message_id}")
    flash(request, "Message withdrawn. Users no longer see it.", "ok")
    return _go("/admin/messages")
