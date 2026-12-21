import os
import tempfile
from datetime import datetime, timedelta, timezone

_db = os.path.join(tempfile.mkdtemp(), "test_cleanup.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_db}"

from app.db import init_db, session_scope  # noqa: E402
from app.models import Application, Job  # noqa: E402
from scripts.cleanup_old_jobs import main as cleanup_main  # noqa: E402

OLD = datetime.now(timezone.utc) - timedelta(days=90)
RECENT = datetime.now(timezone.utc) - timedelta(days=1)


def test_old_unapplied_job_is_deleted():
    init_db()
    with session_scope() as s:
        s.add(Job(linkedin_id="old-1", title="Old", url="https://x", found_at=OLD))

    cleanup_main()

    with session_scope() as s:
        assert s.query(Job).filter_by(linkedin_id="old-1").first() is None


def test_old_applied_job_is_kept():
    init_db()
    with session_scope() as s:
        job = Job(linkedin_id="old-2", title="Old but applied", url="https://x", found_at=OLD)
        s.add(Application(job=job, platform="Easy Apply"))

    cleanup_main()

    with session_scope() as s:
        assert s.query(Job).filter_by(linkedin_id="old-2").first() is not None


def test_recent_job_is_kept():
    init_db()
    with session_scope() as s:
        s.add(Job(linkedin_id="new-1", title="New", url="https://x", found_at=RECENT))

    cleanup_main()

    with session_scope() as s:
        assert s.query(Job).filter_by(linkedin_id="new-1").first() is not None
