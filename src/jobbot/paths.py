"""Filesystem locations, resolved relative to the project root regardless of the process's cwd -
matters because pipeline.py/app.py (root shims) and Task Scheduler both run with the project root
as the working directory today, but nothing here should silently break if that ever changes.
"""

import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent  # src/jobbot/paths.py -> src/jobbot -> src -> root

DATA_DIR = ROOT_DIR / "data"
LOG_DIR = ROOT_DIR / "logs"
OUTPUT_DIR = DATA_DIR / "output"

# JOBBOT_DB_PATH lets qa/test_mcp_server.py point a spawned server at a throwaway DB instead of
# the real one - nothing in production sets it.
DB_PATH = Path(os.environ.get("JOBBOT_DB_PATH", DATA_DIR / "jobs.db"))
# The user's candidate profile (resume master record) - personal, so it lives in gitignored data/.
PROFILE_PATH = Path(os.environ.get("JOBBOT_PROFILE_PATH", DATA_DIR / "profile.md"))
SCRAPE_STATE_PATH = DATA_DIR / "scrape_state.json"
# What a running scrape is doing right now ("LinkedIn 3/9") - exists only while one runs.
SCRAPE_PROGRESS_PATH = DATA_DIR / "scrape_progress.json"
# Resume tailoring (personal content - gitignored data/). blocks.json = every approved resume
# building block; main.json = the main resume as a selection from them; jobs/ = per-job resumes.
# JOBBOT_RESUME_DIR: tests point this at a throwaway folder (same idea as JOBBOT_DB_PATH).
RESUME_DIR = Path(os.environ.get("JOBBOT_RESUME_DIR", DATA_DIR / "resume"))
RESUME_BLOCKS_PATH = RESUME_DIR / "blocks.json"
RESUME_MAIN_PATH = RESUME_DIR / "main.json"
RESUME_JOBS_DIR = RESUME_DIR / "jobs"
# One copy per distinct version of the main resume that was sent with an application - many
# applications share it instead of each keeping its own copy.
RESUME_MAIN_VERSIONS_DIR = RESUME_DIR / "main_versions"
# The academic transcript, appended after the resume page for "resume + transcript" downloads
# (applications that take a single upload). Optional - the button only shows when it exists.
RESUME_TRANSCRIPT_PATH = RESUME_DIR / "transcript.pdf"
# Gmail agent. The credentials file is the OAuth client downloaded from Google Cloud; the token is
# created on first login and is the real key to the mailbox - both stay in gitignored data/.
GMAIL_CREDENTIALS_PATH = DATA_DIR / "gmail_credentials.json"
GMAIL_TOKEN_PATH = DATA_DIR / "gmail_token.json"
GMAIL_STATE_PATH = DATA_DIR / "gmail_state.json"  # when the Gmail agent last finished a run

DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)
