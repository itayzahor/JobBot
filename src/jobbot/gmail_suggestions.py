"""Turn stored application emails into Inbox cards, and apply a card when the user accepts it.

Pure rules, no AI: the agent (gmail_agent.py) only stores what each email is and which job it's
about. Everything here is computed at display time from the job's *current* status, so a card never
proposes something stale (e.g. you already moved the job by hand).

One card per job (user decision 2026-11-06): all of a job's pending emails are grouped, and the
card proposes a single change based on the latest email that implies a status. Rules, per the
action table in CLAUDE.md ("Planned next: Gmail agent"):
- rejection -> close the application, also one in an interview process (user, 2026-12-01 - it used
  to stay in process with a note, and finished processes piled up); the email is kept as a note
- interview invite / home assignment -> move to process
- confirmation -> mark applied (only if the job isn't already applied or further)
- other_update -> a note only
Ambiguous emails (several of the user's applications fit) act on the oldest application - the one
applied to first - and the note records that it was a guess (decision 4 in CLAUDE.md).
A guess can turn out wrong: an interview or home task arrives for a job a guessed rejection closed.
That job moves to process as usual, and the rejection moves to the guess's other candidate - when
exactly one other is still open; with several, a note says the rejection is unaccounted for.
"""

import json
import re
import sqlite3
from dataclasses import dataclass, field

from jobbot import db

# Types that say where an application stands; other_update / recruiter_outreach don't
_STATUS_TYPES = {"confirmation", "rejection", "interview_invite", "home_assignment"}
_NOTE_LABELS = {
    "rejection": "Rejected",
    "interview_invite": "Interview invite",
    "home_assignment": "Home assignment",
    "other_update": "Update",
}
_LATER_THAN_APPLIED = {"applied", "process", "closed"}


@dataclass
class Card:
    key: str  # stable id for the Accept/Dismiss forms
    emails: list[dict]  # oldest first
    job: dict | None = None  # None for an application not in the DB, or outreach
    action: str = "none"  # mark_applied | to_process | close | add_note | add_job | none
    new_status: str = ""  # for add_job: the status the created job starts in
    via_process: bool = False  # for add_job: it had an interview/home task, then was closed
    notes: list[str] = field(default_factory=list)
    guessed_between: list[dict] = field(default_factory=list)  # ambiguous: every candidate
    # A wrong guess undone: this job was closed by a guessed rejection and now has an interview.
    # reassign_to = the other candidate the rejection really belongs to (closed on Accept).
    reassign_to: dict | None = None
    reassign_notes: list[str] = field(default_factory=list)

    @property
    def latest(self) -> dict:
        return self.emails[-1]

    @property
    def rejected(self) -> bool:
        """The latest status-bearing email is a rejection - the Inbox shows its change in red."""
        types = [e["type"] for e in self.emails if e["type"] in _STATUS_TYPES]
        return bool(types) and types[-1] == "rejection"

    @property
    def visible(self) -> bool:
        """Worth showing: it changes something, or it's outreach the user may want to read."""
        return self.action != "none" or bool(self.notes) or self.latest["type"] == "recruiter_outreach"


def build_cards(conn) -> list[Card]:
    """Every pending Inbox email grouped into cards, newest activity first.

    Input: a DB connection.
    Output: Cards - including invisible no-op ones (confirmations of jobs already applied), which
    the agent auto-resolves so they don't sit in the table forever.
    """
    conn.row_factory = sqlite3.Row
    jobs = _jobs_by_id(conn)
    groups: dict[str, Card] = {}
    for row in db.get_pending_suggestions(conn):
        email = {**dict(row), "job_ids": json.loads(row["job_ids"])}
        key, job, candidates = _card_key(email, jobs)
        if key is None:  # an application made outside JobBot
            key = _outside_card_key(email, groups)
        card = groups.setdefault(key, Card(key=key, emails=[], job=job))
        card.emails.append(email)
        if candidates:
            card.guessed_between = candidates
    cards = list(groups.values())
    for card in cards:
        _decide(card)
        if card.action == "to_process" and card.job and card.job["status"] == "closed":
            _undo_wrong_guess(conn, card, jobs)
    return sorted(cards, key=lambda c: c.latest["received"], reverse=True)


