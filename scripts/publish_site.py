"""Publish project content and the main resume from JobBot into the personal site.

JobBot is the single source of truth: this copies what the site shows into the site repo
(`site/itayzahor/`, a git submodule) as plain files. The site's React code renders them.
Nothing is committed or pushed - preview with `npm run dev` in the site, then push by hand.

    python scripts/publish_site.py            # write the files and print where each field came from
    python scripts/publish_site.py --check    # only validate, write nothing

Where each field comes from:
  portfolio/projects.json      `popular` (hand-picked one-click searches on the portfolio page), and per
                               project: tagline, start/end/size/featured (timeline), role, summary, links,
                               and the optional page blocks: features, demo, screens, architecture,
                               challenges, stats, sections
  portfolio/media/<id>/        images and videos the blocks name (copied to public/portfolio-media/<id>/)
  data/resume/blocks.json      name + subtitle (split from the resume title), bullets, skills
  data/resume/main.pdf         -> public/Itay_Zahor.pdf
"""

import argparse
import filecmp
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from jobbot import paths  # noqa: E402

PORTFOLIO = ROOT / "portfolio" / "projects.json"
MEDIA = ROOT / "portfolio" / "media"
BLOCKS = paths.RESUME_DIR / "blocks.json"
MAIN_PDF = paths.RESUME_DIR / "main.pdf"

SITE = ROOT / "site" / "itayzahor"
SITE_JSON = SITE / "src" / "content" / "projects.json"
SITE_PDF = SITE / "public" / "Itay_Zahor.pdf"
SITE_MEDIA = SITE / "public" / "portfolio-media"
# Not under /projects/: that path belongs to the site's project pages
MEDIA_URL = "/portfolio-media"

# links are optional: private client work has nothing public to link to
REQUIRED = ("id", "tagline", "start", "size", "role", "summary")
# Optional page blocks, passed to the site as-is (after media paths are resolved)
BLOCK_KEYS = (# the page's opening: why the project exists (label, bolded goal, background)
              "why",
              "status", "features", "features_title",
              # one line at the end of the page: what comes next
              "next", "demo", "screens", "screens_frame", "architecture", "pipeline", "conversation",
              "challenges", "stats", "sections",
              # the /projects card: its own lines (what the project does), else which resume bullets
              # to show (default: all); and phrases to bold
              "card_lines", "card_bullets", "card_emphasis",
              # timeline dot diameter as a fraction of the biggest dot, overriding the size tier's
              "dot")
TURN_ROLES = ("user", "assistant", "tool")
SIZES = ("small", "medium", "large", "xlarge", "xxlarge")  # dot size on the site's timeline
MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")  # "2026-09"
# Resume titles look like "ScanMate – Computer Vision Chess Platform"
TITLE_SEPARATORS = (" – ", " — ", " - ")


# ---------- helpers ----------

def _rel(p: Path) -> str:
    """Path relative to the JobBot root, for readable output."""
    return p.relative_to(ROOT).as_posix()


def _split_title(title: str) -> tuple[str, str]:
    """'Job Bot – AI-Powered ...' -> ('Job Bot', 'AI-Powered ...'); no separator -> (title, '')."""
    for sep in TITLE_SEPARATORS:
        if sep in title:
            name, subtitle = title.split(sep, 1)
            return name.strip(), subtitle.strip()
    # "Video Streaming Platform (YouTube-inspired)": a trailing "(...)" becomes the subtitle
    m = re.match(r"^(.*\S)\s*\(([^()]+)\)\s*$", title)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return title.strip(), ""


def _media_refs(entry: dict) -> list[tuple[dict, str]]:
    """Every (object, key) in a project's blocks that names a media file."""
    refs = []
    demo = entry.get("demo") or {}
    for key in ("video", "image", "poster"):
        if demo.get(key):
            refs.append((demo, key))
    for shot in entry.get("screens") or []:
        refs.append((shot, "src"))
    for ch in entry.get("challenges") or []:
        for img in ch.get("images") or []:
            refs.append((img, "src"))
        clip = ch.get("clip") or {}
        for key in ("video", "poster"):
            if clip.get(key):
                refs.append((clip, key))
    return refs


# ---------- validate ----------

