"""The resume sidebar's structure and length limit - the Python half, with no model call.

Covers the group order per kind of job, the item order inside a group, what gets cut first, and the
limit itself (the line over Languages may not be lower than the Military Service line), rendered
for real from the made-up example resume.

    venv\\Scripts\\python.exe qa\\test_sidebar.py
"""

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from jobbot.resume import render, tailor  # noqa: E402

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


EXAMPLE = json.loads((ROOT / "src/jobbot/resume/example_resume.json").read_text(encoding="utf-8"))
FILLERS = ["LLM APIs", "Computer Vision", "Node.js", "Flask", "React Native", "MySQL", "SQLite", "JavaScript"]
BLOCKS = {
    "fixed": {k: EXAMPLE[k] for k in ("name", "education", "military", "contact", "languages")},
    "projects": [{"id": "demo", "title": "Demo – x", "bullets": ["A bullet."] * 6, "skills": FILLERS, "fillers": FILLERS}],
    "general_skills": ["Linux"],
    "skill_pool": [
        {"group": "AI & Machine Learning", "items": ["LLM APIs", "Computer Vision"]},
        {"group": "Programming", "items": ["Java", "Python", "JavaScript", "SQL"]},
        {"group": "Backend & Frontend", "items": ["Node.js", "FastAPI", "Flask", "React", "React Native"]},
        {"group": "Data", "items": ["MySQL", "SQLite"]},
        {"group": "Networking", "items": ["TCP/IP", "UDP"]},
        {"group": "Developer Tools", "items": ["Claude Code", "Git", "GitHub", "Linux"]},
        {"group": "Relevant Coursework", "items": ["Algorithms", "Operating Systems"]}],
}
COURSES = ("Relevant Coursework", [("Algorithms", "related"), ("Operating Systems", "related")])
AI, PROG, WEB, DATA, TOOLS = "AI & Machine Learning", "Programming", "Backend & Frontend", "Data", "Developer Tools"


def build(category="software_engineer", groups=(), ai_focused=False, ai_emphasis=(), extras=FILLERS, description=""):
    """Made-up model output -> (selection, drop_order, reasons)."""
    item = lambda n, layer: tailor.SkillItem(name=n, layer=layer, because="")
    draft = tailor.TailoredDraft(
        requirements=[], rewordings=[], about_why="", about_category=category, ai_focused=ai_focused,
        ai_emphasis=list(ai_emphasis), independence_asked=[],
        projects=[tailor.ProjectPick(id="demo", bullets=[1], why="")],
        skills=[tailor.SkillGroup(group=g, items=[item(*i) for i in items]) for g, items in groups],
        extras=[item(n, "extra") for n in extras])
    reasons = {}
    selection, drop_order = tailor._to_selection(draft, BLOCKS, {"title": "", "description": description}, [], reasons)
    return selection, drop_order, reasons


def order(**kw):
    return [g["group"] for g in build(**kw)[0]["skills"]]


def items(group, **kw):
    return next(g["items"] for g in build(**kw)[0]["skills"] if g["group"] == group)


def main():
    check("software job -> AI after Data, Developer Tools last", order() == [PROG, WEB, DATA, AI, TOOLS])
    check("software job that emphasizes AI -> AI first", order(ai_emphasis=["build LLM agents"]) == [AI, PROG, WEB, DATA, TOOLS])
    check("AI-focused job of any kind -> AI first", order(category="solutions", ai_focused=True)[0] == AI)
    check("AI / ML jobs -> AI first", order(category="ai_engineer")[0] == AI and order(category="ml_cv")[0] == AI)
    check("data job -> its own order, even with AI in it",
          order(category="data", ai_emphasis=["LLM"]) == [PROG, DATA, AI, WEB, TOOLS])
    tools_first = (TOOLS, [("Linux", "asked")])
    check("the model's group order is ignored", order(groups=[tools_first])[-1] == TOOLS)
    check("coursework listed first -> first", order(groups=[COURSES, tools_first])[0] == COURSES[0])
    check("coursework listed later -> last, below Developer Tools",
          order(groups=[tools_first, COURSES])[-2:] == [TOOLS, COURSES[0]])

    check("Backend & Frontend: backend first, each side in the model's order",
          items(WEB, groups=[("x", [("React", "asked"), ("Flask", "asked"), ("Node.js", "related")])])
          == ["Flask", "Node.js", "React", "React Native"])
    check("Java first, then what's asked, then pool order",
          items(PROG, groups=[("x", [("SQL", "asked")])]) == ["Java", "SQL", "Python", "JavaScript"])
    check("Claude Code leads Developer Tools", items(TOOLS, groups=[tools_first]) == ["Claude Code", "Linux", "Git"])
    check("a general skill can fill space though no project has it; another such skill can't",
          items(TOOLS, extras=["Linux", "GitHub"]) == ["Claude Code", "Git", "Linux"])
    net = [("x", [("TCP/IP", "asked")])]
    check("Networking: only when asked, alone is fine, just above Developer Tools",
          order(groups=net)[-2:] == ["Networking", TOOLS]
          and "Networking" not in order(groups=[("x", [("TCP/IP", "role")])], extras=["UDP"]))
    github = [("x", [("GitHub", "asked")])]
    check("GitHub only when the posting names it",
          "GitHub" in items(TOOLS, groups=github, description="CI on GitHub Actions")
          and "GitHub" not in items(TOOLS, groups=github, description="Use GitHub Copilot, see github.com/acme"))

    # Cut order: extras, role, related, asked; core never.
    selection, _, reasons = build(groups=[("x", [("FastAPI", "asked"), ("MySQL", "related"), ("Node.js", "role")])],
                                  extras=["Flask", "LLM APIs", "Computer Vision"])
    extras, cut = reasons.pop("_extras_order"), []
    while victim := tailor._sidebar_victim(selection["skills"], extras, reasons):
        victim[0]["items"].remove(victim[1])
        cut.append(victim[1])
    check("cut order: extras (least relevant first), role, related, asked",
          cut[-3:] == ["Node.js", "MySQL", "FastAPI"] and cut.index("Computer Vision") < cut.index("Flask"))
    check("core skills are never cut", {i for g in selection["skills"] for i in g["items"]} == set(tailor.CORE_SKILLS))

    # The limit itself.
    tall = dict(EXAMPLE, skills=[{"group": "Programming", "items": [f"Skill {n}" for n in range(20)]}])
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "x.pdf"
        check("a short sidebar renders", render.render(EXAMPLE, pdf).sidebar_free_mm >= 0)
        try:
            render.render(tall, pdf)
            msg = ""
        except render.ResumeCheckError as e:
            msg = str(e)
        check("a sidebar past the Military Service line is refused, though it fits the page",
              "past the Military Service line" in msg and "pages" not in msg)
        selection, drop_order, reasons = build()
        selection["about"] = EXAMPLE["about"]
        before = sum(len(g["items"]) for g in selection["skills"])
        fitted = tailor._fit(selection, drop_order, BLOCKS, [], reasons.pop("_extras_order"), reasons)
        check("a draft that's too long is trimmed to the line", sum(len(g["items"]) for g in fitted["skills"]) < before)

    print(f"\n{'ALL PASSED' if not FAILURES else f'{len(FAILURES)} FAILED'}")
    sys.exit(1 if FAILURES else 0)


main()
