"""Employer side: company profile, job postings, ranked applicants, human decisions and the shortlist."""
from __future__ import annotations

import csv
import io

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import db, llm
from app.matching import identity_blind_check, match_job, recommendation, scrub_identity
from app.taxonomy import SKILLS

from . import hiring
from .web import flash, render, require_employer

router = APIRouter(prefix="/employer")
JOB_TYPES = ["Full-time", "Part-time", "Internship", "Contract"]


def _go(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _org(user: dict) -> tuple[dict | None, RedirectResponse | None]:
    org = hiring.get_org(user["id"])
    return org, (None if org else _go("/employer/setup"))


def _job(org: dict, job_id: int) -> dict:
    job = hiring.get_org_job(org["id"], job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return job


def _label(profile: dict, application_id: int, blind: bool) -> str:
    return f"Candidate #{application_id}" if blind else (profile.get("name") or f"Candidate #{application_id}")


# --------------------------------------------------------------------------- company
@router.get("/setup", response_class=HTMLResponse)
def setup_form(request: Request, user: dict = Depends(require_employer)):
    return render(request, "e_setup.html", org=hiring.get_org(user["id"]))


@router.post("/setup")
def setup_save(request: Request, name: str = Form(""), industry: str = Form(""), size: str = Form(""),
               website: str = Form(""), user: dict = Depends(require_employer)):
    if not name.strip():
        flash(request, "Company name is required.", "error")
        return _go("/employer/setup")
    hiring.save_org(user["id"], name, industry, size, website)
    db.audit(user["id"], "org_saved", f"user:{user['id']}", name)
    return _go("/employer")


@router.post("/delete")
def delete_account(request: Request, confirm: str = Form(""), user: dict = Depends(require_employer)):
    if confirm.strip().upper() != "DELETE":
        flash(request, "Type DELETE to confirm.", "error")
        return _go("/employer/setup")
    hiring.delete_employer(user["id"])
    db.audit(None, "account_deleted", f"user:{user['id']}", "employer requested deletion")
    request.session.clear()
    flash(request, "Your company account, postings and the applications to them have been deleted.", "ok")
    return _go("/")


# --------------------------------------------------------------------------- dashboard + postings
@router.get("", response_class=HTMLResponse)
def dashboard(request: Request, user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    if redirect:
        return redirect
    jobs = hiring.org_jobs(org["id"])
    stats = {"open": sum(1 for j in jobs if j["status"] == "open"), "apps": sum(j["n_apps"] for j in jobs),
             "pending": sum(j["n_new"] for j in jobs), "short": sum(j["n_short"] for j in jobs)}
    return render(request, "e_dashboard.html", org=org, jobs=jobs, stats=stats)


def _form_ctx(job: dict | None, form: dict | None = None, notice: str = "") -> dict:
    j, f = job or {}, form or {}
    return {
        "job": job, "notice": notice, "job_types": JOB_TYPES, "all_skills": sorted(SKILLS),
        "title": f.get("title", j.get("title", "")),
        "description": f.get("description", j.get("description", "")),
        "location": f.get("location", j.get("location", "")),
        "job_type": f.get("job_type", j.get("job_type", "Full-time")),
        "required_text": f.get("required", hiring.skills_to_text(j.get("required", {}))),
        "preferred_text": f.get("preferred", ", ".join(j.get("preferred", []))),
        "min_years": f.get("min_years", j.get("min_years", 0)),
        "status": f.get("status", j.get("status", "open")),
    }


@router.get("/jobs/new", response_class=HTMLResponse)
def job_new(request: Request, user: dict = Depends(require_employer)):
    _, redirect = _org(user)
    return redirect or render(request, "e_job_form.html", **_form_ctx(None))


@router.get("/jobs/{job_id}/edit", response_class=HTMLResponse)
def job_edit(job_id: int, request: Request, user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    return redirect or render(request, "e_job_form.html", **_form_ctx(_job(org, job_id)))


@router.post("/jobs/save")
def job_save(request: Request, job_id: str = Form(""), action: str = Form("save"), title: str = Form(""),
             description: str = Form(""), location: str = Form(""), job_type: str = Form("Full-time"),
             required: str = Form(""), preferred: str = Form(""), min_years: str = Form("0"),
             status: str = Form("open"), user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    if redirect:
        return redirect
    existing = _job(org, int(job_id)) if job_id.isdigit() else None
    form = dict(title=title, description=description, location=location, job_type=job_type, required=required,
                preferred=preferred, min_years=min_years, status=status)

    if action == "extract":
        found = hiring.extract_skills(f"{title}\n{description}")
        merged, _ = hiring.parse_skill_weights(required)
        for s in found:
            merged.setdefault(s, 2)
        form["required"] = hiring.skills_to_text(merged)
        note = f"Found {len(found)} skill(s) in the description. Check the weights (1 to 3) before saving."
        return render(request, "e_job_form.html", **_form_ctx(existing, form, note))

    req, unknown_r = hiring.parse_skill_weights(required)
    pref, unknown_p = hiring.parse_skill_weights(preferred, 1)
    errors = []
    if not title.strip():
        errors.append("Job title is required.")
    if not req:
        errors.append("Add at least one required skill from the catalogue (for example python:3, sql:2).")
    if errors:
        for e in errors:
            flash(request, e, "error")
        return render(request, "e_job_form.html", **_form_ctx(existing, form))
    if unknown_r + unknown_p:
        flash(request, "Not in the skill catalogue, so ignored: " + ", ".join(unknown_r + unknown_p), "warn")
    try:
        years = max(0.0, min(float(min_years or 0), 20.0))
    except ValueError:
        years = 0.0
    jid = hiring.save_job(org["id"], existing["id"] if existing else None, title.strip(), description.strip(),
                          location.strip(), job_type if job_type in JOB_TYPES else "Full-time", req, list(pref), years,
                          status if status in ("draft", "open", "closed") else "open")
    db.audit(user["id"], "job_updated" if existing else "job_created", f"job:{jid}", title)
    flash(request, "Job saved.", "ok")
    return _go(f"/employer/jobs/{jid}")


# --------------------------------------------------------------------------- applicants
@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def applicants(job_id: int, request: Request, user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    if redirect:
        return redirect
    job = _job(org, job_id)
    blind = request.query_params.get("blind") == "1"
    status = request.query_params.get("status", "")
    everyone = hiring.ranked(job)
    check = identity_blind_check(job, everyone) if everyone else {"identical": True, "n": 0}
    rows = [{**r, "label": _label(r["profile"], r["application_id"], blind)}
            for r in everyone if not status or r["status"] == status]
    db.audit(user["id"], "ranking_viewed", f"job:{job_id}", f"{len(everyone)} candidates, blind={blind}")
    return render(request, "e_candidates.html", job=job, rows=rows, blind=blind, check=check, total=len(everyone),
                  status_filter=status, labels=hiring.STATUS_LABELS)


@router.post("/jobs/{job_id}/status")
def job_status(job_id: int, request: Request, status: str = Form(...), user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    if redirect:
        return redirect
    _job(org, job_id)
    if status not in ("open", "closed"):
        raise HTTPException(400, "Invalid status")
    db.run("UPDATE jobs SET status=? WHERE id=? AND org_id=?", (status, job_id, org["id"]))
    db.audit(user["id"], f"job_{status}", f"job:{job_id}")
    return _go(f"/employer/jobs/{job_id}")


def _application(org: dict, app_id: int) -> tuple[dict, dict, dict]:
    """(application row, job, applicant) - only for applications to this company's own jobs."""
    a = hiring.application_for_org(org["id"], app_id)
    if not a:
        raise HTTPException(404, "Application not found")
    job = _job(org, a["job_id"])
    cand = next(c for c in hiring.job_applicants(job["id"]) if c["application_id"] == app_id)
    return a, job, cand


def _blinded(cand: dict, match: dict) -> tuple[dict, dict]:
    """Strip identity from everything the review page shows: contact details, institutions and evidence lines."""
    def clean(text: str) -> str:
        return scrub_identity(text or "", cand["profile"]).strip()

    d = cand["data"]
    data = {
        **d,
        "basics": {"name": "", "headline": clean(d["basics"]["headline"]), "email": "", "phone": "",
                   "location": "", "links": []},
        "summary": clean(d["summary"]),
        "extras": [],
        "certifications": [c for c in (clean(c) for c in d["certifications"]) if c],
        "education": [{**e, "institution": "", "details": ""} for e in d["education"]],
        "experience": [{**e, "bullets": [clean(b) for b in e["bullets"]]} for e in d["experience"]],
        "projects": [{**p, "name": clean(p["name"]), "description": clean(p["description"]),
                      "bullets": [clean(b) for b in p["bullets"]]} for p in d["projects"]],
    }
    m = {**match, **{k: [{**i, "evidence": clean(i.get("evidence", ""))} for i in match[k]]
                     for k in ("matched", "partial")}}
    return data, m


@router.get("/applications/{app_id}", response_class=HTMLResponse)
def candidate_detail(app_id: int, request: Request, user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    if redirect:
        return redirect
    a, job, cand = _application(org, app_id)
    blind = request.query_params.get("blind") == "1"
    m = match_job(cand["profile"], cand["resume_text"], job)
    narrative, source = llm.narrate("candidate", {
        "job": job["title"], "score": m["score"], "recommendation": m["recommendation"],
        "matched": [i["skill"] for i in m["matched"]], "missing": [i["skill"] for i in m["missing"]]})
    data, m = _blinded(cand, m) if blind else (cand["data"], m)
    db.audit(user["id"], "application_viewed", f"application:{app_id}", f"blind={blind}")
    return render(request, "e_candidate.html", job=job, application=a, m=m, d=data, blind=blind,
                  label=_label(cand["profile"], app_id, blind), email="" if blind else cand["profile"]["email"],
                  years=cand["profile"]["experience_years"], narrative=narrative, source=source,
                  history=hiring.decisions(app_id), labels=hiring.STATUS_LABELS)


@router.post("/applications/{app_id}/decision")
def decide(app_id: int, request: Request, decision: str = Form(...), reason: str = Form(""),
           share_feedback: str = Form(""), blind: str = Form(""), user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    if redirect:
        return redirect
    _, job, cand = _application(org, app_id)
    if decision not in hiring.DECISIONS:
        raise HTTPException(400, "Invalid decision")
    query = "?blind=1" if blind else ""
    if len(reason.strip()) < 5:
        flash(request, "A reason is required (at least a short sentence).", "error")
        return _go(f"/employer/applications/{app_id}{query}")
    m = match_job(cand["profile"], cand["resume_text"], job)
    feedback = ""
    if decision == "reject":
        feedback, _ = llm.narrate("feedback", {"job": job["title"], "score": m["score"],
                                               "missing": [i["skill"] for i in m["missing"]]})
    hiring.record_decision(app_id, decision, reason.strip(), recommendation(m["score"]), feedback,
                           bool(share_feedback), user["id"])
    db.audit(user["id"], f"decision_{decision}", f"application:{app_id}",
             f"ai={recommendation(m['score'])} score={m['score']} reason={reason.strip()[:120]}")
    flash(request, f"Decision recorded: {hiring.STATUS_LABELS[hiring.DECISIONS[decision]]}.", "ok")
    return _go(f"/employer/jobs/{job['id']}{query}")


# --------------------------------------------------------------------------- shortlist
def _shortlist(job: dict) -> list[dict]:
    out = []
    for r in hiring.ranked(job):
        if r["status"] != "shortlisted":
            continue
        history = hiring.decisions(r["application_id"])
        last = history[0] if history else {}
        out.append({**r, "reason": last.get("reason", ""), "decided_at": last.get("decided_at", "")})
    return out


@router.get("/jobs/{job_id}/shortlist", response_class=HTMLResponse)
def shortlist(job_id: int, request: Request, user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    if redirect:
        return redirect
    job = _job(org, job_id)
    return render(request, "e_shortlist.html", job=job, items=_shortlist(job))


def _cell(value) -> str:
    """Stop spreadsheet programs from running applicant-supplied text as a formula."""
    s = str(value)
    return "'" + s if s.startswith(("=", "+", "-", "@", "\t", "\r")) else s


@router.get("/jobs/{job_id}/shortlist.csv")
def shortlist_csv(job_id: int, request: Request, user: dict = Depends(require_employer)):
    org, redirect = _org(user)
    if redirect:
        return redirect
    job = _job(org, job_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["rank", "name", "email", "match_score", "ai_recommendation", "decision_reason", "decided_at"])
    for r in _shortlist(job):
        w.writerow([_cell(v) for v in (r["rank"], r["profile"]["name"], r["profile"]["email"], r["match"]["score"],
                                       r["match"]["recommendation"], r["reason"], r["decided_at"])])
    db.audit(user["id"], "shortlist_exported", f"job:{job_id}")
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="shortlist-job-{job_id}.csv"'})
