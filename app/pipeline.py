"""One full run: search -> details -> eligibility -> Telegram. GitHub Actions calls this
every 10 minutes; it can also be run by hand with `python -m app.pipeline`.

Job statuses written here:
  new          found, not judged yet (LLM was down) - retried next run
  filtered     skipped by a fixed rule before any LLM call (skip list, title, company too small)
  not_eligible judged, not a fit
  eligible     judged a fit but not sent (Telegram down or per-run limit hit)
  notified     sent to Telegram
"""
import logging
import os
import random
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.db import init_db, release_lock, session_scope, try_lock
from app.filters import company_size, effective_profile, get_setting, set_setting
from app.judge import judge, pre_filter, size_filter
from app.linkedin import search as search_mod
from app.linkedin.detail import fetch_detail
from app.linkedin.search import HEADERS, dedupe, search
from app.llm.client import AllProvidersFailed
from app.models import Evaluation, Job, SearchProfile
from app.notify.telegram import send_job

log = logging.getLogger("pipeline")

MAX_NEW_JOBS_PER_RUN = 30  # keeps one run well inside the 10 minute window
MAX_NOTIFICATIONS_PER_RUN = 10
COMPANY_FETCH_PAUSE = (4, 7)  # the company page blocks quicker than the job pages
LOCK_SECONDS = 15 * 60  # a crashed run frees the lock after this


def ensure_default_profile(session) -> None:
    """First run: create a search profile from the .env settings so there is something to search."""
    if session.scalar(select(SearchProfile.id).limit(1)) is None:
        s = get_settings()
        session.add(SearchProfile(name="AI Engineer", keywords=s.search_keywords, hours=s.search_hours,
                                  work_types=s.search_work_types, geo_id=s.search_geo_id))
        session.flush()


def collect_new_jobs(session, client: httpx.Client, stats: dict | None = None) -> int:
    """Search every active profile and store jobs we have not seen before.

    Commits after every keyword rather than once at the end. With one keyword the
    whole loop used to finish fast enough that holding a single open transaction
    never mattered; with several keywords (each a LinkedIn search plus a 2-4s sleep,
    more with a 429 backoff) the transaction can sit idle long enough that Neon's
    pooler kills it with "idle in transaction timeout" before the final flush ever
    runs, losing every job found in the run. Committing per keyword keeps each open
    transaction to one quick INSERT, with no network I/O inside it.
    """
    stats = stats if stats is not None else {}
    stats["listed"] = 0
    pages = get_settings().search_pages
    seen = set(session.scalars(select(Job.linkedin_id)))
    added = 0
    profiles = session.scalars(select(SearchProfile).where(SearchProfile.active.is_(True))).all()
    for profile in profiles:
        for keyword in profile.keyword_list:
            cards = search(keyword, hours=profile.hours, work_types=profile.work_types,
                           geo_id=profile.geo_id, pages=pages, client=client, under_10=profile.under_10)
            stats["listed"] += len(cards)
            stats["linkedin_http"] = search_mod.last_status
            for card in dedupe(cards, seen):
                seen.add(card.linkedin_id)
                session.add(Job(linkedin_id=card.linkedin_id, title=card.title, company=card.company,
                                location=card.location, url=card.url, posted_at=card.posted_at,
                                company_url=card.company_url, search_profile_id=profile.id))
                added += 1
            session.commit()
            time.sleep(random.uniform(2, 4))
    return added


def check_company_size(session, job: Job, client: httpx.Client) -> str | None:
    """Look up how many people the company has and return a reason to skip, or None.

    Runs before the job detail request and the LLM call, so a company that is too
    small costs one cached lookup instead of a scrape plus tokens.
    """
    s = get_settings()
    if s.min_company_size <= 0:
        return None
    size, fetched = company_size(session, job.company, job.company_url, client=client)
    job.company_size_band = size.band if size else ""
    job.company_size_min = size.minimum if size else None
    job.company_size_max = size.maximum if size else None
    if fetched:
        time.sleep(random.uniform(*COMPANY_FETCH_PAUSE))
    return size_filter(size, s.min_company_size, s.notify_unknown_company_size)


def process_job(session, job: Job, client: httpx.Client, profile: dict) -> str:
    reason = pre_filter(job.title, job.company, profile) or check_company_size(session, job, client)
    if reason:
        session.add(Evaluation(job=job, reason=reason, provider="rule"))
        job.status = "filtered"
        return job.status

    if not job.description:
        detail = fetch_detail(job.linkedin_id, client=client)
        if detail is None:
            return job.status  # stays "new", retried next run
        job.description = detail.description
        job.seniority = detail.seniority
        job.employment_type = detail.employment_type
        job.applicants = detail.applicants
        job.posted_ago = detail.posted_ago
        job.easy_apply = detail.easy_apply
        job.apply_url = detail.apply_url
        time.sleep(random.uniform(2, 5))

    sp = job.search_profile
    # RESUME_TEXT: fallback for the DB-less scan (no Resume row to upload a file to yet)
    resume_text = sp.resume.text if sp and sp.resume else os.getenv("RESUME_TEXT", "")
    verdict, provider = judge(
        job.title, job.company, job.location, job.description,
        looking_for=sp.name if sp else "AI Engineer",
        resume_text=resume_text,
        profile=profile,
    )
    session.add(Evaluation(job=job, provider=provider, **verdict.model_dump()))
    job.status = "eligible" if verdict.eligible else "not_eligible"
    return job.status