def _check_entry(entry: dict, problems: list[str]) -> None:
    """Append every problem found in one portfolio entry."""
    pid = entry.get("id", "?")
    for field in REQUIRED:
        # a page that opens with 'why' can say what it does with 'features' alone
        if field == "summary" and entry.get("why") and entry.get("features"):
            continue
        if not entry.get(field):
            problems.append(f"{pid}: '{field}' is missing or empty")
    for link in entry.get("links", []):
        if not str(link.get("url", "")).startswith("https://"):
            problems.append(f"{pid}: link '{link.get('label')}' must be an https:// URL")

    # Timeline fields: start "YYYY-MM", end "YYYY-MM" or null (= ongoing), size, featured
    start, end = entry.get("start"), entry.get("end")
    if start and not MONTH.match(str(start)):
        problems.append(f"{pid}: 'start' must look like 2026-09, got {start!r}")
    if end is not None and not MONTH.match(str(end)):
        problems.append(f"{pid}: 'end' must look like 2026-09 or be null (ongoing), got {end!r}")
    elif end is not None and start and str(end) < str(start):
        problems.append(f"{pid}: 'end' ({end}) is before 'start' ({start})")
    if entry.get("size") and entry["size"] not in SIZES:
        problems.append(f"{pid}: 'size' must be one of {', '.join(SIZES)}")
    dot = entry.get("dot")
    if dot is not None and not (isinstance(dot, (int, float)) and 0 < dot <= 1):
        problems.append(f"{pid}: 'dot' must be a fraction of the biggest dot, between 0 and 1")
    if not isinstance(entry.get("featured", False), bool):
        problems.append(f"{pid}: 'featured' must be true or false")
    why = entry.get("why")
    if why is not None and not (isinstance(why, dict) and why.get("goal") and why.get("text")):
        problems.append(f"{pid}: 'why' needs 'goal' and 'text' (and optionally 'label')")
    for t in (why.get("timeline") or []) if isinstance(why, dict) else []:
        if not (t.get("when") and t.get("title") and t.get("text")):
            problems.append(f"{pid}: each 'why' timeline step needs 'when', 'title' and 'text'")

    # Page blocks
    for s in entry.get("sections") or []:
        if not s.get("heading") or not s.get("body"):
            problems.append(f"{pid}: a section needs both 'heading' and 'body'")
    for i, ch in enumerate(entry.get("challenges") or [], 1):
        for field in ("title", "problem", "solution"):
            if not ch.get(field):
                problems.append(f"{pid}: challenge {i} needs '{field}'")
        for st in ch.get("steps") or []:
            if not st.get("name"):
                problems.append(f"{pid}: challenge {i} has a step without 'name'")
        ex = ch.get("example")
        if ex:
            for part in ("posting", "output", "decision"):
                if not (ex.get(part) or {}).get("text" if part == "posting" else "code"):
                    problems.append(f"{pid}: challenge {i} example needs '{part}'")
            hl = (ex.get("posting") or {}).get("highlight")
            if hl and hl not in ex["posting"].get("text", ""):
                problems.append(f"{pid}: challenge {i} example highlight isn't in the posting text")
        chart = ch.get("chart")
        if chart:
            keys = [m.get("key") for m in chart.get("metrics") or []]
            if not keys or not chart.get("rows"):
                problems.append(f"{pid}: challenge {i} chart needs 'metrics' and 'rows'")
            for row in chart.get("rows") or []:
                for k in keys:
                    v = (row.get("values") or {}).get(k)
                    if not isinstance(v, (int, float)) or not 0 <= v <= 1:
                        problems.append(f"{pid}: chart row '{row.get('label')}' needs '{k}' between 0 and 1")
    pipe = entry.get("pipeline")
    if pipe:
        stages = pipe.get("stages") or []
        for stage in stages:
            n = len(stage.get("steps") or [])
            if any(not 0 <= lp["to"] < lp["from"] < n for lp in stage.get("loops") or []):
                problems.append(f"{pid}: a loop in '{stage.get('title')}' must go back to an earlier step")
        for st in [s for stage in stages for s in stage.get("steps") or []] + [
                n for k in ("steps", "branches", "base") for n in pipe.get(k) or []]:
            if not st.get("name"):
                problems.append(f"{pid}: a pipeline step/branch needs 'name'")
    conv = entry.get("conversation")
    if conv:
        for t in conv.get("turns") or []:
            if t.get("role") not in TURN_ROLES or not t.get("text"):
                problems.append(f"{pid}: each conversation turn needs 'role' ({'/'.join(TURN_ROLES)}) and 'text'")
    arch = entry.get("architecture")
    if arch:
        if not (arch.get("client") or {}).get("name"):
            problems.append(f"{pid}: architecture needs 'client.name'")
        for sv in arch.get("services") or []:
            if not sv.get("name"):
                problems.append(f"{pid}: an architecture service needs 'name'")

    # Every named media file must exist, so the page never shows a broken image
    for obj, key in _media_refs(entry):
        f = MEDIA / pid / obj[key]
        if not f.is_file():
            problems.append(f"{pid}: media file not found: {_rel(f)}")


