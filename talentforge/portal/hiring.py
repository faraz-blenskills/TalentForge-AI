"""Hiring data: organisations, postings, applications, and matching a shared resume against a job."""
from __future__ import annotations

import json
import re

from app import db
from app.matching import match_job, rank_candidates
from app.parsing import _find_skills, _parse_education, _parse_experience
from app.taxonomy import SKILLS

from .resume_struct import normalize, to_text

STATUS_LABELS = {"applied": "Applied", "shortlisted": "Shortlisted", "on_hold": "On hold", "rejected": "Not selected"}
DECISIONS = {"shortlist": "shortlisted", "hold": "on_hold", "reject": "rejected"}

_ALIAS = {a.lower(): canon for canon, (_, aliases) in SKILLS.items() for a in [canon, *aliases]}


# ----------------------------------------------------------------------------- skills
def parse_skill_weights(text: str, default_weight: int = 2) -> tuple[dict[str, int], list[str]]:
    """"python:3, sql" -> ({"python": 3, "sql": 2}, [names that are not in the catalogue])."""
    out: dict[str, int] = {}
    unknown: list[str] = []
    for tok in re.split(r"[,\n;]+", text or ""):
        tok = tok.strip()
        if not tok:
            continue
        w = default_weight
        if ":" in tok:
            tok, ws = tok.rsplit(":", 1)
            try:
                w = max(1, min(3, int(ws.strip())))
            except ValueError:
                pass
        canon = _ALIAS.get(tok.strip().lower())
        if canon:
            out[canon] = w
        else:
            unknown.append(tok.strip())
    return out, unknown


def skills_to_text(req: dict[str, int]) -> str:
    return ", ".join(f"{k}:{v}" for k, v in req.items())


def extract_skills(text: str) -> list[str]:
    return [s["name"] for s in _find_skills(text)]


# ----------------------------------------------------------------------------- resume -> matching profile
def profile_from_resume(data: dict, fallback_name: str = "") -> tuple[dict, str]:
    """Turn the portal's structured resume into the profile the matching engine reads, plus its plain text.
    Name and contact details are kept for display only; the engine does not score them."""
    d = normalize(data)
    text = to_text(d)
    body = to_text({**d, "basics": {**d["basics"], "name": "", "email": "", "phone": "", "location": "", "links": []}})
    dates = [f"{e['role']} {e['start']} - {e['end'] or 'present'}" for e in d["experience"] if e["start"]]
    years, _ = _parse_experience(dates or [e["role"] for e in d["experience"]], body)
    edu_lines = [", ".join(x for x in (e["degree"], e["institution"], e["year"]) if x) for e in d["education"]]
    education, level, cs_related = _parse_education(edu_lines)
    profile = {
        "name": d["basics"]["name"] or fallback_name,
        "email": d["basics"]["email"],
        "skills": _find_skills(body),
        "education": education,
        "highest_degree_level": level,
        "cs_related": cs_related,
        "experience_years": years,
        "projects": [p["name"] for p in d["projects"] if p["name"]],
        "certifications": d["certifications"],
    }
    return profile, text


# ----------------------------------------------------------------------------- organisations + jobs
def get_org(owner_id: int) -> dict | None:
    return db.one("SELECT * FROM organisations WHERE owner_id=?", (owner_id,))


def save_org(owner_id: int, name: str, industry: str, size: str, website: str) -> None:
    vals = (name.strip()[:120], industry.strip()[:80], size.strip()[:40], website.strip()[:200])
    org = get_org(owner_id)
    if org:
        db.run("UPDATE organisations SET name=?, industry=?, size=?, website=? WHERE id=?", vals + (org["id"],))
    else:
        db.run("INSERT INTO organisations(name, industry, size, website, owner_id) VALUES (?,?,?,?,?)",
               vals + (owner_id,))


def _job(row: dict) -> dict:
    return {**row, "required": json.loads(row["required_json"]), "preferred": json.loads(row["preferred_json"])}


def org_jobs(org_id: int) -> list[dict]:
    return db.rows(
        "SELECT j.*, (SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id) AS n_apps, "
        "(SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id AND a.status='applied') AS n_new, "
        "(SELECT COUNT(*) FROM applications a WHERE a.job_id=j.id AND a.status='shortlisted') AS n_short "
        "FROM jobs j WHERE j.org_id=? ORDER BY j.created_at DESC, j.id DESC", (org_id,))


def get_org_job(org_id: int, job_id: int) -> dict | None:
    r = db.one("SELECT * FROM jobs WHERE id=? AND org_id=?", (job_id, org_id))
    return _job(r) if r else None


