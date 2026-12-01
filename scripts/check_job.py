"""Print one job's current status and evaluation, by LinkedIn job id. Read-only,
for checking what happened to a specific job without needing DB access locally.

Usage: python scripts/check_job.py 4496250712
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sqlalchemy import select

from app.db import init_db, session_scope
from app.models import Job


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Usage: python scripts/check_job.py <linkedin_id>")
    linkedin_id = sys.argv[1]
    init_db()
    with session_scope() as session:
        job = session.scalar(select(Job).where(Job.linkedin_id == linkedin_id))
        if job is None:
            print(f"no job with linkedin_id={linkedin_id} in the database")
            return
        print(f"title: {job.title}")
        print(f"company: {job.company}")
        print(f"status: {job.status}")
        print(f"found_at: {job.found_at}")
        print(f"company_size_band: {job.company_size_band!r}")
        ev = job.evaluation
        if ev is None:
            print("evaluation: none yet")
        else:
            print(f"evaluation.provider: {ev.provider}")
            print(f"evaluation.eligible: {ev.eligible}")
            print(f"evaluation.match_score: {ev.match_score}")
            print(f"evaluation.reason: {ev.reason}")


if __name__ == "__main__":
    main()
