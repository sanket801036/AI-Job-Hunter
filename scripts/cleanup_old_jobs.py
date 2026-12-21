"""Delete jobs older than settings.job_retention_days to keep the database small
(Neon's free tier has a storage/compute quota - a scan every 10 minutes adds rows
fast). A job with an Application is never deleted, no matter how old: that is
real job-hunting history (interview rounds, referrals, notes), not scan noise.

Usage: python scripts/cleanup_old_jobs.py
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sqlalchemy import select

from app.config import get_settings
from app.db import init_db, session_scope
from app.models import Job


def main() -> None:
    init_db()
    cutoff = datetime.now(timezone.utc) - timedelta(days=get_settings().job_retention_days)
    with session_scope() as session:
        stale = session.scalars(
            select(Job).where(Job.found_at < cutoff, Job.application == None)  # noqa: E711
        ).all()
        for job in stale:
            if job.evaluation is not None:
                session.delete(job.evaluation)
            session.delete(job)
        print(f"deleted {len(stale)} job(s) found before {cutoff.date()} with no application")


if __name__ == "__main__":
    main()
