"""Dry run of jobbot.dedup over the whole DB - read-only, changes nothing.

Replays every job in first_seen order and asks dedup.check() what it would have done with it,
given every job seen before it. Writes qa/data/dedup_dry_run.txt (gitignored - it names
companies the user applied to). Statuses are today's, not what they were at the time.

    python qa/dedup_dry_run.py
"""

import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from jobbot import db, dedup  # noqa: E402

OUT = Path(__file__).parent / "data" / "dedup_dry_run.txt"


def main():
    conn = db.get_connection()
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, title, company, description, first_seen, status, site, location FROM jobs ORDER BY first_seen"
    ).fetchall()
    jobs = [dedup.Job(r["id"], r["title"] or "", r["company"] or "", r["description"] or "",
                      datetime.strptime(r["first_seen"], "%Y-%m-%d %H:%M:%S"),
                      r["status"], r["site"] or "", r["location"] or "") for r in rows]

    t0 = time.perf_counter()
    verdicts = [(j, dedup.check(j, jobs[:i])) for i, j in enumerate(jobs)]
    elapsed = time.perf_counter() - t0

    hides = [(j, v) for j, v in verdicts if v and v.action == "hide"]
    notes = [(j, v) for j, v in verdicts if v and v.action == "note"]
    fmt = lambda j: (f"{j.status:8} {j.first_seen:%m-%d} {j.site:8} {j.title} @ {j.company}"
                     f" [{j.location[:30]}]")
    lines = [f"{len(jobs)} jobs replayed in {elapsed:.1f}s ({1000 * elapsed / max(len(jobs), 1):.1f} ms/job)",
             f"would hide {len(hides)} (copy within {dedup.COPY_WINDOW_DAYS} days), "
             f"would add a note to {len(notes)} (older look-alike of a job you acted on)", ""]

    # The cases to read closely: a hide where the user had acted on the copy being hidden.
    risky = [(j, v) for j, v in hides if j.status in ("applied", "process", "closed")]
    lines += [f"== HIDE, but you acted on the hidden copy ({len(risky)}) ==",
              "  (fine when you acted on the earlier one too - then it's a job you saw twice)"]
    for j, v in risky:
        lines += [f"  sim {v.similarity:.2f} gap {v.gap_days:.1f}d", f"    hidden:  {fmt(j)}", f"    earlier: {fmt(v.match)}"]

    pairs = Counter(tuple(sorted((j.site, v.match.site))) for j, v in hides)
    lines += ["", "== HIDE, by site pair ==", *(f"  {a} + {b}: {n}" for (a, b), n in pairs.most_common())]
    cross = sorted(v.gap_days for j, v in hides if j.site != v.match.site)
    if cross:
        lines.append(f"  LinkedIn<->Indeed gap: median {cross[len(cross) // 2]:.1f}d, max {cross[-1]:.1f}d")

    lines += ["", f"== HIDE, all ({len(hides)}) =="]
    for j, v in hides:
        lines += [f"  sim {v.similarity:.2f} gap {v.gap_days:.1f}d", f"    hidden:  {fmt(j)}", f"    earlier: {fmt(v.match)}"]
    lines += ["", f"== NOTE ({len(notes)}) =="]
    for j, v in notes:
        lines += [f"  sim {v.similarity:.2f} gap {v.gap_days:.0f}d", f"    shown:   {fmt(j)}", f"    earlier: {fmt(v.match)}"]

    OUT.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[:2]))
    print(f"report: {OUT}")


if __name__ == "__main__":
    main()
