"""Notices sent by the TalentForge Team (admins) to everyone, to all candidates, to all employers or to one user.

A broadcast is stored once (not copied per user). Whoever signed up after it was sent does not see it, and each
user's read state lives in admin_message_reads.
"""
from __future__ import annotations

from app import db

SENDER = "TalentForge Team"
AUDIENCES = {"all": "Everyone", "candidates": "All candidates", "employers": "All employers", "user": "One user"}
_VISIBLE = ("((m.audience='user' AND m.recipient_id=?) OR "
            "(m.audience<>'user' AND m.created_at>=? AND (m.audience='all' OR m.audience=?)))")


def _args(user: dict) -> tuple:
    return (user["id"], user.get("created_at") or "", user["role"] + "s")


def inbox(user: dict) -> list[dict]:
    """Messages for this user, newest first; `new` is true until the notifications page has been opened."""
    rows = db.rows(
        "SELECT m.id, m.title, m.body, m.created_at, m.audience, "
        "CASE WHEN r.id IS NULL THEN 1 ELSE 0 END AS is_new "
        "FROM admin_messages m LEFT JOIN admin_message_reads r ON r.message_id=m.id AND r.user_id=? "
        f"WHERE {_VISIBLE} ORDER BY m.id DESC LIMIT 100", (user["id"],) + _args(user))
    for r in rows:
        r["new"] = bool(r["is_new"])
    return rows


def unread_count(user: dict) -> int:
    r = db.one("SELECT COUNT(*) AS n FROM admin_messages m "
               "WHERE NOT EXISTS (SELECT 1 FROM admin_message_reads r WHERE r.message_id=m.id AND r.user_id=?) "
               f"AND {_VISIBLE}", (user["id"],) + _args(user))
    return int(r["n"]) if r else 0


def mark_read(user: dict, ids: list[int]) -> None:
    for mid in ids:
        if not db.one("SELECT 1 AS x FROM admin_message_reads WHERE user_id=? AND message_id=?", (user["id"], mid)):
            db.run("INSERT INTO admin_message_reads(user_id, message_id, read_at) VALUES (?,?,?)",
                   (user["id"], mid, db.now()))


# ------------------------------------------------------------------ admin side
def recipients(audience: str, recipient_id: int | None = None) -> int:
    if audience == "user":
        return 1 if recipient_id else 0
    where = {"all": "role IN ('candidate','employer')", "candidates": "role='candidate'",
             "employers": "role='employer'"}[audience]
    r = db.one(f"SELECT COUNT(*) AS n FROM users WHERE {where}")
    return int(r["n"]) if r else 0


def send(sender_id: int, audience: str, title: str, body: str, recipient_id: int | None = None) -> int:
    if audience not in AUDIENCES:
        raise ValueError("unknown audience")
    if audience == "user" and not recipient_id:
        raise ValueError("choose a user")
    mid = db.run("INSERT INTO admin_messages(sender_id, audience, recipient_id, title, body, created_at) "
                 "VALUES (?,?,?,?,?,?)",
                 (sender_id, audience, recipient_id if audience == "user" else None, title.strip()[:120],
                  body.strip()[:2000], db.now()))
    return mid


def history(limit: int = 100) -> list[dict]:
    rows = db.rows(
        "SELECT m.id, m.audience, m.recipient_id, m.title, m.body, m.created_at, u.email AS to_email, u.name AS to_name, "
        "(SELECT COUNT(*) FROM admin_message_reads r WHERE r.message_id=m.id) AS n_read "
        "FROM admin_messages m LEFT JOIN users u ON u.id=m.recipient_id ORDER BY m.id DESC LIMIT ?", (limit,))
    for r in rows:
        r["label"] = AUDIENCES.get(r["audience"], r["audience"])
        r["reach"] = recipients(r["audience"], r["recipient_id"]) if r["audience"] != "user" else (1 if r["to_email"] else 0)
    return rows


def delete(message_id: int) -> None:
    db.run("DELETE FROM admin_message_reads WHERE message_id=?", (message_id,))
    db.run("DELETE FROM admin_messages WHERE id=?", (message_id,))


def for_user(user_id: int, limit: int = 20) -> list[dict]:
    return db.rows("SELECT id, title, created_at FROM admin_messages WHERE audience='user' AND recipient_id=? "
                   "ORDER BY id DESC LIMIT ?", (user_id, limit))