# ---------- build ----------

def check_popular(popular: list, projects: list[dict], problems: list[str]) -> list[str]:
    """The hand-picked one-click searches under the site's search box.

    A term that isn't any project's skill still works if the site's alias list knows it ("LLM"),
    which only the site can tell - so that's a note to check, not an error.
    Output: notes to print.
    """
    if not isinstance(popular, list) or not all(isinstance(t, str) and t.strip() for t in popular):
        problems.append("'popular' must be a list of non-empty strings")
        return []
    skills = {s.lower() for p in projects for s in p["skills"]}
    return [f"popular '{t}' is not a project skill - check the site finds it (alias)"
            for t in popular if t.lower() not in skills]


def build() -> tuple[list[dict], list[str], dict[str, list[str]]]:
    """Merge the two sources by project id.

    Output: (projects for the site, problems, {project id: media file names to copy}).
    Any problem means nothing is written.
    """
    portfolio = json.loads(PORTFOLIO.read_text(encoding="utf-8"))["projects"]
    blocks = {p["id"]: p for p in json.loads(BLOCKS.read_text(encoding="utf-8"))["projects"]}
    problems: list[str] = []
    media: dict[str, list[str]] = {}

    # Every resume project needs a portfolio entry, so a new project can't be forgotten silently
    for pid in blocks:
        if pid not in {p.get("id") for p in portfolio}:
            problems.append(f"'{pid}' is in blocks.json but has no entry in {_rel(PORTFOLIO)}")

    out = []
    for entry in portfolio:
        pid = entry.get("id", "?")
        _check_entry(entry, problems)
        block = blocks.get(pid)
        if block is None:
            # Portfolio-only project (not on the resume): it brings its own name and skills
            if not entry.get("name") or not entry.get("skills"):
                problems.append(f"{pid}: not in blocks.json, so it needs its own 'name' and 'skills'")
                continue
            block = {"title": entry["name"], "bullets": [], "skills": entry["skills"]}
            if entry.get("subtitle"):
                block["title"] = f"{entry['name']} – {entry['subtitle']}"

        # Work on a copy: media names become site URLs, the source file keeps bare names
        entry = json.loads(json.dumps(entry))
        names = []
        for obj, key in _media_refs(entry):
            names.append(obj[key])
            obj[key] = f"{MEDIA_URL}/{pid}/{obj[key]}"
        media[pid] = sorted(set(names))

        name, subtitle = _split_title(block["title"])
        project = {
            "id": pid,
            # from blocks.json (or the portfolio entry itself, for a portfolio-only project)
            "name": name,
            "subtitle": subtitle,
            "bullets": block["bullets"],
            "skills": block["skills"],
            # from portfolio/projects.json
            "short_name": entry.get("short_name") or None,  # optional, for the timeline
            "tagline": entry.get("tagline", ""),
            "start": entry.get("start", ""),
            "end": entry.get("end"),
            "size": entry.get("size", "medium"),
            "featured": entry.get("featured", False),
            "role": entry.get("role", ""),
            "summary": entry.get("summary", ""),
            "links": entry.get("links", []),
        }
        for key in BLOCK_KEYS:
            if entry.get(key):
                project[key] = entry[key]
        _check_card(project, problems)
        out.append(project)
    return out, problems, media


CARD_MAX = {"small": 3, "medium": 3}  # bullets per card; big cards show up to 4


def _check_card(project: dict, problems: list[str]) -> None:
    """The card shows resume bullets (or the first features): indices must exist, bold phrases must appear."""
    pid, bullets = project["id"], project["bullets"]
    picks = project.get("card_bullets")
    if picks is not None and any(not isinstance(i, int) or not 0 <= i < len(bullets) for i in picks):
        problems.append(f"{pid}: 'card_bullets' has an index outside its {len(bullets)} resume bullets")
        return
    lines = project.get("card_lines") or ([bullets[i] for i in picks] if picks else bullets)
    if not lines:
        lines = project.get("features", [])
    lines = lines[: CARD_MAX.get(project["size"], 4)]
    for phrase in project.get("card_emphasis", []):
        if not any(phrase in line for line in lines):
            problems.append(f"{pid}: card_emphasis phrase not on the card: {phrase!r}")


# ---------- report ----------

