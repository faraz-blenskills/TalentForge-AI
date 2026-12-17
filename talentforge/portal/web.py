"""Shared web helpers: templates, session user, role guards and flash messages."""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app import db

from . import ai, hiring, messages
from .supa_auth import supa

BASE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


def _fmt_dt(v: str | None) -> str:
    return (v or "")[:16].replace("T", " ")


templates.env.filters["dt"] = _fmt_dt
templates.env.filters["score_class"] = lambda s: "good" if s >= 70 else "mid" if s >= 50 else "low"


class NeedLogin(Exception):
    def __init__(self, next_url: str = "/dashboard"):
        self.next_url = next_url


def current_user(request: Request) -> dict | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    db.ensure_upgraded()
    u = db.one("SELECT id, email, name, role, created_at, suspended FROM users WHERE id=?", (uid,))
    return None if not u or u["suspended"] else u          # a suspended account is signed out everywhere


def home_for(user: dict | None) -> str:
    role = user["role"] if user else ""
    return "/employer" if role == "employer" else "/admin" if role == "admin" else "/dashboard"


def require_account(request: Request) -> dict:
    u = current_user(request)
    if not u:
        raise NeedLogin(str(request.url.path))
    return u


def require_user(request: Request) -> dict:
    """Candidate pages."""
    u = require_account(request)
    if u["role"] != "candidate":
        raise HTTPException(403, "This page is for job-seeker accounts.")
    return u


def require_member(request: Request) -> dict:
    """Candidate or employer (pages every non-admin account may open, such as notifications)."""
    u = require_account(request)
    if u["role"] not in ("candidate", "employer"):
        raise HTTPException(403, "This page is for job-seeker and employer accounts.")
    return u


def require_employer(request: Request) -> dict:
    u = require_account(request)
    if u["role"] != "employer":
        raise HTTPException(403, "This page is for employer accounts.")
    return u


def flash(request: Request, msg: str, kind: str = "info") -> None:
    request.session.setdefault("flash", []).append([kind, msg])


def password_login_allowed() -> bool:
    return os.environ.get("ALLOW_PASSWORD_LOGIN", "1") != "0"


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    ctx.setdefault("user", current_user(request))
    user = ctx["user"]
    ctx["unread"] = 0
    if user and user["role"] in ("candidate", "employer"):
        ctx["unread"] = messages.unread_count(user) + (hiring.unread_count(user["id"]) if user["role"] == "candidate" else 0)
    ctx["flashes"] = request.session.pop("flash", [])
    ctx["llm_on"] = ai.enabled()
    ctx["supa_on"] = supa.enabled
    ctx["allow_password"] = password_login_allowed()
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
