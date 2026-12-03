"""Add a job by hand - one the scraper missed, or one with no posting at all (a relative emailed
it). Shared by the dashboard's "Add a job" form and the MCP server's add_job tool, so both follow
the same rules.

A hand-added job skips the filter (adding it means the user wants it) and lands on New with
reason = db.MANUAL_REASON, which expiry never touches. Duplicates are caught three ways:
- by link: a LinkedIn link is rewritten to the scraper's form, so a later scrape matches it;
- with no link, by company + title (the id is derived from them);
- by content (dedup.py): a copy of a job seen in the last few days is that job, not a new one.
A job already in the DB but hidden (rejected by the filter, deleted, expired) is brought back to New.
"""

import re
import sqlite3
from datetime import datetime, timezone

from jobbot import db, dedup

_LINKEDIN_JOB_ID = re.compile(r"linkedin\.com/.*?(?:jobs/view/(?:[^/?]*-)?|currentJobId=)(\d{6,})")


def normalize_job_url(url: str) -> tuple[str, str]:
    """(url, site) for a job added by hand. A LinkedIn link is rewritten to the exact form the
    scraper stores (https://www.linkedin.com/jobs/view/<id>), whatever page it was copied from
    (search results, a tracking-laden share link), so the same job found by a later scrape is
    recognized as a duplicate instead of showing up twice."""
    m = _LINKEDIN_JOB_ID.search(url)
    if m:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}", "linkedin"
    return url, "indeed" if "indeed." in url.lower() else "manual"


def manual_id(company: str, title: str) -> str:
    """Id for a job with no link: the same company + title always gives the same id."""
    key = " ".join(re.sub(r"\W+", " ", f"{company}|{title}".lower()).split())
    return db.hash_url(f"manual:{key}")


def add_job(conn: sqlite3.Connection, title: str, company: str, url: str = "",
            location: str = "", description: str = "") -> tuple[str, str]:
    """Add a job to New.

    Input: title and company (required), and optionally the posting's link, location and the
    pasted description (the AI resume draft reads it).
    Output: (job_id, result) - result is "ok" (added), "restored" (was hidden, back on New), or
    the status of the job already in the DB ("new", "applied", "process", "closed").
    """
    title, company, url = title.strip(), company.strip(), url.strip()
    if not (title and company):
        raise ValueError("title and company are required")
    if url:
        url, site = normalize_job_url(url)
        job_id = db.hash_url(url)
    else:
        site, job_id = "manual", manual_id(company, title)
    conn.row_factory = sqlite3.Row

    # Same job under another link (or none)? A copy of a job first seen in the last few days is
    # that job. An older look-alike of one the user acted on is added, with the "similar job" note.
    similar_to = None
    if not db.job_exists(conn, job_id):
        me = dedup.Job(job_id, title, company, description.strip(),
                       datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0), "", site, location)
        verdict = dedup.check(me, [dedup.job_from_row(r) for r in db.get_dedup_candidates(conn)])
        if verdict and verdict.action == "hide":
            job_id = verdict.match.id
        elif verdict:
            similar_to = verdict.match.id

    job = {"id": job_id, "url": url or None, "title": title, "company": company,
           "location": location.strip() or None, "description": description.strip() or None,
           "site": site, "decision": "yes", "reason": db.MANUAL_REASON, "similar_to": similar_to}
    if db.insert_job(conn, job):
        return job_id, "ok"
    status = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()["status"]
    if status in ("rejected", "deleted"):
        db.update_status(conn, job_id, "new")
        conn.execute("UPDATE jobs SET reason = ? WHERE id = ?", (db.MANUAL_REASON, job_id))
        conn.commit()
        return job_id, "restored"
    return job_id, status
