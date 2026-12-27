"""Skill gaps: which skills the jobs the user applies to ask for and the user lacks, ranked.

The tailoring agent's draft already marks each requirement have / partial / missing, and names the
learnable skills behind each gap (`gaps`, tailor.Requirement). When the job is marked applied
(db.mark_applied - the one function every apply path uses), those names are copied here, because the
draft itself is deleted with the job row (retention). Undoing an Apply removes them again.

- `skill_gaps`: one row per (application, skill). Never auto-deleted. No company or title in it.
- `skills`: what the user decided about a skill (STATUSES). No row = not decided yet.

Nothing here changes a resume: a skill appears on one only once the user adds it to the skill pool,
and from then on it counts as "have" here too.
"""

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_gaps (
    job_id TEXT NOT NULL,
    skill TEXT NOT NULL COLLATE NOCASE,
    must_have INTEGER NOT NULL,
    match TEXT NOT NULL,
    added TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (job_id, skill)
);
CREATE TABLE IF NOT EXISTS skills (
    name TEXT PRIMARY KEY COLLATE NOCASE,
    status TEXT NOT NULL
);
"""
STATUSES = {"learn": "To learn", "learning": "Learning", "have": "Have it", "ignore": "Ignore"}
# Names counted as one skill (user, 2026-12-07: learning one cloud covers most of the others).
CLOUD = "Cloud (AWS / GCP / Azure)"
MERGED = {name: CLOUD for name in (
    "aws", "amazon web services", "gcp", "google cloud", "google cloud platform", "azure", "microsoft azure",
    "cloud", "cloud platforms", "cloud computing")}
COURSEWORK_GROUP = "Relevant Coursework"  # a course isn't practical experience - doesn't close a gap
MAX_KNOWN_NAMES = 400  # names shown to the model so it reuses them


def points(must_have: bool, match: str) -> float:
    """A missing must-have counts 3, a missing nice-to-have 1, a partial match half of that."""
    return (3 if must_have else 1) * (1 if match == "missing" else 0.5)


def record(conn: sqlite3.Connection, job_id: str, requirements: list[dict], added: str | None = None) -> int:
    """Store one application's gaps, replacing any stored before. A skill named by several
    requirements counts once, at its highest points. Returns how many skills were stored."""
    known = {name.lower(): name for (name,) in conn.execute("SELECT DISTINCT skill FROM skill_gaps")}
    best = {}
    for r in requirements:
        if r.get("match") not in ("partial", "missing"):
            continue
        for raw in r.get("gaps") or []:
            name = " ".join(str(raw).split())
            name = MERGED.get(name.lower(), name)
            if not name:
                continue
            row = (known.get(name.lower(), name), bool(r.get("must_have")), r["match"])
            if name.lower() not in best or points(*row[1:]) > points(*best[name.lower()][1:]):
                best[name.lower()] = row
    conn.execute("DELETE FROM skill_gaps WHERE job_id = ?", (job_id,))
    conn.executemany(
        "INSERT INTO skill_gaps (job_id, skill, must_have, match, added) VALUES (?, ?, ?, ?, COALESCE(?, datetime('now')))",
        [(job_id, name, int(must), match, added) for name, must, match in best.values()],
    )
    conn.commit()
    return len(best)


def record_application(conn: sqlite3.Connection, job_id: str) -> None:
    """Called on every Apply: store the gaps the job's AI draft found (none without a draft)."""
    from jobbot.resume import job_resumes  # lazy: the resume package imports db, which calls this

    if draft := job_resumes.load_draft(job_id):
        record(conn, job_id, draft.get("requirements", []))


def forget_application(conn: sqlite3.Connection, job_id: str) -> None:
    """Called when an Apply is undone."""
    conn.execute("DELETE FROM skill_gaps WHERE job_id = ?", (job_id,))
    conn.commit()


def set_status(conn: sqlite3.Connection, name: str, status: str) -> None:
    """Save the user's decision about a skill; anything not in STATUSES clears it."""
    if status in STATUSES:
        conn.execute("INSERT INTO skills (name, status) VALUES (?, ?) "
                     "ON CONFLICT (name) DO UPDATE SET status = excluded.status", (name, status))
    else:
        conn.execute("DELETE FROM skills WHERE name = ?", (name,))
    conn.commit()


def _pool_names(skill_pool: list[dict]) -> set[str]:
    """Lowercased skills the user already claims on resumes (courses don't count)."""
    return {i.lower() for g in skill_pool if g["group"] != COURSEWORK_GROUP for i in g["items"]}


def known_names(conn: sqlite3.Connection, skill_pool: list[dict] = ()) -> list[str]:
    """Names already in use - the model reuses them so counts add up. Ones the user decided about
    first, then the most common; skills in the pool are left out (they're not gaps)."""
    pool = _pool_names(skill_pool)
    names = [row[0] for row in conn.execute(
        "SELECT g.skill FROM skill_gaps g LEFT JOIN skills s ON s.name = g.skill "
        "GROUP BY g.skill ORDER BY MAX(s.name IS NOT NULL) DESC, COUNT(*) DESC, g.skill")]
    return [n for n in names if n.lower() not in pool][:MAX_KNOWN_NAMES]


def ranking(conn: sqlite3.Connection, skill_pool: list[dict] = ()) -> list[dict]:
    """Every skill, highest points first: {name, points, jobs, missing, must, partial, status,
    in_pool}. `must` = applications where it's a missing must-have. A skill in the resume's skill
    pool is "have" whatever was chosen - the user claims it already."""
    pool = _pool_names(skill_pool)
    chosen = {name.lower(): status for name, status in conn.execute("SELECT name, status FROM skills")}
    out = {}
    for name, must, match in conn.execute("SELECT skill, must_have, match FROM skill_gaps"):
        key = name.lower()
        s = out.setdefault(key, {"name": name, "points": 0, "jobs": 0, "missing": 0, "must": 0, "partial": 0,
                                 "in_pool": key in pool,
                                 "status": "have" if key in pool else chosen.get(key, "")})
        s["points"] += points(bool(must), match)
        s["jobs"] += 1
        s["missing" if match == "missing" else "partial"] += 1
        s["must"] += bool(must) and match == "missing"
    return sorted(out.values(), key=lambda s: (-s["points"], -s["jobs"], s["name"].lower()))
