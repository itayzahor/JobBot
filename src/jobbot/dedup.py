"""Is a newly scraped job one we already have under another URL?

The same real job reaches the DB under several URLs: once per site (LinkedIn and Indeed each give
it their own), and again when an employer posts it twice or reposts it. A URL check can't see any
of that. Neither can a job ID - LinkedIn's ID belongs to one posting, and its guest pages (what
JobSpy scrapes) don't say "Reposted" (checked 2026-12-01). So this compares content: company,
title and description, plus the employer's own requisition number when the posting has one
(about 6% do) - same number means same job, different numbers mean different jobs.

What a match means depends on the time between the two copies (user decision, 2026-12-01):
- earlier copy first seen <= COPY_WINDOW_DAYS ago: the same posting again (LinkedIn vs Indeed
  usually lag by a day or two, double postings are simultaneous) -> hide it, no Gemini call.
- older: may be a genuinely new opening - big companies reuse the same text for the same role
  every month - so it is never hidden. If the user acted on the earlier one (applied, in process,
  closed, deleted), New shows it with a "similar to a job you ..." note instead.

Pure functions only - pipeline.py and qa/dedup_dry_run.py both drive them.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher

COPY_WINDOW_DAYS = 3
DESCRIPTION_THRESHOLD = 0.85
# LinkedIn and Indeed render one posting differently (boilerplate, edited requirement lists) - a
# real pair scored 0.71. With the exact title and company also required, every cross-site pair
# between 0.6 and 0.85 in the history was the same job (dry run, 2026-12-01).
CROSS_SITE_THRESHOLD = 0.6
# Statuses that mean the user saw the earlier copy and did something with it - only those are
# worth a note on an older look-alike.
ACTED_STATUSES = ("applied", "process", "closed", "deleted")

_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)
# Legal/marketing suffixes that differ between how two sites spell one company.
_COMPANY_NOISE = re.compile(
    r"\b(?:ltd|inc|llc|corp|corporation|co|company|technologies|technology|tech|group|israel|"
    r"il|labs?|solutions|systems|software|the)\b"
)
# "Acme Labs, acquired by Globex" is also Globex.
_ACQUIRED_BY = re.compile(r"\bacquired by\s+(.+)$", re.IGNORECASE)
# Requisition numbers: "Req ID: 12345", "Job #R123456", "JR2025271", or a bare 3-6 digit number in
# the title ("Data Engineer - 243878", "QA Engineer (5516)").
_REQ_IN_TEXT = re.compile(
    r"(?i)(?:\breq(?:uisition)?\.?\s*(?:id|#|no\.?|number)?|\bjob\s*(?:id|#|code|number)|"
    r"\bposition\s*(?:id|#|number)|\bref(?:erence)?\s*(?:#|no\.?|number|id))\s*[:#\-]?\s*"
    r"([A-Z]{0,4}[-_]?\d{3,})|\b(JR\d{5,}|R\d{6,})\b"
)
_NUMBER_IN_TITLE = re.compile(r"(?<![\w.])(\d{3,6})(?![\w.])")


def _norm(text: str) -> str:
    return " ".join(_NON_WORD.sub(" ", (text or "").lower()).split())


def company_keys(name: str) -> set[str]:
    """Normalized forms of a company name - several when it says "X, acquired by Y"."""
    names = [name or ""]
    m = _ACQUIRED_BY.search(names[0])
    if m:
        names = [names[0][: m.start()], m.group(1)]
    keys = set()
    for n in names:
        n = (n or "").lower().replace(".fm", " ").replace(".com", " ").replace(".ai", " ai")
        n = _COMPANY_NOISE.sub(" ", _NON_WORD.sub(" ", n))
        key = n.replace(" ", "")
        if key:
            keys.add(key)
    return keys


def companies_match(a: set[str], b: set[str]) -> bool:
    """Same company: equal keys, or one contains the other ("acme" / "acmefm")."""
    for x in a:
        for y in b:
            if x == y or (min(len(x), len(y)) >= 4 and (x in y or y in x)):
                return True
    return False


def req_ids(title: str, description: str) -> set[str]:
    ids = {m.upper().replace("-", "").replace("_", "") for m in _NUMBER_IN_TITLE.findall(title or "")}
    for a, b in _REQ_IN_TEXT.findall(description or ""):
        ids.add((a or b).upper().replace("-", "").replace("_", ""))
    return ids


@dataclass
class Job:
    """What the matcher needs from a job (a DB row or a scraped one), precomputed once."""
    id: str
    title: str
    company: str
    description: str
    first_seen: datetime
    status: str = ""
    site: str = ""
    location: str = ""

    def __post_init__(self):
        self.company_keys = company_keys(self.company)
        self.title_key = _norm(self.title)
        # Words, not characters: difflib's default "autojunk" on a long character string treats
        # common letters as junk and made one real pair score 0.99 one way round and 0.008 the
        # other. Word lists with autojunk off are symmetric, and faster (fewer elements).
        self.description_words = _norm(self.description).split()
        self.req_ids = req_ids(self.title, self.description)


def job_from_row(row) -> Job:
    """A Job from a db.get_dedup_candidates() row."""
    return Job(row["id"], row["title"] or "", row["company"] or "", row["description"] or "",
               datetime.strptime(row["first_seen"], "%Y-%m-%d %H:%M:%S"), row["status"],
               row["site"] or "", row["location"] or "")


def same_job(a: Job, b: Job) -> float | None:
    """Description similarity if `a` and `b` look like the same job, else None. Cheapest checks
    first: almost every pair stops at the company."""
    if not companies_match(a.company_keys, b.company_keys):
        return None
    if a.req_ids and b.req_ids and not (a.req_ids & b.req_ids):
        return None  # both name their requisition, and they differ
    # Exact title (after normalizing case/punctuation). A fuzzy title only ever matched
    # "Software Engineer" with "Sr. Software Engineer" - a different job with the same text.
    if a.title_key != b.title_key:
        return None
    if not a.description_words or not b.description_words:
        return None
    threshold = CROSS_SITE_THRESHOLD if a.site and b.site and a.site != b.site else DESCRIPTION_THRESHOLD
    sm = SequenceMatcher(None, a.description_words, b.description_words, autojunk=False)
    if sm.real_quick_ratio() < threshold or sm.quick_ratio() < threshold:
        return None
    ratio = sm.ratio()
    return ratio if ratio >= threshold else None


@dataclass
class Verdict:
    action: str  # "hide" (a copy - don't show it) | "note" (show, with a note about the earlier one)
    match: Job
    similarity: float
    gap_days: float


def check(new: Job, earlier: list[Job]) -> Verdict | None:
    """Compare a new job with jobs already in the DB. A copy within COPY_WINDOW_DAYS wins over a
    note; among notes, the most recent acted-on job."""
    best_note = None
    for old in earlier:
        if old.id == new.id:
            continue
        sim = same_job(new, old)
        if sim is None:
            continue
        gap = (new.first_seen - old.first_seen).total_seconds() / 86400
        if gap <= COPY_WINDOW_DAYS:
            return Verdict("hide", old, sim, gap)
        if old.status in ACTED_STATUSES and (best_note is None or old.first_seen > best_note.match.first_seen):
            best_note = Verdict("note", old, sim, gap)
    return best_note
