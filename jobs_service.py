"""
Live Jobs Service for AnupPilot.
Supports JSearch (RapidAPI) and Adzuna India API with clean fallback messaging.
"""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlencode

logger = logging.getLogger(__name__)

_JOBS_CACHE: dict[tuple[str, str, str], tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL_SECONDS = 6 * 3600


def _get_setting(key: str, default: str = "") -> str:
    try:
        from flask import current_app, has_app_context
        if has_app_context():
            val = current_app.config.get(key)
            if val:
                return str(val).strip()
    except Exception:
        pass
    return str(os.environ.get(key, default)).strip()


def get_available_jobs(query: str = "", location: str = "India", job_type: str = "") -> dict:
    """
    Search live jobs/internships.

    Returns dict:
        {
            "jobs": [...],
            "source": "jsearch" | "adzuna" | "fallback",
            "configured": bool,
            "notice": str,
        }
    """
    query = (query or "").strip()
    location = (location or "India").strip()
    job_type = (job_type or "").strip()

    cache_key = (query.lower(), location.lower(), job_type.lower())
    now = time.time()
    with _CACHE_LOCK:
        hit = _JOBS_CACHE.get(cache_key)
        if hit and (now - hit[0]) < _CACHE_TTL_SECONDS:
            return {**hit[1], "cached": True}

    rapidapi_key = _get_setting("RAPIDAPI_KEY")
    adzuna_app_id = _get_setting("ADZUNA_APP_ID")
    adzuna_app_key = _get_setting("ADZUNA_APP_KEY")

    errors = []

    if rapidapi_key:
        try:
            jobs = _search_via_rapidapi(query, location, job_type, rapidapi_key)
            res = {
                "jobs": jobs,
                "source": "jsearch",
                "configured": True,
                "notice": "" if jobs else "No live jobs matched your search. Try broader keywords.",
            }
            if jobs:
                with _CACHE_LOCK:
                    _JOBS_CACHE[cache_key] = (time.time(), res)
            return res
        except Exception as exc:
            logger.warning("JSearch API error: %s", exc)
            errors.append(f"JSearch error: {exc}")

    if adzuna_app_id and adzuna_app_key:
        try:
            jobs = _search_via_adzuna(query, location, job_type, adzuna_app_id, adzuna_app_key)
            res = {
                "jobs": jobs,
                "source": "adzuna",
                "configured": True,
                "notice": "" if jobs else "No India jobs matched your search on Adzuna.",
            }
            if jobs:
                with _CACHE_LOCK:
                    _JOBS_CACHE[cache_key] = (time.time(), res)
            return res
        except Exception as exc:
            logger.warning("Adzuna API error: %s", exc)
            errors.append(f"Adzuna error: {exc}")

    if errors:
        notice = "Live job API request failed (" + "; ".join(errors) + "). You can still add vacancies manually."
        configured = True
    else:
        notice = (
            "Live job API keys are not configured yet. Add RAPIDAPI_KEY (JSearch) "
            "or ADZUNA_APP_ID + ADZUNA_APP_KEY in your .env file to fetch live vacancies, "
            "or add any company manually with '+ Add Vacancy'."
        )
        configured = False

    return {
        "jobs": [],
        "source": "fallback",
        "configured": configured,
        "notice": notice,
    }


def _search_via_rapidapi(query: str, location: str, job_type: str, api_key: str) -> list[dict]:
    """Search jobs via JSearch API on RapidAPI using documented snake_case response fields."""
    search_terms = query or "software intern developer"
    if location and location.lower() not in search_terms.lower():
        search_terms = f"{search_terms} in {location}"

    params = {
        "query": search_terms,
        "page": "1",
        "num_pages": "1",
    }

    jt_lower = job_type.lower()
    if "intern" in jt_lower:
        params["employment_types"] = "INTERN"
    elif "full" in jt_lower:
        params["employment_types"] = "FULLTIME"
    elif "part" in jt_lower:
        params["employment_types"] = "PARTTIME"
    elif "remote" in jt_lower:
        params["remote_jobs_only"] = "true"

    url = f"https://jsearch.p.rapidapi.com/search?{urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "X-RapidAPI-Key": api_key,
            "X-RapidAPI-Host": "jsearch.p.rapidapi.com",
            "User-Agent": "AnupPilot/1.0",
        },
        method="GET",
    )

    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    formatted = []
    for job in data.get("data", []) or []:
        city = job.get("job_city") or ""
        state = job.get("job_state") or ""
        country = job.get("job_country") or ""
        loc_parts = [p for p in [city, state, country] if p]
        job_location = ", ".join(loc_parts) or location
        if job.get("job_is_remote") and "remote" not in job_location.lower():
            job_location = f"{job_location} (Remote)"

        min_sal = job.get("job_min_salary")
        max_sal = job.get("job_max_salary")
        curr = job.get("job_salary_currency") or ""
        salary = ""
        if min_sal and max_sal:
            salary = f"{curr} {min_sal} - {max_sal}".strip()
        elif min_sal or max_sal:
            salary = f"{curr} {min_sal or max_sal}".strip()

        emp_raw = (job.get("job_employment_type") or "Full-time").upper()
        if "INTERN" in emp_raw:
            display_type = "Internship"
        elif job.get("job_is_remote"):
            display_type = "Remote"
        elif "PART" in emp_raw:
            display_type = "Part-time"
        else:
            display_type = "Full-time"

        desc = (job.get("job_description") or "").replace("\n", " ").strip()
        if len(desc) > 220:
            desc = desc[:217] + "..."

        posted = (job.get("job_posted_at_datetime_utc") or "")[:10]

        formatted.append({
            "id": str(job.get("job_id") or uuid.uuid4()),
            "title": job.get("job_title") or "Position",
            "company": job.get("employer_name") or "Company",
            "location": job_location,
            "job_type": display_type,
            "description": desc,
            "company_logo": job.get("employer_logo") or "",
            "apply_link": job.get("job_apply_link") or "#",
            "salary": salary,
            "posted_date": posted,
        })

    return formatted


