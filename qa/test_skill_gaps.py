"""Skill gaps (jobbot.skill_gaps): counted on Apply, removed on Undo, ranked, shown on the Skills tab.
Throwaway DB and resume folder, made-up jobs, no model call.

    venv\\Scripts\\python.exe qa\\test_skill_gaps.py
"""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="jobbot_gaps_test_"))
os.environ["JOBBOT_DB_PATH"] = str(TMP / "jobs.db")  # before importing jobbot - never the real data
os.environ["JOBBOT_RESUME_DIR"] = str(TMP / "resume")
sys.path.insert(0, str(ROOT / "src"))

from jobbot import db, skill_gaps, webapp  # noqa: E402

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def req(match, must, *gaps):
    return {"quote": "q", "match": match, "must_have": must, "evidence": "", "gaps": list(gaps)}


def add_job(conn, n, requirements=None):
    """A made-up job; with `requirements`, also its AI draft."""
    url = f"https://example.com/job/{n}"
    db.insert_job(conn, {"url": url, "title": f"Engineer {n}", "company": f"Acme {n}", "description": "x"})
    job_id = db.hash_url(url)
    if requirements is not None:
        (TMP / "resume/jobs/" / f"{job_id}.draft.json").write_text(
            json.dumps({"requirements": requirements}), encoding="utf-8")
    return job_id


def main():
    (TMP / "resume/jobs").mkdir(parents=True)
    pool = [{"group": "Programming", "items": ["C++"]}, {"group": "Relevant Coursework", "items": ["Machine Learning"]}]
    (TMP / "resume/blocks.json").write_text(json.dumps({"skill_pool": pool}), encoding="utf-8")
    conn = db.get_connection()
    rank = lambda: {s["name"]: s for s in skill_gaps.ranking(conn, pool)}

    one = add_job(conn, 1, [req("missing", True, "Docker"), req("missing", False, "Docker", "Kafka"),
                            req("partial", True, "C++", "Machine Learning"), req("have", True, "Python")])
    two = add_job(conn, 2, [req("missing", False, "docker"), req("partial", False, " Kafka ", "AWS", "Azure"), {"quote": "old draft", "match": "missing", "must_have": True}])
    none = add_job(conn, 3)
    check("nothing is counted before applying", rank() == {})

    for job in (one, two, none):
        db.mark_applied(conn, job)
    r = rank()
    check("one row per skill and application, at its highest points; spelling joined",
          r["Docker"]["points"] == 4 and r["Docker"]["jobs"] == 2 and r["Docker"]["must"] == 1 and "docker" not in r)
    check("partial counts half", r["Kafka"]["points"] == 1.5 and r["Kafka"]["partial"] == 1)
    check("AWS and Azure in one application count once, as cloud",
          r[skill_gaps.CLOUD]["points"] == 0.5 and "AWS" not in r)
    check("what the candidate has isn't a gap", "Python" not in r)
    check("a skill in the pool counts as have - a course doesn't",
          r["C++"]["status"] == "have" and r["Machine Learning"]["status"] == "")
    check("highest points first", skill_gaps.ranking(conn, pool)[0]["name"] == "Docker")
    check("a job with no draft is still applied", conn.execute("SELECT status FROM jobs WHERE id = ?", (none,)).fetchone()[0] == "applied")

    db.mark_applied(conn, one)
    check("applying twice doesn't count twice", rank()["Docker"]["points"] == 4)
    conn.execute("DELETE FROM jobs WHERE id = ?", (two,))
    conn.commit()
    check("counts survive the job row's cleanup", rank()["Docker"]["jobs"] == 2)

    skill_gaps.set_status(conn, "Kafka", "learn")
    check("names for the model: decided ones first, pool skills left out",
          skill_gaps.known_names(conn, pool) == ["Kafka", "Docker", skill_gaps.CLOUD, "Machine Learning"])

    web = webapp.app.test_client()
    page = web.get("/skills").get_data(as_text=True)
    check("the Skills tab lists them", "Docker" in page and "In your skill pool" in page)
    web.post("/skills/status", data={"name": "Docker", "status": "learn"})
    check("a decision is saved", rank()["Docker"]["status"] == "learn")
    web.post("/skills/status", data={"name": "docker", "status": "ignore"})
    check("...changed, whatever the spelling", rank()["Docker"]["status"] == "ignore")
    web.post("/skills/status", data={"name": "Docker", "status": ""})
    check("...and cleared", rank()["Docker"]["status"] == "")
    check("every tab links to Skills", all('href="/skills"' in web.get(p).get_data(as_text=True)
                                           for p in ("/", "/inbox", "/applied", "/processes", "/closed", "/deleted")))

    db.undo_applied(conn, one)
    check("undo removes that application's gaps", rank()["Docker"]["jobs"] == 1 and "C++" not in rank())
    conn.close()

    print(f"\n{'ALL PASSED' if not FAILURES else f'{len(FAILURES)} FAILED'}")
    sys.exit(1 if FAILURES else 0)


main()
