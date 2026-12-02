"""Tracks when the pipeline last actually scraped, so it can self-throttle to roughly every
config.SCRAPE_INTERVAL_HOURS and widen its search window to cover any gap after a long pause
(computer asleep/off) instead of missing everything posted during it.
"""

import json
import os
import time
from datetime import datetime, timezone

from jobbot.paths import SCRAPE_PROGRESS_PATH, SCRAPE_STATE_PATH


def get_last_scrape_time() -> datetime | None:
    if not SCRAPE_STATE_PATH.exists():
        return None
    with open(SCRAPE_STATE_PATH, encoding="utf-8") as f:
        data = json.load(f)
    return datetime.fromisoformat(data["last_scrape"])


def set_last_scrape_time(dt: datetime) -> None:
    with open(SCRAPE_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"last_scrape": dt.isoformat()}, f)


def hours_since_last_scrape() -> float | None:
    """None means no recorded scrape yet (fresh checkout) - callers should treat that as
    "always due" rather than crashing or assuming zero elapsed time."""
    last = get_last_scrape_time()
    if last is None:
        return None
    return (datetime.now(timezone.utc) - last).total_seconds() / 3600


# A progress file older than this belongs to a run that died without cleaning up (killed process,
# reboot). One LinkedIn search takes 1-2 minutes and the Gmail check a few, so a live run always
# updates it well within this.
PROGRESS_STALE_MINUTES = 20


def set_progress(label: str) -> None:
    """Record what the running scrape is doing, e.g. "LinkedIn 3/9". A file rather than a variable
    because a scheduled run is a separate process from the dashboard that shows it."""
    # Written to a temp file and swapped in, so the dashboard never reads a half-written file.
    # Never raises: a progress label must not stop a scrape.
    tmp = SCRAPE_PROGRESS_PATH.with_suffix(".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"label": label, "updated": datetime.now(timezone.utc).isoformat()}, f)
        for _ in range(5):
            try:
                os.replace(tmp, SCRAPE_PROGRESS_PATH)
                return
            except PermissionError:  # Windows: the dashboard has the file open this instant
                time.sleep(0.1)
    except OSError as e:
        print(f"[warning] couldn't write scrape progress: {e}")


def clear_progress() -> None:
    try:
        SCRAPE_PROGRESS_PATH.unlink(missing_ok=True)
    except OSError:
        pass  # held open this instant - it goes stale on its own (PROGRESS_STALE_MINUTES)


def get_progress() -> str | None:
    """The running scrape's label, or None when no scrape is running."""
    try:
        with open(SCRAPE_PROGRESS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        updated = datetime.fromisoformat(data["updated"])
    except (OSError, ValueError, KeyError):
        return None  # no file, or caught mid-write
    if (datetime.now(timezone.utc) - updated).total_seconds() > PROGRESS_STALE_MINUTES * 60:
        return None
    return data["label"]
