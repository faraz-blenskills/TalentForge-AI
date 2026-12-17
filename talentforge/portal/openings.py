"""Candidate side of hiring: browse employer postings, apply with a chosen resume, withdraw."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import db
from app.matching import match_job

from . import hiring, messages, store
from .web import flash, render, require_member, require_user

router = APIRouter(prefix="/openings")
alerts = APIRouter()


def _go(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _score(resume: dict, job: dict, name: str) -> dict:
    profile, text = hiring.profile_from_resume(resume["data"], name)
    return match_job(profile, text, job)


@alerts.get("/notifications", response_class=HTMLResponse)
def notifications(request: Request, user: dict = Depends(require_member)):
    notices = messages.inbox(user)                    # read the "new" flags before clearing them
    items = hiring.notifications(user["id"]) if user["role"] == "candidate" else []
    messages.mark_read(user, [n["id"] for n in notices if n["new"]])
    if user["role"] == "candidate":
        hiring.mark_seen(user["id"])
    return render(request, "notifications.html", items=items, notices=notices, sender=messages.SENDER)


@router.get("", response_class=HTMLResponse)
def listing(request: Request, user: dict = Depends(require_user)):
    resume = store.default_resume(user["id"])
    applied = {a["job_id"]: a for a in hiring.candidate_applications(user["id"])}
    jobs = hiring.open_jobs()
    profile, text = hiring.profile_from_resume(resume["data"], user["name"]) if resume else (None, "")
    for j in jobs:
        j["score"] = match_job(profile, text, j)["score"] if resume else None
        j["application"] = applied.get(j["id"])
    if resume:
        jobs.sort(key=lambda j: -j["score"])
    return render(request, "openings.html", jobs=jobs, resume=resume)


@router.get("/{job_id}", response_class=HTMLResponse)
def opening(job_id: int, request: Request, user: dict = Depends(require_user)):
    job = hiring.get_open_job(job_id)
    if not job:
        raise HTTPException(404, "This job is no longer open")
    hiring.mark_seen(user["id"], {job_id})
    chosen = request.query_params.get("resume", "")
    resume = (store.get_resume(user["id"], int(chosen)) if chosen.isdigit() else None) \
        or store.default_resume(user["id"])
    return render(request, "opening.html", job=job, resumes=store.list_resumes(user["id"]), resume=resume,
                  m=_score(resume, job, user["name"]) if resume else None,
                  applied=hiring.has_applied(job_id, user["id"]))


@router.post("/{job_id}/apply")
def apply(job_id: int, request: Request, resume_id: str = Form(""), consent: str = Form(""),
          user: dict = Depends(require_user)):
    job = hiring.get_open_job(job_id)
    if not job:
        flash(request, "This job is no longer open.", "error")
        return _go("/openings")
    if hiring.has_applied(job_id, user["id"]):
        flash(request, "You have already applied to this job.", "warn")
        return _go("/applications")
    resume = store.get_resume(user["id"], int(resume_id)) if resume_id.isdigit() else None
    if not resume or not consent:
        flash(request, "Choose a resume and agree to share it with this employer.", "error")
        return _go(f"/openings/{job_id}")
    app_id = hiring.apply(job, user, resume)
    db.audit(user["id"], "applied", f"application:{app_id}", f"job:{job_id} resume:{resume['id']}")
    flash(request, f"Application sent to {job['org_name']}.", "ok")
    return _go("/applications")


@router.post("/applications/{app_id}/withdraw")
def withdraw(app_id: int, request: Request, user: dict = Depends(require_user)):
    if not hiring.withdraw(app_id, user["id"]):
        raise HTTPException(404, "Application not found")
    db.audit(user["id"], "application_withdrawn", f"application:{app_id}")
    flash(request, "Application withdrawn. The employer can no longer see it.", "ok")
    return _go("/applications")