def _search_via_adzuna(query: str, location: str, job_type: str, app_id: str, app_key: str) -> list[dict]:
    """Search jobs via Adzuna India API (/in/search/1) with safe nested-dict parsing."""
    base_url = "https://api.adzuna.com/v1/api/jobs/in/search/1"

    what_query = query or ("internship" if "intern" in job_type.lower() else "software developer")
    if "intern" in job_type.lower() and "intern" not in what_query.lower():
        what_query = f"{what_query} intern"

    params = {
        "app_id": app_id,
        "app_key": app_key,
        "what": what_query,
        "results_per_page": 12,
        "content-type": "application/json",
    }
    if location and location.lower() not in {"india", "remote", "anywhere"}:
        params["where"] = location

    url = f"{base_url}?{urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "AnupPilot/1.0"}, method="GET")

    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    formatted = []
    for job in data.get("results", []) or []:
        company_obj = job.get("company")
        company_name = (
            company_obj.get("display_name") if isinstance(company_obj, dict) else str(company_obj or "")
        ) or "Company"

        loc_obj = job.get("location")
        job_location = (
            loc_obj.get("display_name") if isinstance(loc_obj, dict) else str(loc_obj or "")
        ) or location

        cat_obj = job.get("category")
        cat_label = (
            cat_obj.get("label") if isinstance(cat_obj, dict) else str(cat_obj or "")
        )
        title = job.get("title") or "Position"
        display_type = "Internship" if "intern" in title.lower() or "intern" in job_type.lower() else (
            "Remote" if "remote" in (title + " " + job_location).lower() else "Full-time"
        )

        sal_min = job.get("salary_min")
        sal_max = job.get("salary_max")
        salary = ""
        if sal_min and sal_max:
            salary = f"INR {int(sal_min):,} - {int(sal_max):,}"
        elif sal_min or sal_max:
            salary = f"INR {int(sal_min or sal_max):,}"

        desc = (job.get("description") or "").replace("\n", " ").strip()
        if len(desc) > 220:
            desc = desc[:217] + "..."

        posted = (job.get("created") or "")[:10]

        formatted.append({
            "id": str(job.get("id") or uuid.uuid4()),
            "title": title,
            "company": company_name,
            "location": job_location,
            "job_type": display_type if display_type else (cat_label or "Full-time"),
            "description": desc,
            "company_logo": "",
            "apply_link": job.get("redirect_url") or "#",
            "salary": salary,
            "posted_date": posted,
        })

    return formatted
