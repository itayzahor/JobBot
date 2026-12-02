"""Runs the full pipeline: scrape -> filter by years of experience -> store new jobs.

Self-throttles to roughly every config.SCRAPE_INTERVAL_HOURS when not forced, so it's cheap to
invoke frequently (e.g. every 15 min via Task Scheduler) without actually scraping every time.

The CLI entry point (--log-to-file, --force) lives in the thin pipeline.py shim at the project
root, not here - see that file for why it stays at the root.
"""

import queue
import threading
from datetime import datetime, timezone

import pandas as pd

from jobbot import config, db, dedup, scrape_state
from jobbot.filters import filter_job
from jobbot.scraper import scrape_batches

_SITE_LABELS = {"linkedin": "LinkedIn", "indeed": "Indeed"}


def _text(value) -> str:
    """A scraped text field as a plain string. Missing values come back from pandas as NaN (a
    float), not None - and NaN is truthy, so `row.get(...) or ""` doesn't catch it. A job with no
    company name crashed every run on `.lower()` for 18 days before this existed."""
    return value if isinstance(value, str) else ""


def run(force: bool = False, hours_old: int | None = None) -> None:
    if not force:
        elapsed = scrape_state.hours_since_last_scrape()
        if elapsed is not None and elapsed < config.SCRAPE_INTERVAL_HOURS:
            print(f"Only {elapsed:.1f}h since last scrape (need {config.SCRAPE_INTERVAL_HOURS}h) - skipping")
            return

    # hours_old is an explicit override for a one-off wider scrape (e.g. manually pulling in more
    # ground-truth examples to label) - takes precedence over the normal auto-computed window. None
    # (the normal case) falls back to elapsed time since the last scrape, which itself falls back to
    # config.HOURS_OLD inside scrape_batches if no prior scrape was recorded. Widening to actual elapsed
    # time (rather than always using the fixed default) means a gap - computer asleep/off - doesn't
    # silently miss everything posted during it.
    # The gap-widening is capped at config.MAX_JOB_AGE_DAYS, though: after a long absence, postings
    # older than that aren't wanted anyway, and an uncapped window just means a slower scrape
    # full of stale jobs.
    if hours_old is not None:
        hours_old_override = hours_old
    else:
        elapsed = scrape_state.hours_since_last_scrape()
        hours_old_override = None if elapsed is None else min(elapsed, config.MAX_JOB_AGE_DAYS * 24)
    try:
        conn = db.get_connection()
        # The URL check can't see the same job under another URL (the other site, a double
        # posting, a repost, or another search term's copy from earlier in this run). So every new
        # job is also compared by content with every job already in the DB (dedup.py) - before
        # Gemini, so a copy costs no call. Jobs inserted during this run join the list as they go,
        # which is what dedups across batches: LinkedIn is scraped first, so when a job is on both
        # sites the Indeed copy is the one hidden.
        earlier = [_dedup_job(r) for r in db.get_dedup_candidates(conn)]
        counts = {"inserted": 0, "rejected": 0, "dupe": 0, "copy": 0, "error": 0}
        _scrape_and_process(conn, hours_old_override, earlier, counts)
        _finish_run(conn, counts)
    finally:
        scrape_state.clear_progress()


def _scrape_and_process(conn, hours_old_override, earlier: list[dedup.Job], counts: dict) -> None:
    """Scrape in a background thread and filter/save each (site, term) batch as it arrives, so
    jobs reach the dashboard while later terms are still being scraped, and Gemini calls overlap
    the wait for LinkedIn instead of all running after it. The DB connection stays on this thread.
    """
    batches: queue.Queue = queue.Queue()
    done = object()
    failure: list[BaseException] = []

    def show_search(site: str, number: int, of: int) -> None:
        scrape_state.set_progress(f"{_SITE_LABELS.get(site, site)} {number}/{of}")

    def scrape() -> None:
        try:
            for batch in scrape_batches(hours_old_override, on_search=show_search):
                batches.put(batch)
            scrape_state.set_progress("Filtering the last jobs…")
        except BaseException as e:  # re-raised below, so the run isn't recorded as a success
            failure.append(e)
        finally:
            batches.put(done)

    threading.Thread(target=scrape, name="scraper", daemon=True).start()

    while (item := batches.get()) is not done:
        _step, _total, site, term, df = item
        before = counts["inserted"]
        for _, row in df.iterrows():
            # One malformed row must never sink the whole run: a crash here skips the
            # set_last_scrape_time() below, so every later run silently retries (and re-crashes on)
            # an ever-widening window - exactly what happened with the missing-company bug.
            try:
                counts[_process_row(conn, row, earlier)] += 1
            except Exception as e:
                counts["error"] += 1
                print(f"  skipped {row.get('job_url')}: {type(e).__name__}: {e}")
        print(f"  '{term}' on {site}: {counts['inserted'] - before} new on the dashboard")

    if failure:
        raise failure[0]