def report(projects: list[dict], media: dict[str, list[str]]) -> None:
    """Print where each part of every project came from."""
    print(f"Sources:\n  A = {_rel(PORTFOLIO)}\n  B = {_rel(BLOCKS)}\n  M = {_rel(MEDIA)}/<id>/\n")
    for p in projects:
        print(f"{p['id']}")
        print(f"  B  name / subtitle   {p['name']!r} / {p['subtitle']!r}")
        print(f"  B  bullets           {len(p['bullets'])} resume bullets")
        print(f"  B  skills            {len(p['skills'])}: {', '.join(p['skills'][:6])}"
              + (", ..." if len(p["skills"]) > 6 else ""))
        print(f"  A  tagline           {p['tagline'][:70]}...")
        print(f"  A  timeline          {p['start']} -> {p['end'] or 'now'}, {p['size']}"
              + (", featured" if p["featured"] else ""))
        print(f"  A  role              {p['role']}")
        blocks = [k for k in BLOCK_KEYS if k in p]
        detail = {
            "challenges": lambda v: f"challenges ({len(v)})",
            "sections": lambda v: f"sections ({len(v)})",
            "screens": lambda v: f"screens ({len(v)})",
        }
        print("  A  page blocks       "
              + (", ".join(detail.get(k, lambda v, k=k: k)(p[k]) for k in blocks) or "none"))
        print(f"  A  links             " + ", ".join(link['label'] for link in p['links']))
        if media.get(p["id"]):
            print(f"  M  media             {len(media[p['id']])} files")
        print()


# ---------- write ----------

def write_media(media: dict[str, list[str]]) -> None:
    """Mirror each project's referenced media into the site; files no block names are not published.

    Only changed files are copied and only stale ones deleted: wiping and re-copying every folder
    on each run made the site's dev server (Vite, on Windows) lose track of a folder and 404 it.
    """
    SITE_MEDIA.mkdir(parents=True, exist_ok=True)
    for pid, names in media.items():
        dest = SITE_MEDIA / pid
        if not names:
            if dest.exists():
                shutil.rmtree(dest)
            continue
        dest.mkdir(parents=True, exist_ok=True)
        for name in names:
            src, out = MEDIA / pid / name, dest / name
            if not out.exists() or out.read_bytes() != src.read_bytes():
                shutil.copyfile(src, out)
        # files this project no longer names
        for old in dest.iterdir():
            if old.is_file() and old.name not in names:
                old.unlink()
    # Projects that were removed from the portfolio
    for old in SITE_MEDIA.iterdir():
        if old.is_dir() and old.name not in media:
            shutil.rmtree(old)
    total = sum(len(v) for v in media.values())
    print(f"synced  {_rel(SITE_MEDIA)}/  ({total} files)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="validate only, write nothing")
    args = parser.parse_args()

    if not SITE.is_dir():
        print(f"Site not found at {_rel(SITE)} - run `git submodule update --init`.")
        return 1

    projects, problems, media = build()
    if problems:
        print("Not published - fix these first:")
        for p in problems:
            print(f"  - {p}")
        return 1

    popular = json.loads(PORTFOLIO.read_text(encoding="utf-8")).get("popular", [])
    notes = check_popular(popular, projects, problems)
    if problems:
        print("Not published - fix these first:")
        for p in problems:
            print(f"  - {p}")
        return 1

    report(projects, media)
    print(f"  A  popular searches  {', '.join(popular) or 'none (the site picks the most used skills)'}")
    for n in notes:
        print(f"     note: {n}")
    print()
    if args.check:
        print("Check passed. Nothing written (--check).")
        return 0

    # Projects JSON: the site's build bundles this file into the page
    SITE_JSON.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "_generated": "by JobBot scripts/publish_site.py - do not edit here; edit "
                      "portfolio/projects.json or the Resume tab in JobBot and re-run it",
        "popular": popular,
        "projects": projects,
    }
    new_text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    old_text = SITE_JSON.read_text(encoding="utf-8") if SITE_JSON.exists() else None
    SITE_JSON.write_text(new_text, encoding="utf-8")
    print(f"{'unchanged' if old_text == new_text else 'wrote'}  {_rel(SITE_JSON)}")

    write_media(media)

    # Resume PDF: the site's "résumé.pdf" object links to this exact path
    if not MAIN_PDF.exists():
        print(f"skipped  {_rel(SITE_PDF)} - no {_rel(MAIN_PDF)} (save the main resume first)")
    elif SITE_PDF.exists() and filecmp.cmp(MAIN_PDF, SITE_PDF, shallow=False):
        print(f"unchanged  {_rel(SITE_PDF)}")
    else:
        shutil.copyfile(MAIN_PDF, SITE_PDF)
        print(f"wrote  {_rel(SITE_PDF)}  (from {_rel(MAIN_PDF)})")

    print("\nNext: preview with `npm run dev` in site/itayzahor, then commit + push there.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
