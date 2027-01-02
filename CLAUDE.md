# Project: Automated Job Filtering System

## Goal
A script that crawls job boards, filters listings by title / location / required years of experience, and displays only the relevant ones with no duplicates. Saves time otherwise spent manually filtering out jobs that require more experience than the user has.

## Architecture (flow)
Job boards (LinkedIn, Indeed) -> Scraper (JobSpy) -> Filtering (title/language/Gemini) -> SQLite DB with dedup -> Flask dashboard. Self-throttling (`pipeline.run()`) plus Windows Task Scheduler stands in for a background service - no Telegram bot (considered, then dropped: the computer needs to be on regardless, so a pull-based dashboard is simpler than push notifications).

## Project layout
```
JobBot/
├── pipeline.py, app.py       # thin entry-point shims - see "Why pipeline.py/app.py stay at the root" below
├── start_dashboard.bat       # manual launcher (desktop shortcut target - see Scheduling)
├── scripts/run_pipeline_task.bat   # manual convenience only, NOT used by Task Scheduler (see Scheduling)
├── src/jobbot/                # the actual package - everything importable lives here
│   ├── paths.py               # single source of truth for data/log directory locations
│   ├── config.py, db.py, scraper.py, scrape_state.py, pipeline.py, webapp.py
│   ├── filters/                # title/language/regex/gemini filters
│   └── templates/              # Flask templates (Flask resolves this relative to webapp.py)
├── qa/                        # permanent test harness - unchanged location, imports from jobbot.*
├── data/                      # gitignored runtime state: jobs.db, scrape_state.json, output/
└── logs/                      # gitignored: pipeline.log, app.log
```
**Why `pipeline.py`/`app.py` stay at the root instead of moving into `src/jobbot/`:** the
`JobBot-Pipeline` and `JobBot-Dashboard` Windows Scheduled Tasks, `start_dashboard.bat`, and the
desktop shortcut all hard-code these two paths (`pythonw.exe pipeline.py` / `pythonw.exe app.py`,
project root as working directory). Keeping thin shims at those exact paths means the real package
restructure (below) needed zero changes to any of that live, external automation. Each shim just
adds `src/` to `sys.path`, imports the real logic from `jobbot.pipeline` / `jobbot.webapp`, and
handles the `--log-to-file` redirect (now writing to `logs/`) before delegating.

## Trying it
- **Never the real dashboard.** The `JobBot-Dashboard` task holds port 5000 on the real
  `data/`. Check changes on a second dashboard running on copies:
  `cp data/jobs.db <scratch>/jobs.db && cp -r data/resume <scratch>/resume`, then
  `JOBBOT_DB_PATH=<scratch>/jobs.db JOBBOT_RESUME_DIR=<scratch>/resume venv/Scripts/python.exe app.py --port 5055`
  and open http://localhost:5055. On the copy, Apply / Delete / Restore / Inbox Accept / notes /
  Add a job are all safe.
- **Never click or run, even on the copy:**
  - **Scrape Now**: `scrape_state.json` has no override, so it resets the real schedule (and
    makes paid Gemini calls).
  - **Draft with AI / Redraft**: a paid Gemini call. Opening Resume on a job with no saved
    resume starts one automatically, so pick a job that already has one unless the change is
    about tailoring.
  - **Approve, save & mark applied**: writes the PDF into the real Downloads folder, replacing
    the user's resume file.
  - `pipeline.py`, `scripts/gmail_run.py`: a real scrape and Gmail run against real state.
- **Afterwards:** stop the server and delete the copies, because they hold the real job history.
- **Screenshots** show real applications. They go in the report to the user and never in a
  commit or PR (the repo is public).

## Step 1 - Scraping
- Library: `python-jobspy` (`pip install python-jobspy`)
- Scrapes each (search term, site) pair as a *separate* `scrape_jobs` call, not one combined
  `site_name=["linkedin", "indeed"]` call - required because of the `hours_old` quirk below.
- **Batches, processed while scraping (2026-12-01)**: `scraper.scrape_batches()` yields each
  (site, term) result as soon as it's in; `pipeline._scrape_and_process` runs it in a background
  thread and filters/saves each batch on the main thread (which owns the DB connection) while the
  next term is scraped. Before, nothing reached New until all 18 searches (~12 min) were done -
  the user thought the scrape was broken. **All LinkedIn terms run before any Indeed term** (user
  applies on LinkedIn): the same job on both sites is then caught by the content dedup
  (`dedup.check`, against every job saved so far this run) and the later Indeed copy is the one
  hidden; a job found again under another term is skipped by the URL check. `scrape_all()` (all
  batches + `_dedup_cross_site`) remains for `qa/build_review.py` only. Progress ("LinkedIn 3/9",
  "Checking email…") goes to `data/scrape_progress.json` via `scrape_state.set_progress` - a file,
  since a scheduled run is another process; treated as no-scrape after 20 min without an update
  (a killed run can't clean up). A search with 0 results is skipped: JobSpy returns a DataFrame
  with *no columns* then, and reading its `description` crashed every run on 2026-12-02 (Indeed
  "product manager") - the crash skips the last-scrape timestamp, so every 15-min task firing
  scraped again from scratch.
- `country_indeed="Israel"` (required for Indeed)
- `location="Tel Aviv, Israel"` (or another city - LinkedIn is global, doesn't need a country param)
- `linkedin_fetch_description=True` - critical, fetches the full description needed for step 2
- ZipRecruiter / Bayt / Glassdoor - not relevant / weak coverage for Israel, not used for now
- Indeed's `hours_old` filter works in day-level buckets, not real hours: confirmed any value from
  6-24h returns 0 results even when jobs clearly exist (LinkedIn works fine at any window) - only
  jumps to real counts at 48h. `scraper.SITE_HOURS_OLD` gives Indeed a `max(base, 48)` floor
  regardless of the base window, so it's never silently broken by a short base window.
- `scrape_all(hours_old_override=None)` - the base window is normally `config.HOURS_OLD`, but
  `pipeline.py` overrides it with the actual elapsed time since the last successful scrape (see
  `scrape_state.py` under Scheduling) so a gap - computer asleep/off - widens the window to cover
  what was posted during it, instead of the fixed default silently missing it. That widening is
  capped at `config.MAX_JOB_AGE_DAYS` (4) days - after a long absence (a 3-week vacation), postings
  older than that aren't wanted anyway. JobSpy's `hours_old` is int-only, so a fractional override
  is rounded UP, never down.
- **Real posting dates, patched at import time**: JobSpy's LinkedIn parser only looks for
  `<time class="job-search-card__listdate">`, but confirmed via raw HTML comparison that setting
  `hours_old` (which we always do) makes LinkedIn render the exact same date under
  `job-search-card__listdate--new` instead (a genuine JobSpy selector gap, not missing data -
  the date is right there, just under an extra `--new` suffix). Without setting `hours_old`,
  dates come through fine; with it, LinkedIn dates were 100% null before this fix. `scraper.py`
  monkeypatches `jobspy.linkedin.LinkedIn._process_job` once at import: run the original, and if
  `date_posted` is still `None`, check the `--new` class on the same `job_card` and fill it in
  (`.date()`, matching the model's field type - a bare `datetime.strptime()` result triggers a
  Pydantic serialization warning since the field wants `date`, not `datetime`). Indeed's
  `date_posted` was already reliable (0 nulls observed) and needed no patch. Isolated and
  low-maintenance (a handful of lines wrapping one method), but tied to JobSpy's current internals
  - if it ever silently stops helping (JobSpy changes its own parsing), the dashboard's fallback to
  `first_seen` still holds, so this degrades gracefully rather than breaking anything.
- Output: DataFrame with title, company, city/state, description, job_url, date_posted, plus a
  `search_terms` column (which of `config.SEARCH_TERMS` surfaced this job - a job can match more
  than one; comma-joined) computed at dedup time, since `drop_duplicates` would otherwise silently
  discard that provenance
- The same real job gets a different `job_url` on each site, so URL-based dedup alone lets it
  through twice. `scraper._dedup_cross_site` catches this with a fuzzy match on description
  content (`SequenceMatcher` ratio >= 0.97 after stripping punctuation), pre-filtered to pairs
  sharing the same (company, title) - company alone isn't tight enough (a recruiting agency like
  "Gotfriends" posts dozens of genuinely distinct roles under one company). Location is NOT part
  of the pre-filter: Indeed returns city/region names in the site's local script (e.g. Hebrew for
  Israeli listings) regardless of the request's locale headers - JobSpy already sends
  `indeed-locale: en-US`, Indeed just doesn't honor it for place names - so a LinkedIn
  "Tel Aviv-Yafo" would never string-match Indeed's "תל אביב -יפו" for the same job. Exact-match
  on description was confirmed insufficient even after normalization: the same NVIDIA posting
  rendered "doing**" on LinkedIn vs "doing:**" on Indeed, and LinkedIn's copy had an extra trailing
  req id ("jr2025271") Indeed's didn't. When merged, LinkedIn's row is kept over Indeed's (it's the
  platform actually browsed day to day) and their
  `search_terms` are unioned.

## Step 1.5 - Content dedup across runs (`src/jobbot/dedup.py`, built 2026-12-01)
The URL check and `_dedup_cross_site` (one run only - and since batching, `qa/` only) missed the same job under another URL: the
other site scraped a day later, an employer posting twice, a repost. The user applied to several jobs
twice, finding out only on the company's site after tailoring a resume. No ID solves it: LinkedIn's
ID is per posting and its guest pages don't say "Reposted" (checked); the employer's requisition
number is in only ~6% of postings, so it only breaks ties (same number = same job, different
numbers = different jobs).
- `pipeline._process_row` compares each new job with **every** DB row, before Gemini. Match =
  same company (loose: case, suffixes like Ltd/.fm/Labs, containment, "X, acquired by Y"), exact
  normalized title (fuzzy titles only ever matched "Software Engineer" with "Sr. Software
  Engineer"), word-level description similarity >= 0.85 (>= 0.6 across LinkedIn/Indeed - one job's
  two copies scored 0.71). ~2 ms per job; a copy saves a Gemini call.
- **Earlier copy first seen <= 3 days ago -> hidden**: stored `rejected`, reason "Copy of: ...".
  3 days is the user's choice (LinkedIn/Indeed lag: median 0.7d, max 2.7d in the history).
  Same-day same-title postings in different locations count as one job (user decision).
