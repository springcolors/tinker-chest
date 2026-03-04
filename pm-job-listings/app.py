import re
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, render_template

import requests

app = Flask(__name__)

SENIOR_PM_PATTERNS = re.compile(
    r'\b(sr\.?|senior|lead|principal|staff)\b.{0,30}\b(product manager|pm|product management)\b',
    re.IGNORECASE,
)
PM_PATTERNS = re.compile(
    r'\b(product manager|product management)\b',
    re.IGNORECASE,
)
SENIOR_PATTERNS = re.compile(
    r'\b(sr\.?|senior|lead|principal|staff)\b',
    re.IGNORECASE,
)


def is_senior_pm(title: str, tags: list[str] | None = None) -> bool:
    if not title:
        return False
    if SENIOR_PM_PATTERNS.search(title):
        return True
    # Title has PM and Senior separately
    if PM_PATTERNS.search(title) and SENIOR_PATTERNS.search(title):
        return True
    # Check tags if title only has senior
    if tags and SENIOR_PATTERNS.search(title):
        tags_text = " ".join(tags)
        if re.search(r'\bproduct\b', tags_text, re.IGNORECASE):
            return True
    return False


def salary_info(low: int | float | None, high: int | float | None) -> dict:
    """Return salary display string and whether it meets the $180K threshold."""
    threshold = 180_000
    if low and high:
        low, high = int(low), int(high)
        display = f"${low:,} – ${high:,}/yr"
        meets = low >= threshold
    elif low:
        low = int(low)
        display = f"${low:,}+/yr"
        meets = low >= threshold
    elif high:
        high = int(high)
        display = f"Up to ${high:,}/yr"
        meets = high >= threshold
    else:
        return {"display": "Pay not disclosed", "meets_threshold": None}
    return {"display": display, "meets_threshold": meets}


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------

def fetch_remoteok() -> list[dict]:
    """RemoteOK public API — no auth required."""
    url = "https://remoteok.com/api"
    headers = {"User-Agent": "SeniorPMJobTracker/1.0 (educational project)"}
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        # First item is legal notice metadata
        return [j for j in data if isinstance(j, dict) and "position" in j]
    except Exception as exc:
        print(f"[RemoteOK] error: {exc}")
        return []


def fetch_themuse() -> list[dict]:
    """The Muse public API — no auth required for basic use."""
    jobs: list[dict] = []
    page = 1
    try:
        while page <= 3:  # cap at 3 pages to be respectful
            resp = requests.get(
                "https://www.themuse.com/api/public/jobs",
                params={
                    "category": "Product Management",
                    "level": "Senior Level",
                    "location": "Flexible / Remote",
                    "page": page,
                    "api_key": "public",
                },
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            results = data.get("results", [])
            if not results:
                break
            jobs.extend(results)
            if page >= data.get("page_count", 1):
                break
            page += 1
    except Exception as exc:
        print(f"[TheMuse] error: {exc}")
    return jobs


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

def normalise_remoteok(raw: dict, cutoff: datetime) -> dict | None:
    epoch = raw.get("epoch")
    if not epoch:
        return None
    posted = datetime.fromtimestamp(int(epoch), tz=timezone.utc)
    if posted < cutoff:
        return None

    title = raw.get("position", "")
    tags = raw.get("tags", []) or []

    if not is_senior_pm(title, tags):
        return None

    sal = salary_info(raw.get("salary_min"), raw.get("salary_max"))
    return {
        "title": title,
        "company": raw.get("company", "Unknown"),
        "url": raw.get("url") or raw.get("apply_url") or "#",
        "salary": sal["display"],
        "meets_threshold": sal["meets_threshold"],
        "source": "RemoteOK",
        "posted": posted.strftime("%b %d, %Y %H:%M UTC"),
        "posted_iso": posted.isoformat(),
        "location": "Remote",
        "tags": tags[:6],
    }


def normalise_themuse(raw: dict, cutoff: datetime) -> dict | None:
    pub = raw.get("publication_date", "")
    if not pub:
        return None
    try:
        posted = datetime.fromisoformat(pub.replace("Z", "+00:00"))
    except ValueError:
        return None
    if posted < cutoff:
        return None

    title = raw.get("name", "") or raw.get("title", "")
    if not is_senior_pm(title):
        return None

    # Verify remote location
    locations = raw.get("locations", []) or []
    loc_names = [loc.get("name", "").lower() for loc in locations]
    if loc_names and not any(
        "remote" in l or "flexible" in l or "anywhere" in l for l in loc_names
    ):
        return None

    company = raw.get("company", {}).get("name", "Unknown")
    url = raw.get("refs", {}).get("landing_page", "#")
    sal = salary_info(None, None)  # Muse rarely has salary data

    return {
        "title": title,
        "company": company,
        "url": url,
        "salary": sal["display"],
        "meets_threshold": sal["meets_threshold"],
        "source": "The Muse",
        "posted": posted.strftime("%b %d, %Y %H:%M UTC"),
        "posted_iso": posted.isoformat(),
        "location": "Remote",
        "tags": [],
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/jobs")
def api_jobs():
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)

    jobs: list[dict] = []
    errors: list[str] = []

    # RemoteOK
    for raw in fetch_remoteok():
        result = normalise_remoteok(raw, cutoff)
        if result:
            jobs.append(result)

    # The Muse
    for raw in fetch_themuse():
        result = normalise_themuse(raw, cutoff)
        if result:
            jobs.append(result)

    # Deduplicate by URL
    seen: set[str] = set()
    unique: list[dict] = []
    for job in jobs:
        key = job["url"]
        if key not in seen:
            seen.add(key)
            unique.append(job)

    # Sort: jobs with known salary meeting threshold first, then others
    def sort_key(j: dict):
        meets = j.get("meets_threshold")
        return (0 if meets is True else (1 if meets is False else 2), j["posted_iso"])

    unique.sort(key=sort_key, reverse=False)

    return jsonify(
        {
            "jobs": unique,
            "total": len(unique),
            "fetched_at": now.isoformat(),
            "cutoff": cutoff.isoformat(),
            "errors": errors,
        }
    )


if __name__ == "__main__":
    app.run(debug=True, port=5050)