def recheck_job(session, job: Job) -> None:
    """Judge a job again, e.g. after I added skills the LLM had marked missing."""
    if job.evaluation is not None:
        session.delete(job.evaluation)
        session.flush()
        session.expire(job, ["evaluation"])
    keep = job.status if job.status in ("applied", "saved", "skipped") else None
    job.status = "new"
    with httpx.Client(headers=HEADERS, timeout=20, follow_redirects=True) as client:
        status = process_job(session, job, client, effective_profile(session))
    if keep:
        job.status = keep
    elif status == "eligible":
        job.status = "notified"  # I am already looking at it, no need for a Telegram message


def run_once(source: str = "github") -> dict:
    init_db()
    stats = {"found": 0, "judged": 0, "eligible": 0, "notified": 0, "filtered": 0, "errors": 0}
    if not try_lock("scan", LOCK_SECONDS):
        log.info("another scan is running, skipping this one")
        return {**stats, "skipped": True}
    try:
        with httpx.Client(headers=HEADERS, timeout=20, follow_redirects=True) as client:
            with session_scope() as session:
                ensure_default_profile(session)
                stats["found"] = collect_new_jobs(session, client, stats)
            judge_pending(client, stats)
        notify_eligible(stats)
        with session_scope() as session:  # shown by the Telegram "status" command
            record = {"at": datetime.now(timezone.utc).isoformat(), "source": source, **stats}
            set_setting(session, "last_scan", record)
            history = get_setting(session, "scan_history", [])[-59:]
            set_setting(session, "scan_history", history + [record])
    finally:
        release_lock("scan")
    log.info("run finished: %s", stats)
    return stats


def judge_pending(client: httpx.Client, stats: dict) -> None:
    """Fetch details and ask the LLM for every job still marked "new"."""
    with session_scope() as session:
        profile = effective_profile(session)  # profile.yaml + blocked companies from the dashboard
        pending = session.scalars(
            select(Job).where(Job.status == "new").order_by(Job.found_at.desc()).limit(MAX_NEW_JOBS_PER_RUN)
        ).all()
        for job in pending:
            try:
                status = process_job(session, job, client, profile)
            except AllProvidersFailed as e:
                log.error("no LLM available, stopping this run: %s", e)
                stats["errors"] += 1
                break
            except Exception:
                log.exception("job %s failed", job.linkedin_id)
                stats["errors"] += 1
                continue
            session.commit()  # keep progress if a later job fails
            if status == "filtered":
                stats["filtered"] += 1
            elif status in ("eligible", "not_eligible"):
                stats["judged"] += 1


def notify_eligible(stats: dict) -> None:
    with session_scope() as session:
        to_send = session.scalars(
            select(Job).where(Job.status == "eligible").order_by(Job.found_at.desc())
            .limit(MAX_NOTIFICATIONS_PER_RUN)
        ).all()
        stats["eligible"] = len(to_send)
        for job in to_send:
            if send_job(job, job.evaluation):
                job.status = "notified"
                stats["notified"] += 1


def fetch_now(profile_ids: list[int], hours: int, under_10: bool, work_types: str) -> int:
    """Dashboard "Fetch now": search right away with the filters I picked, using the
    keywords of the chosen profiles. Returns how many new jobs were stored; judging
    them is done separately (in the background) by judge_pending()."""
    init_db()
    added = 0
    with httpx.Client(headers=HEADERS, timeout=20, follow_redirects=True) as client, session_scope() as session:
        seen = set(session.scalars(select(Job.linkedin_id)))
        for profile in session.scalars(select(SearchProfile).where(SearchProfile.id.in_(profile_ids))):
            for keyword in profile.keyword_list:
                cards = search(keyword, hours=hours, work_types=work_types, geo_id=profile.geo_id,
                               pages=1, client=client, under_10=under_10)
                for card in dedupe(cards, seen):
                    seen.add(card.linkedin_id)
                    session.add(Job(linkedin_id=card.linkedin_id, title=card.title, company=card.company,
                                    location=card.location, url=card.url, posted_at=card.posted_at,
                                    company_url=card.company_url, search_profile_id=profile.id))
                    added += 1
                time.sleep(random.uniform(1, 2))
    return added


def judge_and_notify_in_background() -> None:
    stats = {"judged": 0, "filtered": 0, "errors": 0, "eligible": 0, "notified": 0}
    if not try_lock("scan", LOCK_SECONDS):
        return  # the running scan will judge these jobs too
    try:
        with httpx.Client(headers=HEADERS, timeout=20, follow_redirects=True) as client:
            judge_pending(client, stats)
        notify_eligible(stats)
    except Exception:
        log.exception("background judging failed")
    finally:
        release_lock("scan")


def summary_text(stats: dict) -> str:
    if stats.get("skipped"):
        return "Another scan was already running, so its results will come from that one."
    text = (f"Scan finished: {stats['found']} new jobs, {stats['judged']} checked, "
            f"{stats['notified']} sent to you.")
    if stats.get("errors"):
        text += f" {stats['errors']} errors."
    return text


if __name__ == "__main__":
    import os

    from app.notify.telegram import send_message

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    result = run_once(source=os.getenv("SCAN_SOURCE", "github"))
    if os.getenv("NOTIFY_SUMMARY") == "true":
        send_message(summary_text(result))