def save_job(org_id: int, job_id: int | None, title: str, description: str, location: str, job_type: str,
             required: dict[str, int], preferred: list[str], min_years: float, status: str) -> int:
    vals = (title[:160], description[:12000], location[:120], job_type, json.dumps(required),
            json.dumps(preferred), min_years, status)
    if job_id:
        db.run("UPDATE jobs SET title=?, description=?, location=?, job_type=?, required_json=?, preferred_json=?, "
               "min_years=?, status=? WHERE id=? AND org_id=?", vals + (job_id, org_id))
        return job_id
    return db.run("INSERT INTO jobs(title, description, location, job_type, required_json, preferred_json, "
                  "min_years, status, org_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)", vals + (org_id, db.now()))


# postings of a suspended employer are hidden from candidates until the account is reactivated
_ACTIVE_OWNER = "o.owner_id NOT IN (SELECT id FROM users WHERE suspended=1)"


def open_jobs() -> list[dict]:
    return [_job(r) for r in db.rows(
        "SELECT j.*, o.name AS org_name FROM jobs j JOIN organisations o ON o.id=j.org_id "
        "WHERE j.status='open' AND " + _ACTIVE_OWNER + " ORDER BY j.created_at DESC, j.id DESC LIMIT 100")]


def get_open_job(job_id: int) -> dict | None:
    r = db.one("SELECT j.*, o.name AS org_name, o.industry, o.website FROM jobs j "
               "JOIN organisations o ON o.id=j.org_id WHERE j.id=? AND j.status='open' AND " + _ACTIVE_OWNER, (job_id,))
    return _job(r) if r else None


# ----------------------------------------------------------------------------- notifications
# A notification is simply an open posting. Nothing is copied per user, so accounts created after a job was
# posted see it too, and closing a job removes it for everyone.
def _open_ids() -> set[int]:
    return {r["id"] for r in db.rows("SELECT j.id FROM jobs j JOIN organisations o ON o.id=j.org_id "
                                     "WHERE j.status='open' AND " + _ACTIVE_OWNER)}


def _seen_ids(user_id: int) -> set[int]:
    row = db.one("SELECT seen_jobs_json FROM users WHERE id=?", (user_id,))
    return set(json.loads(row["seen_jobs_json"] or "[]")) if row else set()


def unread_count(user_id: int) -> int:
    return len(_open_ids() - _seen_ids(user_id))


def notifications(user_id: int) -> list[dict]:
    seen = _seen_ids(user_id)
    return [{**j, "new": j["id"] not in seen} for j in open_jobs()]


def mark_seen(user_id: int, job_ids: set[int] | None = None) -> None:
    """Mark the given postings (default: every open one) as read."""
    seen = _seen_ids(user_id)
    wanted = _open_ids() if job_ids is None else job_ids
    if not wanted <= seen:
        db.run("UPDATE users SET seen_jobs_json=? WHERE id=?", (json.dumps(sorted(seen | wanted)), user_id))


# ----------------------------------------------------------------------------- applications
def has_applied(job_id: int, candidate_id: int) -> bool:
    return bool(db.one("SELECT 1 AS x FROM applications WHERE job_id=? AND candidate_id=?", (job_id, candidate_id)))


def apply(job: dict, candidate: dict, resume: dict) -> int:
    """Store a copy of the chosen resume with the application, so later edits do not change what was sent."""
    profile, text = profile_from_resume(resume["data"], candidate["name"])
    m = match_job(profile, text, job)
    return db.run(
        "INSERT INTO applications(job_id, candidate_id, status, match_score, match_json, applied_at, resume_id, "
        "resume_json) VALUES (?,?,?,?,?,?,?,?)",
        (job["id"], candidate["id"], "applied", m["score"], json.dumps(m, default=str), db.now(), resume["id"],
         json.dumps(resume["data"])))


def candidate_applications(candidate_id: int) -> list[dict]:
    """What a candidate may see: status, and feedback only when the employer chose to share it.
    The employer's private reason is never selected here."""
    items = db.rows(
        "SELECT a.id, a.job_id, a.status, a.applied_at, j.title, j.location, o.name AS org_name, "
        "d.feedback, d.share_feedback FROM applications a JOIN jobs j ON j.id=a.job_id "
        "JOIN organisations o ON o.id=j.org_id "
        "LEFT JOIN decisions d ON d.id=(SELECT MAX(id) FROM decisions WHERE application_id=a.id) "
        "WHERE a.candidate_id=? ORDER BY a.applied_at DESC, a.id DESC", (candidate_id,))
    for i in items:
        i["label"] = STATUS_LABELS.get(i["status"], i["status"])
        if not (i["status"] == "rejected" and i["share_feedback"]):
            i["feedback"] = ""
    return items


