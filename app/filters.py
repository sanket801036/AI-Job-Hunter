"""Skip lists = profile.yaml defaults + what I add from the dashboard, plus the
cached company sizes the "more than N employees" rule needs."""
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_profile, get_settings
from app.linkedin.company import CompanySize, fetch_size, normalise_url
from app.models import Company, Setting

log = logging.getLogger(__name__)

EXTRA_TITLE_WORDS = "extra_title_skip_words"
EXTRA_SKILLS = "extra_skills"
ABOUT_ME = "about_me"


def get_setting(db: Session, key: str, default):
    row = db.get(Setting, key)
    return row.value if row is not None else default


def set_setting(db: Session, key: str, value) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


def effective_profile(db: Session) -> dict:
    """profile.yaml with the dashboard's blocked companies and skip words merged in."""
    profile = dict(get_profile())
    blocked = db.scalars(select(Company.name).where(Company.blocked.is_(True))).all()
    profile["skip_companies"] = sorted({*profile.get("skip_companies", []), *blocked}, key=str.lower)
    extra = get_setting(db, EXTRA_TITLE_WORDS, [])
    profile["titles_skip"] = sorted({*profile.get("titles_skip", []), *extra}, key=str.lower)
    # skills I added from the dashboard because the LLM marked them missing
    known = {s.lower() for s in profile.get("skills", [])}
    profile["skills"] = list(profile.get("skills", [])) + [
        s for s in get_setting(db, EXTRA_SKILLS, []) if s.lower() not in known]
    profile["about_me"] = get_setting(db, ABOUT_ME, "")
    return profile


def add_skill(db: Session, skill: str) -> None:
    skill = skill.strip()
    if not skill:
        return
    current = get_setting(db, EXTRA_SKILLS, [])
    if skill.lower() not in {s.lower() for s in current}:
        set_setting(db, EXTRA_SKILLS, [*current, skill])


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; treat those as UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _cached(row: Company | None) -> tuple[bool, CompanySize | None]:
    """(is the cache still good, what it holds). None size = "we could not read it"."""
    if row is None:
        return False, None
    checked = _as_utc(row.size_checked_at)
    if checked is None:
        return False, None
    s = get_settings()
    days = s.company_size_cache_days if row.size_band else s.company_size_retry_days
    if datetime.now(timezone.utc) - checked > timedelta(days=days):
        return False, None
    if not row.size_band:
        return True, None
    return True, CompanySize(row.size_band, row.size_min, row.size_max)


def company_size(db: Session, name: str, linkedin_url: str = "",
                 client: httpx.Client | None = None) -> tuple[CompanySize | None, bool]:
    """Employee count for one company, read once and then reused.

    Returns (size, fetched). `size` is None when LinkedIn would not tell us. `fetched`
    says whether this call hit the network, so the caller can pace itself: the company
    page is rate limited far harder than the job pages.
    """
    row = db.scalar(select(Company).where(func.lower(Company.name) == name.strip().lower()))
    fresh, size = _cached(row)
    if fresh:
        return size, False

    url = normalise_url(linkedin_url or (row.linkedin_url if row else ""))
    size = fetch_size(url, client=client) if url else None

    if row is None:
        row = Company(name=name.strip())
        db.add(row)
    if url:
        row.linkedin_url = url
    row.size_band = size.band if size else ""
    row.size_min = size.minimum if size else None
    row.size_max = size.maximum if size else None
    row.size_checked_at = datetime.now(timezone.utc)
    db.flush()
    if size is None:
        log.info("company size unknown for %s", name)
    return size, bool(url)