def apply_card(conn, card: Card) -> None:
    """Make the card's change in the DB and mark its emails accepted. Uses the same db.py
    functions as the dashboard and MCP server, so the applied counter stays exact: a job is counted
    once, on the way into 'applied', whichever path gets it there."""
    conn.row_factory = sqlite3.Row
    job_id = card.job["id"] if card.job else None
    status = card.job["status"] if card.job else "new"

    if card.action == "add_job":
        # Emails about one outside application name it differently ("Junior Data Scientist" vs
        # "... | TLV", or not at all) - take the first company and the most specific role
        company = next((e["company"] for e in card.emails if e["company"]), "(unknown company)")
        role = max((e["role"] or "" for e in card.emails), key=len) or "(role not stated)"
        job_id = db.insert_job_from_email(conn, card.emails[0]["email_id"], company, role, _gmail_link(card.latest))
        target = card.new_status
    else:
        target = {"mark_applied": "applied", "to_process": "process", "close": "closed"}.get(card.action)

    if target:
        if status not in _LATER_THAN_APPLIED:
            db.mark_applied(conn, job_id)  # count it - applied outside the dashboard
        if card.via_process:
            db.update_status(conn, job_id, "process")  # sets was_process: Reopen returns it there
        if target != "applied":
            db.update_status(conn, job_id, target)
    if card.notes and job_id:
        _append_notes(conn, job_id, card.notes)
    if card.reassign_to:
        # Only applied/process/closed jobs qualify (_is_open), so the counter already has it
        db.update_status(conn, card.reassign_to["id"], "closed")
        _append_notes(conn, card.reassign_to["id"], card.reassign_notes)
    db.resolve_suggestions(conn, [e["email_id"] for e in card.emails], "accepted")


def _decide(card: Card) -> None:
    """Fill in the card's action, notes and (for add_job) starting status."""
    status_emails = [e for e in card.emails if e["type"] in _STATUS_TYPES]
    decisive = status_emails[-1]["type"] if status_emails else None
    card.notes = [
        f"[{e['received'][:10]}] {_NOTE_LABELS[e['type']]}: {e['evidence']}".strip()
        for e in card.emails if e["type"] in _NOTE_LABELS
    ]
    if card.latest["type"] == "recruiter_outreach":
        card.action, card.notes = "none", []
        return
    if card.job is None:  # applied outside JobBot
        card.action = "add_job"
        # An interview or home task means it became a process; a rejection closes it either way,
        # but a closed process is remembered as one (kept notes, Reopen -> Processes)
        had_process = any(e["type"] in ("interview_invite", "home_assignment") for e in card.emails)
        if decisive == "rejection":
            card.new_status, card.via_process = "closed", had_process
        else:
            card.new_status = "process" if had_process else "applied"
        return

    status = card.job["status"]
    if decisive == "rejection":
        card.action = "none" if status == "closed" else "close"
    elif decisive in ("interview_invite", "home_assignment"):
        card.action = "add_note" if status == "process" else "to_process"
    elif decisive == "confirmation":
        card.action = "none" if status in _LATER_THAN_APPLIED else "mark_applied"
    # Record a guess only when it changes something - a guessed confirmation of a job that's
    # already applied would otherwise surface as a card whose only content is the guess
    if card.guessed_between and card.action in ("close", "to_process", "mark_applied"):
        names = ", ".join(j["title"] for j in card.guessed_between)
        card.notes.append(f"[{card.latest['received'][:10]}] Matched by guess (oldest application) - the email could be about any of: {names}")
    if card.action == "none" and card.notes:
        card.action = "add_note"


def _undo_wrong_guess(conn, card: Card, jobs: dict) -> None:
    """The card moves a closed job to process. If a guessed rejection is what closed it, the guess
    was wrong: the rejection belongs to one of the guess's other candidates. Fill in reassign_to
    when exactly one of them is still open; otherwise just note it on this job."""
    job = card.job
    notes = job["notes"] or ""
    for row in conn.execute(
        "SELECT received, evidence, job_ids FROM email_suggestions "
        "WHERE status = 'accepted' AND type = 'rejection' AND match = 'ambiguous' ORDER BY received DESC"
    ):
        day = row["received"][:10]
        ids = json.loads(row["job_ids"])
        # The guess note marks which candidate the guess picked - the email row doesn't store it
        if job["id"] in ids and f"[{day}] Matched by guess" in notes:
            break
    else:
        return
    others = [jobs[i] for i in ids if i != job["id"] and i in jobs and _is_open(jobs[i])]
    today = card.latest["received"][:10]
    if len(others) == 1:
        card.reassign_to = others[0]
        card.notes.append(f"[{today}] The rejection of {day} was a wrong guess - moved to {others[0]['title']}")
        card.reassign_notes = [
            f"[{day}] Rejected: {row['evidence']}".strip(),
            f"[{today}] Rejection moved here from {job['title']} - an interview for that one showed the guess was wrong",
        ]
    else:
        names = ", ".join(j["title"] for j in others) or "none still open"
        card.notes.append(f"[{today}] The rejection of {day} was a wrong guess - it was about one of: {names}")