def withdraw(application_id: int, candidate_id: int) -> bool:
    if not db.one("SELECT 1 AS x FROM applications WHERE id=? AND candidate_id=?", (application_id, candidate_id)):
        return False
    db.run("DELETE FROM decisions WHERE application_id=?", (application_id,))
    db.run("DELETE FROM applications WHERE id=? AND candidate_id=?", (application_id, candidate_id))
    return True


def job_applicants(job_id: int) -> list[dict]:
    out = []
    for r in db.rows(
        "SELECT a.id AS application_id, a.candidate_id, a.status, a.applied_at, a.resume_json, u.name AS account_name, "
        "u.email AS account_email FROM applications a JOIN users u ON u.id=a.candidate_id WHERE a.job_id=?",
            (job_id,)):
        data = normalize(json.loads(r["resume_json"] or "{}"))
        profile, text = profile_from_resume(data, r["account_name"])
        profile["email"] = profile["email"] or r["account_email"]
        out.append({"application_id": r["application_id"], "candidate_id": r["candidate_id"], "status": r["status"],
                    "applied_at": r["applied_at"], "data": data, "profile": profile, "resume_text": text})
    return out


def ranked(job: dict) -> list[dict]:
    return rank_candidates(job, job_applicants(job["id"]))


def application_for_org(org_id: int, application_id: int) -> dict | None:
    return db.one("SELECT a.id, a.job_id, a.status, a.applied_at FROM applications a JOIN jobs j ON j.id=a.job_id "
                  "WHERE a.id=? AND j.org_id=?", (application_id, org_id))


def decisions(application_id: int) -> list[dict]:
    return db.rows("SELECT d.*, u.name AS decider FROM decisions d JOIN users u ON u.id=d.decided_by "
                   "WHERE d.application_id=? ORDER BY d.id DESC", (application_id,))


def record_decision(application_id: int, decision: str, reason: str, ai_recommendation: str, feedback: str,
                    share: bool, decided_by: int) -> None:
    db.run("INSERT INTO decisions(application_id, decision, reason, ai_recommendation, feedback, share_feedback, "
           "decided_by, decided_at) VALUES (?,?,?,?,?,?,?,?)",
           (application_id, decision, reason[:1000], ai_recommendation, feedback, 1 if share else 0, decided_by,
            db.now()))
    db.run("UPDATE applications SET status=? WHERE id=?", (DECISIONS[decision], application_id))


def purge_messages(user_id: int) -> None:
    db.run("DELETE FROM admin_message_reads WHERE user_id=?", (user_id,))
    db.run("DELETE FROM admin_messages WHERE audience='user' AND recipient_id=?", (user_id,))


def delete_candidate(uid: int) -> None:
    """Remove a job seeker and everything that belongs to them."""
    purge_messages(uid)
    for sql in ("DELETE FROM job_results WHERE user_id=?",
                "DELETE FROM agent_runs WHERE agent_id IN (SELECT id FROM job_agents WHERE user_id=?)",
                "DELETE FROM job_agents WHERE user_id=?", "DELETE FROM resumes WHERE user_id=?",
                "DELETE FROM decisions WHERE application_id IN (SELECT id FROM applications WHERE candidate_id=?)",
                "DELETE FROM applications WHERE candidate_id=?", "DELETE FROM candidate_profiles WHERE user_id=?",
                "DELETE FROM users WHERE id=?"):
        db.run(sql, (uid,))


def delete_employer(owner_id: int) -> None:
    purge_messages(owner_id)
    jobs = "SELECT j.id FROM jobs j JOIN organisations o ON o.id=j.org_id WHERE o.owner_id=?"
    for sql in (f"DELETE FROM decisions WHERE application_id IN (SELECT id FROM applications WHERE job_id IN ({jobs}))",
                f"DELETE FROM applications WHERE job_id IN ({jobs})",
                "DELETE FROM jobs WHERE org_id IN (SELECT id FROM organisations WHERE owner_id=?)",
                "DELETE FROM decisions WHERE decided_by=?",
                "DELETE FROM organisations WHERE owner_id=?",
                "DELETE FROM users WHERE id=?"):
        db.run(sql, (owner_id,))
