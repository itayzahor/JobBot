"""The tailoring agent's About Me choice and project order - the Python half, with no model call.

The model only names an About Me category and quotes the posting's independence wording; Python
picks the approved text (tailor._pick_about) and puts the right project first (tailor._to_selection).
These checks feed both made-up model outputs and a made-up library - nothing personal is in this
file (the repo is public).

    venv\\Scripts\\python.exe qa\\test_about_pick.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from jobbot.resume import tailor  # noqa: E402

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


BLOCKS = {
    "about_library": [
        {"id": "software_engineer", "for": "general", "versions": {"ownership": "SE own.", "growth": "SE grow."}},
        {"id": "ai_engineer", "for": "AI", "versions": {"ownership": "AI own.", "growth": "AI grow."}},
        {"id": "qa", "for": "QA", "versions": {"growth": "QA grow."}},
        {"id": "data", "for": "data", "versions": {"fixed": "Data fixed."}},
    ],
    "projects": [
        {"id": "jobbot", "title": "Job Bot – x", "bullets": ["j1", "j2"], "skills": [], "fillers": []},
        {"id": "scanmate", "title": "ScanMate – x", "bullets": ["s1"], "skills": [], "fillers": []},
        {"id": "cancer_atlas", "title": "Cancer Atlas – x", "bullets": ["c1"], "skills": [], "fillers": []},
    ],
    "skill_pool": [{"group": "Programming", "items": ["Java", "Python", "SQL"]},
                   {"group": "Development Tools", "items": ["Git", "GitHub"]},
                   {"group": "AI-Assisted Development", "items": ["Claude Code"]}],
}


def pick(category, asked):
    notes = []
    text, options = tailor._pick_about(category, asked, BLOCKS, notes)
    return text, options, notes


def draft(category, project_ids, ai_focused=False):
    return tailor.TailoredDraft(
        requirements=[], skills=[], extras=[], rewordings=[], about_why="",
        about_category=category, ai_focused=ai_focused, independence_asked=[],
        projects=[tailor.ProjectPick(id=p, bullets=[1], why="") for p in project_ids])


def lead(category, project_ids, ai_focused=False):
    notes = []
    selection, _ = tailor._to_selection(draft(category, project_ids, ai_focused), BLOCKS,
                                        {"title": "", "description": ""}, notes, {})
    return [p["id"] for p in selection["projects"]]


def main():
    text, options, _ = pick("ai_engineer", ['"work independently"'])
    check("independence asked -> ownership version", text == "AI own.")
    check("  ...editor gets both versions, ownership marked chosen",
          [o["style"] for o in options] == ["Ownership", "Growth"] and options[0]["chosen"] and not options[1]["chosen"])
    check("  ...and the ownership card carries the quotes", options[0].get("asked") == ['"work independently"'])

    text, _, _ = pick("ai_engineer", [])
    check("nothing asked -> growth version", text == "AI grow.")

    text, options, _ = pick("qa", ['"self-starter"'])
    check("QA has only growth - kept even when independence is asked", text == "QA grow." and len(options) == 1)

    text, options, _ = pick("data", ['"autonomous"'])
    check("a fixed category always gets its one version", text == "Data fixed." and options[0]["style"] == "Fixed")
    check("  ...and its card is titled for the user, not 'Fixed'", options[0]["label"] == "For this kind of job")

    text, _, notes = pick("astronaut", [])
    check("unknown category -> software engineer fallback, with a note",
          text == "SE grow." and any("Unknown About Me category" in n for n in notes))

    check("AI engineer job -> Job Bot first", lead("ai_engineer", ["scanmate", "jobbot"]) == ["jobbot", "scanmate"])
    check("software engineer job -> ScanMate first", lead("software_engineer", ["jobbot", "scanmate"]) == ["scanmate", "jobbot"])
    check("AI-focused solutions job -> Job Bot first",
          lead("solutions", ["scanmate", "jobbot"], ai_focused=True) == ["jobbot", "scanmate"])
    check("solutions job without AI -> ScanMate first",
          lead("solutions", ["jobbot", "scanmate"], ai_focused=False) == ["scanmate", "jobbot"])
    check("no ScanMate on the resume -> the model's order stays", lead("data", ["jobbot", "cancer_atlas"]) == ["jobbot", "cancer_atlas"])

    print(f"\n{'ALL PASSED' if not FAILURES else f'{len(FAILURES)} FAILED'}")
    sys.exit(1 if FAILURES else 0)


main()