def _is_open(job: dict) -> bool:
    """Still waiting on an answer: applied or in process, or closed only for silence."""
    return job["status"] in ("applied", "process") or (
        job["status"] == "closed" and f"{db.AUTO_CLOSED}:" in (job["notes"] or ""))


def _card_key(email: dict, jobs: dict) -> tuple[str, dict | None, list[dict]]:
    """Which card an email belongs to: (key, job or None, ambiguous candidates or [])."""
    if email["type"] == "recruiter_outreach":
        return f"outreach:{email['email_id']}", None, []
    candidates = [jobs[i] for i in email["job_ids"] if i in jobs]
    if email["match"] == "job" and candidates:
        # Duplicate scrapes of one job: act on the copy the user actually engaged with
        job = max(candidates, key=lambda j: j["status"] in _LATER_THAN_APPLIED)
        return f"job:{job['id']}", job, []
    if email["match"] == "ambiguous" and candidates:
        if len({(_norm(j["company"]), _norm(j["title"])) for j in candidates}) == 1:
            # "Ambiguous" between duplicate scrapes of one posting isn't a real guess
            job = max(candidates, key=lambda j: j["status"] in _LATER_THAN_APPLIED)
            return f"job:{job['id']}", job, []
        job = _oldest_open_application(candidates)
        return f"job:{job['id']}", job, candidates
    # not_in_db, or every matched id has since been cleaned up
    return None, None, []


def _outside_card_key(email: dict, groups: dict) -> str:
    """Card for an application made outside JobBot. Emails join an existing card when they're in
    the same Gmail thread, or from the same company with a compatible role - one names it, the
    other doesn't, or one is a longer form of the other ("Junior Data Scientist | TLV"). Without
    this, one outside application split into several cards and accepting each made duplicates."""
    company, role = _norm(email["company"]), _norm(email["role"])
    for key, card in groups.items():
        if not key.startswith("new:"):
            continue
        if any(e["thread_id"] == email["thread_id"] for e in card.emails):
            return key
        card_company = next((_norm(e["company"]) for e in card.emails if e["company"]), "")
        card_role = max((_norm(e["role"]) for e in card.emails), key=len)
        if company and company == card_company and (not role or not card_role or role in card_role or card_role in role):
            return key
    return f"new:{email['email_id']}"


def _oldest_open_application(candidates: list[dict]) -> dict:
    """The application made first, skipping ones already closed - a second rejection from the
    same company is about the next application, not the one already closed. A job closed only for
    silence (db.AUTO_CLOSED) still counts as open: the company never actually answered it."""
    open_ones = [j for j in candidates
                 if j["status"] != "closed" or f"{db.AUTO_CLOSED}:" in (j["notes"] or "")] or candidates
    return min(open_ones, key=lambda j: j["last_changed"] or "")


def _jobs_by_id(conn) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT id, title, company, status, url, notes, COALESCE(status_changed_at, first_seen) AS last_changed FROM jobs"
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def _append_notes(conn, job_id: str, lines: list[str]) -> None:
    row = conn.execute("SELECT notes FROM jobs WHERE id = ?", (job_id,)).fetchone()
    existing = (row["notes"] or "").rstrip()
    new = [line for line in lines if line not in existing]  # accepting twice never duplicates
    if new:
        db.update_notes(conn, job_id, "\n".join(filter(None, [existing, *new])))


def _gmail_link(email: dict) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{email['thread_id']}"


def _norm(s: str | None) -> str:
    return re.sub(r"\W+", " ", (s or "").lower()).strip()