- **Older -> never hidden** (big companies reuse one text for each month's new opening): if the
  user acted on the earlier job (applied/process/closed/deleted), the row gets `similar_to` and New
  plus the job's Resume page show "⚠ You applied to a similar job on Oct 22 ↗".
- **difflib gotcha**: `SequenceMatcher` on long character strings with default autojunk is
  asymmetric - one real pair scored 0.99 one way, 0.008 the other. Compare word lists with
  `autojunk=False` (also fixed in `scraper.is_same_posting`).
- `qa/dedup_dry_run.py` replays the whole DB through `dedup.check()` read-only and writes
  `qa/data/dedup_dry_run.txt` (gitignored - names companies); counts in CLAUDE.local.md. Re-run it
  after changing any threshold.

## Step 2 - Filtering
`jobbot.filters.filter_job(title, description, location=None) -> (min_years, decision, reason)`.
Every path returns a `reason` string, stored and shown on the dashboard so the user can spot-check
the call at a glance.

- Pass 0 - title filter (`src/jobbot/filters/title_filter.py`), runs before any other check:
  - Rejects seniority/leadership titles outright: senior, sr./sr, principal, staff (sits above
    Senior on most IC ladders - Engineer -> Senior -> Staff -> Principal), mid-level, head of,
    director, vp/vice president, chief, team lead/leader, and company leveling suffixes (e.g. "Software
    Engineer III" - Roman numeral III+ as its own token; II and below is fine) - applies
    universally, including to Product Manager titles.
  - Rejects generic "manager" titles, except "product manager" and "program manager" (individual-
    contributor roles despite the title). Substring match, so "Technical Program Manager" is
    covered by the plain "program manager" check - no need to separately spell out qualifiers.
  - Hebrew equivalents included: מנהל (manager, exempts מנהל מוצר), בכיר (senior),
    ראש צוות (team lead), and כלכל* (economist - not a seniority signal, just an irrelevant
    profession that slips through broad search-term matches).
  - Rejects "Field Engineer" / "Field Applications Engineer" / "Field Service Engineer"-style
    titles (`\bfield\s+(?:\w+\s+)?engineer\b`) - customer-site/travel-heavy roles the user noticed
    slipping through, same "wrong field entirely" category as economist/student.- Pass 0 - location filter (`src/jobbot/filters/location_filter.py`): rejects a job whose location
  contains Ashdod (English or אשדוד) - outside the commute range `config.DISTANCE_MILES` is meant
  to enforce, but the user kept seeing Ashdod postings anyway. Not fixed by shrinking the radius:
  LinkedIn only supports fixed radius steps (5/10/25/50/75/100 mi), and the next step down (10mi)
  would also cut out Ra'anana/Holon, which are wanted - so this is a location-text filter instead,
  same shape as the title filter. Checked in `filter_job` alongside the title check, before
  language/Gemini.
- Pass 0.5 - language filter (`src/jobbot/filters/language_filter.py`): rejects descriptions that aren't
  Hebrew or English (via `langdetect`) before spending a Gemini call - a non-Hebrew/English
  posting is assumed not relevant to the user regardless of what it requires.
- Years-of-experience regex on the description (`src/jobbot/filters/regex_filter.py`) was tried and then
  dropped from the live pipeline - "3-5 years" phrasing has too many forms to chase reliably
  (en dashes vs hyphens, Markdown-escaped punctuation, degree-conditional alternates, a number
  landing in a "nice to have" section rather than requirements), and Gemini reads all of it
  correctly without a growing pile of special-case patterns. The file is kept as a fallback: if
  Gemini's free-tier quota ever becomes the binding constraint, reintroduce it as a cheap first
  pass ahead of Gemini rather than deleting it outright.
- Gemini call (`src/jobbot/filters/gemini_filter.py`) now runs for every job that clears title +
  location + language filtering, not just ones a regex pass couldn't classify:
  - **Live production prompt (promoted 2026-09-19): `quote_first_background_v3`**, the winner of the
    `qa/prompt_eval.py` comparison on real human labels (recall 1.000, precision 0.309 - vs. 0.971 /
    0.237 for the previous years-only prompt; full table in the `# SCORES` comments in
    `qa/prompt_variants.py`). It makes two independent judgments per job: `years_estimate` (explicit
    number/range only; quote-the-sentence-first; a capped carve-out when the posting itself invites
    less-experienced candidates) and `relevant_background` (is the role's core discipline software /
    data / ML-AI / product-or-technical-program management, vs. a clearly different profession -
    sales, business intelligence, support, hardware technician, admin, ...; permissive when
    ambiguous). **`fit` is never asked of the model** - `classify()` derives
    `fit = years_estimate <= MAX_YEARS_EXPERIENCE and relevant_background` in Python (the model's own
    `fit` field was measured disagreeing with its own `years_estimate` at the boundary). The prompt
    text is the plain string `gemini_filter.SYSTEM_INSTRUCTION`; `qa/prompt_variants.py` imports it
    so the eval and production can't drift, and keeps the old prompt frozen as `LEGACY_CURRENT`.
    Trade-off accepted: ~1255 tokens/call vs ~1120 for the old prompt.
  - **v6 (live since 2026-11-14) = v3 + a third judgment, `student_only`**: the posting accepts only
    current students ("at least 2 semesters left", "currently pursuing a B.Sc.", "3rd year or
    above"). The user has graduated and kept seeing these; `classify(judge_student=True)` (the
    default) sets `fit=False` in Python when it's true. Graduates-also-welcome postings ("recent
    graduate or final-year student") stay, and so does a line that only names fields of study -
    the first wording hid a liked trading internship over "Studying Math, Physics, CS...".
    Internships as such are NOT filtered (a blanket title filter was tried and undone the same day:
    the user wants the ones open to graduates). Regression-tested on the full ground truth: the only
    applied job v6 hid was a background-judgment flip that showed 4/4 on re-runs (noise); every
    other change hides a deleted job (11 student-only postings). ~1450 tokens/call. v3's exact text
    is frozen in `qa/prompt_variants.py`; `quote_first_background_v6` imports production.
  - Model: `gemini-3.1-flash-lite` (`gemini-3-flash-lite` does not exist as a model name). Billing is
    enabled on the API key, so the free-tier daily cap described below no longer binds.
  - The bullets below through "Case battery" describe the **previous years-only prompt**. They stay as
    the rationale for behavior the v3 prompt preserves (explicit-number-only, "or" branches).
  - The previous prompt: `system_instruction` was an f-string parameterized by
    `config.MAX_YEARS_EXPERIENCE`. Two-step: Gemini first estimates
    `years_estimate` from an EXPLICIT number/range only (0 if none is given; lower bound of a
    range; ignores a lower number that only applies with an advanced degree the candidate doesn't
    have), then `fit = years_estimate <= MAX_YEARS_EXPERIENCE`.
  - Deliberately does NOT let qualitative scope/expertise language ("proven experience,"
    "substantial experience," "extensive experience," "mandatory," a disclaimer that project
    experience "isn't a substitute" for professional experience) push years_estimate up on its
    own, however strongly worded, when there's no explicit number - per explicit, repeated user
    direction ("I would not mind some false positives"; confirmed again on a specific job with
    "recent and substantial hands-on experience... Mandatory" language and no number, which the
    user said they'd apply to anyway). A clearly senior-titled job is already filtered out before
    Gemini ever sees it (title filter, Pass 0), so this isn't relied on as a second seniority check.
  - Also tells it that an "or" between two qualification branches (e.g. "B.Sc. OR alumnus of an
    elite IDF unit") means satisfying either is enough - added after a real miss where it read the
    more demanding branch as required regardless, on a posting most Israeli tech job seekers will
    encounter in some form (degree-or-equivalent-military-service framing is common here).
  - Both of the above confirmed fixed: verified against the real flagged posting for the "or" case,
    and against a full real run of `qa/build_review.py` (112 jobs, 0 errors after quota recovered)
    for the permissive-by-default change.
  - Case battery to regression-test after any future prompt change: explicit "N+ years", explicit
    "N-M years" range, qualitative-only "substantial/extensive experience" with no number (should
    be fit=true), vague/no requirement, an "N years but projects don't substitute" disclaimer, an
    "X or Y" alternative-qualification requirement, the German ADMS "advanced experience" case.
  - `contents` = job title + description (any language - not a problem)
  - `classify(title, description, verbose=False)` - the `verbose` flag is the production/test split
    (see "Test tooling" below): `verbose=False` (production default) requests the minimal
    `BackgroundJudgment(years_estimate, relevant_background)` schema - no `reason` field, since
    generating a full sentence is the one part of this call with real added latency/output-token
    cost. `verbose=True` (`qa/` only) requests `VerboseBackgroundJudgment`, adding `reason`. Both
    paths share one client, one throttle/retry engine, one `SYSTEM_INSTRUCTION` - only the requested
    schema differs, so a prompt fix always applies to both automatically. The return is always a
    `JobFitResult(fit, years_estimate, reason)` with `fit` derived as described above.
  - `decision` stored in the DB is `"yes"` if `fit` else `"no"` (no three-way enum - ambiguous cases
    already lean `fit=true` per the prompt).
  - Rate-limited on the free tier per-minute AND per-day (500 requests/day for this model - a hard
    cap, distinct from the per-minute limit) - calls are throttled and retried with backoff on
    429/5xx before giving up for the rest of a run. If quota is exhausted, remaining jobs default
    to `decision="yes"` (not auto-screened, flagged for manual review) rather than being hidden.
    **HTTP 402 (prepaid credits depleted) takes the same path, immediately** - found 2026-11-11 when
    the credits ran out: before, 402 fell into "non-transient error, re-raise", so every job was
    skipped by `pipeline.run()`'s per-row except and, once out of the scrape window, never seen.
  - `classify()` also takes optional `system_instruction` (override the module `SYSTEM_INSTRUCTION`)
    and `return_usage` (return `(JobFitResult, usage_metadata)` instead of just `JobFitResult`) -
    both `qa/prompt_eval.py`-only, unused by production, added so the eval harness can drive
    arbitrary prompt text through the exact same client/throttle/retry path instead of duplicating it.
    `judge_background` defaults to `True` (the production schema above); `False` selects the legacy
    years-only schema where the model outputs `fit` itself, kept solely so the eval can still score the
    older variants.

## Prompt-engineering evaluation (`qa/prompt_eval.py`) and the promoted prompt
Goal: score candidate `SYSTEM_INSTRUCTION` rewrites against real human labels instead of against
Gemini's own past output (the frozen `qa/data/` dataset has zero human labels - every field in it
is Gemini's own verdict, useless as ground truth).

- **`pipeline.py --force --hours-old N`**: forces an immediate scrape of the last N hours,
  overriding the normal auto-computed window - a manual one-off for pulling in a bigger batch to
  label right away instead of waiting for the next scheduled run (real scrapes are self-throttled
  to `config.SCRAPE_INTERVAL_HOURS`), used to jump-start ground-truth collection after flipping
  `COLLECTING_GROUND_TRUTH`. Not used by any scheduled task.
- **Ground truth comes from real dashboard use, not a separate labeling tool**: `status='applied'`/
  `'process'` -> label `True` ("I'd apply to this"), `status='deleted'` -> label `False` ("I saw
  this and didn't want it"). Noisier than a dedicated per-job judgment (a deletion could be about
  company/role fit, not years-of-experience) but costs no extra manual effort - accepted trade-off,
  per explicit user direction.
- **`config.COLLECTING_GROUND_TRUTH` (now `False` - turned off 2026-09-19 when `v3` was promoted, so
  Gemini gates automatically again and 7-day retention has resumed; see the merge note under
  `qa/collect_ground_truth.py` below for why labels survive that)**: while it was set,
  `filter_job()` skips the Gemini call entirely (title/location/language filters still run) so
  every job that clears them reaches the dashboard as `'new'` - this closes the biggest blind spot
  in the applied/deleted signal, since a job Gemini would score `fit=false` normally never reaches
  the dashboard at all and so could never be applied/deleted on. Also makes `db.cleanup_old_rows()`
  skip the `new`/`deleted`/`rejected` retention rules (7 days), so labels aren't auto-deleted
  before `qa/collect_ground_truth.py` can use them. Flip back to `False` once enough labels have
  accumulated (see that script's printed count).
- **`qa/purge_filtered_rows.py`** (one-off, already run once): deletes existing `new`/`deleted`/
  `rejected` rows that today's title/location filters would reject - run once when the location
  filter and the "field role" title pattern were added, since older `deleted` rows predating those
  (and predating some now-standard seniority/manager patterns too) would otherwise contaminate the
  ground truth with "Gemini got this wrong" labels for jobs actually rejected for an unrelated
  reason. Reuses `title_filter`/`location_filter` directly rather than a separately-maintained
  pattern list. Leaves `applied`/`process` rows alone even if they match (real decisions, not
  noise). 379 of 696 checked rows were purged the first time it ran (most were old `'rejected'`
  rows already outside the ground-truth set - only `'deleted'` rows actually move the accuracy
  numbers, and 36 of 90 of those matched).
- **`qa/collect_ground_truth.py`**: extracts `qa/data/ground_truth.json` from the DB per the labels
  above; safe to re-run anytime as more accumulate. **Merges into the existing snapshot instead of
  overwriting it**: with retention back on, `deleted` rows are auto-cleaned after 7 days, so the DB
  is no longer a complete record of past labels - entries whose row has been cleaned are kept, and
  entries whose row still exists but changed status (e.g. Restore -> `new`) are dropped. Re-run it
  periodically to keep banking new applied/deleted labels for future prompt experiments. **The
  snapshot (`qa/data/ground_truth.json`) and the per-job scores keyed to it
  (`qa/data/prompt_eval_results.json`) are gitignored on purpose**: they record which jobs were applied
  to and deleted, and the GitHub repo is public. The aggregate `prompt_eval_report.json` is gitignored
  too since 2026-11-14 (its counts reveal how many jobs were applied to). A fresh clone rebuilds them locally with `qa/collect_ground_truth.py` + `qa/prompt_eval.py`.
- **`qa/rescreen_new_jobs.py`** (one-off, run at promotion time): jobs scraped while
  `COLLECTING_GROUND_TRUTH` was on reached the dashboard un-screened, so this ran the production filter
  over every `status='new'` row and moved rejects to `'rejected'`. Non-destructive - rows are kept, with
  Gemini's one-line reason stored in `reason` (the normal pipeline stores none) for spot-checking - and
  it only touches rows still `'new'` at update time.
- **`qa/prompt_variants.py`**: candidate `SYSTEM_INSTRUCTION` rewrites to score. Each entry is
  `{"instruction": ..., "judge_background": bool}` - `judge_background` tells `classify()` which
  request schema to use (see below).
  - `current` (production baseline), `shortened` (same rules, trimmed repetition), `fewshot`
    (short rule + 3 labeled examples instead of prose), `quote_first` (asks the model to quote the
    relevant sentence before estimating years).
  - `quote_first_background`: adds a second independent judgment, `relevant_background` (does the
    role's core discipline actually match what the candidate wants - SWE/data/ML/product-PM
    tracks - vs. a different profession entirely). Added after real usage data showed most false
    positives weren't years-of-experience mistakes at all: jobs like Business Intelligence
    Analyst, Application Engineer, Solution Architect, Pre-Sales Engineer, Industrial Engineer
    routinely have a fine (low/no) years requirement but are the wrong profession, and the
    years-only prompt was never asked to judge that dimension. `relevant_background` is
    deliberately permissive (defaults true when ambiguous or technical-adjacent), matching the
    same lean-permissive stance as the years judgment.
  - `quote_first_background_v2` folds an "employer explicitly says less-experienced candidates are
    welcome" carve-out into `years_estimate` (recovers the recall `quote_first_background` lost);
    `quote_first_background_v3` caps that carve-out to modest requirements (~2-4 years) after v2
    was seen zeroing out a 15-year requirement on generic "exceptional candidates considered"
    boilerplate, and calls Business Intelligence out as not-data-engineering.
  - Every variant's measured scores live in a `# SCORES [...]` comment block above its prompt in
    `qa/prompt_variants.py` (355 jobs, scored 2026-09-19): `quote_first_background_v3` is best -
    recall 1.000, precision 0.309, accuracy 0.786, ~1255 tokens/call - vs `quote_first` (1.000 /
    0.241 / 0.699, ~948) and `current` (0.971 / 0.237 / 0.699, ~1120). Precision 0.31 is still far
    from 0.50: what remains are mostly legitimate SWE/AI roles deleted for reasons a job
    description can't reveal (company, tech-stack interest, gut feel).
  - `qa/prompt_eval.py --variant NAME` scores a single variant on its own (repeatable flag).
  - **Follow-up round after reviewing what v3 hid in production** (user feedback: data analyst is CS
    work while BI is industrial-engineering work; and two hidden jobs carrying "requirement is flexible"
    wording should have been shown). `v4` fixed the analyst reasoning but not the exception - prose can't
    force the model to lower its own number. `v5` moved the exception into code
    (`classify(judge_flexibility=True)`: the model reports `experience_flexible`, Python applies it up to
    `config.MAX_YEARS_WITH_FLEXIBLE_REQUIREMENT = 4`), and it works on the two target jobs. **But v5 is
    NOT promoted**: on 357 jobs it scores recall 0.971 vs v3's 1.000 (loses one applied CRM-flavoured
    AI role to a "CRM/billing" example added to the business-side list), precision a wash
    (0.306 vs 0.309), +12% tokens. **v3 remains the production prompt.** Re-running the disagreeing jobs
    showed ~3 of 10 flip between identical runs, i.e. differences of a few jobs on a 357-job set are
    within noise - judge a candidate on stable flips and on recall, not on a headline precision delta.
    Note also that the years-only data-analyst worry was overstated: every hidden Data Analyst job also
    required 2-3 years and would have been hidden by the years rule regardless.
- **`gemini_filter.classify(..., judge_background=False)`**: when `True`, requests
  `BackgroundJudgment`/`VerboseBackgroundJudgment` (`years_estimate` + `relevant_background`, no
  `fit` field at all) instead of the normal schema, and derives
  `fit = years_estimate <= MAX_YEARS_EXPERIENCE and relevant_background` **in Python**, never
  asking the model for the combined boolean. This is a direct fix for a real bug `qa/prompt_eval.py`
  found: `current`/`shortened`/`fewshot` all sometimes output `years_estimate=1` (at the exact
  `MAX_YEARS_EXPERIENCE` cutoff) yet `fit=False` anyway - the model's own `fit` field can silently
  disagree with its own extracted number. `quote_first`'s explicit step-by-step derivation reduced
  this (recall 1.00 vs `current`'s 0.97 on real data) but still asks the model to state `fit`
  itself; `judge_background=True` removes that risk entirely for the dimensions it covers, by
  never asking for `fit` at all.
- **`qa/prompt_eval.py`**: scores every variant against `ground_truth.json`, saving each
  `(variant, job)` result incrementally to `qa/data/prompt_eval_results.json` (same crash-safety
  pattern as `qa/build_review.py`'s `stage2.json` - resumable, skips already-scored pairs).
  Primary metric is **recall on the "should show" class** (minimize false negatives, per the
  lean-permissive filtering stance), not raw accuracy; reports a Wilson 95% CI on recall so a small
  gap between variants can be read as noise given the sample size actually available; token count
  is the secondary/tiebreaker axis. Writes a ranked comparison to `qa/data/prompt_eval_report.json`.
  `--limit N` scores only the first N labeled jobs, for a quick smoke test.
  - **Why precision/accuracy are unreliable here, concretely**: on the first real run `quote_first`
    scored recall=1.00 but precision=0.23 - the false positives are mostly `deleted` jobs the model was still right to call `fit=true` on
    (years-wise), deleted for an unrelated reason (company/location/interest, or - before
    `quote_first_background` - wrong profession entirely). Precision/accuracy conflate "wrong
    about years" with "right about years, wrong about everything else," which is why they're
    secondary metrics, not the ones prompt changes are judged on.
  - First real result (after `COLLECTING_GROUND_TRUTH` had gathered enough
    post-bypass data to actually exercise the blind spot): `quote_first` recall=1.00 (0 misses),
    `current` recall=0.97 (missed one job at the exact `years_estimate=1` boundary - the bug
    above), `shortened`/`fewshot` recall=0.91 each (both let the "don't infer seniority from
    qualitative language alone" guardrail lapse when they trimmed it - confirmed on a real miss:
    `shortened` output `years_estimate=0` but `fit=False` anyway, reasoning about a "Senior AI
    Engineer" title that shouldn't have influenced the years-only decision at all).

## Step 3 - Storage and dedup (SQLite)
`jobs` table:
```
id (normalized hash of job_url) PK
title, company, location, url, description
min_years, decision, reason, site, date_posted
status: 'new' | 'deleted' | 'rejected' | 'applied' | 'process'
first_seen, status_changed_at, notes
```
`notes` is free text, meaningful only for `status='process'` rows - what happened in the interview
process, why it failed, per explicit user request to record that qualitatively rather than as a
separate terminal status (see the `'interviewing'`/`'closed'` -> `'process'` merge below).
`db.update_notes()` writes it without touching `status_changed_at` (editing a note isn't a status
change and shouldn't bump the row's sort order).
`date_posted` (ISO `"YYYY-MM-DD"` string, or `NULL`) is the real posting date from the source when
JobSpy could extract one (see the scraping-patch note in Step 1) - `pipeline.py` converts the
scraped `datetime.date` via `str()`, and uses `pd.isna()` (not `is None`) to detect a missing
value, since pandas represents it as `NaN`, not `None`.
`reason` stays in the schema (dropping a SQLite column is more churn than it's worth for a
personal local DB) but `pipeline.py` no longer populates it - new rows get `NULL` there, since
`filter_job` is called with the default `verbose=False` (see Step 2) and Gemini's reason text is
`qa/`-only. `site` (`'linkedin' | 'indeed'`) is populated and shown on the dashboard.

`status_changed_at` is nullable with no table-level default (unlike `first_seen`) - SQLite
disallows a non-constant default, like a `datetime('now')` function call, on a column added via
`ALTER TABLE` to an already-existing table, which the migration path needs to do. `NULL` means
"never explicitly changed since creation," and every query treats that as equivalent to
`first_seen` via `COALESCE(status_changed_at, first_seen)` - also the semantically correct
fallback, since a status that was never touched "last changed" at creation time. `update_status`
sets it on every call.

Dedup: `pipeline.py` checks the URL hash BEFORE calling `filter_job` (not just before inserting) -
a job already in the DB is skipped without spending a Gemini call on it again. This matters more
now that Indeed's window (48h) overlaps runs a lot more than LinkedIn's does. Every job that is
classified gets inserted regardless of decision (rejected ones with `status='rejected'` immediately)
so a still-posted rejected job doesn't get re-classified on some future run either.

**`'deleted'` vs `'rejected'`**: two distinct statuses for two different things, split out after the
user noticed `/deleted` was dominated by jobs they'd never actually seen. `'rejected'` = the filter
pipeline screened the job out (`pipeline.py`'s `decision == "no"` path) before it ever reached the
dashboard. `'deleted'` = the job *was* shown as `'new'` and the user clicked Delete on it themselves.
Only `'deleted'` rows appear on `/deleted` - `'rejected'` rows are invisible by design (that's the
whole point of the filter) but still occupy a DB row so dedup remembers them. One-time migration
when this was introduced: existing `status='deleted'` rows were reclassified to `'rejected'` when
their `decision` was `'no'` (never shown to the user) and left as `'deleted'` when `decision` was
`'yes'`/`'unsure'` (shown as `'new'`, then manually deleted) - `decision` is a reliable signal here
because pipeline.py never sets `status='deleted'` directly, only `/delete/<id>` does.

**`'interviewing'`/`'closed'` merged into one `'process'` status.** Originally two statuses
(`applied` -> `interviewing` -> `closed` as a terminal "didn't work out" state), collapsed into a
single `process` status per explicit user request: an interview process that fails is recorded via
the `notes` field on the same row ("why did it fail and how did it go"), not by moving to another
status - there's no longer a dedicated terminal state to move to. `db.get_connection()` runs an
idempotent `UPDATE jobs SET status = 'process' WHERE status IN ('interviewing', 'closed')` on every
connection (same pattern as the `ALTER TABLE ADD COLUMN` migrations above it) so this is self-
healing with no separate one-off script to run.

**Persistent applied counter, independent of row counts.** `db.get_applied_count()` /
`db.mark_applied()` / `db.undo_applied()` maintain a `meta` table (`key`/`value`, currently just
`applied_count`) tracking the total number of jobs ever applied to - deliberately NOT derived by
counting rows with `status='applied'`, because:
- `applied` rows are auto-deleted after 90 days (see Retention below), which would silently shrink
  a naive `COUNT(*)` over time even though the user did apply to those jobs.
- a job moving `applied` -> `process` no longer has `status='applied'` at all, so a naive count
  would also drop it despite it still being a real, counted application.

`db.mark_applied()` (used by `/apply/<id>`) sets `status='applied'` AND increments the counter in
one call, so the two can never drift apart. `db.undo_applied()` (used by the new
`/undo_apply/<id>`, "I clicked Apply by accident") reverses both: back to `status='new'` and
decrements the counter. Moving `applied` -> `process` (`/interview/<id>`) deliberately does NOT
touch the counter - explicit user requirement, since that's the same application continuing, not a
new one. One-time seed when this was introduced: `applied_count` was initialized to
`COUNT(status IN ('applied', 'process'))` at migration time (the best available reconstruction from
existing data - older rows that had already been through the pre-existing weekly-equivalent cleanup
by that point, if any, aren't recoverable, but none had at that point in practice).

**Stale-job expiry**: `db.expire_old_new_jobs(conn, days)` moves `'new'` rows posted more than
`days` ago (`date_posted`, falling back to `first_seen`) to `'rejected'`, with
`reason = "Expired: posted more than N days ago"`. `pipeline.run()` calls it with
`config.MAX_JOB_AGE_DAYS` (4) at the end of every run; the dashboard's "Clear jobs older than [N]
days" form (`POST /clear_old`) calls it with whatever N the user types. `'rejected'` rather than
`'deleted'` on purpose: the user never looked at these, so they must not appear on `/deleted` or
become "didn't want it" ground-truth labels, and keeping the row keeps its dedup memory.

**Retention**: `db.cleanup_old_rows()`, called once at the end of every `pipeline.run()`,
permanently `DELETE`s rows per `db._CLEANUP_RULES` - a per-status day threshold, not one blanket
number: `new`/`deleted`/`rejected` at 7 days, `applied` at 90 days (long enough that an open
application doesn't vanish from view after a week, per explicit user request). `process` has no
entry in `_CLEANUP_RULES` at all and is never auto-deleted - kept indefinitely so its `notes` stay
available; neither is a `closed` row with `was_process` set (a finished process), for the same
reason. Losing an `applied` row after 90 days never loses the *count* of it, since
`applied_count` (above) is independent of the row's existence.
Accepted trade-off: deleting a `new`/`deleted`/`rejected` row also erases its dedup memory, so if
that exact posting is still live and gets scraped again later, it could reappear as "new" -
considered rare/minor enough to accept rather than keeping a permanent "expired-but-remembered"
record.

**Closing silent applications (user decision 2026-12-01).** `db.close_stale_applications()` runs
at the end of every real `pipeline.run()`, after the Gmail agent: an `applied` or `process` job with
no activity for `db.STALE_DAYS` (30) -> `closed`, with the note "[date] Auto-closed: no reply in 30
days". Activity (`db.last_activity`) = the latest of the status change, any email about the job in
`email_suggestions` (pending ones too) and any `[YYYY-MM-DD]` note line - the status date alone was
misleading, since accepting the Gmail backfill re-dated old processes to Nov 7. The applied counter
is untouched. `was_process` ('1' once a job has ever been in `process`, set by `update_status`)
keeps a closed process recognizable: it is never auto-deleted, Reopen sends it back to Processes
instead of Applied ("Reopen as process" on the Closed tab), and `interview_prep` still reads its
notes. An Inbox email about a closed job still works: an interview/home task moves it to process,
and an ambiguous match treats an auto-closed job (never answered) as open.

## Step 4 - Display
- **Current phase:** local HTML on top of Flask - deliberately chosen first because it's easy to develop and debug against (just refresh the page) before adding the complexity of a bot.
  - Four pages, each with a `New | Deleted | Applied | Processes` nav bar (plain links, no
    client-side routing) to jump between them - these are the "windows" the user asked for,
    implemented as pages within one Flask app/browser tabs rather than separate server processes:
    - `/` (`dashboard.html`) - `status='new'`, unchanged behavior.
    - `/deleted` (`deleted.html`) - `status='deleted'` only (jobs the user actually saw and chose
      to delete - see the `'deleted'` vs `'rejected'` split above; auto-rejected jobs never appear
      here). Two actions: "Restore" (`POST /restore/<id>` -> `new`, for an accidental delete) and
      "Apply" (reuses the existing `POST /apply/<id>` as-is - it already sets `status='applied'`
      unconditionally regardless of prior status, so applying straight from a deleted job needed no
      new route).
    - `/applied` (`applied.html`) - `status='applied'` only. Header shows both the count of
      currently-open applications and `db.get_applied_count()` ("3 open · 4 applied all-time") -
      the second number survives the 90-day cleanup, the first doesn't. Two actions: "Move to
      Process" (`POST /interview/<id>` -> `process`, doesn't touch the counter) and "Undo"
      (`POST /undo_apply/<id>` -> `new`, decrements the counter - for an accidental Apply click).
    - `/processes` (`processes.html`) - `status='process'` only, i.e. active or finished interview
      processes (see the `'interviewing'`/`'closed'` merge above). No status-changing action at
      all - instead, an inline textarea + "Save notes" button (`POST /notes/<id>`) for recording
      how it went or why it failed, per explicit user request. Split out from `/applied` per
      explicit user request to keep "jobs I applied to" and "jobs I'm actively in process with" as
      separate tabs rather than one combined list with conditional buttons.
    - Every form that a route shared across pages (`/apply`, `/delete`, `/interview`) can be reached
      from carries a hidden `next` field, so `app._redirect_back()` returns the user to whichever
      page they actually clicked from instead of always landing on `/`.
  - endpoints: `/delete/<id>`, `/restore/<id>`, `/interview/<id>` - thin wrappers around
    `db.update_status`; `/apply/<id>` and `/undo_apply/<id>` wrap `db.mark_applied`/
    `db.undo_applied` instead (status change + counter adjustment together, see Step 3); `/notes/<id>`
    wraps `db.update_notes` (no status change).
  - the dashboard only shows rows with `status='new'`
  - Shows title, company, location, a site badge (LinkedIn/Indeed), the expandable job
    description, and Applied/Delete actions. Deliberately no decision/years badges - a job
    appearing on the dashboard already means Gemini approved it, so per user direction ("I'd
    ideally only want to press on the links and that's it") those badges were never adding
    information worth the visual clutter. `min_years`/`reason` are still in the DB row if ever
    needed later, just not surfaced in this template.
  - Each job shows "Posted N days ago" (from `date_posted`) when the source gave a real date, or
    "Added N ago" (from `first_seen`) when it didn't - `app._format_posted` picks whichever is
    available, so the display always has something rather than a blank when a source lacks the
    data. Computed in the `/` route (`dict(row)` + a `posted_display` key) rather than in the
    template, since Jinja doesn't parse dates.
- **"Add a job by hand"** (collapsible form on New, `POST /add_job`, and the MCP `add_job` tool -
  both call `manual_jobs.add_job`): title, company, optional link/location/pasted description - for
  a job the scraper missed (usually a search term it doesn't cover), or one with no posting at all
  (a relative emailed it - link optional since 2026-12-02). Manual entry on purpose (user: rare
  enough that filling a form beats a fragile fetcher; `scripts/add_job.py` still fetches LinkedIn
  links from the command line). Skips the filter, `reason = db.MANUAL_REASON` ("Added by hand"),
  which `expire_old_new_jobs` never expires. A LinkedIn link is rewritten to the scraper's
  `/jobs/view/<id>` form so dedup still matches; other links keep their URL with `site='manual'`.
  **No link:** `url` is NULL, `site='manual'`, and the id is a hash of `manual:` + normalized
  company + title - so adding the same job twice is caught (no date in it on purpose: re-adding a
  job you already applied to says which tab it's on instead of duplicating it). Every "Open
  listing" link is hidden when `url` is empty. **Content dedup** (`dedup.check`) runs on every
  manual add: a copy of a job first seen in the last 3 days *is* that job; an older look-alike of
  one the user acted on is added with `similar_to`. Already in the DB: rejected/deleted -> back to
  New, otherwise a notice (or the tool's message) names the tab it's on.
- A "Clear jobs older than [N] days" form (`POST /clear_old`, defaults to `config.MAX_JOB_AGE_DAYS`,
  asks for confirmation) - see "Stale-job expiry" in Step 3.
- A "Last scraped: X ago" line and a "Scrape Now" button (`POST /scrape`) let the user trigger a
  scrape on demand instead of waiting for the next scheduled one - see Scheduling below for how
  this interacts with the automatic schedule. Runs in a background thread (`threading.Thread`) so
  the request returns immediately rather than blocking on the several minutes a full scrape takes;
  the progress file (Step 1) plus a module-level `_scraping_in_progress` flag stop a double-click
  or a click during a scheduled run from starting two concurrent scrapes against the same DB, and
  the page shows a disabled "Scraping… LinkedIn 3/9" button while one (either kind) is running. The page never reloads itself: it used to
  (`<meta refresh>` every 10s), which closed any open description and jumped the list mid-read.
  Now a small script polls `GET /scrape_status?since=<page load time>` (every 10s while scraping,
  60s otherwise - so it also notices scheduled scrapes) and shows a "N new jobs found · Show them"
  toast; the page reloads only on that click. The button and "Last scraped" update in place. `app.run(..., use_reloader=False)`: the debug reloader spawns a second process,
  which would double-fire that background thread.
- Telegram was considered (inline Applied/Delete buttons pushed to chat) and explicitly dropped:
  since the computer needs to be on regardless for any of this to run, a pull-based dashboard the
  user opens when they want is simpler than maintaining a push-notification bot for no real gain.

## MCP server (`mcp_server.py` -> `src/jobbot/mcp_server.py`)
Exposes the jobs DB to an LLM client (Claude Desktop / Claude Code) over stdio, so the user can say
"I have an interview Wednesday with Acme" in chat and the model calls the tools itself.
- SDK is `mcp` **2.x**: `FastMCP` is now `mcp.server.mcpserver.MCPServer`. Anticipated failures
  must raise `ToolError` - any other exception is treated as a crash and its message is hidden
  from the model (it only sees "Error executing tool X").
- Tools: `search_jobs`, `get_job`, `add_job`, `mark_applied`, `move_to_process`, `add_note`, `get_stats`,
  `get_profile`, `suggest_profile_update`; prompt: `interview_prep(company, stage)`; resource: `profile://me`. Job tools
  wrap `db.py`, so status rules match the dashboard. `add_job` shares `manual_jobs.add_job` with the
  dashboard form (link optional - see "Add a job by hand"); its docstring tells the model to call it
  only after `search_jobs` found nothing, never to invent a link, and to follow with `mark_applied`
  if the user already applied. The Gmail agent's allowlist keeps it read-only, so it can't add jobs.
- **Candidate profile** (`data/profile.md`, gitignored - personal, repo is public; path override
  `JOBBOT_PROFILE_PATH`): the user's master record - skills with honest levels, every project,
  home assignments, courses, interview stories. Exposed both as a resource (user-attached in
  Claude Desktop) and as the `get_profile` tool (model-fetched - Claude Desktop doesn't let the
  model read resources on its own). It is the source of truth for future resume tailoring:
  select and rephrase from it, never add. `suggest_profile_update` lets the model capture
  new facts from chats, but only into an append-only "Pending review" section at the end - it never
  edits the rest, and `get_profile` tells the model pending items are unverified (never resume
  material) until the user moves them in by hand. Drafted from the resumes + transcript in the user's
  Google Drive "Job Search" folder; the national ID on the transcript is deliberately left out.
  `move_to_process` on a not-yet-applied job (applied outside the dashboard) calls `mark_applied`
  first, so the applied counter is incremented exactly once per job on every path.
- Notes are appended with a date stamp, never overwritten. Interview prep stays in the chat, not
  in `notes` (per user decision), so notes remain the user's own record.
- Nothing in the server may print to stdout - stdout is the protocol channel.
- `qa/test_mcp_server.py` spawns the server as a subprocess like Claude Desktop does and checks
  every tool against a throwaway DB (`JOBBOT_DB_PATH` env override in `paths.py`).
- Claude Desktop here is the Microsoft Store build: its config is at
  `%LOCALAPPDATA%\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Roaming\Claude\claude_desktop_config.json`.

## Test tooling (`qa/`)
A permanent, checked-in QA tool for manually auditing the filter pipeline - separate from and
never imported by the production path (`pipeline.py`/`db.py`/`app.py`), but built entirely from
the same shared modules (`scraper.py`, `filters/*`) via normal imports, so a fix to the title
filter or the Gemini prompt applies to both automatically with nothing to keep in sync by hand.
(`qa/collect_ground_truth.py`, `qa/prompt_variants.py`, `qa/prompt_eval.py`, and
`qa/purge_filtered_rows.py` are the prompt-eval project's tooling - see "Prompt-engineering
evaluation" above.)

- `qa/build_review.py` - the one entry point:
  - `python qa/build_review.py` - reuses the frozen dataset in `qa/data/frozen_test_scrape.csv`
    and (re-)classifies it. Only touches jobs that aren't already fully classified - an `"error"`
    status (e.g. a quota wall) is retried, everything else is left alone - so re-running after
    fixing a quota issue or a prompt bug doesn't burn calls re-doing settled work.
  - `python qa/build_review.py --rescrape` - takes a fresh scrape first (overwrites the frozen
    CSV and invalidates any partial classification), for when you deliberately want current data
    rather than testing a code change against a fixed dataset.
  - Classifies with `verbose=True` (wants the `reason` text) and writes progress to
    `qa/data/stage2.json` after every single job, not just at the end - a crash or quota wall
    partway through must never lose completed work (this was a real incident earlier: an early
    version only saved at the very end, and the very last job hitting a `continue` path skipped
    the save entirely, silently leaving a `null` in the output that crashed the review page's JS).
  - Ends by merging classifications into `qa/data/frozen_test_scrape.json` and writing the final
    standalone page to `qa/data/review.html`, ready to hand to the Artifact tool to publish -
    publishing itself is a manual/Claude-side step, the script has no way to call it.
- `qa/review_template.html` - the review page itself: three independent lenses (All / Regex on
  title / Gemini), each with its own stats row and status-filter dropdown, so each stage's effect
  can be judged in isolation rather than only as a combined pipeline result. Shows the job's
  `search_terms` provenance (which `config.SEARCH_TERMS` found it) as chips - production doesn't
  carry this field into the DB at all, it's purely a test-time debugging aid.
- `qa/data/` - the frozen dataset and build artifacts, checked into the repo (exempted from the
  blanket `*.csv` gitignore rule) so "once in a while" means deliberately building on or replacing
  a known dataset, not starting from nothing each session.

## Scheduling
Everything runs locally on the user's machine - no external server or always-on service needed.

**One self-throttling entry point, not a separate scheduler process.** `pipeline.run(force=False)`
checks `scrape_state.hours_since_last_scrape()` (a UTC timestamp persisted in `data/scrape_state.json`)
before doing any work: if less than `config.SCRAPE_INTERVAL_HOURS` (6) has passed, it prints one
line and returns immediately. This makes it cheap enough to invoke very frequently regardless of
whether that invocation actually ends up scraping.

- **Windows Task Scheduler**: one task, `JobBot-Pipeline`, triggered every 15 minutes all day,
  running `venv\Scripts\pythonw.exe pipeline.py --log-to-file` directly (no `.bat`/`cmd.exe`
  wrapper) with the project root as working directory. Almost every firing is a fast no-op; real
  scraping happens roughly every 6 hours - and immediately after a gap, via two settings on that
  task (Settings tab):
  - **`pythonw.exe`, not `python.exe`, and no `.bat` in between**: a console-subsystem process
    (`python.exe`, or `cmd.exe` when Task Scheduler runs a `.bat` file) always briefly flashes a
    window when launched, even with the task's own "Hidden" setting off - that "Hidden" flag only
    controls Task Scheduler UI visibility, not the launched process's own window. `pythonw.exe` is
    a GUI-subsystem build of the same interpreter with no console at all, baked into the exe
    itself, so nothing ever flashes regardless of how it's launched. Since `pythonw` has no real
    stdout to print to, `pipeline.py --log-to-file` (only used by this task, not manual runs)
    redirects `sys.stdout`/`sys.stderr` to `logs/pipeline.log` (gitignored) itself before running, so
    scheduled-run output isn't silently lost.
  - **"Run task as soon as possible after a scheduled start is missed": ON.** The standard Windows
    mechanism for "computer was asleep/off when a trigger was due" - the moment the machine is
    next on, Windows fires the missed run itself. Covers both sleep and full shutdown with one
    setting; no custom wake/unlock trigger logic needed.
  - **"Wake the computer to run this task": OFF** (explicit user choice - screen/sound behavior on
    forced wake varies by machine and wasn't worth the uncertainty). A run due while asleep is
    simply skipped, then caught up by the setting above once the computer is naturally on again.
- **Dashboard "Scrape Now" button** (`POST /scrape` in `app.py`) calls `pipeline.run(force=True)`,
  bypassing the throttle - and since it updates the same `data/scrape_state.json` the scheduled path
  reads, this is exactly "resets the timer" for the next automatic check, with no separate logic
  needed to keep the two in sync.
- **A manual click and a scheduled run are two independent OS processes with no lock between
  them** - Task Scheduler's "ignore new instance" setting and the dashboard's in-memory
  `_scraping_in_progress` flag each only guard against double-firing *within* their own path, not
  across the two. `db.get_connection()` uses `timeout=30` (vs. Python's 5s default) so a genuine
  write collision waits instead of erroring, and `db.insert_job` catches `sqlite3.IntegrityError`
  as a normal "already inserted by the other process" rather than crashing - confirmed with an
  actual two-thread test that races both through the exists-check before either writes (the real
  TOCTOU window): one insert succeeds, the other returns `False` cleanly. Worst case on a genuine
  overlap is a few duplicate Gemini calls on whatever job both happened to pick up, not a crash.
- **Covering a long gap**: `hours_since_last_scrape()` is passed into `scraper.scrape_all` as
  `hours_old_override`, so a run after a 2-day gap asks for a ~48h window instead of the normal
  ~6h one, catching what was posted during the gap - capped at `config.MAX_JOB_AGE_DAYS` (4 days).
- **A run that crashes never updates `scrape_state.json`**, so the next run retries with an even
  wider window - this is how a single NaN `company` value (pandas' missing value is a truthy float,
  so `row.get("company") or ""` didn't catch it) silently broke every scrape from 2026-09-23 to
  2026-10-11 while the dashboard just showed "Last scraped: 18 days ago". Fixed with
  `pipeline._text()` for every scraped text field, plus a per-row try/except in `pipeline.run()` so
  one bad row is logged and skipped instead of sinking the run. If "Last scraped" ever looks stale
  again, check `logs/pipeline.log` / `logs/app.log` for a traceback first. Known limit: `RESULTS_WANTED_PER_TERM` (200) is
  a ceiling, not unbounded - an extremely long gap could in principle have more than 200 new
  postings for one search term, in which case only the most recent 200 are captured. Not solved
  (would need real backfill/pagination beyond the ceiling); acceptable given how rare a multi-day
  gap should be in practice.
- **The dashboard used to not survive a reboot at all.** Unlike the pipeline, which has always
  been a real Task Scheduler task, `app.py` was only ever started by hand (a tool call, or a
  double-click on `start_dashboard.bat`) - nothing registered it to come back after a restart, so
  a reboot (or just closing whatever window/session had launched it) always silently killed it.
  Fixed with a second Task Scheduler task, mirroring the pipeline one:
  - **`JobBot-Dashboard`**: trigger "At log on" for this Windows user (not "At startup"/SYSTEM -
    the app reads/writes files under the user's own profile, so it needs the user's own logon
    session, not a SYSTEM one), action `venv\Scripts\pythonw.exe app.py --log-to-file` directly (no
    `.bat`/`cmd.exe`, same reasoning as `JobBot-Pipeline` - avoids a console flash at every login).
    `app.py --log-to-file` (mirrors `pipeline.py`'s flag) redirects `sys.stdout`/`sys.stderr` to
    `logs/app.log` (gitignored) since `pythonw` has no real stdout to print to.
- **`start_dashboard.bat`** at the project root - the manual path: checks whether something is
  already listening on port 5000 (`Get-NetTCPConnection -LocalPort 5000 -State Listen`) before
  starting a new `venv\Scripts\python.exe app.py` (visible console - the user explicitly wants to
  be able to see this one, unlike the scheduled tasks), then always opens the dashboard in the
  default browser. The port check matters because `JobBot-Dashboard` (above) is very likely
  already running by the time anyone clicks this - without it, a click would try to bind port 5000
  a second time, fail immediately, and print a spurious "address already in use" error. A desktop
  shortcut ("JobBot Dashboard.lnk", created via `WScript.Shell`'s `CreateShortcut`, target =
  `start_dashboard.bat`) gives one-click access to open the dashboard regardless of whether the
  auto-start task already has it running - the "even a desktop button" part of the request.
- **`run_pipeline_task.bat`** - no longer used by Task Scheduler (see above - the scheduled task
  now calls `pythonw.exe` directly to avoid the console flash a `.bat` file causes). Kept as a
  convenience for manually triggering a real, visible-console pipeline run outside the dashboard.

## Roadmap (step order)
1. Scrape LinkedIn + Indeed with JobSpy -> DataFrame/CSV
2. Add years-of-experience filtering (title/language/Gemini)
3. Build an HTML view for comfortable browsing + delete/applied buttons
4. Run in the background without manual terminal commands (self-throttling pipeline + Task
   Scheduler + a dashboard "Scrape Now" button - see Scheduling)
5. Monitoring and improvement - tune the title filter/prompt based on real-world mistakes; the
   permanent `qa/` tool exists for exactly this

## Gmail agent (built 2026-11)
Reads new emails, recognizes ones about the user's applications, matches them to a job in the DB,
and *suggests* the status update in an Inbox tab - the user accepts or dismisses each one. Never
changes data on its own. **Personal results (counts, which companies, eval history) live in the
gitignored `CLAUDE.local.md`, not here - the repo is public and the user doesn't want which jobs
they apply to, or how many, to be visible. Keep real company names and counts out of committed
files (code comments, prompt examples and tests use made-up companies).**
- **Flow:** `gmail_agent.run()`: fetch new mail since the last check (`gmail_client`, Gmail API,
  read-only scope) -> cheap pre-filter (`gmail_prefilter`, no AI: Promotions/Social, own sent mail,
  job-alert senders, login/verification mail) -> classify (`gmail_classifier`, one Gemini call) ->
  match to a job (`gmail_matcher`, the agent) -> store one `email_suggestions` row per application
  email -> Inbox tab. Runs at the end of every real `pipeline.run()` scrape (lazy import, own
  try/except - a Gmail failure never fails the scrape), or by hand via `scripts/gmail_run.py`.
  Checkpoint `data/gmail_state.json` only advances when every email matched (one retry per email -
  a network `httpx.ReadError` once killed a whole run). First run backfills 60 days.
- **Stack:** LangGraph + Gemini (already billed) for the matching agent, calling the project's own
  MCP server - the same tools serve Claude Desktop and this agent. Chosen partly because "agentic AI
  frameworks" was a gap a recruiter pointed out; Claude Agent SDK would need a separate Anthropic API
  account. **No `langchain-mcp-adapters`**: it pins `mcp<2`, and installing it silently downgraded the
  SDK and broke the server (mcp 2.x API); `gmail_matcher.mcp_tools()` does the MCP -> LangChain tool
  wrapping in ~20 lines instead.
- **Classifier:** one structured Gemini call -> `evidence` (the decisive sentence, quoted first -
  same trick as the job filter), `type` (confirmation / rejection / interview_invite /
  home_assignment / recruiter_outreach / other_update / unrelated), `company` (the employer, never
  the ATS that sent it - Comeet, Workday, Greenhouse...), `role`, `job_reference` (requisition ids,
  for telling same-company applications apart). Shares `gemini_filter`'s client/throttle (one API
  key, one rate limit). Strips quoted reply history first (`strip_quoted`) - a real miss judged a
  reply by the text it quoted. Hebrew emails name companies in Hebrew; the eval accepts `|` aliases.
- **Matching agent:** LangGraph loop `agent -> tools -> agent`, ending when the model calls
  `submit_match` (`tool_choice="any"`, so it never answers in free text; recursion limit 16). Talks
  to `mcp_server.py` over stdio with an **allowlist of read tools** (`search_jobs`, `get_job`) - it
  cannot write. Prompt rules that mattered: a date rule (the user marks a job applied the day they
  apply, so an email can't be about an applied job dated days after it - reposts of the same role
  are common), a job reference in the posting beats dates and titles, try the English name for a
  Hebrew one. `recruiter_outreach` skips matching in code. Answers `job` / `ambiguous` (+ all
  candidates) / `not_in_db`. Verified to work under `pythonw` (the scheduled path spawns the MCP
  server with no console).
- **What Accept does** (`gmail_suggestions.py`, pure rules, built **at display time** from each
  job's current status so a card never proposes something stale; Accept recomputes the card
  server-side - the form only carries its key):
  | Email | job `new`/`deleted` | job `applied` | job `process` |
  |---|---|---|---|
  | confirmation | -> applied (+counter) | nothing | nothing |
  | interview invite / home assignment | -> applied, then process | -> process + note | append note |
  | rejection | -> closed | -> closed | -> closed + note |
  | recruiter outreach | shown in Inbox, no DB action | | |
  A card whose latest status email is a rejection shows its change badge in red, not green.
- **Decisions:**
  1. Rejection of a not-yet-interviewed application -> **`closed`** status (own tab), so Applied
     only shows applications still waiting on an answer. **Since 2026-12-01 a rejected `process` row
     is closed too** (it used to stay in process with a note, and finished processes piled up on the
     Processes tab); the rejection is still a dated note. Applied counter untouched either way. `closed` is a live status again - the old
     per-connection migration that folded `closed` into `process` was narrowed to `interviewing`
     only, or every close would have been silently undone.
  2. Emails about a job not in the DB (applied on a company site / referral) -> **"Add to JobBot"**
     with company/role from the email (id = hash of `gmail:<message_id>`, `site='gmail'`), so the
     counter and tabs cover every application. An outside application that ever had an interview or
     home task is added as `process` (a later rejection becomes a note, per decision 1).
  3. **One card per job:** a job's pending emails are grouped; the card proposes one change from the
     latest status-bearing email. Outside applications group by Gmail thread, or same company with a
     compatible role (one outside application had split into several cards, and accepting each
     would have created duplicates).
  4. **Ambiguous match -> act on the oldest application, don't ask.** When an email fits several
     applications at one company and nothing in it says which, the card targets the one applied to
     first - companies tend to answer in order. The model only reports `ambiguous` + candidates;
     Python picks the oldest (same split as `fit` in the job filter), skipping ones already closed.
     The note records that it was a guess, but only when the card changes a status. "Ambiguous"
     between duplicate scrapes of one posting is treated as a plain match. **A wrong guess is
     undone (2026-12-02):** when an interview/home task arrives for a job a guessed rejection
     closed, the card moves it to process as usual and, if exactly one other candidate of that
     rejection is still open, also closes that one ("also closes: X" badge) with the rejection and
     why it moved in its notes. Several open candidates -> nothing else closes, a note names them.
     The guessed job is recognized by its "[date] Matched by guess" note plus the accepted
     ambiguous rejection row (the email row doesn't store which candidate was picked).
- **Eval tooling (`qa/`):** `gmail_dataset.py` (save pre-filtered mail with bodies),
  `label_emails.py` (port 5001, review labels), `gmail_eval.py` (classifier), `gmail_match_eval.py`
  (matcher, fed the classifier's saved output so the two are scored separately), and
  `test_gmail_suggestions.py` (every Accept rule against a throwaway DB). Data and labels are
  `qa/data/gmail_*.json` - gitignored (personal mail).
- **Gotchas:** Google OAuth apps left in "Testing" mode lose their refresh token after 7 days - the
  app is published "In production" (unverified is fine for personal use; Google requires a homepage
  and privacy-policy URL for that, hence `PRIVACY.md`). Token/credentials files live in gitignored
  `data/`.

## Resume rendering (`src/jobbot/resume/`) - first step of resume tailoring
Content and layout are separate: a resume is JSON data, `template.html` is the design (a copy of
the user's Google Slides resume: Poppins, 210x300mm page, grey sidebar), and `render.py` turns it
into a PDF with headless Chromium (Playwright `page.pdf()`). Chosen over editing Google Slides via
its API: the Slides resume is one big text box (bullet edits mean character-index surgery), the API
can't tell when text overflows the page, and the Slides print path had lost the LinkedIn link.
- **Every render is checked** and raises `ResumeCheckError` instead of returning a broken resume:
  main column and sidebar each end above the page bottom (reports free mm - the tailoring step
  will use it to decide whether to drop a bullet), the PDF is 1 page, every URL in the data is a
  real link annotation in the PDF (read back with pypdf), and Poppins actually loaded.
- Fonts are bundled in `resume/fonts/` (OFL) and embedded base64, so rendering needs no network.
- Slides' "115%" line spacing is relative to Poppins' tall natural line height - about 1.35 in CSS.
- **One source of resume content** (`resume/content.py`): `data/resume/blocks.json` holds every
  approved block - fixed sections (contact, education, military, languages), About Me versions,
  each project's approved bullets + title + link, and the skill pool. A resume (the main one,
  `data/resume/main.json`, or a per-job one) is a *selection*: About Me text, chosen projects with
  their bullets, sidebar skill groups. `assemble()` merges in the fixed blocks for rendering.
  `check()` makes an unknown project or a skill outside the pool an **error**, and a bullet whose
  wording isn't approved only a **warning** - the user may edit wording on purpose. All of
  `data/resume/` is personal and gitignored.
- **Resume tab** (`/resume`, `resume/web.py` blueprint + `templates/resume_main.html`): edits the
  main resume. Editor on the left (About Me with a pick-a-saved-version dropdown; projects and
  bullets added/removed/reordered; skill groups with chips from the pool only), live preview on the
  right - the server fills the real template via the real `assemble()` on every change (debounced,
  stale responses dropped), and the browser measures fit in the preview iframe the same way
  `render.py` does ("Fits · N mm free" / "Too long by N mm"). **Save** re-checks server-side,
  renders the PDF to a temp file first and only then replaces `main.json`/`main.pdf`, so a resume
  that fails any check is never saved. **Editing a bullet on this page changes its approved wording**
  in `blocks.json` (sent as `{project, old, new}` replacements, confirmed in a dialog) - main is
  the master copy. Open/Download PDF serve `data/resume/main.pdf` as "<name>.pdf".
- **Adding skills in the editor:** each sidebar group's "Add skill" list shows only its own pool
  group (matched by name, with aliases like Databases -> Data; an unmatched group lists the whole
  pool). A skill can also be typed: if it isn't in the pool, `POST /resume/pool/add` adds it to
  that pool group in `blocks.json` first (so `check()` accepts it) - it's then usable on every
  resume, and like any new skill it isn't a filler of any project.
- **Relevant Coursework** in the pool is the full CS-department transcript (Jewish-studies electives
  left out), not a selection. The tailoring agent puts the coursework group first or last
  (`tailor._place_coursework`, whichever end is nearer the model's ranking) - never between skill
  groups; last means just above Languages.
- **Per-job resumes** (`/resume/job/<id>`, same `resume_editor.html` in `mode="job"`): a "Resume"
  button on New / Applied / Processes cards ("Resume (draft)" / green "Resume ✓" once one exists).
  Opens the editor starting from the current main resume, plus the job (posting link, collapsible
  description to read while editing) and a live "Changes from your main resume" list. Here a bullet
  edit is **for this job only** - it stays in the job's selection as unapproved wording (a warning)
  and `blocks.json` is never touched. **Apply flow** (user's steps, 2026-11-12): pressing Resume on
  a job with nothing saved **starts the AI draft automatically** (a stored draft is the baseline, so
  leaving without approving doesn't warn unless it was edited); the bar has **Open listing ↗** and
  **"Approve, save & mark applied"** - one click saves the PDF to Downloads, posts to `/apply/<id>`
  (so the resume freezes as sent) and returns to New with a "moved to Applied" notice (`?moved=`).
  No Save draft button - the user doesn't keep drafts; the AI draft is stored anyway for the
  feedback step. An accidental approve is undone with Undo on the Applied tab. Approve copies the PDF to the real Downloads folder (read from the registry) as `<name>.pdf`, **replacing**
  the previous one - a browser download can't overwrite, it makes "<name> (1).pdf"; the server can,
  since it runs on the user's machine. A file held open by a viewer -> a clear "close it and press
  Approve again" message, and the job is not marked applied. "Reset to main" and "Make this my main resume" (refused while
  the job version has reworded bullets - main holds approved wording only). Stored by
  `resume/job_resumes.py` as `data/resume/jobs/<id>.json` + `.pdf`, with a snapshot of the job
  (job rows get auto-deleted by retention, the resume shouldn't lose its context) and
  `main_at_start` - the main resume it was compared to, kept for the later feedback step. The fit
  badge and save messages report the tighter of the two columns.
- **Editor layout (both modes):** every editor section (AI draft, Changes from main, About Me,
  Projects, Skills) is a collapsible `<details class="section">`, closed by default, opening in
  place and pushing the rest down - per user request, to focus on one section at a time. Each
  header shows a one-line summary of its contents. On a job's page, About Me opens to one card per
  version the draft offers (Ownership / Growth, or one "For this kind of job"; drafts from before
  2026-12-07 show Strengths / Personal) plus Main resume - each editable, "Use this" puts one on
  the resume; the chosen style and all texts are saved with the job (`about_style`, `about_texts`).
- **Sidebar structure and length (2026-12-07)** - replaces the group names, group order, "cut from
  the last group" and lone-group rules in the next bullets. Five fixed skill groups (the pool groups in
  `blocks.json`): AI & Machine Learning, Programming, Backend & Frontend, Data, Developer Tools
  (Claude Code first; also Copilot, ChatGPT, Git, Linux, Bash...). Code puts every skill in its pool
  group and orders the groups (`tailor._group_order`): AI first for AI / ML jobs and any job whose
  posting emphasizes AI (`ai_emphasis`: the model quotes it, a passing mention doesn't count); data
  jobs Programming -> Data -> AI -> Backend & Frontend; the rest Programming -> Backend & Frontend
  -> Data -> AI. Developer Tools always ends the skills; coursework first or last, as before. Inside
  a group: Java / Claude Code first, then what the posting asks for, then pool order - except
  Backend & Frontend: backend skills, then frontend, each side in the model's ranking.
  `blocks.json` `general_skills` (Linux, Bash, PowerShell - university, no project) may appear unasked
  on any resume, like a chosen project's fillers; they still show under Developer Tools.
  A sixth group, Networking (TCP/IP, UDP, HTTP, DNS - basic, from the course), and "REST APIs" show
  only when the posting asks; Networking sits just above Developer Tools.
  **Leftover space -> AI group** (user, 2026-12-27; `tailor._fill_ai_group`, after `_fit`): with
  JobBot on the resume, the missing ones of LLM APIs, AI Agents, Prompt Engineering (that order) are added, all
  or none, if the page still passes its checks; then Computer Vision the same way when ScanMate is
  on it too. A new AI group goes just above Developer Tools.
  **Length limit:** the line over Languages may not be lower than the Military Service line
  (`render.py` refuses it, so Save does too; the fit badge shows it). Cut order: extras, role,
  related, asked; never core (GitHub is no longer core: Git is enough, GitHub shows only when the
  posting names it - user, 2026-12-07). A heading costs about 2 skills of space. `qa/test_sidebar.py` covers it.
- **Sidebar = justified items only** (user caught JavaScript/TypeScript/three databases kept on
  every draft - a prompt target "about as long as the main resume's" made the model pad with the
  main sidebar). No length target now; each item carries a `layer`: asked (posting names it),
  related (close substitute: Kotlin -> Java), core (`tailor.CORE_SKILLS` = Java, Python, SQL, Git -
  added by code if missing, never dropped by `_fit`), role (typical for the role, unnamed; code caps
  at 3). **Relevant Coursework** is a `skill_pool` group in `blocks.json` (short course names from
  the transcript); the agent picks 2-4, code keeps courses in that one group. Groups are ordered
  most relevant first, so `_fit` cuts sidebar overflow from the last group. The AI panel lists
  "Why each sidebar item" (layer + the posting's words). Note: `|tojson`/`jsonify` sort dict keys,
  so anything order-sensitive (project reasons) is rendered by iterating the selection, not the dict.
  **Extras** (added after a long-shot modem role came out with a near-empty sidebar): the model also
  ranks up to 10 more pool skills that show general engineering ability (layer `extra`); code adds
  them all to their usual groups, then `_fit` trims extras least-relevant-first before anything
  else - so the sidebar fills to the bottom by relevance with no hard-coded count. Core grew to
  Java, Python, SQL, Git, GitHub, Claude Code (user: Claude Code always). Same incident fixed
  About Me copying the posting's domain ("focused on system modeling" for a candidate who has
  never done it): sentence 1's focus must be the candidate's real work, and nothing the model
  marked missing/partial in `requirements` may appear as a focus or strength.
  **Two skill levels, per project** (2026-11-12): each project in `blocks.json` has `skills` (all it
  used) and `fillers` (the subset the user is comfortable talking about - set by the user, per
  project, since comfort differs: Node.js is a filler in one project, not another). Only a chosen
  project's `fillers` may appear unasked - as `extra` or `role` (code drops a non-filler `role` item
  with a note); every other skill appears only when the posting asks for it (`asked`/`related`).
  New skills default to only-if-asked. This replaced both "any skill the chosen projects used" (let
  NumPy/OpenCV in as fillers) and, briefly, "the main resume's sidebar" (it only covers JobBot and
  ScanMate, so it failed for the other projects). The `ASKED_ONLY` constant is gone - the data holds
  it now. The "names C" check unescapes Markdown first (a posting's `C\#` had read as plain C) and ignores
  "C-level". **Fewer
  one-line groups**: pool groups Data + Databases are one group titled just "Data", Testing is in Development Tools. Groups are never merged under joined titles (user disliked "Backend & Frontend"): `_fix_lonely_groups` tops a lone item's group up with up to 2 more items from the same pool group that are fillers of the chosen projects (marked extra, trimmed first); still alone and only an extra -> left off; a lone asked/related/core item keeps its line; Claude Code alone under AI-Assisted Development is OK. `tailor._call_model` also retries dropped connections (httpx/httpcore), not just Gemini API errors.
- **Prompt structure (audited 2026-11-11, input ~9.6k -> ~7.8k tokens, no quality loss):** tagged
  parts, stable first and the job last - `<profile>`, `<resume_blocks>`, `<about_categories>`,
  `<job_posting>` (tags, not `#` headings: the profile has its own headings; `<main_about>` and
  `<length_limit>` went away with model-written About Me, 2026-12-07).
  `SYSTEM_INSTRUCTION` is the agent's **single rulebook** - the profile's "## Resume" section (the
  human-readable copy of the same rules, which had drifted) is left out, as are "What I'm looking
  for", Pending review / Interview stories / Personal, and the Basics bullets for military, contact,
  links and location (code fills contact/links; military is fixed and banned from About Me). Only
  the main *About Me* is sent - its projects and sidebar anchored the model. The old About Me
  examples (one says "Passionate") are gone too. So: **changing a resume rule means editing
  `SYSTEM_INSTRUCTION` (and the profile's Resume section, for humans) - the agent never reads the
  latter.** Each draft records `token_breakdown` (input / cached_input / output / thinking);
  typical: ~8k in, ~2k out, 2-7k thinking. Requirement calibration rules: "partial" = less of the
  same thing (not adjacent); an unmet number (GPA, years) is "missing"; evidence respects skill
  tiers.
- **About Me is no longer written by the model (2026-12-07, after a recruiter's review)** - this
  replaces the "About Me wording", "max 4 lines" shortening and Strengths/Personal parts below.
  `blocks.json` `about_library` holds the user's approved texts per job category (software
  engineer = fallback, AI engineer, ML/CV, solutions/FDE, product/TPM, QA, data, embedded,
  security), each with `ownership` + `growth` versions or one `fixed`. The model returns
  `about_category` + `independence_asked` (quotes); `tailor._pick_about` picks ownership when the
  posting asks for independence, else growth - same split as `fit` in the filter. The editor shows
  the category's versions (AI's pick preselected; a single `fixed` version is titled "For this
  kind of job") plus main; old drafts still show Strengths/Personal, and every draft keeps the
  wording it was made with. `_to_selection` also puts JobBot first for AI engineer jobs and for
  solutions jobs the model marks `ai_focused`, and ScanMate first otherwise. `qa/test_about_pick.py` covers both with made-up data. Old blocks/main are in
  `data/resume/archive/2026-12-06/`.
- **About Me wording** (picked by the user from a side-by-side of 4 variants x 4 jobs): sentence 1 is
  "<Title> who builds <1-2 broad areas>" with areas from a fixed list in the prompt (AI-powered
  applications, backend systems, data-driven applications, automation tools, end-to-end products,
  computer vision applications, mobile apps) - "focused on <...>" invited the model to stuff in
  techniques ("multi-stage processing pipelines" for a modem role). Strengths sentence 2 =
  disciplines, not tasks; Personal sentence 2 is verb-led ("Takes full ownership...") - the
  "Brings X, Y, and Z" pattern read stiff and is code-flagged.
- **About Me is max 4 lines** (`render.MAX_ABOUT_LINES`) - a 5-line Personal version pushed
  Military Service to the bottom edge. Measured, not word-counted (line count depends on font and
  column width): `render.py` measures the `#about` paragraph's height / line-height, a longer one
  fails the render check like an overflow (so Save refuses it), and the editor's fit badge shows
  "About Me N/4 lines" live, red when over. Since 2026-12-07 the agent no longer writes About Me
  (every approved library text measures 3 lines), so its character budget and the
  `_fit_about` shortening calls are gone.
- **Resume storage** (user: "I don't want 170 copies of my main resume"). Measured: a PDF is ~22 KB, the JSON 3-12 KB, but the HTML the PDF is rendered from was ~420 KB (embedded font) and unused - `render.render()` now writes it to a temp dir (`keep_html=` only for `render_resume.py`). An application sent with the main resume points to `main_versions/<fingerprint>.pdf|json` - one copy per distinct version of the main resume (fingerprint = hash of the assembled resume), shared by every application sent with it; `sent_pdf_path()` resolves which PDF a job shows. **Retention follows the job row** (user decision, keeping the existing 90-day applied rule): `job_resumes.cleanup()` runs after `db.cleanup_old_rows()` in every `pipeline.run()` and deletes a job's resume/draft files once its row is gone (new/deleted/rejected 7d, applied/closed 90d, process never), main versions no record points to, and any leftover HTML. Whole app at the time: data 15 MB (13 MB jobs.db), resumes ~0.1 MB, venv 608 MB, Playwright browsers ~2.3 GB outside the project (3 Chromium versions; JobBot uses the newest).
- **Resume lock - the version sent stays as sent** (built 2026-11-11, user requirement). `db.mark_applied` - the one function the dashboard's Apply, the MCP `mark_applied` and an Inbox Accept all use - calls `job_resumes.freeze()`: a saved/approved resume becomes `status='sent'`; with nothing saved, the main resume (what was actually sent) is copied in with its PDF. Idempotent. Gmail-found outside applications (`site='gmail'`) are never frozen - what was sent is unknown. `db.undo_applied` -> `unfreeze()` (an accidental Apply). The hook is a lazy import (resume imports db), never fatal, and warns to **stderr** (db runs inside the MCP server, where stdout is the protocol). A sent resume - or an applied job with nothing recorded (applied before this existed) - opens the read-only `resume_sent.html` (PDF preview + download); save and AI draft return 409. Applied/Processes cards show only "Resume sent". `paths.RESUME_DIR` honours `JOBBOT_RESUME_DIR` so tests never touch real resumes: `qa/test_resume_lock.py` (13 checks, made-up data), and `test_mcp_server.py` / `test_gmail_suggestions.py` now set it too (their mark_applied calls would otherwise freeze fake jobs into the real data/resume/jobs/).
- **Tailoring agent** (`resume/tailor.py`, model `gemini-3.8-flash` - stronger than the filter's
  flash-lite, affordable since it runs once per click). `thinking_level="low"`: the model call was
  32 of a draft's 35s; low cut drafts to ~16-19s (from 30-56s) with the same projects, near-identical
  sidebar, same requirement calls and equivalent About Me on the 3 test jobs. Same split as the job filter: the model
  judges, Python decides. One structured call: `requirements` first (each quoted from the posting,
  must-have vs nice, have/partial/missing with evidence from the profile - quote-first), then 2
  projects with their bullet **numbers ranked** by relevance, the sidebar, About Me, and (usually
  none) rewording suggestions. Python then copies bullets from `blocks.json` by number **in their
  approved order** - the user's bullets tell each project's story in sequence; an earlier version
  that reordered them by relevance read as buzzwords to the user, so the ranking is now used only
  as the drop order. Rewordings are never applied - the editor shows them with "Use this wording".
  Python also drops unknown projects and skills outside the pool, keeps "C" only if the posting
  names C, **puts Java first** in its group (the user's interview language), renames a "Languages"
  group (until 2026-12-07 it also wrote two About Me versions, "Strengths" and "Personal", and
  red-flag-checked them - replaced by the approved `about_library`, see the note above), and
  **fits the page by dropping the
  lowest-ranked bullet of the fullest project / last sidebar skill and re-rendering**. Every enforced
  rule becomes a visible note. The prompt gets the profile **minus** "Pending review" (unverified),
  "Interview stories" and "Personal". Drafts are stored as `data/resume/jobs/<id>.draft.json`,
  separate from the user's saved version, for the later feedback comparison. On the job's resume
  page: an "AI draft" panel (Draft with AI / Redraft, ~20-40s; requirement checklist with missing
  must-haves highlighted; why each project; notes) - a job with a draft but no saved resume opens
  with the draft in the editor. `scripts/tailor_resume.py [job_id ...]` runs it from the command
  line (default: the 3 jobs in the gitignored `data/resume/test_jobs.json`). First run: project
  choice/order, sidebar and requirement checks were good; About Me tended to inflate ("Experienced
  in designing LangGraph agents" for one agent) - left for the user's edits to decide.
- **Resume + transcript in one PDF** (2026-12-02, for applications that take a single upload):
  `?transcript=1` on any resume PDF route (main, per-job, sent) appends
  `data/resume/transcript.pdf` after the resume with pypdf, served as "<name> - Resume and
  Transcript.pdf". Merged on request, never stored. The "Download with transcript" button shows
  only when that file exists (gitignored - personal; check a new copy for the national ID before
  dropping it in).
- `scripts/render_resume.py [json] [-o out.pdf]` renders by hand (default: the main resume);
  `resume/example_resume.json` is a made-up full resume for the public repo.
- The rules for what tailoring may change per section (fixed blocks, About Me rewritten, projects
  picked with frozen bullets, skills sidebar built per job) live in `data/profile.md` under
  "## Resume". Build order (user's call: screens before the agent, so they're tested on the main
  resume first): content file -> Main Resume editor page -> per-job resume editor -> tailoring
  agent that fills the editor with a draft -> feedback review / eval set from saved edits.
- **JobBot's own resume block now covers the tailoring agent** (2026-11-23). New 7th bullet: "Built
  an AI agent that tailors my resume to each job, choosing projects and skills from approved content
  to fit one page." The main resume had only 1.8 mm free, so there was no room to add a line: three
  3-line bullets (eval harness, dashboard, MCP server) were shortened to 2 lines each. All 7 are now
  2 lines (14 total, was 15), leaving 7.1 mm free. Measured by rendering each wording option, not by
  counting words. Skills added to the JobBot block: Playwright, JavaScript, HTML/CSS (HTML/CSS is new
  in the pool, under Frontend). Of these, only JavaScript is a filler; Playwright and HTML/CSS
  appear only when a posting asks for them (user's choice). Earlier per-job AI drafts
  (`<id>.draft.json`) keep the old wording on purpose, as a record of what the AI produced. Sent
  resumes are frozen PDFs and didn't change. **Superseded 2026-12-06:** after a recruiter's review
  JobBot and ScanMate were rewritten to 4 bullets each (old blocks/main in
  `data/resume/archive/2026-12-06/`); drafts again keep the wording they were made with.

## Skill gaps (`src/jobbot/skill_gaps.py`, the Skills tab, built 2026-12-07)
Which skills the jobs the user applies to ask for and the user lacks, ranked, to decide what to learn.
- The tailoring draft's requirements also carry `gaps`: short names of the learnable skills behind
  each partial / missing one, reusing `<known_skill_gaps>` so counts add up. No extra model call.
- `db.mark_applied` copies them into the `skill_gaps` table (drafts are deleted with the job row;
  these rows never are, and hold no company or title); `undo_applied` removes them. No draft, no count.
- Points: missing must-have 3, missing nice-to-have 1, partial half. One count per application.
  AWS / GCP / Azure / "cloud" count as one skill (`MERGED`).
- The user marks each skill To learn / Learning / Have it / Ignore (`skills` table). A skill in the
  resume's skill pool is "have" automatically; a course isn't. Nothing here changes a resume.
- The ranking is personal (it lists gaps) - it stays in the DB, never in committed files.
- `qa/test_skill_gaps.py` covers it.

## Personal website (`site/itayzahor/`) - a separate git repo inside this folder
The user's personal site (TanStack Start + React, built with Lovable) was moved here on 2026-11-23
so both projects can be worked on in one place. It is **its own git repo** with its own `.git`
and remote (`github.com/itayzahor/itayzahor`, branch `main`) - run git commands for it from
inside `site/itayzahor/`, never from the JobBot root.
- **A git submodule of JobBot** (user wanted it visible as part of the project, not gitignored):
  JobBot's repo stores only a pointer to a site commit (`.gitmodules` + the `site/itayzahor`
  entry). After site commits are pushed, JobBot shows the pointer as modified - commit it when
  JobBot should point at the newer site version. A fresh clone needs
  `git clone --recurse-submodules` (or `git submodule update --init`) to get the site's files.
- **Lovable-synced:** Lovable is connected to that GitHub repo, not to a folder on disk, so moving
  it changed nothing for Lovable. Pushes to `main` show up in the Lovable editor, and edits made in
  Lovable come down with `git pull`. **Never force-push, rebase, amend or squash pushed commits**
  there - it rewrites Lovable's history and the user loses their project history (see the
  site's `AGENTS.md`). Keep `main` in a working state.
- **Portfolio (built 2026-11-23..26, uncommitted until the page is ready):** JobBot stays the
  single source of truth for project content and the main resume. `scripts/publish_site.py` merges
  `portfolio/projects.json` (public, committed - written from `profile.md` but reviewed, since the
  profile has private details) with `data/resume/blocks.json` (name, bullets, skills), copies the
  media each project names from `portfolio/media/<id>/` to the site's `public/portfolio-media/<id>/`
  (not `/projects/` - that's the page route), and `data/resume/main.pdf` -> `public/Itay_Zahor.pdf`.
  It validates first (dates, sizes, every referenced media file exists) and writes nothing on a
  problem. Preview with `npm run dev` in the site before the user pushes.
  - `/projects` cards follow the project's size (`cardTier`: xlarge/xxlarge/large = big, medium,
    small). Cards are text only - tagline + bullets + skills (6/4/3) + Read the full story + GitHub
    (when public); no summary paragraph, no demo/diagram/stat (tried and dropped 2026-11-30: user
    wants the features, like the resume). Bullets = the project's own `card_lines` (what the product
    does for a user - ScanMate's, since its resume bullets are about how it was built), else its
    resume bullets from `blocks.json` (`card_bullets` picks indices; Job Bot has 4 bullets since 2026-12-06 and shows them all), else
    its first `features`; max 4 on big
    cards, 3 otherwise. `card_emphasis` lists phrases bolded in dark rust; `publish_site.py` refuses
    a phrase that isn't on the card. Big cards are widest with the accent bar; small are narrower.
    On the desktop reel a big card's stop is 82vh, medium 64vh, small 46vh.
  - `publish_site.py` copies only changed media and deletes only stale files - it used to wipe and
    re-copy every folder, and a long-running Vite dev server then 404'd one project's files.
  - `/projects`: wide screens scroll vertically with a pinned side timeline, reels-style (a wheel
    handler moves exactly one card per gesture and ignores trackpad momentum until it stops for
    120 ms; the move is its own 320 ms ease-out, with CSS snapping paused while it runs, since the
    browser's "smooth" felt slow; CSS `snap-mandatory` covers keyboard/scrollbar; off below 640px height and for search
    results - plain CSS snapping alone snapped small wheel ticks back to the same card); under 1024px a top
    timeline + left/right swipe between cards. Per project: `start`, `end` (null = ongoing),
    `size`, `featured`, optional `short_name`. `size` (small/medium/large/xlarge/xxlarge - JobBot is
    xlarge, ScanMate xxlarge) sets the timeline dot's diameter (8/14/24/80/96 px, x0.55 on phones)
    and its shade on one orange ramp, light for small to near-black rust for the biggest. An optional
    per-project `dot` (fraction of the biggest dot) overrides the tier's diameter without changing
    the card tier - Cancer Atlas and Video Platform 0.6, Arkanoid 0.4 (user, 2026-11-30: size = build time, a semester outweighs a week; cards follow it too - Arkanoid has a medium card, but Desktop Dictation keeps its medium card despite one week, as the paid contract); the color
    is blended along the ramp by diameter, so a bigger dot is always darker. A key
    ("Bigger dot = longer build" - dot size means build time, user 2026-11-30; three sample dots) sits above the newest project and moves with the
    side timeline: the text level with the top of Job Bot's card (half the measured card height above
    the first dot). The side timeline is anchored to the cards, not to the middle of its sticky box:
    the current dot sits level with its card's center, also at page load (header showing) and before
    the box pins - it used to sit ~380 px below Job Bot's card on load. Then the three dots stacked on
    the line, growing upward, then the line. On phones it's one row above the strip. The line runs
    only from the newest project to the oldest. Year labels: anything ongoing or ending in the current year is under
    "Now" - the current year never gets its own label. The
    timeline strips use `overflow: clip`, not `hidden`: clicking a name focuses its button, and the
    browser used to scroll a `hidden` box to it, knocking the timeline out of line with the cards.
  - **Every page opens with `why`** (2026-12-01, user: think in pain -> answer / goals):
    `{label, goal, text}` - a label, one bolded goal line, 2-3 sentences of background - shown
    full width above the overview, which then reads as "What it does": numbered `features`
    (numbers, not checks - the parts of the system; no links to sections, user: too much), and
    `summary` may be empty when `why` + `features` exist (JobBot has none). Label by project kind:
    personal "The goal", degree project "Why this project" (why the topic, what appealed),
    course projects "The assignment", hiring exercises "The brief", contract "The client's
    problem". JobBot is done; the others wait on the user's background answers.
  - **Skill-titled sections** (2026-12-01, user: show the skills, not "hard parts"): a challenge with
    `skill` gets its own section headed by it (no "01", no eyebrow), with optional per-challenge
    `stats`; `conversation.after` places the chat after the section with that skill. JobBot:
    Architecture -> Prompt engineering (the LLM finds, the code decides - no filter rules shown) ->
    Evaluation (the chart) -> MCP (tool list grouped Read/Update/Profile/Prompt via
    `conversation.tools`, the Gmail agent line, then the chat) -> Resume tailoring. Reliability was
    cut (user, 2026-12-01). No top-level stats; Evaluation has no stat cards either (the chart
    shows them), and its chart rows use generic labels ("+ a second judgment", "+ an exception rule")
    so the filter's rules stay off the page. A top-level `next` line closes the page ("Learning from
    feedback": AI resume drafts vs what was sent -> an eval set for the resume agent). The
    architecture section has no eyebrow and its pipeline cards show tech as chips, no step numbers.
    "Tracker" was renamed "database" on the page (it meant the SQLite data, not the dashboard).
  - `/projects/<id>` is one template of optional blocks, in this order: overview (`summary`,
    `features`, `demo` looping video + YouTube link), `screens`, `architecture` (client + services
    with link labels, optional `store`/`parts`), `challenges` (problem / what I did / `steps` /
    `after` / `result` / `images`), `stats`, then the resume bullets + skills. Old free-form
    `sections` still render for projects not converted yet. ScanMate is the first converted one;
    its content was checked against the ScanMate2 code (YOLO decides moves, the change tracker only
    triggers - `profile.md` had it reversed and was fixed).
  - App screenshots showing the account picker, profile or friends list are left out (they show
    emails and a friend's name).
  - More blocks (2026-11-26): `status` (note above the summary), `pipeline` (linear steps +
    "built on top" branches; shares the "How it's built" section with `architecture`),
    `conversation` (chat transcript with tool calls), and per challenge `example` (made-up input ->
    model JSON -> the deciding code) and `chart` (grouped bars on one 0-1 scale, table toggle;
    two colors checked with the dataviz validator). The search indexes all of them.
  - **JobBot's page: no tracker screenshots, ever** (user: a recruiter seeing your list of other
    companies' jobs is weird) - its visuals are the pipeline, a worked example and the chat, all
    with made-up companies (Acme Robotics), and the prompt-eval chart (ratios only, no counts).
    The resume agent is shown on purpose (user: proud of it), framed by its guardrails - "can't
    lie on it". Gmail agent: one line, no numbers. The chart's numbers are the 355-job round in
    `qa/prompt_variants.py` SCORES.
  - All four projects use the blocks now (2026-11-26). Claims were checked against each project's
    repo/docs, but **the repos aren't the whole record**: Cancer Atlas's raw CDC data had 45M+ rows
    before filtering (the repo only has the filtered 153,723), and on the video platform the user did
    most of the Android work - the teammate was learning and did smaller parts, even though git
    commit counts look close to even. Don't infer size or ownership from what's left in a repo; ask.
    (Both resume bullets were briefly reworded on that wrong inference and then restored.)
    Teammates aren't named on the page.
  - **Hiring exercises (2026-11-26..29):** shown as small projects named for the problem, never
    the company (it reveals where the user applied). Portfolio-only entries carry their own
    `name`/`skills` (not in `blocks.json`). Voice Tutor (repo renamed `voice-tutor`) and the
    Approval-Rate Investigation are up; that task's brief forbids naming the real company
    anywhere public - its company/merchant ("Northwind", "Nova Markets") are fictional. The
    Playwright exercise is up as "Form Test Automation"; its repo was renamed
    `playwright-form-automation` and its history rewritten (2026-11-29, user-approved) to remove the
    company's name, brief PDF and mock-up from every commit. The paid one-week Rust/Tauri
    contract is up as "Desktop Dictation App": client-owned code, so no repo link (links are
    optional now), no client name, no product screenshots, and a `status` note offering a
    walkthrough instead. The small-claims lawsuit agent is up as
    "Small Claims Agent" (done 2027-01-02): `small-claims-agent` is a cleaned public copy, and the
    original history stays private as `small-claims-agent-original` - never push that one to the
    public repo. Chart `unit: "percent"` prints 0-1 values as %. More options:
    `demo.image` (a still instead of a video), `screens_frame: "browser"` for desktop screenshots,
    and a resume title ending in "(...)" becomes the page's subtitle.
  - **Arkanoid** (2026-11-29): the pre-AI Java/OOP course game (`github.com/itayzahor/Arkanoid`, no
    local copy - content written from a fresh clone). Media are the README's GIFs, cropped and
    re-encoded (the dithered backgrounds made a 25 MB video; denoised to ~1.8 MB). Dated 2023-05..06
    from the file timestamps in the course submission zip (the repo was only uploaded 2023-09). The
    source headers had the user's ID number; removed from the whole history (and the submission zip
    dropped) on 2026-11-29, force-pushed with the user's OK.

## To do
- **Resume tailoring feedback step** (user, 2026-12-01): learn from what the user changes. Every
  AI draft is stored (`<id>.draft.json`) next to the version the user approved, with
  `main_at_start` - compare them (About Me rewritten? projects swapped? bullets/skills added or
  dropped?) and turn the recurring edits into prompt/code fixes, plus an eval set to test them.
- ~~**About Me wording**~~ (user, 2026-12-01) - done another way on 2026-12-07: the user wrote and
  approved every About Me (`about_library`), the agent only picks. New wording = editing the
  library, not the prompt.
- **The MCP client doesn't always look a job up** (user, 2026-12-01): talking about a job in Claude
  Desktop doesn't reliably trigger `search_jobs`/`get_job`. Chosen: (1) + (2), plus "JB" in a
  message as the user's explicit "check JobBot" keyword. (1) done 2026-12-01; (2) is the user's
  Claude Desktop setting. Reconsider (3)/(4) only if this wastes context or time. Options, cheapest first: (1) reword
  the `search_jobs` docstring and the server `instructions` as a trigger ("call this whenever the
  user mentions a company, role or interview, before answering"); (2) a Claude Desktop Project with
  standing instructions to check JobBot first - Project instructions are always in context, server
  instructions may not be; (3) a `job_context(company)` prompt the user picks from the menu, like
  `interview_prep`; (4) one `find_job` tool returning the full best match, so a lookup is one call.
- **"Tell me about yourself / why this job" paragraph** (user, 2026-11-12): the tailoring agent
  also writes one per job, for application forms and interviews.
- **Embeddings as a free pre-filter** (user, 2026-12-07): embed each job and compare it with
  applied/deleted jobs to screen out obvious misses before the Gemini filter (a local embedding
  model costs nothing). Not for picking About Me categories - that rides on the tailoring call at
  no extra cost, and ownership-vs-growth depends on specific phrases embeddings don't capture.

## Rejected: Secret Hunter (secrethunter.io)
Investigated as an extra source; not pursued. Its `/jobs/search` endpoint has no public API - the
frontend calls it via POST with an `x-recaptcha-verified-token` header, and the server 403s
("Verification required") on requests missing a valid one. That token can only come from a real
browser completing Google's reCAPTCHA flow, so the only way in is full browser automation
(Playwright), not a lightweight `requests` scraper like `scraper.py`. Decided against it: heavier
to build and maintain (real Chromium dependency, fragile to their frontend/anti-bot changes) than
it's worth given the site doesn't carry that many additional listings anyway.