def _finish_run(conn, counts: dict) -> None:
    expired = db.expire_old_new_jobs(conn, config.MAX_JOB_AGE_DAYS)
    cleaned_up = db.cleanup_old_rows(conn)
    # Resume files go with their job rows (resume/job_resumes.py). Never fatal for the scrape.
    try:
        from jobbot.resume import job_resumes

        removed = job_resumes.cleanup(conn)
        if any(removed.values()):
            print(f"Resume cleanup: {removed}")
    except Exception as e:
        print(f"[warning] resume cleanup failed: {type(e).__name__}: {e}")
    conn.close()
    scrape_state.set_last_scrape_time(datetime.now(timezone.utc))
    print(
        f"Pipeline done: {counts['inserted']} new jobs inserted, "
        f"{counts['rejected']} skipped (too much experience required), "
        f"{counts['dupe']} skipped (already in DB), "
        f"{counts['copy']} hidden (copy of a job from the last {dedup.COPY_WINDOW_DAYS} days), "
        f"{counts['error']} skipped (error), "
        f"{expired} new jobs expired (older than {config.MAX_JOB_AGE_DAYS}d), "
        f"{cleaned_up} stale rows cleaned up (new/deleted/rejected @7d, applied/closed @90d)"
    )

    # The Gmail agent rides on the same schedule. Imported here, not at the top, so the frequent
    # throttled no-op runs above never pay for loading LangGraph; and a Gmail failure (expired
    # login, network) must never look like a failed scrape.
    scrape_state.set_progress("Checking email…")
    try:
        from jobbot import gmail_agent

        gmail_agent.run()
    except Exception as e:
        print(f"Gmail agent failed: {type(e).__name__}: {e}")

    # After the Gmail agent, so an email that arrived this run counts as news
    conn = db.get_connection()
    closed = db.close_stale_applications(conn)
    conn.close()
    if closed:
        print(f"{closed} applications/processes closed (no news in {db.STALE_DAYS} days)")


def _dedup_job(row) -> dedup.Job:
    return dedup.Job(row["id"], row["title"] or "", row["company"] or "", row["description"] or "",
                     datetime.strptime(row["first_seen"], "%Y-%m-%d %H:%M:%S"), row["status"],
                     row["site"] or "", row["location"] or "")


def _process_row(conn, row, earlier: list[dedup.Job]) -> str:
    """Dedup, classify and store one scraped row. Returns which counter it lands in:
    "inserted", "rejected", "dupe" or "copy"."""
    url = row.get("job_url")

    # Check dedup BEFORE classifying, not just before inserting - otherwise a job already
    # in the DB gets re-run through Gemini every time it reappears in a scrape (Indeed's
    # window overlaps runs a lot more than LinkedIn's, so this matters more than it used to).
    if db.job_exists(conn, db.hash_url(url)):
        return "dupe"

    title = _text(row.get("title"))
    description = _text(row.get("description"))
    location = _text(row.get("location"))
    company = _text(row.get("company"))

    # Same job under another URL? A copy from the last few days is stored hidden (status
    # 'rejected', so its URL is remembered) without a Gemini call; an older look-alike of a job
    # the user acted on is classified as usual but carries a note (similar_to) on New.
    # first_seen is UTC, like SQLite's datetime('now') that fills the column.
    me = dedup.Job(db.hash_url(url), title, company, description,
                   datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0), "", _text(row.get("site")), location)
    verdict = dedup.check(me, earlier)
    if verdict and verdict.action == "hide":
        m = verdict.match
        copy = {"title": title, "company": company or None, "location": location or None, "url": url,
                "description": description, "site": row.get("site"),
                "reason": f"Copy of: {m.title} @ {m.company} ({m.status}, first seen {m.first_seen:%Y-%m-%d})"}
        if not db.insert_job(conn, copy, status="rejected"):
            return "dupe"
        me.status = "rejected"
        earlier.append(me)
        return "copy"

    # verbose=False (default): skips Gemini's reason text, the one part of the call with
    # real added latency/output-token cost - reason is qa/ tooling only, not shown in
    # production, so `reason` is intentionally left out of the job dict below (stored NULL).
    min_years, decision, _reason = filter_job(title, description, location=location)

    # date_posted: the real posting date from LinkedIn/Indeed when JobSpy could extract one
    # (a plain datetime.date - stored as its ISO string, "YYYY-MM-DD"). Missing shows up as
    # NaN (pandas), not None, so pd.isna() is required to detect it. The dashboard falls back
    # to first_seen (when we found it) when this is absent.
    date_posted = row.get("date_posted")
    date_posted = None if pd.isna(date_posted) else str(date_posted)

    job = {
        "title": title,
        "company": company or None,
        "location": location or None,
        "url": url,
        "description": description,
        "min_years": min_years,
        "decision": decision,
        "site": row.get("site"),
        "date_posted": date_posted,
        "similar_to": verdict.match.id if verdict else None,
    }
    # Insert regardless of decision so dedup covers rejected jobs too - otherwise the same
    # still-posted "no" job gets re-classified (and re-billed against Gemini) every run.
    # 'rejected' (auto-screened) is distinct from 'deleted' (user clicked Delete on the
    # dashboard) so /deleted only ever shows jobs the user actually chose to reject.
    status = "rejected" if decision == "no" else "new"
    if not db.insert_job(conn, job, status=status):
        return "dupe"
    me.status = status
    earlier.append(me)
    return "rejected" if decision == "no" else "inserted"
